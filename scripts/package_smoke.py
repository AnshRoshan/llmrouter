"""Install local build artifacts and exercise their public CLI (never publish)."""
from __future__ import annotations

import argparse
from email.parser import Parser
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
from urllib.request import Request, urlopen

TOKEN = "offline-package-smoke-token"


def request(base: str, path: str, body: dict | None = None) -> dict:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
    with urlopen(Request(base + path, data=data, headers=headers), timeout=3) as resp:
        return json.load(resp)


def exercise(command: list[str], name: str, root: Path, env: dict[str, str],
             fixture: Path, expected_version: str) -> None:
    # Run outside the checkout: only the installed artifacts may provide CLI modules.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    args = command + ["serve", "--host", "127.0.0.1", "--port", str(port),
                      "--token", TOKEN, "--fleet-config", str(fixture),
                      "--outcomes-v2"]
    with tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(args, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
        try:
            deadline = time.monotonic() + 12
            while True:
                if proc.poll() is not None or time.monotonic() > deadline:
                    log.seek(0)
                    raise RuntimeError(f"{name} installed CLI failed to start: "
                                       + log.read(2000).decode(errors="replace"))
                try:
                    health = request(base, "/healthz")
                    break
                except (OSError, TimeoutError):
                    time.sleep(0.05)
            assert health.get("ok") is True
            assert health.get("version") == expected_version, health.get("version")
            assert health["models"] == 2 and health["backends"] == 2
            assert "outcomes_final_v2" in health["capabilities"]
            pair = {"model_id": "example/local-small", "backend_id": "local-region-a"}
            payload = {"request_id": "offline-package-smoke", "workload": "chat",
                       "messages": [{"role": "user", "content": "offline fixture"}],
                       "constraints": {"allowed_pairs": [pair]}}
            plan = request(base, "/decide/v2", payload)
            assert (plan["model_id"], plan["backend_id"]) == (pair["model_id"], pair["backend_id"])
            attempt = {"request_id": payload["request_id"], "decision_id": plan["decision_id"],
                       "event_id": "event-1", "attempt_id": "attempt-1",
                       "actual": pair, "outcome": "succeeded"}
            assert request(base, "/feedback/v2", attempt)["replayed"] is False
            final = {"request_id": payload["request_id"], "decision_id": plan["decision_id"],
                     "final_event_id": "final-1", "served_attempt_id": "attempt-1",
                     "outcome": "succeeded"}
            receipt = request(base, "/feedback/v2/final", final)
            assert receipt == {"replayed": False, "learning_applied": False}
            assert request(base, "/feedback/v2/final", final)["replayed"] is True
            print(f"{name} {expected_version}: installed CLI, explicit fleet, v2 attempt/final receipt PASS")
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--wheel", type=Path, required=True)
    parser.add_argument("--npm-package", type=Path, required=True)
    parser.add_argument("--fleet", type=Path, required=True)
    args = parser.parse_args()
    wheel, npm_pkg, fleet = (p.resolve(strict=True) for p in
                            (args.wheel, args.npm_package, args.fleet))
    with zipfile.ZipFile(wheel) as archive:
        matches = [n for n in archive.namelist() if n.endswith(".dist-info/METADATA")]
        if len(matches) != 1:
            raise ValueError("wheel must have one distribution metadata file")
        py_meta = Parser().parsestr(archive.read(matches[0]).decode("utf-8"))
    with tarfile.open(npm_pkg, "r:gz") as archive:
        member = archive.extractfile("package/package.json")
        if member is None:
            raise ValueError("npm tarball has no package manifest")
        js_meta = json.load(member)
    assert py_meta["Name"] == "llmrouter" and py_meta["Version"]
    assert js_meta["name"] == "llmrouter" and js_meta["version"]
    print(f"Built wheel: {py_meta['Name']} {py_meta['Version']} ({wheel.name})")
    print(f"Built npm tarball: {js_meta['name']} {js_meta['version']} ({npm_pkg.name})")
    print("Source commit:", os.environ.get("GITHUB_SHA") or
          subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip())
    # Prevent accidentally importing an editable checkout or inherited module path.
    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "NODE_PATH"):
        env.pop(key, None)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    npm = shutil.which("npm")
    if npm is None:
        raise RuntimeError("npm is required")
    with tempfile.TemporaryDirectory(prefix="llmrouter-package-smoke-") as tmp:
        root = Path(tmp)
        env["npm_config_cache"] = str(root / "npm-cache")
        fixture = root / "fleet.json"
        shutil.copyfile(fleet, fixture)
        pyenv = root / "python"
        subprocess.run([sys.executable, "-m", "venv", str(pyenv)], cwd=root, env=env,
                       check=True, timeout=60)
        python = pyenv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run([str(python), "-m", "pip", "install", "--no-index", "--no-deps", str(wheel)],
                       cwd=root, env=env, check=True, timeout=60)
        exercise([str(python), "-m", "llmrouter"], "Python wheel", root, env, fixture, py_meta["Version"])
        prefix = root / "node"
        prefix.mkdir()
        subprocess.run([npm, "install", "--offline", "--ignore-scripts", "--no-audit", "--no-fund",
                        "--prefix", str(prefix), str(npm_pkg)], cwd=root, env=env,
                       check=True, timeout=60)
        node_cli = prefix / "node_modules" / ".bin" / "llmrouter"
        exercise([str(node_cli)], "npm tarball", root, env, fixture, js_meta["version"])


if __name__ == "__main__":
    main()
