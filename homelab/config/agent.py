"""Vimes, on IronClaw 1.4.1, for door.py.

IronClaw approves tool calls by itself unless told otherwise, and ignores the old
ALLOW_LOCAL_TOOLS and AGENT_AUTO_APPROVE_TOOLS variables. The setting lives in his
database, so settle() puts it right on every start and problems() rechecks it.
door.py removes the same tools from his model requests, which also covers the few
IronClaw adds without listing them.
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
import uuid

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
# What the desk may send: a heading, then up to 40 lines of codes.
CODES = re.compile(
    r"Blink moderation batch [0-9TZ:-]{17,20}, ([0-9]{1,2}) cases\."
    r"(\ncase=C[0-9]{1,2} reason=[A-Z_]{1,24} about=[A-Z_]{1,24} advice=[A-Z_]{1,24}( minutes=[0-9]{1,4})?"
    r"( rule=[A-Z_]{1,24})?( hold=[A-Z_]{1,24})?( now=[A-Z_]{1,24})?){1,40}", re.ASCII)


def fits(text):
    found = CODES.fullmatch(text)
    return bool(found) and int(found[1]) == text.count("\n")


def call(path, body=None):
    request = urllib.request.Request(
        BASE + path, None if body is None else json.dumps(body).encode(),
        {"Authorization": "Bearer " + os.environ["RUNTIME_TOKEN"], "Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=10) as answer:
        return json.loads(answer.read(4 * 1024 * 1024))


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
    channel = call("/session")["session_channel_extension_id"]
    thread = call("/threads", {"client_action_id": str(uuid.uuid4())})["thread"]["thread_id"]
    sent = call(f"/channels/{channel}/messages",
                {"content": text, "thread_id": thread, "client_action_id": str(uuid.uuid4())})
    if sent.get("outcome") != "submitted":
        raise RuntimeError("not accepted")
    while time.monotonic() < deadline:
        time.sleep(2)
        for message in reversed(call(f"/threads/{thread}/timeline").get("messages", [])):
            if message.get("kind") == "assistant" and message.get("status") == "finalized" and message.get("content"):
                return message["content"]
    raise TimeoutError
