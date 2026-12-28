"""The smoke harness's own limits, against stand-ins for the Node sidecar. Needs `node`, no gateway."""
import contextlib
import http.server
import io
import os
import pathlib
import tempfile
import time
import unittest
from unittest import mock

import smoke

# Called like the real CLI: serve --host 127.0.0.1 --port N --token T
CHILD = """
const [port, token] = [process.argv[6], process.argv[8]];
%s;
require("node:http").createServer((req, res) => { %s }).listen(port, "127.0.0.1");
"""
HEALTHY = """
const ok = req.headers.authorization === "Bearer " + token;
res.writeHead(ok ? 200 : 401);
res.end(JSON.stringify({ ok, capabilities: ["allowed_pairs_v1"] }));
"""


class Trap(http.server.BaseHTTPRequestHandler):
    """Counts the requests that a proxy or a redirect took away from the sidecar."""

    def do_GET(self):
        self.server.calls += 1
        self.send_response(204)
        self.end_headers()

    def log_message(self, *_):
        pass


class NodeSidecarTest(unittest.TestCase):
    @contextlib.contextmanager
    def child(self, answer, deadline, first=""):
        """The sidecar context over a child that answers so, and what it prints on a failure."""
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stderr(io.StringIO()) as stderr:
            cli = pathlib.Path(folder) / "cli.cjs"
            cli.write_text(CHILD % (first, answer))
            yield smoke.node_sidecar(cli, deadline), stderr

    @contextlib.contextmanager
    def trap(self):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Trap)
        server.calls = 0
        with smoke.running(server):
            yield server
        self.assertEqual(server.calls, 0)

    def test_a_slow_child_is_given_up_at_the_deadline(self):
        # Healthy at once with the token, then this answer without it.
        refusing = "if (req.headers.authorization) { %s } else { %%s }" % HEALTHY
        drip = "res.writeHead(401); setInterval(() => res.write(' '), 50);"
        log = f"console.log(token, {smoke.PROMPT_MARKER!r})"
        for name, answer in (
            ("never answers", ""),
            ("answers byte by byte", "res.writeHead(200); setInterval(() => res.write(' '), 50);"),
            ("never refuses", refusing % ""),
            ("refuses byte by byte", refusing % drip),
        ):
            with self.subTest(name), self.child(answer, 2, log) as (sidecar, stderr):
                start = time.monotonic()
                with self.assertRaisesRegex(AssertionError, "not healthy within deadline"), sidecar:
                    pass
                self.assertLess(time.monotonic() - start, 4)
                self.assertIn("[redacted synthetic marker] [redacted synthetic marker]", stderr.getvalue())
                self.assertNotIn(smoke.KEYS["LLMROUTER_TOKEN"], stderr.getvalue())
                self.assertNotIn(smoke.PROMPT_MARKER, stderr.getvalue())

    def test_a_success_after_the_deadline_is_refused(self):
        with self.child(HEALTHY, 10) as (sidecar, _):
            real = smoke.call_sidecar

            def late(*args, **kwargs):
                result = real(*args, **kwargs)
                clock.return_value += 11
                return result

            with mock.patch.object(smoke.time, "monotonic", return_value=100.) as clock, \
                    mock.patch.object(smoke, "call_sidecar", late), \
                    self.assertRaisesRegex(AssertionError, "not healthy within deadline"), sidecar:
                pass

    def test_no_proxy_and_no_redirect_takes_a_request_away(self):
        with self.trap() as trap:
            with mock.patch.dict(os.environ, {"http_proxy": smoke.url(trap), "no_proxy": "", "NO_PROXY": ""}):
                with self.child(HEALTHY, 15) as (sidecar, _), sidecar:
                    pass
            redirect = f"res.writeHead(302, {{ location: '{smoke.url(trap)}/healthz' }}); res.end('{{}}');"
            with self.child(redirect, 15) as (sidecar, _):
                with self.assertRaisesRegex(AssertionError, "health check failed"), sidecar:
                    pass


if __name__ == "__main__":
    unittest.main()
