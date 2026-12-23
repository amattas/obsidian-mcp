"""Exercise only synthetic stateless MCP endpoints on loopback."""

import importlib.util
import json
import math
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[2]
path = root / "integrations" / "hermes" / "obsidian-shared" / "transport.py"
if not path.is_file():  # Test the distribution extracted by a user.
    path = Path(__file__).resolve().parents[1] / "transport.py"
spec = importlib.util.spec_from_file_location("wire", path)
wire = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wire)

TOKEN = "local-test-" + "x" * 32


class Peer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append((self.headers, req))
        method = req["method"]
        status = 200
        media = "application/json"
        packet = {"jsonrpc": "2.0", "id": req.get("id")}
        if method == "server/discover":
            status = self.server.probe
            packet["result"] = {"supportedVersions": self.server.versions}
        elif method == "initialize":
            packet["result"] = {"protocolVersion": "2025-11-25"}
        elif method == "notifications/initialized":
            status = 202
        elif self.server.reply:
            packet.update(self.server.reply)
        elif req["params"]["name"] == "update_memory":
            packet["result"] = {
                "structuredContent": {"ok": False, "error": {"code": "conflict"}}
            }
        else:
            media = "text/event-stream"
            packet["result"] = {"content": [{"type": "text", "text": '{"ok":true}'}]}
        data = json.dumps(packet).encode()
        if media == "text/event-stream":
            data = (
                b": heartbeat\r\n\r\ndata: \r\n\r\n"
                b'event: message\ndata: {"jsonrpc":"2.0","method":"notifications/message"}\n\n'
                b"event: message\r\ndata: "
                + data[:1]
                + b"\r\ndata: "
                + data[1:]
                + b"\r\n\r\n"
            )
        if status == 202:
            data = b""
        self.send_response(status)
        if status == 307:
            self.send_header("Location", "/another/secret")
        if self.server.session:
            self.send_header("Mcp-Session-Id", "stateful")
        self.send_header("Content-Type", media)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.server.drip and method == "tools/call":
            # Keep individual read gaps below the socket timeout.
            try:
                for part in [data[i : i + 16] for i in range(0, len(data), 16)]:
                    self.wfile.write(part)
                    time.sleep(0.06)
            except OSError:
                pass  # client enforced its wall-clock deadline
        else:
            self.wfile.write(data)


class TestTransport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.peer = ThreadingHTTPServer(("127.0.0.1", 0), Peer)
        cls.endpoint = f"http://127.0.0.1:{cls.peer.server_port}/secret/mcp"
        cls.base = f"http://127.0.0.1:{cls.peer.server_port}/mcp"
        threading.Thread(target=cls.peer.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.peer.shutdown()
        cls.peer.server_close()

    def setUp(self):
        self.peer.seen = []
        self.peer.probe = 200
        self.peer.reply = {}
        self.peer.session = False
        self.peer.drip = False
        self.peer.versions = ["2026-07-28"]

    def test_modern_headers_and_error_preserved(self):
        with wire.Client(self.base, token=TOKEN) as client:
            result = client.call("update_memory", {})
        self.assertEqual(result, {"ok": False, "error": {"code": "conflict"}})
        self.assertEqual(len(self.peer.seen), 2)
        for headers, req in self.peer.seen:
            self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
            self.assertNotIn(TOKEN, json.dumps(req))
            self.assertEqual(headers["Mcp-Method"], req["method"])
            self.assertEqual(headers["MCP-Protocol-Version"], "2026-07-28")
            self.assertEqual(
                req["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"],
                "2026-07-28",
            )
        self.assertEqual(self.peer.seen[-1][0]["Mcp-Name"], "update_memory")

    def test_handshake_and_sse_text(self):
        self.peer.probe = 400
        with wire.Client(self.endpoint) as client:
            self.assertEqual(client.call("search_memories", {}), {"ok": True})
        self.assertEqual(
            [r["method"] for _, r in self.peer.seen],
            [
                "server/discover",
                "initialize",
                "notifications/initialized",
                "tools/call",
            ],
        )
        self.assertNotIn("id", self.peer.seen[2][1])
        self.assertTrue(all("Authorization" not in h for h, _ in self.peer.seen))
        self.assertEqual(self.peer.seen[-1][0]["MCP-Protocol-Version"], "2025-11-25")

    def test_no_redirect_or_fallback_on_http_failure(self):
        for status in (301, 307, 401, 403, 404, 429, 500):
            with self.subTest(status=status):
                self.peer.probe = status
                self.peer.seen.clear()
                with (
                    self.assertRaises(RuntimeError) as caught,
                    wire.Client(self.base, token=TOKEN),
                ):
                    self.fail("HTTP failure accepted")
                self.assertEqual(len(self.peer.seen), 1)
                self.assertNotIn("secret", str(caught.exception))
                self.assertNotIn(TOKEN, str(caught.exception))

    def test_unknown_tool_only(self):
        for reply in (
            {"error": {"code": -32602, "message": "Unknown tool: recall_memories"}},
            {
                "result": {
                    "isError": True,
                    "content": [
                        {"type": "text", "text": "Unknown tool: 'recall_memories'"}
                    ],
                }
            },
        ):
            with self.subTest(reply=reply), wire.Client(self.base) as client:
                self.peer.reply = reply
                with self.assertRaises(wire.ToolUnavailable):
                    client.call("recall_memories", {})
                self.peer.reply = {}
                self.assertEqual(client.call("search_memories", {}), {"ok": True})

    def test_invalid_replies_never_trigger_fallback_or_write_retry(self):
        good = {"structuredContent": {"ok": True}}
        for reply in (
            {"error": {"code": -32602, "message": "Bad project key"}},
            {"error": {"code": -32602, "message": "Unknown tool: recall_memories"}},
            {"error": {"code": -32603, "message": "internal " + TOKEN}},
            {"result": {"isError": True, "content": [{"type": "text", "text": TOKEN}]}},
            {"result": {"resultType": "input_required", **good}},
            {"result": {"structuredContent": {"ok": 1}}},
            {"result": good, "error": {"code": -32603}},
            {"jsonrpc": "1.0", "result": good},
            {"id": 9999, "result": good},
            {"id": 2.0, "result": good},
        ):
            with self.subTest(reply=reply), wire.Client(self.endpoint) as client:
                self.peer.reply = reply
                n = len(self.peer.seen)
                with self.assertRaises(RuntimeError) as raised:
                    client.call("update_memory", {})
                self.assertNotIsInstance(raised.exception, wire.ToolUnavailable)
                self.assertNotIn(TOKEN, str(raised.exception))
                self.assertNotIn("secret", str(raised.exception))
                self.assertEqual(len(self.peer.seen), n + 1)

    def test_unknown_version_or_stateful_session_refused(self):
        for versions, session in [(["future"], False), (["2026-07-28"], True)]:
            self.peer.versions, self.peer.session = versions, session
            with self.assertRaises(RuntimeError), wire.Client(self.endpoint):
                self.fail("Unsupported MCP service accepted")

    def test_bounded_replies(self):
        for op in ["search_memories", "update_memory"]:
            with (
                wire.Client(self.endpoint) as client,
                patch.object(wire, "_LIMIT", 16),
                self.assertRaises(RuntimeError),
            ):
                client.call(op, {})

    def test_slow_stream_cannot_extend_job_timeout(self):
        self.peer.drip = True
        start = time.monotonic()
        with (
            wire.Client(self.base, timeout=0.3) as client,
            self.assertRaises(RuntimeError),
        ):
            client.call("search_memories", {})
        self.assertLess(time.monotonic() - start, 0.8)

    def test_endpoint_validation(self):
        for url in (
            "http://example.org/mcp",
            "https://user:pass@host/mcp",
            "https://host/mcp?",
            "https://host/mcp#frag",
            "https://host/mcp\n",
            "https://host:0/mcp",
            "https://host:999999/mcp",
            "file:///tmp/mcp",
            "http://127.0.0.1.example.org/mcp",
            "http://[::1]/mcp\\secret",
        ):
            with self.assertRaises(ValueError):
                wire.validate_url(url)
        for url in (
            "https://example.org/mcp",
            "http://127.0.0.1/mcp",
            "http://[::1]:8000/mcp",
        ):
            self.assertIsNone(wire.validate_url(url))

    def test_prevent_mixing_credentials(self):
        full = "https://example.org/app/private-key/private-hash/mcp"
        self.assertIsNone(wire.validate_url(full))
        self.assertIsNone(wire.validate_url(self.base, token=TOKEN))
        with self.assertRaises(ValueError) as raised:
            wire.Client(full, token=TOKEN)
        self.assertNotIn("private-key", str(raised.exception))
        self.assertNotIn(TOKEN, str(raised.exception))
        self.assertFalse(self.peer.seen)

    def test_token_timeout_validation(self):
        for token in (
            "_",
            "-" * 32,
            TOKEN + "\n",
            TOKEN + " ",
            TOKEN + "💡",
            "a" * 257,
        ):
            with self.assertRaises(ValueError) as raised:
                wire.Client(self.base, token=token)
            self.assertNotIn(token, str(raised.exception))
        for timeout in (0, -1, math.inf, math.nan):
            with self.assertRaises(ValueError):
                wire.Client(self.base, timeout=timeout)
        for token in ("", "A" * 32, "_" * 255 + "z"):
            self.assertIsNone(wire.validate_token(token))


if __name__ == "__main__":
    unittest.main()
