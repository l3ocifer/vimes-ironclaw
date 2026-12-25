"""Vimes, on IronClaw 1.4.1, for door.py.

IronClaw approves tool calls by itself unless told otherwise, and ignores the old
ALLOW_LOCAL_TOOLS and AGENT_AUTO_APPROVE_TOOLS variables. The setting lives in his
database, so settle() puts it right on every start and problems() rechecks it.
door.py removes the same tools from his model requests, which also covers the few
IronClaw adds without listing them.
"""
import http.client
import json
import os
import re
import socket
import threading
import time
import urllib.error
import uuid
from contextlib import suppress
from datetime import datetime
from urllib.parse import urlsplit

BASE = "http://127.0.0.1:3000/api/webchat/v2"
SETTINGS = "/settings/tools"
ALLOWED = frozenset({
    "builtin.time",
    "ironclaw.memory.read",
    "ironclaw.memory.search",
    "ironclaw.memory.tree",
    "ironclaw.memory.write",
})
# As his software spells them to the model.
TOOLS = frozenset(name.replace(".", "__") for name in ALLOWED)
# The runtime refuses to change these, so "ask each time" is as far down as they go.
FIXED = frozenset({
    "builtin.notification_channels_set",
    "builtin.operator_config_set_auto_approve",
    "builtin.operator_config_set_tool_permission",
    "builtin.skill_auto_activate_learned_set",
})
# If these are missing from the list, the list is not one we understand.
MUST_SEE = ALLOWED | {"builtin.shell", "builtin.http", "builtin.read_file"}
POLL_SECONDS = 2
# How long before the deadline an answer without words is passed on.
LAST_SECONDS = 2
# What the desk may send: a heading, then up to 40 lines of codes.
CODES = re.compile(
    r"Blink moderation batch ([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?Z), ([0-9]{1,2}) cases\."
    r"(\ncase=C[0-9]{1,2} reason=[A-Z0-9_]{1,24} about=[A-Z_]{1,24} advice=[A-Z0-9_]{1,24}( minutes=[0-9]{1,4})?"
    r"( rule=[A-Z0-9_]{1,24})?( hold=[A-Z0-9_]{1,24})?( now=[A-Z0-9_]{1,24})?){1,40}", re.ASCII)


def fits(text):
    found = CODES.fullmatch(text)
    if not found or int(found[2]) != text.count("\n"):
        return False
    try:
        datetime.fromisoformat(found[1])
    except ValueError:
        return False
    return True


def call(path, body=None, *, timeout=10):
    deadline = time.monotonic() + timeout
    target = urlsplit(BASE)
    method, data = ("GET", None) if body is None else ("POST", json.dumps(body).encode())
    headers = {"Authorization": "Bearer " + os.environ["RUNTIME_TOKEN"], "Content-Type": "application/json"}
    link = http.client.HTTPConnection(target.hostname, target.port, timeout=timeout)
    timer = None
    try:
        link.connect()
        sock = link.sock

        def interrupt():
            with suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)

        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        # Bound the whole call, even if the runtime keeps sending partial data.
        timer = threading.Timer(left, interrupt)
        timer.daemon = True
        timer.start()
        link.request(method, target.path + path, data, headers)
        with link.getresponse() as answer:
            if not 200 <= answer.status < 300:
                raise urllib.error.HTTPError(BASE + path, answer.status, answer.reason, answer.headers, None)
            raw = answer.read(4 * 1024 * 1024)
    except (ConnectionError, http.client.HTTPException) as error:
        if time.monotonic() >= deadline:
            raise TimeoutError from error
        raise
    finally:
        if timer is not None:
            timer.cancel()
        link.close()
    if time.monotonic() >= deadline:
        raise TimeoutError
    return json.loads(raw)


def wanted(name):
    if name in ALLOWED:
        return "always_allow"
    return "ask_each_time" if name in FIXED else "disabled"


def read_settings():
    auto, tools = None, {}
    for entry in call(SETTINGS)["entries"]:
        if entry["key"] == "agent.auto_approve_tools":
            auto = entry["value"]
        elif entry["key"].startswith("tool."):
            tools[entry["key"][len("tool."):]] = entry["value"]["state"]
    return auto, tools


def change(path, body):
    """The runtime allows about 60 changes a minute, and there are over 100 tools."""
    for _ in range(30):
        try:
            return call(path, body)
        except urllib.error.HTTPError as error:
            if error.code != 429:
                raise
            error.close()
            time.sleep(5)
    raise TimeoutError


def settle():
    if read_settings()[0] is not False:
        change(SETTINGS, {"enabled": False})
    # Read again: automatic approval changes how every other tool reads.
    for name, now in read_settings()[1].items():
        if now != wanted(name):
            change(f"{SETTINGS}/{name}", {"state": wanted(name)})


def problems():
    auto, tools = read_settings()
    found = [] if auto is False else ["automatic approval is not off"]
    if not MUST_SEE <= tools.keys():
        found.append("the tool list is incomplete")
    return found + [f"{name} is {now}" for name, now in sorted(tools.items()) if now != wanted(name)]


def ask(text, deadline):
    def in_time(path, body=None, keep=0):
        left = deadline - keep - time.monotonic()
        if left <= 0:
            raise TimeoutError
        answer = call(path, body, timeout=min(10, left))
        if time.monotonic() >= deadline:
            raise TimeoutError
        return answer

    channel = in_time("/session")["session_channel_extension_id"]
    thread = in_time("/threads", {"client_action_id": str(uuid.uuid4())})["thread"]["thread_id"]
    sent = in_time(f"/channels/{channel}/messages",
                   {"content": text, "thread_id": thread, "client_action_id": str(uuid.uuid4())})
    if sent.get("outcome") != "submitted":
        raise RuntimeError("not accepted")
    blank = last = False
    while not last:
        last = deadline - time.monotonic() <= LAST_SECONDS
        try:
            messages = in_time(f"/threads/{thread}/timeline", keep=LAST_SECONDS / 2 if last else LAST_SECONDS).get("messages", [])
        except TimeoutError:  # One slow read says nothing about his answer.
            messages = []
        except urllib.error.HTTPError as error:  # Nor does a runtime that is busy for a moment.
            if error.code < 500 and error.code != 429:
                raise
            error.close()
            messages = []
        for message in reversed(messages):
            said = message.get("content")
            if (message.get("kind"), message.get("status")) != ("assistant", "finalized"):
                continue
            if isinstance(said, str) and said.strip():
                return said
            blank = True
        if not last:
            time.sleep(max(0, min(POLL_SECONDS, deadline - LAST_SECONDS - time.monotonic())))
    # He may still say more after an empty message, so it only counts now. It goes out before the
    # door's own deadline: the desk counts "" as an answer it can't use, and a late one as none.
    if blank:
        return ""
    raise TimeoutError
