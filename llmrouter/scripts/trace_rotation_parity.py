"""Read actual retained Python and Node traces through the Python inspector.

Uses only synthetic events, both real writers and the public keyless CLI.
Run after building npm/llmrouter; no provider or network access.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from llmrouter.trace import TraceSink

ROOT = Path(__file__).resolve().parents[2]
NODE = r"""
import { readFileSync } from 'node:fs';
import { TraceSink } from './dist/index.js';
const sink = new TraceSink(process.argv[1], 1024, 8);
for (const [event, fields] of JSON.parse(readFileSync(0, 'utf8'))) {
    sink.write(event, fields);
}
sink.close();
"""


def write_trace(runtime: str, path: Path) -> None:
    rows = []
    for turn in range(6):
        fields = {"request_id": f"fixture-{turn}", "model_id": "older" if turn == 0 else "newer",
                  "backend_id": "fixture", "workload": "chat"}
        rows.append(("decision", {**fields, "text": "x" * 1500}))
        rows.append(("usage", {**fields, "cost_usd": 0 if turn == 0 else .001}))
    if runtime == "python":
        sink = TraceSink(str(path), max_bytes=1024, max_files=8)
        try:
            for event, fields in rows:
                sink.write(event, fields)
        finally:
            sink.close()
    else:
        subprocess.run(["node", "--input-type=module", "-e", NODE, str(path)],
                       cwd=ROOT / "npm/llmrouter", input=json.dumps(rows),
                       text=True, check=True, timeout=20)


def inspect_trace(path: Path) -> None:
    def cli(action: str, *args: str) -> str:
        result = subprocess.run([sys.executable, "-m", "llmrouter", "trace", action,
                                 str(path), *args], capture_output=True, text=True,
                                check=True, timeout=20)
        return result.stdout

    summary = json.loads(cli("summarize", "--json"))
    assert summary["events"] == {"decision": 6, "usage": 6}, summary
    assert summary["routing_mix"] == {"older": 1, "newer": 5}, summary
    assert summary["cost_coverage"] == {"usage_rows": 6, "priced_rows": 6, "unpriced_rows": 0}
    assert summary["cost_usd"] == .005, summary

    shown = cli("show", "--request-id", "fixture-0")
    event_no, row = shown.split("\n", 1)
    assert event_no == "# event 1" and json.loads(row)["model_id"] == "older"

    csv_path = path.parent / "export.csv"
    cli("export", "--out", str(csv_path))
    with csv_path.open(encoding="utf-8", newline="") as handle:
        assert [r["request_id"] for r in csv.DictReader(handle)] == [
            f"fixture-{turn}" for turn in range(6)
        ]

    report_path = path.parent / "report.html"
    cli("report", "--out", str(report_path))
    html = report_path.read_text(encoding="utf-8")
    assert "6/6 usage rows priced" in html and "$0.005000" in html and "older" in html


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="llmrouter-trace-rotation-") as tmp:
        for runtime in ("python", "node"):
            for name, first_segment in (
                ("trace.jsonl", "trace.1.jsonl.gz"),
                ("app.log", "app.log.1.gz"),
                ("trace", "trace.1.gz"),
            ):
                folder = Path(tmp) / runtime / name
                folder.mkdir(parents=True)
                path = folder / name
                write_trace(runtime, path)
                # Ensure the writer really rotated; an all-active fixture
                # cannot detect loss of older retained history.
                assert (folder / first_segment).is_file()
                inspect_trace(path)
                print(f"TRACE ROTATION {runtime} {name}: summarize/show/export/report PASS")


if __name__ == "__main__":
    main()
