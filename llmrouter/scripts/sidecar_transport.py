"""Real CLI sidecar transport regression: no provider calls, localhost only."""
from __future__ import annotations

import json
import socket
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import urlparse

from sidecar_http_parity import COMMANDS, ROOT, TOKEN, call, launch, row

READ_TIMEOUT = .4
MAX_BODY = 10 * 1024 * 1024
HOST = "127.0.0.1"


def connect(base: str) -> socket.socket:
    sock = socket.create_connection((HOST, urlparse(base).port), timeout=2)
    sock.settimeout(1)
    return sock


def header(path: str, *, length: int | None = None,
           extra: bytes = b"", close: bool = True) -> bytes:
    data = (
        f"POST {path} HTTP/1.1\r\nHost: {HOST}\r\n"
        f"Authorization: Bearer {TOKEN}\r\nContent-Type: application/json\r\n"
    ).encode()
    if length is not None:
        data += f"Content-Length: {length}\r\n".encode()
    if close:
        data += b"Connection: close\r\n"
    return data + extra + b"\r\n"


def status(sock: socket.socket, timeout: float = 1) -> int | None:
    sock.settimeout(timeout)
    first = bytearray()
    try:
        while b"\r\n" not in first and len(first) < 4096:
            part = sock.recv(4096)
            if not part:
                break
            first.extend(part)
    except (ConnectionResetError, BrokenPipeError):
        return None
    if not first:
        return None
    line = bytes(first).split(b"\r\n", 1)[0].split()
    assert len(line) >= 2 and line[0].startswith(b"HTTP/"), first
    return int(line[1])


def transact(base: str, data: bytes, *, half_close: bool = False) -> int | None:
    with connect(base) as sock:
        try:
            sock.sendall(data)
            if half_close:
                sock.shutdown(socket.SHUT_WR)
        except (ConnectionResetError, BrokenPipeError):
            return None
        return status(sock)


def drip(base: str, initial: bytes):
    """Stay below idle timeout, but exceed the absolute read deadline."""
    with connect(base) as sock:
        sock.sendall(initial)
        end = time.monotonic() + 1.2
        while time.monotonic() < end:
            time.sleep(.06)
            try:
                sock.sendall(b" ")
            except (ConnectionResetError, BrokenPipeError):
                break
        # The deadline either closed the socket or emitted a safe timeout.
        assert status(sock, timeout=.6) in (400, 408, None), "slow request escaped deadline"


def scenario(runtime: str, folder: Path):
    state = folder / f"{runtime}-transport-state.json"
    trace = folder / f"{runtime}-transport-trace.jsonl"
    with launch(runtime, state, trace, extra=(
        "--max-connections", "2", "--read-timeout-s", str(READ_TIMEOUT)
    )) as base:
        # Reserve both admitted sockets without finishing headers. A third
        # socket must be closed/rejected before unlimited workers can spawn.
        time.sleep(.03)
        with connect(base) as first, connect(base) as second:
            first.sendall(b"POST /decide HTTP/1.1\r\nHost: localhost\r\n")
            second.sendall(b"POST /decide HTTP/1.1\r\nHost: localhost\r\n")
            time.sleep(.03)
            with connect(base) as third:
                try:
                    third.sendall(
                        f"GET /healthz HTTP/1.1\r\nHost: {HOST}\r\n"
                        f"Authorization: Bearer {TOKEN}\r\nConnection: close\r\n\r\n".encode())
                    assert status(third, timeout=.3) in (None, 503), "connection cap bypassed"
                except (ConnectionResetError, BrokenPipeError):
                    pass
            time.sleep(.8)
            assert status(first, timeout=.5) in (None, 408)
            assert status(second, timeout=.5) in (None, 408)
        assert call(base, "/healthz")[0] == 200

        # Slow header and body drips stay below the idle timeout, but not the
        # total receive deadline. No partial body may reach router learning.
        drip(base, b"POST /decide HTTP/1.1\r\nHost: localhost\r\nX-Slow:")
        drip(base, header("/decide", length=100) + b"{")
        assert call(base, "/healthz")[0] == 200

        # Declared over-size is rejected immediately, without waiting for
        # the body, even when the client never transmits it.
        assert transact(base, header("/decide", length=MAX_BODY + 1)) == 400
        assert transact(base, header("/decide", length=0)) == 400
        assert transact(base, header("/decide", length=1, extra=b"Content-Length: 1\r\n")) == 400
        assert transact(base, header("/decide", length=1, extra=b"Transfer-Encoding: chunked\r\n")) == 400

        # A fully parseable JSON prefix with an unsatisfied length must never
        # be treated as complete. Half-close simulates an interrupted upload.
        valid = json.dumps(row("must-not-pin")).encode()
        assert transact(base, header("/decide", length=len(valid)+10) + valid,
                        half_close=True) in (400, None)
        invalid_utf8 = b'{"messages":[{"role":"user","content":"bad\xff"}]}'
        assert transact(base, header("/decide", length=len(invalid_utf8)) + invalid_utf8) == 400
        assert not state.exists(), "transport failure mutated session state"
        # Admitted connection/worker slots have all been released.
        assert call(base, "/decide", row("normal-after-errors"))[0] == 200
        assert 'sid:normal-after-errors' in json.loads(state.read_text())["sessions"]
        assert call(base, "/healthz")[0] == 200

    # Node already supports chunked HTTP uploads. Verify the new bounded
    # parser does not break normal chunking and rejects an actually oversized
    # chunked transfer without buffering beyond the limit.
    if runtime == "node":
        chunk_state = folder / "node-chunk-state.json"
        with launch(runtime, chunk_state, folder / "node-chunk-trace.jsonl",
                    extra=("--read-timeout-s", "5")) as base:
            with connect(base) as sock:
                data = json.dumps(row("chunked-normal")).encode()
                sock.sendall(header("/decide", extra=b"Transfer-Encoding: chunked\r\n")
                             + f"{len(data):x}\r\n".encode() + data + b"\r\n0\r\n\r\n")
                assert status(sock) == 200
            before = chunk_state.read_bytes()
            with connect(base) as sock:
                sock.settimeout(5)
                body = b"x" * (MAX_BODY + 1)
                sock.sendall(header("/decide", extra=b"Transfer-Encoding: chunked\r\n")
                             + f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n")
                assert status(sock, timeout=2) == 400
            assert chunk_state.read_bytes() == before
            assert call(base, "/healthz")[0] == 200

    for flag, value in (("--max-connections", "0"), ("--read-timeout-s", "0")):
        invalid = subprocess.run(
            COMMANDS[runtime] + [flag, value, "--port", "0"], cwd=ROOT,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10,
        )
        assert invalid.returncode != 0, invalid.stdout.decode(errors="replace")


def main():
    with tempfile.TemporaryDirectory(prefix="llmrouter-transport-") as tmp:
        for runtime in COMMANDS:
            scenario(runtime, Path(tmp))
    print("TRANSPORT: both CLI sidecars passed admission, header/body deadline, invalid length/UTF-8, oversize, disconnected client and healthy recovery")


if __name__ == "__main__":
    main()
