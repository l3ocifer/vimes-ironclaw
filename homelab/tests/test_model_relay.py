"""Run with: python3 -m unittest discover homelab/tests"""
import http.client
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / "config"))
import model_relay


class Gateway(BaseHTTPRequestHandler):
    seen = []
    status = 200

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append((self.path, dict(self.headers), body))
        self.send_response(self.status)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for part in (b"data: one\n\n", b"data: two\n\n"):
            self.wfile.write(part)

    def log_message(self, *_):
        pass


def serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class RelayTest(unittest.TestCase):
    def setUp(self):
        Gateway.seen, Gateway.status = [], 200
        self.gateway, self.relay = serve(Gateway), serve(model_relay.Relay)
        os.environ.update(AGENT_ID="someone", LLM_API_KEY="real-key",
                          GATEWAY_URL=f"http://127.0.0.1:{self.gateway.server_port}")
        for server in (self.gateway, self.relay):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

    def post(self, body, path=model_relay.PATH, headers=None):
        link = http.client.HTTPConnection("127.0.0.1", self.relay.server_port, timeout=5)
        self.addCleanup(link.close)
        link.request("POST", path, body, headers or {})
        answer = link.getresponse()
        return answer.status, answer.read()

    def test_adds_the_name_and_the_real_key(self):
        sent = {"model": "fleet", "user": "leo", "stream": True, "messages": []}
        status, data = self.post(json.dumps(sent), headers={"Authorization": "Bearer placeholder"})
        self.assertEqual((status, data), (200, b"data: one\n\ndata: two\n\n"))
        path, headers, body = Gateway.seen[0]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(headers["Authorization"], "Bearer real-key")
        self.assertEqual(body, {**sent, "user": "someone"})

    def test_passes_refusals_on(self):
        Gateway.status = 429
        self.assertEqual(self.post('{"model": "fleet"}')[0], 429)

    def test_nothing_else_reaches_the_gateway(self):
        for body in ('{"model": "claude-opus-max"}', '{"messages": []}', "[]", "not json"):
            self.assertEqual(self.post(body)[0], 400, body)
        self.assertEqual(self.post('{"model": "fleet"}', path="/key/generate")[0], 404)
        self.assertEqual(self.post('{"model": "fleet"}', headers={"Content-Length": "99999999"})[0], 413)
        self.assertEqual(Gateway.seen, [])

    def test_a_dead_gateway_is_an_error_not_a_hang(self):
        os.environ["GATEWAY_URL"] = "http://127.0.0.1:1"
        self.assertEqual(self.post('{"model": "fleet"}')[0], 502)


if __name__ == "__main__":
    unittest.main()
