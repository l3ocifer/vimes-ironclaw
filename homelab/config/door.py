#!/usr/bin/env python3
"""The one way in and out for an agent on the Blink moderation desk.

It runs beside the agent, whose own server listens inside the pod only.

In:  POST /review takes lines of codes and nothing else, and only while his limits
     hold and his stop switch is off. GET /ready says whether it would.
Out: his model requests, to the shared `fleet` model only, and only while a review is
     open, so old or scheduled work can't start by itself. The gateway wants his name
     on each one, which his software can't send, so this adds it with his key. Tools
     that aren't on his list are removed from each request, and a reply that calls one
     anyway never reaches him. That holds whatever his settings say.

agent.py has what differs between agents.
"""
import http.client
import json
import os
import re
import signal
import socket
import struct
import sys
import threading
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import agent

MODEL = "fleet"
CHAT = "/v1/chat/completions"
MODEL_BODY = 4 * 1024 * 1024
MODEL_LINE = 1024 * 1024
REVIEW_BODY = 96 * 1024
# The gateway gives up on this model after 180 seconds.
MODEL_SECONDS = 190
REVIEW_SECONDS = 240
CHECK_EVERY = 30

model_slots = threading.BoundedSemaphore(4)
one_review = threading.Lock()
review_open = threading.Event()  # set once his limits are known to hold
state = ["still starting"]  # Runtime limits. The stop switch is checked live.
noted = set()


def log(message):
    print("door:", message, file=sys.stderr, flush=True)


def note(message):
    """Log something that may repeat, once."""
    if message not in noted:
        noted.add(message)
        log(message)


def stop_problem():
    # Anything at this path counts, including a folder or a dangling symlink.
    try:
        os.lstat(os.environ["HARDSTOP_PATH"])
    except FileNotFoundError:
        return None
    except OSError:
        return "cannot check the stop switch"
    return "the stop switch is on"


def with_stop(found):
    stopped = stop_problem()
    return [stopped, *found] if stopped else found


def problems():
    """Why the runtime's limits may not hold right now."""
    try:
        return agent.problems()
    except Exception as error:  # an answer we can't read is never a pass
        return [f"no usable answer from the runtime ({type(error).__name__})"]


def watch():
    previous = list(state)
    while True:
        try:
            agent.settle()
        except Exception as error:
            log(f"could not apply his limits yet ({type(error).__name__})")
        found = problems()
        state[:] = found
        current = with_stop(found)
        if current != previous:
            log("; ".join(current) or "his limits hold")
        previous = current
        time.sleep(5 if current else CHECK_EVERY)


def dress(raw):
    """His model request with his name on it and only his tools in it, or None."""
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    if not isinstance(body, dict) or body.get("model") != MODEL:
        return None
    body["user"] = os.environ["AGENT_ID"]
    offered = body.pop("tools", None) or []
    if not isinstance(offered, list):
        return None
    kept = [tool for tool in offered if tool_name(tool) in agent.TOOLS]
    for name in sorted({str(tool_name(tool)) for tool in offered if tool not in kept}):
        note(f"kept a tool from him: {name}")
    for key in ("functions", "function_call", "tool_choice", "web_search_options"):
        body.pop(key, None)
    if kept:
        body["tools"] = kept
    else:
        body.pop("parallel_tool_calls", None)
    return json.dumps(body).encode()


def tool_name(tool):
    if not isinstance(tool, dict) or tool.get("type") != "function":
        return None
    function = tool.get("function")
    name = function.get("name") if isinstance(function, dict) else None
    return name if isinstance(name, str) else None


def calls_only_his_tools(raw):
    """Whether a reply, or one piece of a streamed reply, can be passed to him."""
    try:
        for choice in json.loads(raw).get("choices") or []:
            for part in (choice.get("message") or {}, choice.get("delta") or {}):
                # In a stream only the first piece of a call has the name.
                names = {call["function"].get("name") for call in part.get("tool_calls") or []}
                if part.get("function_call") or names - agent.TOOLS - {None, ""}:
                    return False
        return True
    except (ValueError, AttributeError, KeyError, TypeError, RecursionError):
        return False


def time_left(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def interrupt(link):
    with suppress(OSError):
        link.shutdown(socket.SHUT_RDWR)


class Handler(BaseHTTPRequestHandler):
    timeout = 30  # for a caller that stops sending or reading

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def refuse(self, status, message):
        self.close_connection = True
        self.reply(status, {"error": {"message": message}})

    def body(self, limit):
        """The whole request body, or None once a refusal has been sent."""
        lengths = self.headers.get_all("Content-Length") or []
        if len(lengths) != 1 or not lengths[0].isdecimal() or self.headers.get("Transfer-Encoding"):
            return self.refuse(411, "one plain length is required")
        length = lengths[0].lstrip("0")
        if not length or len(length) > len(str(limit)) or int(length) > limit:
            return self.refuse(413, "wrong size")
        size = int(length)
        data = bytearray()
        deadline = time.monotonic() + self.timeout
        try:
            while len(data) < size:
                self.connection.settimeout(time_left(deadline))
                piece = self.rfile.read1(min(65536, size - len(data)))
                if not piece:
                    break
                data.extend(piece)
        except TimeoutError:
            data = None
        finally:
            self.connection.settimeout(self.timeout)
        if data is None:
            return self.refuse(408, "the request body timed out")
        if len(data) != size:
            return self.refuse(400, "the request was cut short")
        return data

    def log_message(self, *_):
        pass  # never log what he is asked or what he says


class Model(Handler):
    """His model requests. Listens inside the pod only."""

    def unavailable(self):
        if stopped := stop_problem():
            return stopped
        if not review_open.is_set():
            note("refused a model request while no review was open")
            return "no review is open"
        return None

    def do_POST(self):
        if self.path != CHAT:
            return self.refuse(404, "only chat requests are passed on")
        if problem := self.unavailable():
            return self.refuse(403, problem)
        if not model_slots.acquire(blocking=False):
            return self.refuse(429, "too many requests at once")
        try:
            raw = self.body(MODEL_BODY)
            if raw is None:
                return None
            body = dress(raw)
            del raw
            if problem := self.unavailable():
                return self.refuse(403, problem)
            if body is None:
                return self.refuse(400, f"only the {MODEL} model is passed on")
            return self.forward(body)
        finally:
            model_slots.release()

    def forward(self, body):
        target = urlsplit(os.environ["GATEWAY_URL"])
        deadline = time.monotonic() + MODEL_SECONDS
        upstream = http.client.HTTPConnection(target.hostname, target.port, timeout=MODEL_SECONDS)
        started, timer = False, None
        try:
            upstream.connect()
            # A socket timeout alone can be extended by a byte at a time, even in the headers.
            timer = threading.Timer(time_left(deadline), interrupt, args=(upstream.sock,))
            timer.daemon = True
            timer.start()
            upstream.request("POST", CHAT, body, {
                "Authorization": "Bearer " + os.environ["LLM_API_KEY"], "Content-Type": "application/json"})
            with upstream.getresponse() as answer:
                kind = answer.getheader("Content-Type", "application/json")
                streamed = kind.split(";", 1)[0].strip().lower() == "text/event-stream"
                for piece in self.pieces(answer, deadline, streamed):
                    self.connection.settimeout(min(self.timeout, time_left(deadline)))
                    if not started:
                        started = True
                        self.send_response(answer.status)
                        self.send_header("Content-Type", kind)
                        self.end_headers()  # HTTP/1.0: closing the connection ends the answer
                    self.wfile.write(piece)
                    self.wfile.flush()
        except (OSError, http.client.HTTPException, ValueError) as error:
            log(f"model request failed ({type(error).__name__})")
            if started:
                self.close_connection = True
                # Close before the server can send its usual end-of-response FIN.
                with suppress(OSError):  # the peer may already have disconnected
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                self.connection.close()
            else:
                self.refuse(502, "no usable answer from the model gateway")
        finally:
            if timer is not None:
                timer.cancel()
            upstream.close()

    def pieces(self, answer, deadline, streamed):
        """The reply, checked before each piece is passed on. A bad piece ends it, and so does the stop switch."""
        whole = bytearray()
        done = False
        while True:
            piece = answer.readline(MODEL_LINE) if streamed else answer.read1(65536)
            if time.monotonic() >= deadline:
                raise TimeoutError
            if not piece:
                break
            if not streamed:
                whole.extend(piece)
                if len(whole) > MODEL_BODY:
                    raise ValueError
                continue
            self.still_wanted(done)
            text = piece.rstrip(b"\n").removesuffix(b"\r")
            # Other readers also end a line at a lone \r, so only plain lines go through.
            if len(piece) == MODEL_LINE or b"\r" in text or text and not text.startswith((b"data:", b":")):
                raise ValueError("not a plain line of a model reply")
            data = text[5:].strip() if text.startswith(b"data:") else b""
            if data not in (b"", b"[DONE]") and not self.passes(data):
                raise ValueError
            if data == b"[DONE]" and piece.endswith(b"\n"):
                done = True
            yield piece
        if answer.length:
            raise http.client.IncompleteRead(whole, answer.length)
        if streamed:
            if not done:
                raise ValueError("model stream ended without [DONE]")
        else:
            self.still_wanted()
            if answer.status == 200 and not self.passes(whole):
                raise ValueError
            yield whole

    def still_wanted(self, done=False):
        if not done and (problem := self.unavailable()):
            raise ValueError(problem)

    def passes(self, raw):
        fine = calls_only_his_tools(raw)
        if not fine:
            log("held back a reply that called a tool he doesn't have")
        return fine


class Door(Handler):
    """The desk's way in."""

    def reply(self, status, body):
        with suppress(ConnectionError):  # the desk went away while we were replying
            super().reply(status, body)

    def do_GET(self):
        if self.path == "/health":
            return self.reply(200, {"ok": True})
        if self.path == "/ready":
            found = with_stop(list(state))
            return self.reply(503 if found else 200, {"problems": found})
        return self.refuse(404, "not here")

    def do_POST(self):
        if self.path != "/review":
            return self.refuse(404, "not here")
        raw = self.body(REVIEW_BODY)
        if raw is None:
            return None
        text = raw.decode("ascii", "replace")
        if not agent.fits(text):
            return self.refuse(422, "codes only")
        if not one_review.acquire(blocking=False):
            return self.refuse(409, "busy with another batch")
        try:
            found = problems()
            state[:] = found
            found = with_stop(found)
            if found:
                log("turned a batch away: " + "; ".join(found))
                return self.refuse(503, "; ".join(found))
            review_open.set()
            answer = agent.ask(text, time.monotonic() + REVIEW_SECONDS)
            if stopped := stop_problem():
                log("dropped his answer: " + stopped)
                return self.refuse(503, stopped)
            return self.reply(200, {"answer": answer})
        except Exception as error:
            log(f"no answer from him ({type(error).__name__})")
            return self.refuse(502, "no answer from him")
        finally:
            review_open.clear()
            one_review.release()


def main():
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    # A stray newline would otherwise land in an error message, key and all.
    for name in ("LLM_API_KEY", "RUNTIME_TOKEN"):
        if not re.fullmatch(r"[\x21-\x7e]+", os.environ[name]):
            sys.exit(f"door: {name} is not a usable key")
    inside = ThreadingHTTPServer(("127.0.0.1", 4010), Model)
    for work in (inside.serve_forever, watch):
        threading.Thread(target=work, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), Door).serve_forever()


if __name__ == "__main__":
    main()
