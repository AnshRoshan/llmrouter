"""Install local build artifacts and exercise their public CLI (never publish)."""
from __future__ import annotations

import argparse
from email.parser import Parser
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile

TOKEN = "offline-package-smoke-token"


def request(port: int, path: str, body: dict | None = None, *, timeout: float = 3) -> dict:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
    # Literal loopback only: HTTPConnection bypasses OS/environment proxy
    # selection and does not follow redirects to another service.
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET" if data is None else "POST", path, body=data, headers=headers)
        resp = conn.getresponse()
        if resp.status != 200:
            raise OSError(f"unexpected HTTP status {resp.status}")
        return json.load(resp)
    finally:
        conn.close()


def exercise_eval(command: list[str], name: str, root: Path, env: dict[str, str]) -> None:
    # Run the installed offline CLI, including the real stdin parser and its
    # diagnostics (an import-only smoke would not exercise the command entry).
    args = command + ["eval", "--data", "-", "--json"]
    valid = json.dumps({"text": "offline artifact fixture", "workload": "chat"}) + "\n"
    result = subprocess.run(args, input=valid, capture_output=True, encoding="utf-8",
                            cwd=root, env=env, timeout=30, check=True)
    report = json.loads(result.stdout)
    assert report["schema"] == "llmrouter-eval-v1"
    assert report["cases"] == report["routed"] == 1
    for invalid, expected in (('{"text": "fixture-not-echoed"', "invalid JSON"),
                              ("[]", "expected a JSON object")):
        result = subprocess.run(args, input=valid + "# comment\n\n" + invalid,
                                capture_output=True, encoding="utf-8", cwd=root, env=env,
                                timeout=30, check=False)
        assert result.returncode == 2, (name, result.returncode)
        assert result.stdout == ""
        assert result.stderr == f"error: line 4: {expected}\n", (name, result.stderr)
    print(f"{name}: installed CLI stdin eval and malformed-row diagnostics PASS")


def exercise(command: list[str], name: str, root: Path, env: dict[str, str],
             fixture: Path, expected_version: str) -> None:
    # Run outside the checkout: only the installed artifacts may provide CLI modules.
    exercise_eval(command, name, root, env)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    args = command + ["serve", "--host", "127.0.0.1", "--port", str(port),
                      "--token", TOKEN, "--fleet-config", str(fixture),
                      "--outcomes-v2"]
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(args, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 30
            last_probe = "not attempted"
            while True:
                exit_code = proc.poll()
                remaining = deadline - time.monotonic()
                if exit_code is not None or remaining <= 0:
                    log.seek(0)
                    child_status = "still running" if exit_code is None else f"exited {exit_code}"
                    raise RuntimeError(f"{name} installed CLI failed readiness ({child_status}; "
                                       f"last loopback probe: {last_probe}); startup log: "
                                       + log.read(2000).decode(errors="replace"))
                try:
                    health = request(port, "/healthz", timeout=min(3, remaining))
                    break
                except (OSError, http.client.HTTPException, ValueError) as exc:
                    # HTTP parser errors may embed raw response fragments;
                    # report their type only. Socket errors and our explicit
                    # status diagnostic supply useful, bounded detail.
                    last_probe = type(exc).__name__
                    if not isinstance(exc, (http.client.HTTPException, ValueError)):
                        last_probe += f": {exc}"[:240]
                    time.sleep(min(0.05, max(0, deadline - time.monotonic())))
            assert health.get("ok") is True
            assert health.get("version") == expected_version, health.get("version")
            assert health["models"] == 2 and health["backends"] == 2
            assert "outcomes_final_v2" in health["capabilities"]
            pair = {"model_id": "example/local-small", "backend_id": "local-region-a"}
            payload = {"request_id": "offline-package-smoke", "workload": "chat",
                       "messages": [{"role": "user", "content": "offline fixture"}],
                       "constraints": {"allowed_pairs": [pair]}}
            plan = request(port, "/decide/v2", payload)
            assert (plan["model_id"], plan["backend_id"]) == (pair["model_id"], pair["backend_id"])
            attempt = {"request_id": payload["request_id"], "decision_id": plan["decision_id"],
                       "event_id": "event-1", "attempt_id": "attempt-1",
                       "actual": pair, "outcome": "succeeded"}
            assert request(port, "/feedback/v2", attempt)["replayed"] is False
            final = {"request_id": payload["request_id"], "decision_id": plan["decision_id"],
                     "final_event_id": "final-1", "served_attempt_id": "attempt-1",
                     "outcome": "succeeded"}
            receipt = request(port, "/feedback/v2/final", final)
            assert receipt == {"replayed": False, "learning_applied": False}
            assert request(port, "/feedback/v2/final", final)["replayed"] is True
            print(f"{name} {expected_version}: installed CLI, explicit fleet, v2 attempt/final receipt PASS")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def single_artifact(folder: Path, pattern: str) -> Path:
    if folder.is_symlink() or not folder.is_dir():
        raise ValueError(f"expected a real artifact directory: {folder}")
    files = list(folder.glob(pattern))
    if len(files) != 1:
        raise ValueError(f"expected exactly one {pattern} artifact in {folder}; found {len(files)}")
    artifact = files[0]
    if artifact.is_symlink() or not artifact.is_file() or artifact.stat().st_size <= 0:
        raise ValueError(f"expected a nonempty regular {pattern} artifact in {folder}")
    return artifact.resolve(strict=True)


def artifacts_from_root(root: Path) -> tuple[Path, Path]:
    # Both workflows build the wheel from their newly generated sdist. Reject
    # extra entries too: the publisher will receive the entire Python artifact,
    # not just the wheel selected by the smoke test.
    python, node = root / "python", root / "node"
    sdist = single_artifact(python, "*.tar.gz")
    wheel = single_artifact(python, "*.whl")
    npm_pkg = single_artifact(node, "*.tgz")
    if ({entry.name for entry in python.iterdir()} != {sdist.name, wheel.name}
            or {entry.name for entry in node.iterdir()} != {npm_pkg.name}):
        raise ValueError("unexpected extra artifact entries")
    return wheel, npm_pkg


def check_artifact_labels(wheel: Path, npm_pkg: Path, python_version: str, npm_version: str) -> None:
    # Exact inventory already checked; keep each independently versioned
    # package's filename consistent with its parsed distribution metadata.
    # The source archive was built and used to build the wheel by the build
    # job; this name check is not a separate source-install test.
    sdist = single_artifact(wheel.parent, "*.tar.gz")
    if (not wheel.name.startswith(f"llmprism-{python_version}-")
            or sdist.name != f"llmprism-{python_version}.tar.gz"
            or npm_pkg.name != f"llmprism-{npm_version}.tgz"):
        raise ValueError("artifact filenames do not match distribution versions")


def npm_install_command(npm: str, node: str, *, windows: bool) -> list[str]:
    if windows:
        # setup-node's Windows npm.cmd lives next to its npm-cli.js. Invoke
        # the actual JS tool directly when available, rather than relying
        # on command-shell quoting of file paths with spaces.
        cli = Path(npm).resolve().parent / "node_modules" / "npm" / "bin" / "npm-cli.js"
        if cli.is_file():
            return [node, str(cli)]
    return [npm]


def installed_node_command(prefix: Path, node: str, *, windows: bool) -> list[str]:
    modules = prefix / "node_modules"
    entry = modules / "llmprism" / "dist" / "cli.js"
    shim = modules / ".bin" / ("llmrouter.cmd" if windows else "llmrouter")
    if not entry.is_file() or not shim.is_file():
        raise ValueError("installed npm package has no CLI entry or bin shim")
    if windows:
        # Verify npm installed the Windows shim, then run its installed JS
        # entry through Node so Popen can terminate the actual sidecar.
        return [node, str(entry)]
    if shim.resolve() != entry.resolve():
        raise ValueError("installed npm bin shim does not point to the CLI entry")
    return [str(shim)]


def main() -> None:
    parser = argparse.ArgumentParser()
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--wheel", type=Path)
    source.add_argument("--artifact-root", type=Path, help="directory containing python/ and node/ build artifacts")
    parser.add_argument("--npm-package", type=Path)
    parser.add_argument("--fleet", type=Path, required=True)
    args = parser.parse_args()
    if args.artifact_root is not None:
        if args.npm_package is not None:
            parser.error("--npm-package cannot be combined with --artifact-root")
        wheel, npm_pkg = artifacts_from_root(args.artifact_root)
    else:
        if args.npm_package is None:
            parser.error("--npm-package is required with --wheel")
        wheel, npm_pkg = args.wheel.resolve(strict=True), args.npm_package.resolve(strict=True)
    fleet = args.fleet.resolve(strict=True)
    with zipfile.ZipFile(wheel) as archive:
        matches = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        if len(matches) != 1:
            raise ValueError("wheel must have one distribution metadata file")
        py_meta = Parser().parsestr(archive.read(matches[0]).decode("utf-8"))
        assert "llmrouter/py.typed" in archive.namelist(), "wheel missing public type marker"
    with tarfile.open(npm_pkg, "r:gz") as archive:
        member = archive.extractfile("package/package.json")
        if member is None:
            raise ValueError("npm tarball has no package manifest")
        js_meta = json.load(member)
        assert {"package/dist/index.js", "package/dist/index.d.ts", "package/dist/cli.js"} <= set(archive.getnames())
    assert js_meta.get("bin", {}).get("llmrouter") in ("./dist/cli.js", "dist/cli.js")
    assert not any(js_meta.get(field) for field in ("dependencies", "optionalDependencies", "peerDependencies")), "unexpected npm runtime dependencies"
    assert py_meta["Name"] == "llmprism" and py_meta["Version"]
    assert js_meta["name"] == "llmprism" and js_meta["version"]
    if args.artifact_root is not None:
        check_artifact_labels(wheel, npm_pkg, py_meta["Version"], js_meta["version"])
    print(f"Built wheel: {py_meta['Name']} {py_meta['Version']} ({wheel.name})")
    print(f"Built npm tarball: {js_meta['name']} {js_meta['version']} ({npm_pkg.name})")
    print("Source commit:", os.environ.get("GITHUB_SHA") or
          subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip())
    # Prevent accidentally importing an editable checkout or inherited module path.
    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "NODE_PATH", "NODE_OPTIONS"):
        env.pop(key, None)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PYTHONUNBUFFERED"] = "1"
    npm = shutil.which("npm")
    node = shutil.which("node")
    if npm is None or node is None:
        raise RuntimeError("npm and node are required")
    with tempfile.TemporaryDirectory(prefix="llmrouter-package-smoke-") as tmp:
        root = Path(tmp)
        env["npm_config_cache"] = str(root / "npm-cache")
        fixture = root / "fleet.json"
        shutil.copyfile(fleet, fixture)
        pyenv = root / "python"
        subprocess.run([sys.executable, "-m", "venv", str(pyenv)], cwd=root, env=env,
                       check=True, timeout=120)
        python = pyenv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run([str(python), "-m", "pip", "install", "--no-index", "--no-deps", str(wheel)],
                       cwd=root, env=env, check=True, timeout=60)
        exercise([str(python), "-m", "llmrouter"], "Python wheel", root, env, fixture, py_meta["Version"])
        prefix = root / "node"
        prefix.mkdir()
        npm_cmd = npm_install_command(npm, node, windows=os.name == "nt")
        subprocess.run(npm_cmd + ["install", "--offline", "--ignore-scripts", "--no-audit", "--no-fund",
                                  "--prefix", str(prefix), str(npm_pkg)], cwd=root, env=env,
                       check=True, timeout=60)
        node_cmd = installed_node_command(prefix, node, windows=os.name == "nt")
        exercise(node_cmd, "npm tarball", root, env, fixture, js_meta["version"])


if __name__ == "__main__":
    main()
