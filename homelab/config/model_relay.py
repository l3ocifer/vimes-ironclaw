#!/usr/bin/env python3
"""Put Vimes's name on his own model requests.

The gateway answers the shared `fleet` model only when a request carries the
agent's key and a matching `user` field. IronClaw 1.4.1 cannot send that field,
so this relay adds it. It listens inside the pod only, holds the model key so
the agent's container does not have to, and passes on nothing but chat requests
for `fleet`.
"""
import http.client
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

MODEL = "fleet"
PATH = "/v1/chat/completions"
MAX_BODY = 4 * 1024 * 1024
# The gateway gives up on this model after 180 seconds.
TIMEOUT = 190


def label(raw, name):
    """The request with this agent's name on it, or None if it isn't allowed."""
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(body, dict) or body.get("model") != MODEL:
        return None
    return json.dumps({**body, "user": name}).encode()


class Relay(BaseHTTPRequestHandler):
    def fail(self, status, message):
        data = json.dumps({"error": {"message": message}}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/health":
            return self.fail(200, "ok")
        return self.fail(404, "only chat requests are relayed")

    def do_POST(self):
        if self.path != PATH:
            return self.fail(404, "only chat requests are relayed")
        try:
            size = int(self.headers.get("Content-Length", ""))
        except ValueError:
            return self.fail(411, "a length is required")
        if not 0 < size <= MAX_BODY:
            return self.fail(413, "the request is too large")
        body = label(self.rfile.read(size), os.environ["AGENT_ID"])
        if body is None:
            return self.fail(400, f"only the {MODEL} model is relayed")
        target = urlsplit(os.environ["GATEWAY_URL"])
        upstream = http.client.HTTPConnection(target.hostname, target.port, timeout=TIMEOUT)
        started = False
        try:
            upstream.request("POST", PATH, body, {
                "Authorization": "Bearer " + os.environ["LLM_API_KEY"],
                "Content-Type": "application/json",
            })
            answer = upstream.getresponse()
            self.send_response(answer.status)
            started = True
            self.send_header("Content-Type", answer.getheader("Content-Type", "application/json"))
            self.end_headers()  # HTTP/1.0: the end of the connection ends the answer
            while chunk := answer.read1(65536):
                self.wfile.write(chunk)
                self.wfile.flush()
        except (OSError, http.client.HTTPException) as error:
            print("relay:", type(error).__name__, file=sys.stderr, flush=True)
            if not started:
                self.fail(502, "the model gateway did not answer")
        finally:
            upstream.close()

    def log_message(self, *_):
        pass  # never log what he is asked or what he says


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 4010), Relay).serve_forever()
