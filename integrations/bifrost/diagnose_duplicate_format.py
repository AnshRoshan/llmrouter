"""Optional Linux negative diagnostic for pinned Bifrost duplicate formats.

This reproduces a known normalization gap, not an acceptance test, security
sandbox, or production parser. Exit 3 means the pinned gap was reproduced.
Other mismatches are inconclusive/errors, not evidence of a fix. Never run in
default CI. Use only trusted ABI-matched builds and synthetic loopback data.
"""
import argparse
import fcntl
import hashlib
import importlib.util
import json
import pathlib
import socket
import struct
import sys

EXPECTED_FIXTURE = "bd2a10939df04a411d7e92595ff44a799ee5d73212a8d68492519ad587b94bf9"  # #179


def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1 << 20):
            h.update(block)
    return h.hexdigest()


def isolate_check():
    if not __debug__:
        raise RuntimeError("do not disable verification")
    assert [line.split(":")[0].strip()
            for line in pathlib.Path("/proc/net/dev").read_text().splitlines()[2:]] == ["lo"]
    assert all(line.split()[0] == "lo"
               for line in pathlib.Path("/proc/net/route").read_text().splitlines()[1:])
    assert all(line.split()[-1] == "lo"
               for line in pathlib.Path("/proc/net/ipv6_route").read_text().splitlines())
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        req = struct.pack("16sh", b"lo", 0)
        flags = struct.unpack("16sh", fcntl.ioctl(s.fileno(), 0x8913, req)[:18])[1]
        fcntl.ioctl(s.fileno(), 0x8914, struct.pack("16sh", b"lo", flags | 1))


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    for arg in ("bifrost", "plugin"):
        ap.add_argument("--" + arg, type=lambda p: pathlib.Path(p).resolve(), required=True)
        ap.add_argument("--" + arg + "-sha256", required=True,
                        help="recorded digest of your own trusted pinned ABI-matched build")
    ap.add_argument("--fixture", type=lambda p: pathlib.Path(p).resolve(),
                    default=pathlib.Path(__file__).resolve().with_name("smoke_bifrost.py"),
                    help="exact #179 structured host fixture")
    args = ap.parse_args()
    isolate_check()
    if sha256(args.fixture) != EXPECTED_FIXTURE:
        ap.error("requires exact reviewed #179 structured smoke fixture (see RFC)")
    for path, digest in ((args.bifrost, args.bifrost_sha256), (args.plugin, args.plugin_sha256)):
        if sha256(path) != digest:
            ap.error(f"artifact digest mismatch: {path.name}")
        print(f"{path.name} sha256={digest}", flush=True)
    print("Recorded artifact hashes match; only loopback network interface/routes", flush=True)

    spec = importlib.util.spec_from_file_location("proof", args.fixture)
    p = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(p)
    existing = p.structured_schema_checks
    def witness(port, trace, host_log, side, a, b):
        existing(port, trace, host_log, side, a, b)
        plain = b'{"type":"text"}'
        literal = b'"response_format":'
        escaped = b'"response_fo\\u0072mat":'
        cases = [
            ("text-then-schema", literal + plain + b',' + literal + p.FORMAT_RAW, False),
            ("schema-then-text", literal + p.FORMAT_RAW + b',' + literal + plain, True),
            ("escaped-text-then-schema", escaped + plain + b',' + literal + p.FORMAT_RAW, False),
            ("schema-then-escaped-text", literal + p.FORMAT_RAW + b',' + escaped + plain, True),
            ("literal-text-then-escaped-schema", literal + plain + b',' + escaped + p.FORMAT_RAW, False),
            ("escaped-schema-then-literal-text", escaped + p.FORMAT_RAW + b',' + literal + plain, True),
        ]
        def counts():
            return side.post_arrivals, a.post_arrivals, b.post_arrivals
        def bounded(path):
            with path.open("rb") as stream:
                data = stream.read(p.MAX_TRACE_BYTES + 1)
            assert len(data) <= p.MAX_TRACE_BYTES
            return data
        for name, fields, first_schema in cases:
            for explicit in (False, True):
                target = "mock-b/" + p.MODEL if explicit else "llmrouter-auto"
                body = (b'{"model":' + json.dumps(target).encode("ascii")
                        + b',"messages":[{"role":"user","content":"synthetic duplicate raw ingress probe"}],'
                          b'"stream":false,' + fields + b'}')
                try:
                    p.fixture_json(body)
                except AssertionError as e:
                    assert str(e) == "duplicate decoded fixture field"
                else:
                    raise AssertionError("missing duplicate decoded key")
                before, gets = counts(), side.get_arrivals
                oldtrace, oldlog = bounded(trace), bounded(host_log)
                code, response, headers = p.req_raw(port, body, key=p.VK_B_ONLY, metadata=True)
                delta = tuple(y - x for x, y in zip(before, counts()))
                posttrace = bounded(trace)
                if not explicit and first_schema:
                    assert code == 400 and delta == (0, 0, 0)
                    assert p.fixture_json(response)["error"]["message"] == (
                        "could not auto resolve a provider for the request, please specify a provider explicitly")
                    assert posttrace == oldtrace and side.get_arrivals == gets
                    newlog = bounded(host_log)
                    assert newlog.startswith(oldlog)
                    assert b'for this response format; use an explicit provider/model' in newlog[len(oldlog):]
                    info = "intended-denial"
                else:
                    assert code == 200
                    assert p.fixture_json(response)["choices"][0]["message"]["content"] == "mock-b"
                    assert headers["x-bifrost-routing-info-provider"] == "mock-b"
                    assert headers.get("x-bifrost-routing-info-is-fallback", "").lower() != "true"
                    assert delta == (0 if explicit else 1, 0, 1)
                    assert b.provider_statuses[-1] == 200
                    assert b.received_headers[-1]["authorization"] == "Bearer " + p.PROVIDER_KEYS["mock-b"]
                    assert side.get_arrivals == gets
                    fmt = p.fixture_json(b.raw_posts[-1])["response_format"]
                    observed = p.raw_member(b.raw_posts[-1], ("response_format",))
                    if first_schema:
                        assert explicit and fmt["type"] == "json_schema" and observed == p.FORMAT_RAW
                    else:
                        assert fmt == {"type":"text"} and observed == plain
                        assert p.SCHEMA_MARKER.encode("ascii") not in b.raw_posts[-1]
                    if explicit:
                        assert posttrace == oldtrace
                    else:
                        assert posttrace.startswith(oldtrace) and len(posttrace) > len(oldtrace)
                        assert side.calls[-1]["constraints"]["allowed_pairs"] == [
                            {"model_id":"fixture-chat", "backend_id":"backend-b"}]
                    info = "provider-format=" + fmt["type"]
                assert p.SCHEMA_MARKER.encode("ascii") not in posttrace
                assert all(p.SCHEMA_MARKER.encode("ascii") not in m for m in side.raw_posts)
                print(name, "explicit" if explicit else "alias", code,
                      "POSTs(side,A,B)=", delta, info, flush=True)
        print("KNOWN GAP: 3/6 ambiguous alias inputs reached the inference mock as text; "
              "3/6 were denied as schema. Six explicit controls kept the first format. "
              "This is not a passing acceptance test.", flush=True)
    p.structured_schema_checks = witness
    p.smoke(args.bifrost, args.plugin, real_sidecar=True, structured_only=True)
    return 3  # An observed ingress ambiguity blocks structured auto-routing.


if __name__ == "__main__":
    sys.exit(main())
