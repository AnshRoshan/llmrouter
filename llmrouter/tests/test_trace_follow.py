"""Live trace following: complete-record cursors and observed rotation."""
from __future__ import annotations

import gzip
import json
import queue
import signal
import subprocess
import sys
import threading

import pytest

from llmrouter.trace import TraceSink
from llmrouter.traceview import follow_events, tail_follow_events


def _row(marker):
    return json.dumps({"marker": marker}, ensure_ascii=False).encode("utf-8") + b"\n"


def test_tail_handoff_retains_cursor_and_waits_for_complete_utf8(tmp_path, monkeypatch):
    path = tmp_path / "trace.jsonl"
    with gzip.open(tmp_path / "trace.1.jsonl.gz", "wb") as archive:
        archive.write(_row("archive"))
    path.write_bytes(_row("A") + _row("B"))
    stream = tail_follow_events(str(path), 2, poll_s=0)
    try:
        assert next(stream)["marker"] == "A"
        # An append between the initial snapshot and live handoff is not lost.
        partial = _row("Cé")
        split = partial.index(b"\xc3") + 1
        with path.open("ab") as f:
            f.write(partial[:split])
        assert next(stream)["marker"] == "B"
        calls = []

        def append_on_poll(_):
            assert not calls, "partial record was lost instead of retried"
            calls.append(True)
            with path.open("ab") as f:
                f.write(partial[split:] + b"{broken\n" + _row("D"))

        monkeypatch.setattr("time.sleep", append_on_poll)
        assert next(stream)["marker"] == "Cé"
        assert calls
        assert next(stream)["marker"] == "D"
    finally:
        stream.close()


def test_follow_default_start_and_shrink(tmp_path, monkeypatch):
    path = tmp_path / "trace.jsonl"
    path.write_bytes(_row("old" * 100))
    stream = follow_events(str(path), poll_s=0)
    try:
        assert next(stream)["marker"] == "old" * 100
        path.write_bytes(_row("new"))
        monkeypatch.setattr("time.sleep", lambda _: pytest.fail("shrink not detected"))
        assert next(stream)["marker"] == "new"
    finally:
        stream.close()


@pytest.mark.skipif(sys.platform != "linux", reason="open-descriptor rename control on Linux")
def test_retained_tail_includes_archive_and_recreation(tmp_path, monkeypatch):
    path = tmp_path / "trace.jsonl"
    with gzip.open(tmp_path / "trace.1.jsonl.gz", "wb") as archive:
        archive.write(_row("archived"))
    path.write_bytes(_row("active"))
    stream = tail_follow_events(str(path), 2, poll_s=0)
    try:
        assert next(stream)["marker"] == "archived"
        assert next(stream)["marker"] == "active"
        path.rename(tmp_path / "retired")

        def recreate(_):
            path.write_bytes(_row("recreated"))
            monkeypatch.setattr("time.sleep", lambda _: pytest.fail("replacement not detected"))

        monkeypatch.setattr("time.sleep", recreate)
        assert next(stream)["marker"] == "recreated"
    finally:
        stream.close()


def test_follow_holds_valid_json_until_newline(tmp_path, monkeypatch):
    path = tmp_path / "trace.jsonl"
    path.write_bytes(_row("partial")[:-1])
    calls = []

    def append_on_poll(_):
        assert not calls
        calls.append(True)
        with path.open("ab") as f:
            f.write(b"\n")

    monkeypatch.setattr("time.sleep", append_on_poll)
    stream = follow_events(str(path), poll_s=0)
    try:
        assert next(stream)["marker"] == "partial"
        assert calls
    finally:
        stream.close()


def test_follow_waits_for_missing_file(tmp_path, monkeypatch):
    path = tmp_path / "trace.jsonl"
    calls = []

    def create_on_poll(_):
        assert not calls
        calls.append(True)
        path.write_bytes(_row("created"))

    monkeypatch.setattr("time.sleep", create_on_poll)
    stream = tail_follow_events(str(path), 1, poll_s=0)
    try:
        assert next(stream)["marker"] == "created"
        assert calls
    finally:
        stream.close()


@pytest.mark.skipif(sys.platform != "linux", reason="real rotation witnessed on Linux")
def test_cli_follow_real_rotation_and_larger_replacement(tmp_path):
    path = tmp_path / "trace.jsonl"
    sink = TraceSink(str(path), max_bytes=1024)
    sink.write("decision", {"marker": "A"})
    sink.write("decision", {"marker": "B", "text": "x" * 1500})
    command = [sys.executable, "-m", "llmrouter", "trace", "tail",
               str(path), "--lines", "1"]
    ordinary = subprocess.run(command, text=True, capture_output=True, timeout=10,
                              check=True)
    assert [json.loads(line)["marker"] for line in ordinary.stdout.splitlines()] == ["B"]

    proc = subprocess.Popen(command + ["--follow"], text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE)
    assert proc.stdout is not None
    lines = queue.Queue()
    def read_stdout():
        for line in proc.stdout:
            lines.put(line)

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()
    try:
        def marker():
            return json.loads(lines.get(timeout=10))["marker"]

        assert marker() == "B"
        # B was read from the live descriptor before the initial tail output.
        # The next write rotates via TraceSink's real gzip/unlink path.
        sink.write("decision", {"marker": "C", "text": "y" * 1800})
        assert (tmp_path / "trace.1.jsonl.gz").exists()
        assert marker() == "C"
        sink.close()
        # Replacement larger than the old file: size-only detection is wrong.
        replacement = tmp_path / "replacement"
        replacement.write_bytes(_row("D" + "z" * 2000))
        assert replacement.stat().st_size > path.stat().st_size
        replacement.replace(path)
        assert marker() == "D" + "z" * 2000
        # No extra old record; an ordinary append must appear next.
        with path.open("ab") as f:
            f.write(_row("E"))
        assert marker() == "E"
        proc.send_signal(signal.SIGINT)
        assert proc.wait(timeout=10) == 0
    finally:
        sink.close()
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=10)
        reader.join(timeout=2)
        proc.stdout.close()
        assert proc.stderr is not None
        proc.stderr.close()
