"""Portable artifact selection/installed-entry contract; no registry or providers."""
from __future__ import annotations

import os
from pathlib import Path
import socketserver
import tempfile
import threading
import unittest
from unittest.mock import patch

from package_smoke import TOKEN, artifacts_from_root, installed_node_command, npm_install_command, request


class PackageSmokeHelpers(unittest.TestCase):
    def test_artifacts_require_exactly_one_wheel_sdist_and_tgz(self):
        with tempfile.TemporaryDirectory(prefix="artifact root with spaces ") as folder:
            root = Path(folder)
            (root / "python").mkdir()
            (root / "node").mkdir()
            wheel = root / "python" / "one.whl"
            sdist = root / "python" / "one.tar.gz"
            npm = root / "node" / "one.tgz"
            wheel.touch()
            npm.touch()
            with self.assertRaisesRegex(ValueError, "expected exactly one"):
                artifacts_from_root(root)
            sdist.touch()
            self.assertEqual(artifacts_from_root(root), (wheel.resolve(), npm.resolve()))
            (root / "python" / "second.whl").touch()
            with self.assertRaisesRegex(ValueError, "found 2"):
                artifacts_from_root(root)

    def test_windows_installed_entry_requires_bin_shim_and_js(self):
        with tempfile.TemporaryDirectory(prefix="installed path with spaces ") as folder:
            prefix = Path(folder)
            modules = prefix / "node_modules"
            entry = modules / "llmrouter" / "dist" / "cli.js"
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
            entry = modules / "llmrouter" / "dist" / "cli.js"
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
