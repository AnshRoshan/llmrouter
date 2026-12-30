"""Portable artifact selection/installed-entry contract; no registry or providers."""
from __future__ import annotations

import os
from pathlib import Path
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import patch

from package_smoke import (TOKEN, artifacts_from_root, check_artifact_labels,
                           installed_node_command, npm_install_command, request)


class PackageSmokeHelpers(unittest.TestCase):
    def test_artifacts_require_exactly_one_wheel_sdist_and_tgz(self):
        with tempfile.TemporaryDirectory(prefix="artifact root with spaces ") as folder:
            root = Path(folder)
            (root / "python").mkdir()
            (root / "node").mkdir()
            wheel = root / "python" / "one.whl"
            sdist = root / "python" / "one.tar.gz"
            npm = root / "node" / "one.tgz"
            wheel.write_bytes(b"wheel fixture")
            npm.write_bytes(b"npm fixture")
            with self.assertRaisesRegex(ValueError, "expected exactly one"):
                artifacts_from_root(root)
            sdist.write_bytes(b"sdist fixture")
            self.assertEqual(artifacts_from_root(root), (wheel.resolve(), npm.resolve()))
            (root / "python" / "second.whl").touch()
            with self.assertRaisesRegex(ValueError, "found 2"):
                artifacts_from_root(root)

    def make_artifacts(self, root):
        python, node = root / "python", root / "node"
        python.mkdir(); node.mkdir()
        wheel, sdist, npm_pkg = (python / "llmprism-1.2.3rc1-py3-none-any.whl",
                                python / "llmprism-1.2.3rc1.tar.gz", node / "llmprism-4.5.6-rc.1.tgz")
        for artifact in (wheel, sdist, npm_pkg):
            artifact.write_bytes(b"inventory fixture")
        return wheel, sdist, npm_pkg

    def test_artifact_root_refuses_unconsumed_entries_and_nonregular_matches(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            wheel, sdist, npm_pkg = self.make_artifacts(root)
            self.assertEqual(artifacts_from_root(root), (wheel.resolve(), npm_pkg.resolve()))
            for entry in (wheel.parent / "extra.txt", npm_pkg.parent / "extra.txt"):
                with self.subTest(entry=entry.name, directory=entry.parent.name):
                    entry.write_bytes(b"extra file")
                    with self.assertRaisesRegex(ValueError, "unexpected extra"):
                        artifacts_from_root(root)
                    entry.unlink()
            for path in (wheel, sdist, npm_pkg):
                with self.subTest(artifact=path.name):
                    path.unlink()
                    with self.assertRaisesRegex(ValueError, "expected exactly one"):
                        artifacts_from_root(root)
                    path.mkdir()
                    with self.assertRaisesRegex(ValueError, "nonempty regular"):
                        artifacts_from_root(root)
                    path.rmdir(); path.touch()
                    with self.assertRaisesRegex(ValueError, "nonempty regular"):
                        artifacts_from_root(root)
                    path.write_bytes(b"restored fixture")
                    extra = path.with_name("extra" + (".tar.gz" if path == sdist else path.suffix))
                    extra.write_bytes(b"ambiguous fixture")
                    with self.assertRaisesRegex(ValueError, "found 2"):
                        artifacts_from_root(root)
                    extra.unlink()
            extra_dir = wheel.parent / "subdir"
            extra_dir.mkdir()
            with self.assertRaisesRegex(ValueError, "unexpected extra"):
                artifacts_from_root(root)

    @unittest.skipIf(os.name == "nt", "Windows symlink creation requires special privileges")
    def test_artifact_root_refuses_symlink_files_and_directories(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            wheel, sdist, npm_pkg = self.make_artifacts(root)
            for artifact in (wheel, sdist, npm_pkg):
                target = root / "target"
                artifact.rename(target); artifact.symlink_to(target)
                with self.assertRaisesRegex(ValueError, "nonempty regular"):
                    artifacts_from_root(root)
                artifact.unlink(); target.rename(artifact)
            target_dir = root / "moved"
            npm_pkg.parent.rename(target_dir); npm_pkg.parent.symlink_to(target_dir, target_is_directory=True)
            with self.assertRaisesRegex(ValueError, "real artifact directory"):
                artifacts_from_root(root)

    def test_artifact_root_labels_match_independent_versions(self):
        with tempfile.TemporaryDirectory() as folder:
            wheel, sdist, npm_pkg = self.make_artifacts(Path(folder))
            check_artifact_labels(wheel, npm_pkg, "1.2.3rc1", "4.5.6-rc.1")
            for python_version, npm_version in (("1.2.4", "4.5.6-rc.1"), ("1.2.3rc1", "4.5.7")):
                with self.assertRaisesRegex(ValueError, "distribution versions"):
                    check_artifact_labels(wheel, npm_pkg, python_version, npm_version)
            sdist.rename(sdist.with_name("llmprism-1.2.2.tar.gz"))
            with self.assertRaisesRegex(ValueError, "distribution versions"):
                check_artifact_labels(wheel, npm_pkg, "1.2.3rc1", "4.5.6-rc.1")

    def test_windows_installed_entry_requires_bin_shim_and_js(self):
        with tempfile.TemporaryDirectory(prefix="installed path with spaces ") as folder:
            prefix = Path(folder)
            modules = prefix / "node_modules"
            entry = modules / "llmprism" / "dist" / "cli.js"
            entry.parent.mkdir(parents=True)
            entry.touch()
            shim = modules / ".bin" / "llmrouter.cmd"
            shim.parent.mkdir()
            with self.assertRaisesRegex(ValueError, "no CLI entry or bin shim"):
                installed_node_command(prefix, "node.exe", windows=True)
            shim.touch()
            self.assertEqual(installed_node_command(prefix, "node.exe", windows=True),
                             ["node.exe", str(entry)])

    @unittest.skipIf(os.name == "nt", "POSIX npm uses symlinks, not Windows shims")
    def test_posix_installed_entry_requires_link_to_correct_bin(self):
        with tempfile.TemporaryDirectory() as folder:
            prefix = Path(folder)
            modules = prefix / "node_modules"
            entry = modules / "llmprism" / "dist" / "cli.js"
            entry.parent.mkdir(parents=True)
            entry.touch()
            shim = modules / ".bin" / "llmrouter"
            shim.parent.mkdir()
            shim.touch()
            with self.assertRaisesRegex(ValueError, "does not point"):
                installed_node_command(prefix, "/usr/bin/node", windows=False)
            shim.unlink()
            shim.symlink_to(entry)
            self.assertEqual(installed_node_command(prefix, "/usr/bin/node", windows=False), [str(shim)])

    def test_windows_setup_node_npm_entry_uses_node_for_paths(self):
        with tempfile.TemporaryDirectory(prefix="node installation ") as folder:
            root = Path(folder)
            npm = root / "npm.cmd"
            npm.touch()
            node = root / "node.exe"
            node.touch()
            self.assertEqual(npm_install_command(str(npm), str(node), windows=True), [str(npm)])
            cli = root / "node_modules" / "npm" / "bin" / "npm-cli.js"
            cli.parent.mkdir(parents=True)
            cli.touch()
            self.assertEqual(npm_install_command(str(npm), str(node), windows=True),
                             [str(node), str(cli.resolve())])


class LoopbackProbeContracts(unittest.TestCase):
    def with_response(self, response, check):
        received = []

        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                # Use bare TCPServer here so the probe test itself is not
                # dependent on HTTPServer.server_bind's reverse-DNS lookup.
                while line := self.rfile.readline(2048):
                    received.append(line)
                    if line == b"\r\n":
                        break
                self.wfile.write(response)

        with socketserver.TCPServer(("127.0.0.1", 0), Handler) as server:
            server.timeout = 3
            thread = threading.Thread(target=server.handle_request, daemon=True)
            thread.start()
            try:
                check(server.server_address[1])
            finally:
                thread.join(timeout=5)
            self.assertFalse(thread.is_alive(), "loopback probe did not complete")
        return b"".join(received)

    def test_probe_directly_contacts_numeric_loopback_despite_proxy_environment(self):
        body = b'{"ok":true}'
        response = (b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: "
                    + str(len(body)).encode() + b"\r\n\r\n" + body)
        proxy = "http://127.0.0.1:1"
        with patch.dict(os.environ, {"HTTP_PROXY": proxy, "http_proxy": proxy,
                                     "ALL_PROXY": proxy, "NO_PROXY": "", "no_proxy": ""}):
            got = self.with_response(response, lambda port: self.assertEqual(request(port, "/healthz"), {"ok": True}))
        self.assertTrue(got.startswith(b"GET /healthz HTTP/1.1\r\n"), got)
        self.assertIn(f"authorization: bearer {TOKEN}".encode().lower(), got.lower())

    def test_probe_reports_redirect_status_without_following(self):
        response = (b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/other\r\n"
                    b"Content-Length: 0\r\nConnection: close\r\n\r\n")

        def check(port):
            with self.assertRaisesRegex(OSError, "unexpected HTTP status 302"):
                request(port, "/healthz")

        self.with_response(response, check)


if __name__ == "__main__":
    unittest.main()
