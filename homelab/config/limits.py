"""Keep Vimes to his own memory, and prove it.

IronClaw 1.4.1 approves tool calls by itself unless told otherwise, and ignores
the old ALLOW_LOCAL_TOOLS and AGENT_AUTO_APPROVE_TOOLS variables. The setting
lives in his database, so this runs on every start and again as the readiness
check. If a tool outside the list is on, he gets no work.

    limits.py apply   turn everything else off, then check
    limits.py check   check only
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.environ.get("LIMITS_BASE_URL", "http://127.0.0.1:3000")
SETTINGS = "/api/webchat/v2/settings/tools"
AUTO_APPROVE = "agent.auto_approve_tools"
PREFIX = "tool."
ALLOWED = {
    "builtin.time",
    "ironclaw.memory.read",
    "ironclaw.memory.search",
    "ironclaw.memory.tree",
    "ironclaw.memory.write",
}
# Leo's settings page uses these. The runtime never offers them to the model and
# refuses to change them, so "ask each time" is as far down as they go.
OPERATOR_ONLY = {
    "builtin.notification_channels_set",
    "builtin.operator_config_set_auto_approve",
    "builtin.operator_config_set_tool_permission",
    "builtin.skill_auto_activate_learned_set",
}
# If these are missing from the list, the list is not one we understand.
MUST_SEE = {"builtin.shell", "builtin.http", "builtin.read_file", "builtin.operator_config_set_auto_approve"}


def wanted(name):
    if name in ALLOWED:
        return "always_allow"
    return "ask_each_time" if name in OPERATOR_ONLY else "disabled"


def call(path, body=None):
    request = urllib.request.Request(
        BASE + path,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": "Bearer " + os.environ["IRONCLAW_REBORN_WEBUI_TOKEN"],
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read(4 * 1024 * 1024))


def read_settings():
    auto, tools = None, {}
    for entry in call(SETTINGS)["entries"]:
        value = entry.get("value")
        if entry["key"] == AUTO_APPROVE:
            auto = value
        elif entry["key"].startswith(PREFIX):
            tools[entry["key"][len(PREFIX):]] = value.get("state") if isinstance(value, dict) else value
    return auto, tools


def problems(auto, tools):
    found = []
    if os.path.exists(os.environ.get("HARDSTOP_PATH", "/data/HARDSTOP-VIMES")):
        found.append("the stop switch is on")
    if auto is not False:
        found.append("automatic approval is not off")
    if not MUST_SEE <= set(tools):
        found.append("the tool list is incomplete")
    for name, state in sorted(tools.items()):
        if state != wanted(name):
            found.append(f"{name} is {state}, expected {wanted(name)}")
    return found


def wait_until_up(seconds=150):
    deadline = time.monotonic() + seconds
    while True:
        try:
            return read_settings()
        except (OSError, ValueError, KeyError) as error:
            if time.monotonic() > deadline:
                raise SystemExit(f"limits: no answer from the runtime ({type(error).__name__})")
            time.sleep(2)


def change(path, body):
    """The runtime allows about 60 changes a minute, and there are over 100 tools."""
    for _ in range(20):
        try:
            return call(path, body)
        except urllib.error.HTTPError as error:
            if error.code != 429:
                raise
            time.sleep(5)
    raise SystemExit("limits: the runtime kept refusing changes")


def apply():
    auto, _ = wait_until_up()
    if auto is not False:
        change(SETTINGS, {"enabled": False})
    # Read again: automatic approval changes how every other tool reads.
    for name, state in read_settings()[1].items():
        if state != wanted(name):
            change(f"{SETTINGS}/{name}", {"state": wanted(name)})


def main():
    if sys.argv[1:] not in (["apply"], ["check"]):
        raise SystemExit(__doc__)
    try:
        if sys.argv[1] == "apply":
            apply()
        found = problems(*read_settings())
    except urllib.error.HTTPError as error:
        raise SystemExit(f"limits: the runtime answered {error.code}")
    except (OSError, ValueError, KeyError) as error:
        raise SystemExit(f"limits: {type(error).__name__}")
    if found:
        raise SystemExit("limits: " + "; ".join(found))
    print("limits: only his own memory and the clock are on")


if __name__ == "__main__":
    main()
