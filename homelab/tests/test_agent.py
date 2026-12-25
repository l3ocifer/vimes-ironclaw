"""Vimes's side of the door. Run with: python3 -m unittest discover homelab/tests"""
import json
import os
import sys
import threading
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parents[1] / "config"))
import agent
import door

BATCH = ("Blink moderation batch 2026-12-25T10:52Z, 2 cases.\n"
         "case=C1 reason=SPAM about=COMMENT advice=TIMEOUT minutes=10 rule=SPAM\n"
         "case=C2 reason=NONCONSENSUAL_INTIMATE about=USER advice=SEND_TO_PERSON hold=URGENT now=URGENT")
# What a new IronClaw 1.4.1 offers, in short. It starts with automatic approval on.
FRESH = {**{name: "always_allow" for name in agent.MUST_SEE}, "github.merge_pull_request": "ask_each_time",
         "builtin.notification_channels_set": "always_allow"}


class Runtime:
    """The parts of IronClaw's settings API that agent.py uses."""

    def __init__(self, auto=True, tools=FRESH):
        self.auto, self.tools, self.busy = auto, dict(tools), 0

    def call(self, path, body=None):
        if body is None:
            return {"entries": [{"key": "agent.auto_approve_tools", "value": self.auto}, {"key": "ui.theme", "value": 1}] + [
                {"key": f"tool.{name}", "value": {"state": state}} for name, state in self.tools.items()]}
        if self.busy:
            self.busy -= 1
            raise urllib.error.HTTPError("", 429, "", {}, None)
        if path == agent.SETTINGS:
            self.auto = body["enabled"]
            return None
        name = path.removeprefix(agent.SETTINGS + "/")
        if name in agent.FIXED and body["state"] == "disabled":
            raise urllib.error.HTTPError("", 400, "", {}, None)
        self.tools[name] = body["state"]
        return None


class AgentTest(unittest.TestCase):
    def use(self, runtime):
        for name, stand_in in (("call", runtime.call), ("time", mock.Mock(monotonic=lambda: 0.0))):
            patch = mock.patch.object(agent, name, stand_in)
            patch.start()
            self.addCleanup(patch.stop)
        return runtime

    def test_a_new_runtime_is_refused_until_it_is_settled(self):
        runtime = self.use(Runtime())
        found = agent.problems()
        self.assertIn("automatic approval is not off", found)
        self.assertIn("builtin.shell is always_allow", found)
        runtime.busy = 3
        agent.settle()
        self.assertEqual(agent.problems(), [])
        self.assertEqual({name for name, state in runtime.tools.items() if state == "always_allow"}, {
            "builtin.time", "ironclaw.memory.read", "ironclaw.memory.search", "ironclaw.memory.tree", "ironclaw.memory.write"})
        self.assertEqual(runtime.tools["builtin.shell"], "disabled")

    def test_any_later_change_is_noticed(self):
        runtime = self.use(Runtime())
        agent.settle()
        runtime.tools["gmail.send"] = "ask_each_time"
        self.assertEqual(agent.problems(), ["gmail.send is ask_each_time"])
        agent.settle()
        runtime.auto = True
        self.assertEqual(agent.problems(), ["automatic approval is not off"])

    def test_a_list_without_the_known_tools_is_not_trusted(self):
        self.use(Runtime(auto=False, tools={}))
        self.assertEqual(agent.problems(), ["the tool list is incomplete"])

    def test_the_model_sees_the_same_five_tools(self):
        self.assertEqual(agent.TOOLS, {"builtin__time", "ironclaw__memory__read", "ironclaw__memory__search",
                                       "ironclaw__memory__tree", "ironclaw__memory__write"})

    def test_a_full_batch_fits(self):
        head, first, second = BATCH.splitlines()
        batch = lambda rows, said: "\n".join([head.replace("2 cases", f"{said} cases"), *rows])
        self.assertTrue(agent.fits(BATCH))
        self.assertTrue(agent.fits(batch([second] * 40, 40)))
        for wrong in (batch([second] * 41, 41), batch([second], 2), batch([], 0), batch([first + " reason=HATE"], 1),
                      batch([first.replace(" advice=TIMEOUT", "")], 1), batch(["case=C1"], 1), "note\n" + BATCH,
                      BATCH + "\nThey wrote something", BATCH.replace("SPAM", "spam me"), BATCH + " x=Y",
                      BATCH.replace("SPAM", "SPÅM"), json.dumps({"text": BATCH})):
            self.assertFalse(agent.fits(wrong), wrong)

    def test_the_heading_requires_a_utc_timestamp(self):
        for stamp in ("2026-12-25T11:00Z", "2026-12-25T11:00:59Z", "2028-02-29T11:00Z"):
            self.assertTrue(agent.fits(BATCH.replace("2026-12-25T10:52Z", stamp)), stamp)
        for stamp in ("0000000000000000Z", "2026-12-25:11:00Z", "2026-12-25T11:00Z:", "2026-12-25T11:00:60Z",
                      "2026-12-25T25:00Z", "2026-02-29T11:00Z", "2026-12-25T11:00+00:00"):
            with self.subTest(stamp=stamp):
                self.assertFalse(agent.fits(BATCH.replace("2026-12-25T10:52Z", stamp)))

    def test_code_fields_can_contain_digits(self):
        for name, value in (("reason", "NONCONSENSUAL_INTIMATE"), ("advice", "SEND_TO_PERSON"), ("rule", "SPAM"),
                            ("hold", "URGENT"), ("now", "URGENT")):
            with self.subTest(name=name):
                self.assertTrue(agent.fits(BATCH.replace(f"{name}={value}", f"{name}={value}2")))
        self.assertFalse(agent.fits(BATCH.replace("about=USER", "about=USER2")))

    def test_only_his_finished_answer_to_this_batch_is_returned(self):
        sent = []
        timelines = [{"messages": [{"kind": "user", "status": "finalized", "content": BATCH}]},
                     {"messages": [{"kind": "assistant", "status": "streaming", "content": "STATUS"}]},
                     {"messages": [{"kind": "assistant", "status": "finalized", "content": said} for said in (" \n", None, ["STATUS"])]},
                     {"messages": [{"kind": "assistant", "status": "finalized", "content": "STATUS: OK"}]}]

        def call(path, body=None, *, timeout=10):
            sent.append((path, body))
            return {"/session": {"session_channel_extension_id": "web-app"}, "/threads": {"thread": {"thread_id": "t1"}},
                    "/channels/web-app/messages": {"outcome": "submitted"}}.get(path) or timelines.pop(0)

        with mock.patch.object(agent, "call", call), mock.patch.object(agent, "time", mock.Mock(monotonic=lambda: 0)):
            self.assertEqual(agent.ask(BATCH, 10), "STATUS: OK")
            with self.assertRaises(TimeoutError):
                agent.ask(BATCH, 0)
        self.assertEqual((sent[2][1]["content"], sent[2][1]["thread_id"]), (BATCH, "t1"))
        self.assertEqual(len(sent), 7)

    def test_a_blank_finished_answer_is_returned_just_before_the_time_is_up(self):
        for content in (" \n", None, ["STATUS"]):
            now = 0

            def sleep(seconds):
                nonlocal now
                now += seconds

            def call(path, body=None, *, timeout=10):
                return {"/session": {"session_channel_extension_id": "web-app"}, "/threads": {"thread": {"thread_id": "t1"}},
                        "/channels/web-app/messages": {"outcome": "submitted"}}.get(path) or {
                            "messages": [{"kind": "assistant", "status": "finalized", "content": content}]}

            with self.subTest(content=content), mock.patch.object(agent, "call", call), mock.patch.object(
                    agent, "time", mock.Mock(monotonic=lambda: now, sleep=sleep)):
                self.assertEqual(agent.ask(BATCH, 60), "")
                self.assertTrue(60 - agent.LAST_SECONDS <= now < 60, now)

    def answered(self, deadline, *told):
        """ask() with a made-up clock. told: (from when, seconds a read takes, what the timeline then holds)."""
        now, reads = 0, []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def call(path, body=None, *, timeout=10):
            if not path.endswith("/timeline"):
                return {"/session": {"session_channel_extension_id": "web-app"}, "/threads": {"thread": {"thread_id": "t1"}},
                        "/channels/web-app/messages": {"outcome": "submitted"}}[path]
            reads.append(now)
            _, takes, said = [entry for entry in told if entry[0] <= now][-1]
            if isinstance(said, int):
                raise urllib.error.HTTPError(path, said, "no", None, None)
            sleep(min(takes, timeout))
            if takes > timeout:
                raise TimeoutError
            return {"messages": [{"kind": "assistant", "status": "finalized", "content": text} for text in said]}

        with mock.patch.object(agent, "call", call), mock.patch.object(
                agent, "time", mock.Mock(monotonic=lambda: now, sleep=sleep)):
            answer = agent.ask(BATCH, deadline)
        self.assertLess(now, deadline)
        self.assertTrue(reads)
        return answer

    def test_an_answer_after_an_empty_message_still_counts(self):
        self.assertEqual(self.answered(240, (0, 0, []), (234, 0, [""]), (237, 0, ["", "STATUS: OK"])), "STATUS: OK")
        self.assertEqual(self.answered(4.5, (0, 0, [""]), (2.4, 0, ["", "STATUS: OK"])), "STATUS: OK")

    def test_a_slow_read_is_tried_again(self):
        self.assertEqual(self.answered(240, (0, 0, []), (2, 0, [""]), (4, 60, []), (12, 0, ["", "STATUS: OK"])), "STATUS: OK")
        self.assertEqual(self.answered(240, (0, 0, []), (2, 0, [""]), (200, 60, [])), "")

    def test_a_busy_runtime_is_asked_again(self):
        for code in (429, 500, 503):
            self.assertEqual(self.answered(240, (0, 0, code), (30, 0, ["STATUS: OK"])), "STATUS: OK")
        self.assertEqual(self.answered(240, (0, 0, [""]), (200, 0, 503)), "")
        with self.assertRaises(urllib.error.HTTPError) as refused:
            self.answered(240, (0, 0, 401))
        refused.exception.close()

    def test_an_answer_just_before_the_end_is_read(self):
        self.assertEqual(self.answered(240, (0, 0, []), (238, 0, ["STATUS: OK"])), "STATUS: OK")
        self.assertEqual(self.answered(1.5, (0, 0, ["STATUS: OK"])), "STATUS: OK")

    def test_a_blank_answer_reaches_the_desk_through_the_door(self):
        blank = {"messages": [{"kind": "assistant", "status": "finalized", "content": ""}]}
        answers = {"/session": {"session_channel_extension_id": "web-app"}, "/threads": {"thread": {"thread_id": "t1"}},
                   "/channels/web-app/messages": {"outcome": "submitted"}}
        with mock.patch.object(agent, "call", lambda path, body=None, *, timeout=10: answers.get(path) or blank), \
                mock.patch.multiple(agent, POLL_SECONDS=0.05, LAST_SECONDS=0.4), mock.patch.multiple(door, REVIEW_SECONDS=1, problems=lambda: []), \
                mock.patch.dict(os.environ, HARDSTOP_PATH="/nonexistent/stop"):
            desk = mock.Mock(path="/review", body=lambda _: BATCH.encode())
            door.Door.do_POST(desk)
        desk.reply.assert_called_once_with(200, {"answer": ""})

    def test_each_step_of_ask_has_only_the_time_left(self):
        now = 0
        timeouts = []

        def sleep(seconds):
            nonlocal now
            now += seconds

        def call(path, body=None, *, timeout=10):
            timeouts.append(timeout)
            if path.endswith("/timeline"):
                return {"messages": []}
            sleep(3)
            return {"/session": {"session_channel_extension_id": "web-app"},
                    "/threads": {"thread": {"thread_id": "t1"}},
                    "/channels/web-app/messages": {"outcome": "submitted"}}[path]

        with (mock.patch.object(agent, "call", call),
              mock.patch.object(agent, "time", mock.Mock(monotonic=lambda: now, sleep=sleep)),
              self.assertRaises(TimeoutError)):
            agent.ask(BATCH, 12)
        self.assertEqual(timeouts, [10, 9, 6, 1, 1])
        self.assertEqual(now, 12 - agent.LAST_SECONDS)


class RuntimeHTTP(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.endswith("/slow"):
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(60):
                    if self.server.done.wait(0.02):
                        return
                    self.wfile.write(b" ")
                self.wfile.write(b"{}")
            except ConnectionError:
                pass
            return
        status = 429 if self.path.endswith("/busy") else 200
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length)) if length else None
        answer = json.dumps({"method": self.command, "path": self.path, "body": body,
                             "authorized": self.headers.get("Authorization") == "Bearer test-token",
                             "json": self.headers.get("Content-Type") == "application/json"}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(answer)))
        self.end_headers()
        self.wfile.write(answer)

    do_POST = do_GET

    def log_message(self, *_):
        pass


class AgentCallTest(unittest.TestCase):
    def setUp(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), RuntimeHTTP)
        server.done = threading.Event()
        threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.done.set)
        self.enterContext(mock.patch.object(agent, "BASE", f"http://127.0.0.1:{server.server_port}/api/webchat/v2"))
        self.enterContext(mock.patch.dict(os.environ, RUNTIME_TOKEN="test-token"))

    def test_call_uses_the_local_runtime_http_api(self):
        expected = {"method": "GET", "path": "/api/webchat/v2/session", "body": None,
                    "authorized": True, "json": True}
        self.assertEqual(agent.call("/session"), expected)
        self.assertEqual(agent.call("/session", {"draft": True}), {**expected, "method": "POST", "body": {"draft": True}})
        with self.assertRaises(urllib.error.HTTPError) as denied:
            agent.call("/busy")
        self.assertEqual(denied.exception.code, 429)
        denied.exception.close()

    def test_call_times_out_even_if_bytes_keep_arriving(self):
        with self.assertRaises(TimeoutError):
            agent.call("/slow", timeout=0.25)


if __name__ == "__main__":
    unittest.main()
