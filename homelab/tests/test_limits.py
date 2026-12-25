"""Run with: python3 -m unittest discover homelab/tests"""
import io
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "config"))
import limits

SHIPPED = sorted(limits.ALLOWED | limits.OPERATOR_ONLY | limits.MUST_SEE | {"github.merge_pull_request"})


class Runtime:
    """The settings routes of IronClaw 1.4.1, as seen on a live 1.4.1 server."""

    def __init__(self, auto=True, busy=0):
        self.auto, self.busy = auto, busy
        self.tools = dict.fromkeys(SHIPPED, "ask_each_time")

    def call(self, path, body=None):
        if body is None:
            entries = [{"key": "agent.auto_approve_tools", "value": self.auto}]
            return {"entries": entries + [{"key": f"tool.{n}", "value": {"state": s}} for n, s in self.tools.items()]}
        if self.busy:
            self.busy -= 1
            raise urllib.error.HTTPError(path, 429, "slow down", {}, io.BytesIO())
        if path == limits.SETTINGS:
            self.auto = body["enabled"]
            return {}
        name = path.rsplit("/", 1)[1]
        if name in limits.OPERATOR_ONLY:
            raise urllib.error.HTTPError(path, 400, "refused", {}, io.BytesIO())
        self.tools[name] = body["state"]
        return {}


class LimitsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.switch = Path(folder.name, "HARDSTOP")
        for patch in (mock.patch.dict(os.environ, HARDSTOP_PATH=str(self.switch)), mock.patch("time.sleep")):
            patch.start()
            self.addCleanup(patch.stop)

    def run_with(self, runtime, command):
        with mock.patch.object(limits, "call", runtime.call), mock.patch.object(sys, "argv", ["limits.py", command]), \
                mock.patch("sys.stdout", io.StringIO()):
            limits.main()

    def test_a_fresh_runtime_is_refused_until_the_limits_are_applied(self):
        runtime = Runtime()
        with self.assertRaisesRegex(SystemExit, "automatic approval is not off"):
            self.run_with(runtime, "check")
        self.run_with(runtime, "apply")
        self.run_with(runtime, "check")
        self.assertIs(runtime.auto, False)
        self.assertEqual({n for n, s in runtime.tools.items() if s == "always_allow"}, limits.ALLOWED)
        self.assertEqual(runtime.tools["github.merge_pull_request"], "disabled")

    def test_waits_when_the_runtime_is_busy(self):
        self.run_with(Runtime(busy=3), "apply")

    def test_notices_a_tool_switched_back_on(self):
        runtime = Runtime()
        self.run_with(runtime, "apply")
        runtime.tools["builtin.shell"] = "always_allow"
        with self.assertRaisesRegex(SystemExit, "builtin.shell is always_allow"):
            self.run_with(runtime, "check")

    def test_notices_a_new_tool_and_an_unknown_list(self):
        runtime = Runtime()
        self.run_with(runtime, "apply")
        runtime.tools["builtin.new_thing"] = "ask_each_time"
        with self.assertRaisesRegex(SystemExit, "builtin.new_thing"):
            self.run_with(runtime, "check")
        runtime.tools = {}
        with self.assertRaisesRegex(SystemExit, "incomplete"):
            self.run_with(runtime, "check")

    def test_the_stop_switch(self):
        runtime = Runtime()
        self.run_with(runtime, "apply")
        self.switch.touch()
        with self.assertRaisesRegex(SystemExit, "stop switch"):
            self.run_with(runtime, "check")


if __name__ == "__main__":
    unittest.main()
