"""Tests for the desktop MCP server's stdio protocol. They need no screen.
Run: python3 -m unittest discover tests"""

import importlib.util
import json
import os
import queue
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from pathlib import Path
from unittest import mock

SERVER = Path(__file__).resolve().parent.parent / "stick/root/usr/local/lib/t3os/desktop_mcp.py"
KEYBOARD = SERVER.with_name("x11_keyboard.py")


def load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_server():
    module = load_module("desktop_mcp", SERVER)
    # Keep unit tests isolated from a live host's /tmp/.X11-unix sockets.
    module.X11_UNIX_DIR = "/nonexistent-x11-test"
    return module


def talk(*messages: dict) -> dict:
    """Sends messages to a fresh server and returns its replies by id."""
    lines = "".join(json.dumps({"jsonrpc": "2.0", **m} if isinstance(m, dict) else m) + "\n" for m in messages)
    out = subprocess.run([sys.executable, str(SERVER)], input=lines, capture_output=True, text=True,
                         timeout=10).stdout
    return {r["id"]: r for r in map(json.loads, out.splitlines())}


@unittest.skipIf(sys.version_info < (3, 10), "the server runs only on the box, which has Python 3.14")
class DesktopMcpTests(unittest.TestCase):
    def test_tools_have_schemas_from_their_signatures(self):
        replies = talk({"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                       {"method": "notifications/initialized"},
                       {"id": 1, "method": "tools/list"})
        self.assertIn("three most recently disconnected", replies[0]["result"]["instructions"])
        self.assertIn("up to 30 minutes", replies[0]["result"]["instructions"])
        tools = {t["name"]: t for t in replies[1]["result"]["tools"]}
        click = tools["click"]["inputSchema"]
        self.assertEqual(click["required"], ["x", "y"])
        self.assertEqual(click["properties"]["count"], {"type": "integer"})
        self.assertEqual(tools["wait"]["inputSchema"]["properties"]["seconds"], {"type": "number"})

    def test_json_that_is_no_request_does_not_end_the_server(self):
        for bad in ([{"id": 1, "method": "ping"}], 7, "ping", None, {"id": [], "method": "tools/call"},
                    {"id": None, "method": "initialize", "params": [1]}):
            with self.subTest(bad=bad):
                replies = talk(bad, {"id": 2, "method": "ping"})
                self.assertEqual((replies[None]["error"]["code"], replies[2]["result"]), (-32600, {}))
        replies = talk({"method": "notifications/cancelled", "params": {"requestId": []}},
                       {"id": 2, "method": "tools/call", "params": {"_meta": [1], "name": "wait"}})
        self.assertTrue(replies[2]["result"]["isError"])

    def test_the_server_names_only_protocol_versions_that_it_supports(self):
        asked = {"2024-11-05": "2024-11-05", "2025-03-26": "2024-11-05",  # 2025-03-26 has batches
                 "2025-06-18": "2025-06-18", "2025-11-25": "2025-11-25", "2099-01-01": "2025-11-25", "1.0": "2025-11-25"}
        replies = talk(*({"id": v, "method": "initialize", "params": {"protocolVersion": v}} for v in asked))
        self.assertEqual({v: r["result"]["protocolVersion"] for v, r in replies.items()}, asked)

    def test_tool_errors_are_results_and_unknown_methods_are_errors(self):
        replies = talk({"id": 1, "method": "tools/call", "params": {"name": "nope", "arguments": {}}},
                       {"id": 2, "method": "resources/list"})
        self.assertTrue(replies[1]["result"]["isError"])
        self.assertEqual(replies[2]["error"]["code"], -32601)

    def test_agents_hear_the_download_folder_of_their_screen(self):
        server = load_server()
        server.SHARED_DISPLAY = None
        server.current = lambda: {"n": 7, "display": ":107", "port": 5917}
        with mock.patch.object(server, "check_screen"), mock.patch.object(server, "tailnet_host"):
            self.assertIn(" ~/Downloads/screen-7/.", server.screen_info())
        with mock.patch.object(server, "spawn"):
            self.assertIn(" ~/Downloads/screen-7/.", server.open_url("https://example.org"))
            server.SHARED_DISPLAY = ":99"
            self.assertNotIn("Downloads", server.open_url("https://example.org"))

    def test_antigravity_conversation_id_becomes_the_session_key(self):
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-1234"}, clear=False):
            os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
            server = load_server()
            self.assertEqual(server.session["key"], "conv-1234")

    def test_screen_info_checks_the_shared_display_before_reporting_it(self):
        server = load_server()
        server.SHARED_DISPLAY = ":99"
        with mock.patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0)
            self.assertEqual(server.screen_info(), "Shared screen DISPLAY=:99.")
            run.assert_called_once_with(["xdpyinfo", "-display", ":99"], capture_output=True, timeout=30)
            run.return_value = subprocess.CompletedProcess([], 1)
            with self.assertRaisesRegex(RuntimeError, "Cannot connect to shared screen :99"):
                server.screen_info()
            run.side_effect = subprocess.TimeoutExpired("xdpyinfo", 30)
            with self.assertRaisesRegex(RuntimeError, "Shared screen :99 did not answer X11"):
                server.screen_info()

    def test_screen_info_checks_the_current_forward_for_this_screen(self):
        server = load_server()
        server.SHARED_DISPLAY = None
        server.current = lambda: {"n": 1, "display": ":101", "port": 5911}
        with mock.patch.object(server.os, "uname") as uname, mock.patch.object(subprocess, "run") as x11, \
                mock.patch.object(subprocess, "check_output") as status, mock.patch.object(server, "time") as clock:
            clock.monotonic.return_value = 0

            def sleep(seconds):
                clock.monotonic.return_value += seconds

            def slow(*_, timeout, **__):
                sleep(min(timeout, 0.4))
                if timeout < 0.4:
                    raise subprocess.TimeoutExpired("tailscale", timeout)
                return b'{}'

            clock.sleep.side_effect = sleep
            uname.return_value.nodename = "example"
            x11.return_value.returncode = 0
            for result in (b'null', b'{}', b'bad json', b'{"TCP":{"5911":{"TCPForward":"localhost:5912"}}}',
                           FileNotFoundError(), PermissionError(), subprocess.CalledProcessError(1, "tailscale"),
                           subprocess.TimeoutExpired("tailscale", 1), b'[1]', b'{"TCP":{"5911":{"HTTPS":true}}}'):
                with self.subTest(result=result):
                    status.side_effect = [result] * 11
                    clock.monotonic.return_value = 0
                    info = server.screen_info()
                    # Only a screen without any forward can get one now.
                    self.assertEqual(clock.sleep.called, result in (b'null', b'{}'))
                    clock.sleep.reset_mock()
                    self.assertNotIn("vnc://example", info)
                    self.assertIn("5911:localhost:5911", info)
                    self.assertIn("vnc://localhost:5911", info)
                    self.assertIn("DISPLAY=:101", info)
            # The daemon shares a new screen just after the agent gets it.
            ready = b'{"TCP":{"5911":{"TCPForward":"localhost:5911"}}}'
            # After a reinstall, the old PC can still have the name "example" on the tailnet.
            node = b'{"BackendState":"Running","Self":{"HostName":"example","DNSName":"example-1.example.ts.net."}}'
            status.side_effect = [b'{}', ready, node]
            self.assertIn("vnc://example-1:5911", server.screen_info())
            self.assertEqual(status.call_args_list[-2].args[0], ["tailscale", "serve", "status", "--json"])
            self.assertEqual(status.call_args.args[0], ["tailscale", "status", "--json", "--peers=false"])
            # After tailscale down, the forward and DNS name can both still be there.
            for state in (node.replace(b"Running", b"Stopped"), b'{"BackendState":"Running","Self":{}}',
                          subprocess.TimeoutExpired("tailscale", 1)):
                status.side_effect = [ready, state]
                self.assertIn("5911:localhost:5911 example`", server.screen_info())
            clock.monotonic.return_value, status.side_effect = 0, slow
            self.assertNotIn("vnc://example", server.screen_info())
            self.assertAlmostEqual(clock.monotonic.return_value, 1)  # with slow replies too

    def test_click_answers_after_x_shows_the_button_as_released(self):
        server = load_server()
        with mock.patch.object(server, "run", side_effect=[b"1440 900", b"", subprocess.TimeoutExpired("X", 15)]) as run:
            with self.assertRaisesRegex(RuntimeError, "did not arrive"):
                server.click(20, 30, "right")
        self.assertEqual(run.call_args_list, [
            mock.call("xdotool", "getdisplaygeometry"),
            mock.call("xdotool", "mousemove", "20", "30", "click", "--repeat", "1", "3", timeout=30),
            mock.call(sys.executable, "-IS", str(SERVER.with_name("wait_button.py")), "3", timeout=15)])

        def new_screen(*args, **kwargs):  # the old one died after the click
            if args[1] == "getdisplaygeometry":
                return b"1440 900"
            if args[0] == sys.executable:
                server.notices.append("Your old screen is gone.")

        with mock.patch.object(server, "run", side_effect=new_screen):
            self.assertEqual(server.click(20, 30), "ok\nYour old screen is gone.")

    def test_a_replacement_screen_never_gets_the_rest_of_an_action(self):
        for action in ("click", "open_url", "key"):
            server = load_server()
            server.SHARED_DISPLAY = None
            server.space.update(n=1, display=":101", conn=mock.Mock(), io=mock.Mock())

            def daemon(msg):
                if msg["op"] == "run":
                    self.fail("program started on the replacement screen")
                return {"n": 1, "display": ":101", "conn": mock.Mock()}

            with self.subTest(action=action), mock.patch.object(server, "daemon", daemon), \
                    mock.patch.object(server, "owned", return_value=True), \
                    mock.patch.object(server, "answers", side_effect=[True, False]), \
                    mock.patch.object(server, "open", mock.mock_open(read_data="agent\n"), create=True), \
                    mock.patch.object(subprocess, "run") as run:
                result = b"1440 900" if action == "click" else b"keycode 71 = F5\n"
                run.return_value = subprocess.CompletedProcess([], 0, result, b"")
                with self.assertRaisesRegex(RuntimeError, "screen was replaced"):
                    if action == "click":
                        server.click(20, 30)
                    elif action == "key":
                        server.key("F5")
                    else:
                        server.open_url("https://example.org")
                self.assertEqual(run.call_count, 0 if action == "open_url" else 1)

    def test_a_stop_during_key_lookup_or_before_launch_prevents_input(self):
        server = load_server()
        server.SHARED_DISPLAY = ":99"
        server.calling.id = 7

        def lookup(argv, **kwargs):
            server.cancellations.setdefault(7, threading.Event()).set()
            return subprocess.CompletedProcess(argv, 0, b"keycode 71 = F5\n", b"")

        with mock.patch.object(subprocess, "run", side_effect=lookup) as run:
            with self.assertRaisesRegex(RuntimeError, "Stopped"):
                server.key("F5 Return")
            run.assert_called_once()
        for action, args in (("launch", {"command": "xterm"}), ("open_url", {"url": "about:blank"})):
            server.cancellations.setdefault(7, threading.Event()).set()
            with self.subTest(action=action), mock.patch.object(subprocess, "Popen") as start, \
                    mock.patch.object(server, "send") as send:
                server.call(7, {"name": action, "arguments": args})
                self.assertTrue(send.call_args.args[0]["result"]["isError"])
                start.assert_not_called()

    def test_a_focus_change_stops_text_before_return(self):
        server = load_server()
        server.SHARED_DISPLAY = ":99"
        typed = []

        def run(argv, **kwargs):
            if argv[1] == "type":
                typed.append(argv[-1])
            return subprocess.CompletedProcess(argv, 0, b"21\n" if typed else b"14\n", b"")

        with mock.patch.object(subprocess, "run", side_effect=run), self.assertRaisesRegex(RuntimeError, "focus"):
            server.type_text("one\ntwo")
        self.assertEqual(typed, ["one"])

    def test_text_outside_ascii_gets_its_own_keys_before_it_is_typed(self):
        server = load_server()
        server.SHARED_DISPLAY = None
        calls = []

        def run(*args: str, timeout: float = 30) -> bytes:
            if args[:4] == (sys.executable, "-IS", str(KEYBOARD), "clear-caps"):
                return b""
            calls.append(args)
            if args[:4] == (sys.executable, "-IS", str(KEYBOARD), "spare-keys"):
                return b"keycode   8 =\nkeycode  38 = a A a A\nkeycode  97 =\n"
            return b""

        with mock.patch.object(server, "run", run), mock.patch.object(server, "KEYS_WAIT", 0):
            server.type_text("plain")
            self.assertEqual([c[-1] for c in calls], ["plain"])  # ASCII needs no new keys
            calls.clear()
            server.type_text("\u00e9")
            self.assertEqual(calls[-1], ("xmodmap", "-e", "keycode 8 = "))  # not the unused key 97
            calls.clear()
            server.type_text("\u00e9a\u0436\x92\u00e9\U0001f680b")  # 3 characters, 2 spare keys. \x92 has no key name
        mark = " NoSymbol NoSymbol NoSymbol 0x10005433"
        self.assertEqual([c[-1] if c[0] == "xdotool" else c[2::2] for c in calls[1:]], [
            ("keycode 8 = U00E9" + mark, "keycode 97 = U0436" + mark), "\u00e9a\u0436\x92\u00e9",
            ("keycode 8 = U1F680" + mark,), "\U0001f680b",
            ("keycode 8 = ", "keycode 97 = ")])
        # A session that is killed would keep the spare keys of a shared screen for good.
        with mock.patch.object(server, "run", run), mock.patch.object(server, "SHARED_DISPLAY", ":99"):
            calls.clear()
            server.type_text("\u00e9")
        self.assertEqual([c[0] for c in calls], ["xdotool"])

    def test_typing_on_a_resumed_screen_reuses_keys_left_by_an_interrupted_text(self):
        server = load_server()
        server.SHARED_DISPLAY = None
        # xmodmap -pke after the first process stopped with both spare keys in use.
        keys = (b"keycode   8 = U4F60 NoSymbol U4F60 NoSymbol 0x10005433\n"
                b"keycode  38 = a A a A\n"
                b"keycode  97 = eacute Eacute eacute Eacute 0x10005433\n"
                b"keycode 103 = U597D NoSymbol U597D\n")
        with mock.patch.object(server, "run", return_value=keys) as run, mock.patch.object(server, "KEYS_WAIT", 0):
            self.assertEqual(server.type_text("再"), "ok")
        self.assertEqual(run.call_args_list, [
            mock.call(sys.executable, "-IS", str(KEYBOARD), "spare-keys", server.TYPING_MARK, timeout=10),
            mock.call("xmodmap", "-e", "keycode 8 = U518D NoSymbol NoSymbol NoSymbol 0x10005433"),
            mock.call(sys.executable, "-IS", str(KEYBOARD), "clear-caps", timeout=10),
            mock.call("xdotool", "type", "--delay", mock.ANY, "--", "再", timeout=mock.ANY),
            mock.call("xmodmap", "-e", "keycode 8 = ", "-e", "keycode 97 = ")])

    def test_spare_keys_use_lowest_xtest_keycodes_and_still_clear_higher_borrowed_keys(self):
        server = load_server()
        server.SHARED_DISPLAY = None
        keys = (b"keycode   8 =\n"
                b"keycode  97 = _ _ _ _ 0x10005433\n")
        with mock.patch.object(server, "run", return_value=keys) as run, mock.patch.object(server, "KEYS_WAIT", 0):
            self.assertEqual(server.type_text("ч"), "ok")
        self.assertEqual(run.call_args_list, [
            mock.call(sys.executable, "-IS", str(KEYBOARD), "spare-keys", server.TYPING_MARK, timeout=10),
            mock.call("xmodmap", "-e", "keycode 8 = U0447 NoSymbol NoSymbol NoSymbol 0x10005433"),
            mock.call(sys.executable, "-IS", str(KEYBOARD), "clear-caps", timeout=10),
            mock.call("xdotool", "type", "--delay", mock.ANY, "--", "ч", timeout=mock.ANY),
            mock.call("xmodmap", "-e", "keycode 8 = ", "-e", "keycode 97 = ")])

    def test_typing_outside_ascii_fails_when_xtest_has_no_spare_keys(self):
        server = load_server()
        server.SHARED_DISPLAY = None
        with mock.patch.object(server, "run", return_value=b"") as run:
            with self.assertRaisesRegex(RuntimeError, "no spare keys"):
                server.type_text("café")
        run.assert_called_once_with(sys.executable, "-IS", str(KEYBOARD), "spare-keys", server.TYPING_MARK, timeout=10)

    def test_keyboard_and_mouse_wait_for_each_other(self):
        server = load_server()
        server.SHARED_DISPLAY = ":101"

        def run(*args, timeout=30):
            if args[:3] == (sys.executable, "-IS", str(KEYBOARD)):
                return b""
            action = "release" if args[0] == sys.executable else args[1]
            if action == "getdisplaygeometry":
                return b"1440 900"
            if action == pause:
                started.set()
                self.assertTrue(finish.wait(10))
            sent.append(action)
            return b""

        text, click = (server.type_text, "text"), (server.click, 10, 20)
        for first, second, pause, order in [
            (text, (server.key, "ctrl+w"), "type", ["type", "key"]),
            (text, click, "type", ["type", "mousemove", "release"]),
            (click, text, "release", ["mousemove", "release", "type"]),
        ]:
            started, finish, sent = threading.Event(), threading.Event(), []
            with self.subTest(order=order), mock.patch.object(server, "run", run), ThreadPoolExecutor(2) as pool:
                a = pool.submit(*first)
                try:
                    self.assertTrue(started.wait(10))
                    b = pool.submit(*second)
                    with self.assertRaises(TimeoutError):
                        b.result(0.2)
                finally:
                    finish.set()
                self.assertEqual((a.result(), b.result()), ("ok", "ok"))
                self.assertEqual(sent, order)

    def test_launch_waits_for_the_last_part_of_a_text(self):
        server = load_server()
        server.SHARED_DISPLAY = ":99"
        first, resume, order = threading.Event(), threading.Event(), []

        def type_part(*args, **kwargs):
            if args[0] != "xdotool":
                return b""
            first.set()
            self.assertTrue(resume.wait(5))
            order.append(args[-1])

        with mock.patch.object(server, "run", type_part), ThreadPoolExecutor(2) as pool, \
                mock.patch.object(server, "spawn", side_effect=lambda argv: order.append(argv[-1])):
            text = pool.submit(server.type_text, "a" * 100 + "b")
            self.assertTrue(first.wait(5))
            try:
                start = pool.submit(server.launch, "xterm")
                with self.assertRaises(TimeoutError):
                    start.result(0.2)
            finally:
                resume.set()
            self.assertEqual(text.result(), "ok")
            self.assertEqual(start.result(), "started")
        self.assertEqual(order, ["a" * 100, "b", "xterm"])

    def test_a_stopped_agent_does_not_type_on(self):
        text = "Every letter, in order. " * 20
        for stop in (False, True):
            with self.subTest(stop=stop):
                server, typed, begun, read = load_server(), [], threading.Event(), threading.Event()
                server.SHARED_DISPLAY = ":99"

                def run(*args, timeout=30):
                    if args[0] != "xdotool":
                        return b""
                    typed.append(args[-1])
                    begun.set()
                    self.assertTrue(read.wait(10))
                    return b""

                def messages():
                    yield json.dumps({"id": 7, "method": "tools/call", "params": {"name": "type_text", "arguments": {"text": text}}})
                    self.assertTrue(begun.wait(10))
                    yield json.dumps({"method": "notifications/cancelled", "params": {"requestId": 7 if stop else 6}})
                    read.set()

                sent = queue.Queue()
                with mock.patch.object(server, "run", run), mock.patch.object(server, "send", sent.put), \
                        mock.patch.object(server.sys, "stdin", messages()):
                    server.serve()
                    result = sent.get(timeout=10)["result"]
                self.assertEqual(result.get("isError", False), stop)
                self.assertEqual("".join(typed), text[:100] if stop else text)
                self.assertFalse(server.cancellations)
                self.assertLessEqual(max(map(len, typed)), 100)  # xdotool ends its part also when this server ends

    def test_a_stopped_agent_does_not_run_the_line_that_it_types(self):
        server, typed = load_server(), []
        server.SHARED_DISPLAY, server.calling.id = ":99", 7

        def run(*args, timeout=30):
            if args[0] != "xdotool":
                return b""
            typed.append(args[-1])
            server.cancellations.setdefault(7, threading.Event()).set()
            return b""

        with mock.patch.object(server, "run", run), self.assertRaisesRegex(RuntimeError, "Stopped"):
            server.type_text("one\ntwo\n")
        self.assertEqual(typed, ["one"])

    def test_a_stopped_text_keeps_its_spare_keys_until_the_app_has_read_them(self):
        server, steps = load_server(), []
        server.SHARED_DISPLAY, server.calling.id = None, 7

        def run(*args, timeout=30):
            steps.append(args[0])
            if args[0] == "xdotool":
                server.cancellations.setdefault(7, threading.Event()).set()
            return b"keycode   8 =\n"

        with mock.patch.object(server, "run", run), \
                mock.patch.object(server.time, "sleep", steps.append), \
                self.assertRaisesRegex(RuntimeError, "Stopped"):
            server.type_text("\u00e9" * 101)
        self.assertEqual(steps[-3:], ["xdotool", server.KEYS_WAIT, "xmodmap"])

    @unittest.skipUnless(sys.platform == "linux", "needs /proc")
    def test_a_text_never_goes_on_on_a_new_screen(self):
        # The new screen can have the same number. An "é" also changes the keyboard map.
        for text in ("x" * 101 + "\n", "ls\n", "é" * 101 + "\n"):
            with self.subTest(text=text[:3]):
                server, sent, ends = load_server(), [], []
                server.SHARED_DISPLAY, server.KEYS_WAIT = None, 0

                def daemon(msg):
                    ours, end = socket.socketpair()
                    ends.append(end)
                    server.space.update(conn=ours, io=ours.makefile())
                    return {"n": 1, "display": ":101", "port": 5911}

                def run(args, **options):
                    if args[:2] == ("xdotool", "getwindowfocus"):
                        return subprocess.CompletedProcess(args, 0, b"42\n", b"")
                    sent.append((len(ends), args[0]))
                    if args[:2] == ("xdotool", "type"):
                        ends[0].close()  # the screen dies after the first part
                    return subprocess.CompletedProcess(args, 0, b"keycode   8 =\n", b"")

                with mock.patch.object(server, "daemon", daemon), mock.patch.object(server, "answers", return_value=True), \
                        mock.patch.object(subprocess, "run", run):
                    with self.assertRaisesRegex(RuntimeError, "The screen was replaced"):
                        server.type_text(text)
                    self.assertEqual({screen for screen, _ in sent}, {1})
                    self.assertEqual([name for _, name in sent].count("xdotool"), 1)
                    self.assertIn("Your old screen is gone", server.key("Return"))  # the next call uses the new one
                    self.assertEqual(sent[-1], (2, "xdotool"))
                for name in ("io", "conn"):
                    server.space[name].close()
                ends[-1].close()

    def test_a_stopped_agent_does_not_press_the_key_or_click_that_waited(self):
        for tool, args in (("key", ("Return",)), ("click", (10, 20)), ("type_text", ("é",))):
            with self.subTest(tool=tool):
                server = load_server()
                server.SHARED_DISPLAY, server.KEYS_WAIT, server.calling.id = None, 0, 7
                server.cancellations.setdefault(7, threading.Event()).set()
                reply = b"1440 900" if tool == "click" else b"keycode   8 =\n"
                with mock.patch.object(server, "run", return_value=reply) as run:
                    with self.assertRaisesRegex(RuntimeError, "Stopped"):
                        getattr(server, tool)(*args)
                    run.assert_not_called()
                    server.calling.id = 8
                    getattr(server, tool)(*args)
                    run.assert_called()

    def test_a_line_break_types_a_return_key(self):
        server = load_server()
        typed = []
        with mock.patch.object(server, "type_keys", typed.append):
            server.SHARED_DISPLAY = ":99"
            server.type_text("one\ntwo\r\n\nfour")
        self.assertEqual(typed, ["one\rtwo\r\rfour"])  # GTK ignores the Linefeed that xdotool makes of \n

    def test_run_uses_a_utf8_locale_for_xdotool(self):
        server = load_server()
        server.SHARED_DISPLAY = ":101"
        with mock.patch.dict(os.environ, {"LC_ALL": "de_DE.UTF-8", "LANG": "de_DE.UTF-8"}), \
                mock.patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, b"42\n", b"")
            server.type_text("café")
        self.assertEqual(run.call_args.kwargs["env"]["LC_ALL"], "C.UTF-8")

    def test_key_reports_a_name_xdotool_ignored_even_when_it_exits_zero(self):
        server = load_server()
        server.SHARED_DISPLAY = ":101"
        server.notices.append("Your old screen is gone.")
        warning = b"(symbol) No such key name 'cmd'. Ignoring it.\n"
        with mock.patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, b"", warning * 2)
            with self.assertRaises(RuntimeError) as error:
                server.key("cmd+a")
            self.assertEqual(str(error.exception).count("No such key name 'cmd'"), 1)
            self.assertIn("Other keys may have been pressed.", str(error.exception))
            self.assertIn("Your old screen is gone.", str(error.exception))
            run.return_value = subprocess.CompletedProcess([], 0, b"", b"")
            self.assertEqual(server.key("ctrl+a"), "ok")

    def test_a_point_outside_the_screen_is_an_error_before_the_mouse_moves(self):
        server = load_server()
        with mock.patch.object(server, "run", return_value=b"1440 900\n") as run:
            for tool, *args in ((server.click, 1440, 300), (server.click, 5, 900), (server.move, -1, 10),
                                (server.scroll, 10, -1), (server.drag, 400, 300, 5, 900), (server.drag, 1440, 0, 5, 5)):
                with self.subTest(tool=tool.__name__, args=args), self.assertRaisesRegex(ValueError, "outside.*1440x900"):
                    tool(*args)
            self.assertEqual({call.args for call in run.call_args_list}, {("xdotool", "getdisplaygeometry")})
            self.assertEqual((server.move(0, 0), server.move(1439, 899)), ("ok", "ok"))

    def test_a_drag_that_fails_releases_the_button(self):
        server = load_server()
        for release in (b"", RuntimeError("the screen is gone")):
            with mock.patch.object(server, "run", side_effect=[
                    b"1440 900\n", subprocess.TimeoutExpired("xdotool", 30), release]) as run:
                with self.assertRaises(subprocess.TimeoutExpired):  # the first error, not the second
                    server.drag(1, 2, 3, 4)
            self.assertEqual(run.call_args, mock.call("xdotool", "mouseup", "1"))
            self.assertFalse(server.input_lock.locked())

    def test_bad_click_and_scroll_counts_never_move_the_mouse(self):
        server = load_server()
        with mock.patch.object(server, "run") as run:
            for value in (0, -1, 1.5, True):
                with self.assertRaises(ValueError):
                    server.click(50, 50, count=value)
                with self.assertRaises(ValueError):
                    server.scroll(50, 50, amount=value)
            run.assert_not_called()

    def test_a_long_scroll_is_fast_and_gets_more_time(self):
        server = load_server()
        with mock.patch.object(server, "run", return_value=b"1440 900\n") as run:
            server.scroll(10, 20, "down", 3000)
        args, timeout = run.call_args.args, run.call_args.kwargs["timeout"]
        self.assertEqual(args[4:], ("click", "--delay", "10", "--repeat", "3000", "5"))
        self.assertGreater(timeout, 3000 * 0.05)  # a step takes about 0.02 s

    def test_drag_rejects_a_negative_x_before_it_presses_the_button(self):
        server = load_server()
        with mock.patch.object(server, "run") as run:
            for start, end in [(400, -10), (400, -430), (-1, 400)]:
                with self.assertRaisesRegex(ValueError, "non-negative x"):
                    server.drag(start, 250, end, 250)
            run.assert_not_called()

    def test_drag_ends_with_three_motions_over_the_target(self):
        server = load_server()
        server.SHARED_DISPLAY = ":101"
        for x2 in (0, 1, 2, 1439):
            with mock.patch.object(subprocess, "run") as run:
                run.return_value = subprocess.CompletedProcess([], 0, b"1440 900", b"")
                server.drag(400, 300, x2, 80)
            _, drag, wait = (call.args[0] for call in run.call_args_list)
            held = " ".join(drag).split("mousedown 1")[1].split("mouseup 1")[0]
            moves = [tuple(map(int, m.split()[:2])) for m in held.split("mousemove ")[1:]]
            self.assertEqual(moves[-1], (x2, 80))
            for (x, y), (after, _) in zip(moves[-3:], moves[-2:]):
                self.assertEqual((abs(x - after), y), (1, 80))
            self.assertTrue(all(0 <= x < 1440 for x, _ in moves), moves)
            self.assertEqual(wait, (sys.executable, "-IS", str(SERVER.with_name("wait_button.py")), "1"))

    def test_windows_gives_the_place_on_the_screen_and_skips_a_window_that_closed(self):
        server = load_server()
        server.SHARED_DISPLAY = ":101"

        def run(args, **_):
            out, code = "", 0
            if "_NET_CLIENT_LIST" in args:
                out = "_NET_CLIENT_LIST(WINDOW): window id # 0x40000c, 0x60000c\n"
            elif args[1] == "getwindowname":
                out = "notes\n"
            elif args[1] == "getwindowgeometry":  # what xdotool says about the same window
                out = "WINDOW=4194316\nX=4\nY=24\nWIDTH=604\nHEIGHT=289\nSCREEN=0\n"
            elif args[0] == "xwininfo":
                code = int("0x60000c" in args)
                out = ('\nxwininfo: Window id: 0x40000c "notes"\n\n  Absolute upper-left X:  2\n'
                       "  Absolute upper-left Y:  -4\n  Relative upper-left X:  2\n  Relative upper-left Y:  28\n"
                       "  Width: 604\n  Height: 289\n  Border Width: 0\n")
            return subprocess.CompletedProcess(args, code, out, "")

        with mock.patch.object(subprocess, "run", run):
            self.assertEqual(server.windows(), "0x40000c 2 -4 604 289 notes")

    def test_a_new_screen_is_told_also_when_the_service_was_still_starting(self):
        server = load_server()
        server.SHARED_DISPLAY = None
        screen = {"n": 1, "display": ":101"}
        replies = [screen, RuntimeError("the screen service does not answer"), screen]
        with mock.patch.multiple(server, daemon=mock.Mock(side_effect=replies), owned=lambda: False), \
                mock.patch.object(server, "open", mock.mock_open(read_data="claude\n"), create=True):
            server.display()
            self.assertEqual(server.told(), "ok")
            with self.assertRaisesRegex(RuntimeError, "does not answer"):
                server.display()
            server.display()
            self.assertIn("You now have a new empty screen, DISPLAY=:101", server.told())
            self.assertEqual(server.told(), "ok")

    @unittest.skipUnless(sys.platform == "linux", "needs /proc")
    def test_screenshot_fails_when_its_screen_is_replaced_during_it(self):
        server = load_server()
        server.SHARED_DISPLAY = None
        alive, dies = [True], [False]  # the X server, and whether it dies after the next capture

        def run(*args: str) -> bytes:
            server.display()
            if dies.pop():
                alive[0] = False
            dies.append(False)
            return b"png"

        def daemon(msg: dict) -> dict:
            alive[0] = True
            return {"n": 1, "display": ":101", "conn": object()}  # the old number can be free again

        with mock.patch.multiple(server, run=run, daemon=daemon, drop=server.space.clear, owned=lambda: True,
                                 answers=lambda path: alive[0], app_windows=lambda *a, **k: ["0x1"],
                                 x11_screenshot=lambda *a, **k: None):
            server.display()
            dies[0] = True
            with self.assertRaisesRegex(RuntimeError, "(?s)replaced.*old screen is gone"):
                server.screenshot()
            self.assertEqual(server.screenshot().data, b"png")

    def test_x11_screenshot_encodes_rgb_png_and_falls_back_on_unsupported_visual(self):
        import struct
        import zlib
        server = load_server()

        def build_setup(w, h, bpp=32, masks=(0xFF0000, 0x00FF00, 0x0000FF)):
            vendor = b"TestX11!"
            fmt = struct.pack("<BBBxxxxx", 24, bpp, 32)
            vis = struct.pack("<IBBHIIIxxxx", 0x21, 4, 8, 256, *masks)
            depth = struct.pack("<BxHxxxx", 24, 1) + vis
            scr = (struct.pack("<IIIIIHH", 0x100, 0, 0, 0, 0, w, h)
                   + b"\x00" * 8
                   + struct.pack("<IBBBB", 0x21, 0, 0, 24, 1)
                   + depth)
            body = struct.pack("<IIIIHHBBBBBBBBxxxx", 0, 0, 0, 0, len(vendor), 0, 1, 1, 0, 0, 32, 32, 8, 255) + vendor + fmt + scr
            return struct.pack("<BBHHH", 1, 0, 11, 0, len(body) // 4) + body

        with tempfile.TemporaryDirectory(dir="/tmp", prefix="t3x11-") as tmp:
            sock_path = os.path.join(tmp, "X99")
            pixels = bytes([
                0x00, 0x00, 0xFF, 0x00,  0x00, 0xFF, 0x00, 0x00,
                0xFF, 0x00, 0x00, 0x00,  0xFF, 0xFF, 0xFF, 0x00,
            ])
            received_auth = []

            def serve_one(setup_blob, send_image=True):
                if os.path.exists(sock_path):
                    os.unlink(sock_path)
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.bind(sock_path)
                srv.listen(1)

                def worker():
                    try:
                        conn, _ = srv.accept()
                        with conn:
                            req = conn.recv(1024)
                            nlen, dlen = struct.unpack_from("<HH", req, 6)
                            an = req[12:12 + nlen]
                            ad_off = 12 + ((nlen + 3) & ~3)
                            ad = req[ad_off:ad_off + dlen]
                            received_auth.append((an, ad))
                            conn.sendall(setup_blob)
                            if send_image:
                                gi = conn.recv(20)
                                assert gi[0] == 73
                                conn.sendall(struct.pack("<BBHI", 1, 24, 1, len(pixels) // 4) + b"\x00" * 24 + pixels)
                    finally:
                        srv.close()

                t = threading.Thread(target=worker, daemon=True)
                t.start()
                return t

            xauth = os.path.join(tmp, "Xauthority")
            host = os.uname().nodename.encode()
            cookie = b"\x01\x02\x03\x04"
            with open(xauth, "wb") as fh:
                for val in (host, b"99", b"MIT-MAGIC-COOKIE-1", cookie):
                    if val is host:
                        fh.write(struct.pack(">H", 256))
                    fh.write(struct.pack(">H", len(val)) + val)

            t = serve_one(build_setup(2, 2))
            with mock.patch.object(server, "X11_UNIX_DIR", tmp), \
                    mock.patch.dict(os.environ, {"XAUTHORITY": xauth}):
                png = server.x11_screenshot(":99", timeout=5.0)
            t.join(timeout=5)
            self.assertIsNotNone(png)
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            self.assertEqual(received_auth[-1], (b"MIT-MAGIC-COOKIE-1", cookie))
            ihdr_len = struct.unpack_from(">I", png, 8)[0]
            self.assertEqual(png[12:16], b"IHDR")
            w, h, depth, ctype = struct.unpack_from(">IIBB", png, 16)
            self.assertEqual((w, h, depth, ctype), (2, 2, 8, 2))
            idat_off = 8 + 12 + ihdr_len
            idat_len = struct.unpack_from(">I", png, idat_off)[0]
            self.assertEqual(png[idat_off + 4:idat_off + 8], b"IDAT")
            raw_rows = zlib.decompress(png[idat_off + 8:idat_off + 8 + idat_len])
            expected_rows = bytes([
                0, 0xFF, 0x00, 0x00, 0x00, 0xFF, 0x00,
                0, 0x00, 0x00, 0xFF, 0xFF, 0xFF, 0xFF,
            ])
            self.assertEqual(raw_rows, expected_rows)

            t2 = serve_one(build_setup(2, 2, bpp=16), send_image=False)
            with mock.patch.object(server, "X11_UNIX_DIR", tmp), \
                    mock.patch.dict(os.environ, {"XAUTHORITY": xauth}):
                self.assertIsNone(server.x11_screenshot(":99", timeout=5.0))
            t2.join(timeout=5)
            self.assertIsNone(server.x11_screenshot("remote:0"))

    def test_x11_fast_run_queries_geometry_focus_caps_and_button_over_socket(self):
        import struct
        server = load_server()
        server.SHARED_DISPLAY = ":99"
        wait_button = str(SERVER.with_name("wait_button.py"))

        def build_setup(w, h):
            vendor = b"TestX11!"
            fmt = struct.pack("<BBBxxxxx", 24, 32, 32)
            vis = struct.pack("<IBBHIIIxxxx", 0x21, 4, 8, 256, 0xFF0000, 0x00FF00, 0x0000FF)
            depth = struct.pack("<BxHxxxx", 24, 1) + vis
            scr = (struct.pack("<IIIIIHH", 0x100, 0, 0, 0, 0, w, h)
                   + b"\x00" * 8
                   + struct.pack("<IBBBB", 0x21, 0, 0, 24, 1)
                   + depth)
            body = struct.pack("<IIIIHHBBBBBBBBxxxx", 0, 0, 0, 0, len(vendor), 0, 1, 1, 0, 0, 32, 32, 8, 255) + vendor + fmt + scr
            return struct.pack("<BBHHH", 1, 0, 11, 0, len(body) // 4) + body

        def query_pointer_reply(mask, same_screen=1):
            return struct.pack("<BBHIIIhhhhH6x", 1, same_screen, 1, 0, 0x100, 0, 0, 0, 0, 0, mask)

        def input_focus_reply(focus):
            return struct.pack("<BBHII", 1, 1, 1, 0, focus) + b"\x00" * 20

        with tempfile.TemporaryDirectory(dir="/tmp", prefix="t3x11c-") as tmp:
            sock_path = os.path.join(tmp, "X99")
            setup_blob = build_setup(1440, 900)

            def serve(handler):
                if os.path.exists(sock_path):
                    os.unlink(sock_path)
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.bind(sock_path)
                srv.listen(1)

                def worker():
                    try:
                        conn, _ = srv.accept()
                        with conn:
                            conn.recv(1024)
                            conn.sendall(setup_blob)
                            handler(conn)
                    finally:
                        srv.close()

                t = threading.Thread(target=worker, daemon=True)
                t.start()
                return t

            with mock.patch.object(server, "X11_UNIX_DIR", tmp), \
                    mock.patch.dict(os.environ, {"XAUTHORITY": os.path.join(tmp, "none")}), \
                    mock.patch.object(subprocess, "run") as sub:
                t = serve(lambda c: None)
                self.assertEqual(server.run("xdotool", "getdisplaygeometry"), b"1440 900\n")
                t.join(timeout=5)
                sub.assert_not_called()

                t = serve(lambda c: (c.recv(4), c.sendall(input_focus_reply(42))))
                self.assertEqual(server.run("xdotool", "getwindowfocus", "-f", timeout=5), b"42\n")
                t.join(timeout=5)
                sub.assert_not_called()

                sub.return_value = subprocess.CompletedProcess([], 0, b"1\n", b"")
                t = serve(lambda c: (c.recv(4), c.sendall(input_focus_reply(1))))
                self.assertEqual(server.run("xdotool", "getwindowfocus", "-f", timeout=5), b"1\n")
                t.join(timeout=5)
                sub.assert_called_once()
                sub.reset_mock()

                def xkb_reply(locked_mods, present=1, maj=135, is_restore=False):
                    def recv_exact(c, n):
                        buf = b""
                        while len(buf) < n:
                            chunk = c.recv(n - len(buf))
                            if not chunk:
                                return b""
                            buf += chunk
                        return buf

                    def handler(c):
                        q = recv_exact(c, 20)
                        assert q[0] == 98 and q[8:17] == b"XKEYBOARD"
                        c.sendall(struct.pack("<BBHIBBB", 1, 0, 1, 0, present, maj, 0) + b"\x00" * 21)
                        if not present:
                            return
                        if is_restore:
                            u = recv_exact(c, 8)
                            assert u[0] == maj and u[1] == 0
                            c.sendall(struct.pack("<BBH", 1, 1, 1) + b"\x00" * 28)
                            lock_sync = recv_exact(c, 20)
                            assert lock_sync[0] == maj and lock_sync[1] == 5 and lock_sync[6] == 0x02 and lock_sync[7] == 0x02
                            assert lock_sync[16] == 43
                            c.sendall(input_focus_reply(42))
                        else:
                            reqs = recv_exact(c, 16)
                            assert reqs[0] == maj and reqs[1] == 0 and reqs[8] == maj and reqs[9] == 4
                            c.sendall(struct.pack("<BBH", 1, 1, 1) + b"\x00" * 28)
                            c.sendall(struct.pack("<BBHIBBBB", 1, 3, 1, 0, 0, 0, 0, locked_mods) + b"\x00" * 20)
                            if locked_mods & 0x02:
                                lock_sync = recv_exact(c, 20)
                                assert lock_sync[0] == maj and lock_sync[1] == 5 and lock_sync[6] == 0x02 and lock_sync[7] == 0x00
                                assert lock_sync[16] == 43
                                c.sendall(input_focus_reply(42))
                    return handler

                t = serve(xkb_reply(0x00))
                self.assertEqual(server.run(sys.executable, "-IS", str(KEYBOARD), "clear-caps", timeout=10), b"")
                t.join(timeout=5)
                sub.assert_not_called()

                t = serve(xkb_reply(0x02))
                self.assertEqual(server.run(sys.executable, "-IS", str(KEYBOARD), "clear-caps", timeout=10), b"1")
                t.join(timeout=5)
                sub.assert_not_called()

                t = serve(xkb_reply(0x02, is_restore=True))
                self.assertEqual(server.run(sys.executable, "-IS", str(KEYBOARD), "restore-caps", timeout=10), b"")
                t.join(timeout=5)
                sub.assert_not_called()

                sub.return_value = subprocess.CompletedProcess([], 0, b"1", b"")
                t = serve(xkb_reply(0x02, present=0))
                self.assertEqual(server.run(sys.executable, "-IS", str(KEYBOARD), "clear-caps", timeout=10), b"1")
                t.join(timeout=5)
                sub.assert_called_once()
                sub.reset_mock()

                def release_second(c):
                    c.recv(8)
                    c.sendall(query_pointer_reply(0x0100))
                    c.recv(8)
                    c.sendall(query_pointer_reply(0x0000))

                t = serve(release_second)
                self.assertEqual(server.run(sys.executable, "-IS", wait_button, "1", timeout=5), b"")
                t.join(timeout=5)
                sub.assert_not_called()

                def stay_pressed(c):
                    while True:
                        req = c.recv(8)
                        if not req:
                            break
                        c.sendall(query_pointer_reply(0x0100))

                t = serve(stay_pressed)
                with self.assertRaises(subprocess.TimeoutExpired):
                    server.run(sys.executable, "-IS", wait_button, "1", timeout=0.05)
                t.join(timeout=5)
                sub.assert_not_called()

                sub.return_value = subprocess.CompletedProcess([], 0, b"", b"")
                t = serve(lambda c: (c.recv(8), c.sendall(query_pointer_reply(0x0000, same_screen=0))))
                self.assertEqual(server.run(sys.executable, "-IS", wait_button, "1", timeout=5), b"")
                t.join(timeout=5)
                sub.assert_called_once()
                sub.reset_mock()

            with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, b"800 600\n", b"")) as sub:
                self.assertEqual(server.run("xdotool", "getdisplaygeometry"), b"800 600\n")
                sub.assert_called_once()

    def test_x11_app_windows_lists_filters_and_falls_back_cleanly(self):
        import struct
        server = load_server()

        def build_setup(w, h):
            vendor = b"TestX11!"
            fmt = struct.pack("<BBBxxxxx", 24, 32, 32)
            vis = struct.pack("<IBBHIIIxxxx", 0x21, 4, 8, 256, 0xFF0000, 0x00FF00, 0x0000FF)
            depth = struct.pack("<BxHxxxx", 24, 1) + vis
            scr = (struct.pack("<IIIIIHH", 0x100, 0, 0, 0, 0, w, h)
                   + b"\x00" * 8
                   + struct.pack("<IBBBB", 0x21, 0, 0, 24, 1)
                   + depth)
            body = struct.pack("<IIIIHHBBBBBBBBxxxx", 0, 0, 0, 0, len(vendor), 0, 1, 1, 0, 0, 32, 32, 8, 255) + vendor + fmt + scr
            return struct.pack("<BBHHH", 1, 0, 11, 0, len(body) // 4) + body

        def atom_reply(atom_id):
            return struct.pack("<BBHII", 1, 0, 1, 0, atom_id) + b"\x00" * 20

        def prop_reply(rtype, fmt, payload):
            nitems = len(payload) // (fmt // 8) if fmt else 0
            pad = (-len(payload)) & 3
            padded = payload + b"\x00" * pad
            return struct.pack("<BBHIIII", 1, fmt, 1, len(padded) // 4, rtype, 0, nitems) + b"\x00" * 12 + padded

        def err_reply():
            return struct.pack("<BBH", 0, 3, 1) + b"\x00" * 28

        def geom_reply(w, h):
            return struct.pack("<BBHIIhhHH", 1, 24, 1, 0, 0x100, 0, 0, w, h) + b"\x00" * 12

        def trans_reply(ax, ay):
            return struct.pack("<BBHIIhh", 1, 1, 1, 0, 0, ax, ay) + b"\x00" * 16

        def recv_exact(conn, n):
            buf = b""
            while len(buf) < n:
                chunk = conn.recv(n - len(buf))
                if not chunk:
                    return b""
                buf += chunk
            return buf

        atoms = {
            b"_NET_CLIENT_LIST": 301,
            b"_NET_WM_WINDOW_TYPE": 302,
            b"_NET_WM_WINDOW_TYPE_DOCK": 303,
            b"_NET_WM_NAME": 304,
        }

        with tempfile.TemporaryDirectory(dir="/tmp", prefix="t3x11w-") as tmp:
            sock_path = os.path.join(tmp, "X99")
            setup_blob = build_setup(1440, 900)

            def serve(props, geoms=None, vanished=()):
                geoms = geoms or {}
                if os.path.exists(sock_path):
                    os.unlink(sock_path)
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.bind(sock_path)
                srv.listen(1)

                def worker():
                    try:
                        conn, _ = srv.accept()
                        with conn:
                            conn.recv(1024)
                            conn.sendall(setup_blob)
                            while True:
                                hdr = recv_exact(conn, 4)
                                if not hdr:
                                    break
                                op, _, req_words = struct.unpack("<BBH", hdr)
                                body = recv_exact(conn, req_words * 4 - 4)
                                if op == 16:
                                    nlen = struct.unpack_from("<H", body, 0)[0]
                                    name = body[4:4 + nlen]
                                    conn.sendall(atom_reply(atoms.get(name, 0)))
                                elif op == 20:
                                    win, prop = struct.unpack_from("<II", body, 0)
                                    if win in vanished:
                                        conn.sendall(err_reply())
                                    elif (win, prop) in props:
                                        conn.sendall(prop_reply(*props[(win, prop)]))
                                    else:
                                        conn.sendall(prop_reply(0, 0, b""))
                                elif op == 14:
                                    win = struct.unpack_from("<I", body, 0)[0]
                                    if win in vanished or win not in geoms:
                                        conn.sendall(err_reply())
                                    else:
                                        conn.sendall(geom_reply(*geoms[win][:2]))
                                elif op == 40:
                                    win = struct.unpack_from("<I", body, 0)[0]
                                    if win in vanished or win not in geoms:
                                        conn.sendall(err_reply())
                                    else:
                                        conn.sendall(trans_reply(*geoms[win][2:]))
                    finally:
                        srv.close()

                t = threading.Thread(target=worker, daemon=True)
                t.start()
                return t

            props = {
                (0x100, 301): (33, 32, struct.pack("<4I", 0x10, 0x20, 0x30, 0x40)),
                (0x10, 302): (4, 32, struct.pack("<I", 303)),
                (0x20, 302): (4, 32, struct.pack("<I", 999)),
                (0x20, 304): (31, 8, "café\nline2".encode("utf-8")),
                (0x40, 39): (31, 8, b"M\xfcller"),
            }
            geoms = {0x20: (800, 600, -10, 20), 0x40: (400, 300, 1, 2)}

            with mock.patch.object(server, "X11_UNIX_DIR", tmp), \
                    mock.patch.dict(os.environ, {"XAUTHORITY": os.path.join(tmp, "none")}), \
                    mock.patch.object(subprocess, "run") as sub:
                t = serve(props, geoms, vanished=(0x30,))
                self.assertEqual(server.app_windows(":99"), [
                    "0x20 -10 20 800 600 café line2",
                    "0x40 1 2 400 300 M\ufffdller",
                ])
                t.join(timeout=5)
                sub.assert_not_called()

                t = serve(props, geoms, vanished=(0x30,))
                self.assertEqual(server.app_windows(":99", first_only=True), ["0x20"])
                t.join(timeout=5)
                sub.assert_not_called()

                t = serve({})
                self.assertIsNone(server.app_windows(":99"))
                t.join(timeout=5)
                sub.assert_not_called()

                t = serve({(0x100, 301): (33, 32, b"")})
                self.assertEqual(server.app_windows(":99"), [])
                t.join(timeout=5)
                sub.assert_not_called()

            with mock.patch.object(server, "xprop", return_value="_NET_CLIENT_LIST:  not found.") as xp:
                self.assertIsNone(server.app_windows(":99"))
                xp.assert_called_once()

    def test_x11_mouse_move_uses_xtest_and_falls_back_when_absent(self):
        import struct
        server = load_server()
        server.SHARED_DISPLAY = ":99"

        def build_setup(w, h):
            vendor = b"TestX11!"
            fmt = struct.pack("<BBBxxxxx", 24, 32, 32)
            vis = struct.pack("<IBBHIIIxxxx", 0x21, 4, 8, 256, 0xFF0000, 0x00FF00, 0x0000FF)
            depth = struct.pack("<BxHxxxx", 24, 1) + vis
            scr = (struct.pack("<IIIIIHH", 0x100, 0, 0, 0, 0, w, h)
                   + b"\x00" * 8
                   + struct.pack("<IBBBB", 0x21, 0, 0, 24, 1)
                   + depth)
            body = struct.pack("<IIIIHHBBBBBBBBxxxx", 0, 0, 0, 0, len(vendor), 0, 1, 1, 0, 0, 32, 32, 8, 255) + vendor + fmt + scr
            return struct.pack("<BBHHH", 1, 0, 11, 0, len(body) // 4) + body

        def recv_exact(conn, n):
            buf = b""
            while len(buf) < n:
                chunk = conn.recv(n - len(buf))
                if not chunk:
                    return b""
                buf += chunk
            return buf

        with tempfile.TemporaryDirectory(dir="/tmp", prefix="t3x11m-") as tmp:
            sock_path = os.path.join(tmp, "X99")
            setup_blob = build_setup(1440, 900)
            captured = []

            def serve(present, major=132):
                if os.path.exists(sock_path):
                    os.unlink(sock_path)
                srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                srv.bind(sock_path)
                srv.listen(1)

                def worker():
                    try:
                        conn, _ = srv.accept()
                        with conn:
                            conn.recv(1024)
                            conn.sendall(setup_blob)
                            qext = recv_exact(conn, 16)
                            self.assertEqual(qext[0], 98)
                            self.assertEqual(qext[8:13], b"XTEST")
                            conn.sendall(struct.pack("<BBHIBBB", 1, 0, 1, 0, present, major, 0) + b"\x00" * 21)
                            if present:
                                fake = recv_exact(conn, 36)
                                sync = recv_exact(conn, 4)
                                captured.append((fake, sync))
                                conn.sendall(struct.pack("<BBHII", 1, 1, 1, 0, 0x100) + b"\x00" * 20)
                    finally:
                        srv.close()

                t = threading.Thread(target=worker, daemon=True)
                t.start()
                return t

            with mock.patch.object(server, "X11_UNIX_DIR", tmp), \
                    mock.patch.dict(os.environ, {"XAUTHORITY": os.path.join(tmp, "none")}), \
                    mock.patch.object(subprocess, "run") as sub:
                t = serve(1, 132)
                self.assertEqual(server.run("xdotool", "mousemove", "120", "340"), b"")
                t.join(timeout=5)
                sub.assert_not_called()
                fake, sync = captured[-1]
                self.assertEqual(struct.unpack("<BBHBB2xII8xhh7xB", fake), (132, 2, 9, 6, 0, 0, 0x100, 120, 340, 0))
                self.assertEqual(sync[0], 43)

                sub.return_value = subprocess.CompletedProcess([], 0, b"", b"")
                t2 = serve(0)
                self.assertEqual(server.run("xdotool", "mousemove", "120", "340"), b"")
                t2.join(timeout=5)
                sub.assert_called_once()

    def test_parallel_strip_png_and_adler32_combine_match_single_threaded(self):
        import struct
        import zlib
        server = load_server()

        for b1, b2 in (
            (b"", b"abc"),
            (b"hello", b""),
            (bytes(range(256)) * 256, bytes(range(255, -1, -1)) * 257),
            (os.urandom(65520), os.urandom(65522)),
        ):
            combined = server._adler32_combine([
                (b"", zlib.adler32(b1), len(b1)),
                (b"", zlib.adler32(b2), len(b2)),
            ])
            self.assertEqual(combined, zlib.adler32(b1 + b2))

        w, h = 320, 220
        raw = bytearray(os.urandom(w * h * 4))
        with mock.patch.object(server.os, "cpu_count", return_value=4):
            png_par = server._encode_png_bgra(raw, w, h)
        with mock.patch.object(server.os, "cpu_count", return_value=1):
            png_seq = server._encode_png_bgra(raw, w, h)

        def decode_idat(png):
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
            i = 8
            idat = bytearray()
            while i < len(png):
                ln = struct.unpack_from(">I", png, i)[0]
                kind = png[i + 4:i + 8]
                data = png[i + 8:i + 8 + ln]
                crc = struct.unpack_from(">I", png, i + 8 + ln)[0]
                self.assertEqual(crc, zlib.crc32(kind + data) & 0xFFFFFFFF)
                if kind == b"IDAT":
                    idat += data
                i += 12 + ln
            return zlib.decompress(bytes(idat))

        self.assertEqual(decode_idat(png_par), decode_idat(png_seq))

    def test_one_non_utf8_title_does_not_hide_the_other_windows(self):
        server = load_server()
        server.SHARED_DISPLAY = ":101"
        titles = {"0x1": b"M\xfcller\n", "0x2": "café\n".encode()}

        def run(args, **kwargs):
            if args[1] == "getwindowname":
                out = titles[args[2]].decode(errors=kwargs.get("errors", "strict"))
            else:
                out = "  Absolute upper-left X:  1\n  Absolute upper-left Y:  2\n  Width: 30\n  Height: 40\n"
            return subprocess.CompletedProcess(args, 0, out, "")

        with mock.patch.object(server, "xprop", side_effect=["window id # 0x1, 0x2", "", ""]), \
                mock.patch.object(subprocess, "run", run):
            self.assertEqual(server.windows(), "0x1 1 2 30 40 M\ufffdller\n0x2 1 2 30 40 café")

    def test_a_title_with_a_line_break_stays_in_one_row(self):
        server = load_server()
        server.SHARED_DISPLAY = ":101"
        titles = {"0x1": "Meeting\nnotes\n", "0x2": "Editor\n"}

        def run(args, **_):
            if args[1] == "getwindowname":
                out = titles[args[2]]
            else:
                out = "  Absolute upper-left X:  1\n  Absolute upper-left Y:  2\n  Width: 30\n  Height: 40\n"
            return subprocess.CompletedProcess(args, 0, out, "")

        with mock.patch.object(server, "xprop", side_effect=["window id # 0x1, 0x2", "", ""]), \
                mock.patch.object(subprocess, "run", run):
            self.assertEqual(server.windows(), "0x1 1 2 30 40 Meeting notes\n0x2 1 2 30 40 Editor")

    def test_the_socket_file_of_a_killed_x_server_is_not_a_screen(self):
        server = load_server()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "X101")
            with socket.socket(socket.AF_UNIX) as x:
                x.bind(str(path))
                x.listen()
                self.assertTrue(server.answers(str(path)))
            self.assertTrue(path.exists())
            self.assertFalse(server.answers(str(path)))

    def test_a_session_without_a_screen_gets_one_after_the_service_restarts(self):
        server = load_server()

        def serve_one_request(reply: dict) -> threading.Thread:
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(f"{server.SPACES}/ctl.sock")
            listener.listen()

            def answer():
                with listener, listener.accept()[0] as conn, conn.makefile() as requests:
                    requests.readline()
                    conn.sendall(json.dumps(reply).encode() + b"\n")

            service = threading.Thread(target=answer, daemon=True)
            service.start()
            return service

        with tempfile.TemporaryDirectory() as tmp:
            server.SPACES = tmp
            service = serve_one_request({"error": "all 40 spaces are in use"})
            with self.assertRaisesRegex(RuntimeError, "all 40 spaces are in use"):
                server.daemon({"op": "create"})
            service.join(10)
            os.remove(f"{tmp}/ctl.sock")
            serve_one_request({"n": 1, "display": ":101"})
            self.assertEqual(server.daemon({"op": "create"}), {"n": 1, "display": ":101"})
            self.assertIsNone(server.space["conn"].gettimeout())
            server.drop()

    def test_daemon_times_out_without_double_creating_and_owned_stays_nonblocking(self):
        server = load_server()
        server.DAEMON_TIMEOUT = 0.2
        with tempfile.TemporaryDirectory() as tmp:
            server.SPACES = tmp
            # Silent socket: daemon() must time out cleanly, drop connection, and NOT retry create.
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(f"{tmp}/ctl.sock")
            listener.listen()
            accepted = []
            release = threading.Event()

            def stall():
                with listener:
                    conn, _ = listener.accept()
                    accepted.append(conn)
                    release.wait(5)
                    conn.close()

            worker = threading.Thread(target=stall, daemon=True)
            worker.start()
            try:
                with self.assertRaisesRegex(RuntimeError, "did not reply within"):
                    server.daemon({"op": "create"})
                self.assertEqual(len(accepted), 1)
                self.assertEqual(server.space, {})
            finally:
                release.set()
                worker.join(5)
                os.remove(f"{tmp}/ctl.sock")

            # Live socket: after a reply, conn timeout is cleared so owned() returns immediately.
            listener = socket.socket(socket.AF_UNIX)
            listener.bind(f"{tmp}/ctl.sock")
            listener.listen()
            hold = threading.Event()

            def reply_and_hold():
                with listener, listener.accept()[0] as conn, conn.makefile() as requests:
                    requests.readline()
                    conn.sendall(b'{"n": 1, "display": ":101"}\n')
                    hold.wait(5)

            worker = threading.Thread(target=reply_and_hold, daemon=True)
            worker.start()
            try:
                self.assertEqual(server.daemon({"op": "create"}), {"n": 1, "display": ":101"})
                self.assertIsNone(server.space["conn"].gettimeout())
                t0 = server.time.monotonic()
                self.assertTrue(server.owned())
                self.assertLess(server.time.monotonic() - t0, 0.15)
            finally:
                hold.set()
                server.drop()
                worker.join(5)

    @unittest.skipUnless(sys.platform == "linux", "needs /proc")
    def test_apps_still_open_after_the_session_folder_is_removed(self):
        server = load_server()
        server.SHARED_DISPLAY = None
        self.addCleanup(os.chdir, os.getcwd())
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp).resolve() / "worktree"
            work.mkdir()
            os.chdir(work)
            work.rmdir()
            with mock.patch.object(server, "owned", return_value=False), \
                    mock.patch.object(server, "daemon", return_value={"n": 1, "display": ":101"}) as daemon:
                server.launch("xterm")
                self.assertEqual(daemon.call_args.args[0]["cwd"], "/")
                work.mkdir()  # the branch with this folder is back
                server.launch("xterm")
                self.assertEqual(daemon.call_args.args[0]["cwd"], str(work))

    @unittest.skipUnless(sys.platform == "linux", "needs /proc")
    def test_shared_screen_launch_runs_in_the_project_folder_after_it_is_recreated(self):
        server = load_server()
        server.SHARED_DISPLAY = ":99"
        self.addCleanup(os.chdir, os.getcwd())
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp).resolve() / "project"
            project.mkdir()
            os.chdir(project)
            project.rmdir()
            project.mkdir()
            with mock.patch.object(subprocess, "Popen") as start:
                server.launch("pnpm dev:desktop")
            cwd = Path(start.call_args.kwargs["cwd"])
            self.assertTrue(cwd.samefile(project))

    def test_function_keys_are_sent_by_keycode_because_xdotool_adds_alt_to_their_names(self):
        server = load_server()
        calls = []

        def run(*args: str, timeout: float = 30) -> bytes:
            if args[:3] == (sys.executable, "-IS", str(KEYBOARD)):
                return b""
            calls.append(args)
            return (b"keycode  67 = F1 F1 F1 F1 F1 F1 XF86Switch_VT_1\nkeycode  70 = F4 F4\n"
                    b"keycode  76 = F10 F10\nkeycode  86 = KP_Add KP_Add\n") if args[0] == "xmodmap" else b""

        with mock.patch.object(server, "run", run):
            server.key("F1 alt+F4 ctrl+shift+F10 KP_Add F13 a")
            self.assertEqual(calls.pop(), ("xdotool", "key", "--", "67", "alt+70", "ctrl+shift+76", "86", "F13", "a"))
            calls.clear()
            server.key("ctrl+l XF86Reload Return")
            self.assertEqual(calls, [("xdotool", "key", "--", "ctrl+l", "XF86Reload", "Return")])

    def test_a_sign_is_sent_by_its_code_because_xdotool_knows_only_names(self):
        server = load_server()
        calls = []
        keymap = (b"     20    \t0x002d (minus)\t0x005f (underscore)\t\n"
                  b"     21    \t0x003d (equal)\t0x002b (plus)\t\n"
                  b"     61    \t0x002f (slash)\t0x003f (question)\t\n")

        def run(*args, **_):
            if args[:3] == (sys.executable, "-IS", str(KEYBOARD)):
                return b""
            calls.append(args)
            return keymap if args == ("xmodmap", "-pk") else b""

        with mock.patch.object(server, "run", run):
            self.assertEqual(server.key("ctrl++ + ctrl+- ctrl+/ ctrl+shift++ ctrl+a Page_Down €"), "ok")
        self.assertEqual(calls, [
            ("xmodmap", "-pk"),
            ("xdotool", "key", "--", "ctrl+U002B", "U002B", "ctrl+U002D", "ctrl+U002F",
             "ctrl+shift+U002B", "ctrl+a", "Page_Down", "€"),
        ])

    def test_an_unmapped_sign_fails_before_any_key_or_modifier_is_sent(self):
        keymap = (b"There are 4 KeySyms per KeyCode; KeyCodes range from 8 to 255.\n\n"
                  b"     20    \t0x002d (minus)\t0x005f (underscore)\t\n"
                  b"     21    \t0x002b0 (not_plus)\t0x100002b (other)\t0x003d (0x002b)\t\n")
        for keys in ("+", "ctrl++", "ctrl+a +", "- +"):
            server = load_server()
            with self.subTest(keys=keys), mock.patch.object(server, "run", return_value=keymap) as run:
                with self.assertRaisesRegex(RuntimeError, r"No key for '\+'"):
                    server.key(keys)
                run.assert_called_once_with("xmodmap", "-pk")

    def test_a_stop_or_replaced_screen_during_sign_check_prevents_input(self):
        keymap = b"     21    \t0x003d (equal)\t0x002b (plus)\t\n"
        server = load_server()
        server.SHARED_DISPLAY = ":99"
        server.calling.id = 7

        def stop_during_query(argv, **kwargs):
            server.cancellations.setdefault(7, threading.Event()).set()
            return subprocess.CompletedProcess(argv, 0, keymap, b"")

        with mock.patch.object(subprocess, "run", side_effect=stop_during_query) as run:
            with self.assertRaisesRegex(RuntimeError, "Stopped"):
                server.key("ctrl++")
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ("xmodmap", "-pk"))

        server = load_server()
        server.SHARED_DISPLAY = None
        server.space.update(n=1, display=":101", conn=mock.Mock(), io=mock.Mock())
        with mock.patch.object(server, "daemon", return_value={"n": 1, "display": ":101", "conn": mock.Mock()}), \
                mock.patch.object(server, "owned", return_value=True), \
                mock.patch.object(server, "answers", side_effect=[True, False]), \
                mock.patch.object(server, "open", mock.mock_open(read_data="agent\n"), create=True), \
                mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, keymap, b"")) as run:
            with self.assertRaisesRegex(RuntimeError, "screen was replaced"):
                server.key("ctrl++")
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], ("xmodmap", "-pk"))

    def test_keypad_digits_do_not_toggle_num_lock(self):
        server = load_server()
        with mock.patch.object(server, "run", return_value=b"") as run:
            server.key("KP_7 ctrl+KP_0 KP_Decimal KP_Home")
        self.assertEqual(run.call_args_list, [
            mock.call(sys.executable, "-IS", str(KEYBOARD), "clear-caps", timeout=10),
            mock.call("xdotool", "key", "--", "7", "ctrl+0", "period", "KP_Home"),
        ])

    def test_caps_lock_is_cleared_during_typing_and_keys_and_restored_afterwards(self):
        server = load_server()
        server.SHARED_DISPLAY = ":99"
        calls = []

        def run(*args, timeout=30):
            calls.append(args)
            if args[:3] == (sys.executable, "-IS", str(KEYBOARD)) and args[3] == "clear-caps":
                return b"1"
            return b""

        with mock.patch.object(server, "run", run):
            self.assertEqual(server.type_text("Pass-Word42"), "ok")
            self.assertEqual(server.key("a Return ctrl+d"), "ok")
        self.assertEqual([c[3] if c[:3] == (sys.executable, "-IS", str(KEYBOARD)) else c[:2] for c in calls], [
            "clear-caps", ("xdotool", "type"), "restore-caps",
            "clear-caps", ("xdotool", "key"), "restore-caps",
        ])

        # A failure while typing still restores Caps Lock without hiding the error.
        calls.clear()

        def fail_on_type(*args, timeout=30):
            calls.append(args)
            if args[:2] == ("xdotool", "type"):
                raise RuntimeError("The window lost focus.")
            return b"1" if args[-1] == "clear-caps" else b""

        with mock.patch.object(server, "run", fail_on_type):
            with self.assertRaisesRegex(RuntimeError, "lost focus"):
                server.type_text("Pass-Word42")
        self.assertEqual([c[3] if c[:3] == (sys.executable, "-IS", str(KEYBOARD)) else c[:2] for c in calls], [
            "clear-caps", ("xdotool", "type"), "restore-caps",
        ])

        # Cancelling mid-typing still restores Caps Lock without sending further input.
        calls.clear()
        server.calling.id = 7

        def cancel_after_first_chunk(argv, **kwargs):
            calls.append(tuple(argv))
            if argv[:2] == ("xdotool", "getwindowfocus"):
                return subprocess.CompletedProcess(argv, 0, b"42\n", b"")
            if argv[:2] == ("xdotool", "type"):
                server.cancellations.setdefault(7, threading.Event()).set()
                return subprocess.CompletedProcess(argv, 0, b"", b"")
            out = b"1" if argv[-1] == "clear-caps" else b""
            return subprocess.CompletedProcess(argv, 0, out, b"")

        try:
            with mock.patch.object(subprocess, "run", side_effect=cancel_after_first_chunk):
                with self.assertRaisesRegex(RuntimeError, "Stopped"):
                    server.type_text("one\ntwo")
        finally:
            server.cancellations.pop(7, None)
            del server.calling.id
        self.assertEqual([c[-1] if c[0] == sys.executable else c[:2] for c in calls], [
            "clear-caps", ("xdotool", "getwindowfocus"), ("xdotool", "type"), "restore-caps",
        ])

        # Explicit Caps_Lock / Shift_Lock key presses are not suppressed or undone.
        calls.clear()
        with mock.patch.object(server, "run", run):
            self.assertEqual(server.key("Caps_Lock"), "ok")
            self.assertEqual(server.key("shift+Shift_Lock"), "ok")
        self.assertEqual(calls, [
            ("xdotool", "key", "--", "Caps_Lock"),
            ("xdotool", "key", "--", "shift+Shift_Lock"),
        ])

    def test_failed_caps_lock_query_aborts_before_typing_or_pressing_keys(self):
        server = load_server()
        server.SHARED_DISPLAY = ":99"
        with mock.patch.object(server, "run", side_effect=RuntimeError("cannot read Caps Lock state")) as run:
            for call in (lambda: server.type_text("Hello"), lambda: server.key("a")):
                run.reset_mock()
                with self.assertRaisesRegex(RuntimeError, "cannot read Caps Lock state"):
                    call()
                run.assert_called_once_with(sys.executable, "-IS", str(KEYBOARD), "clear-caps", timeout=10)

    def test_caps_lock_restore_never_runs_on_a_replacement_screen(self):
        server = load_server()
        server.SHARED_DISPLAY = None
        server.space.update(n=1, display=":101", conn=mock.Mock(), io=mock.Mock())
        calls = []

        def fake_subprocess(argv, **kwargs):
            calls.append(tuple(argv))
            out = b"1" if argv[-1] == "clear-caps" else b"42\n"
            return subprocess.CompletedProcess(argv, 0, out, b"")

        # Screen dies after clear-caps, before xdotool runs; neither xdotool nor restore-caps may run on the new screen.
        with mock.patch.object(server, "daemon", return_value={"n": 1, "display": ":101", "conn": mock.Mock()}), \
                mock.patch.object(server, "owned", return_value=True), \
                mock.patch.object(server, "answers", side_effect=[True, False, False]), \
                mock.patch.object(server, "open", mock.mock_open(read_data="agent\n"), create=True), \
                mock.patch.object(subprocess, "run", side_effect=fake_subprocess):
            with self.assertRaisesRegex(RuntimeError, "screen was replaced"):
                server.key("a")
        self.assertEqual(calls, [(sys.executable, "-IS", str(KEYBOARD), "clear-caps")])

    def test_x11_keyboard_helper_checks_xkb_state_and_only_changes_lock_mask(self):
        helper = load_module("x11_keyboard", KEYBOARD)
        fake_x11 = mock.MagicMock()
        fake_x11.XOpenDisplay.return_value = 0x1234

        # Failed XkbGetState must exit with an error rather than pretending Caps Lock is off.
        fake_x11.XkbGetState.return_value = 1
        with mock.patch.object(helper.ctypes, "CDLL", return_value=fake_x11):
            with self.assertRaisesRegex(SystemExit, "cannot read Caps Lock state"):
                helper.clear_caps_lock()
        fake_x11.XkbLockModifiers.assert_not_called()
        fake_x11.XCloseDisplay.assert_called_once_with(0x1234)

        # When both Caps Lock (0x02) and Num Lock (0x10) are on, only LockMask (0x02) is cleared and restored.
        fake_x11.reset_mock()

        def fill_state(_display, _dev, state_ptr):
            state_ptr._obj.locked_mods = helper.LOCK_MASK | 0x10
            return 0

        fake_x11.XkbGetState.side_effect = fill_state
        fake_x11.XkbLockModifiers.return_value = 1
        with mock.patch.object(helper.ctypes, "CDLL", return_value=fake_x11):
            self.assertTrue(helper.clear_caps_lock())
            helper.restore_caps_lock()
        self.assertEqual(fake_x11.XkbLockModifiers.call_args_list, [
            mock.call(0x1234, helper.XKB_USE_CORE_KBD, helper.LOCK_MASK, 0),
            mock.call(0x1234, helper.XKB_USE_CORE_KBD, helper.LOCK_MASK, helper.LOCK_MASK),
        ])
        self.assertIn("usr/local/lib/t3os/x11_keyboard.py", (SERVER.parents[5] / "desktop.sh").read_text())

    def test_x11_keyboard_helper_reads_xtest_spare_keys_and_ignores_foreign_bindings(self):
        helper = load_module("x11_keyboard", KEYBOARD)
        mark = 0x10005433
        # Build synthetic XKB map for keycodes 8..12:
        # 8: free (0 groups), 9: foreign ('a', 'A'), 10: borrowed width=2 (é), 11: borrowed width=1 (再),
        # 12: foreign with 3 groups whose group 2 is NOT our mark.
        syms_list = [
            0x61, 0x41,                                    # kc 9 (offset 0, g=1, w=2)
            0xE9, 0xC9, 0xE9, 0xC9, mark, 0,               # kc 10 (offset 2, g=3, w=2)
            0x100518D, 0x100518D, mark,                    # kc 11 (offset 8, g=3, w=1)
            0x62, 0x42, 0x62, 0x42, 0x63, 0,               # kc 12 (offset 11, g=3, w=2)
        ]
        syms_arr = (helper.ctypes.c_ulong * len(syms_list))(*syms_list)
        ksm = (helper.XkbSymMapRec * 13)()
        ksm[9] = helper.XkbSymMapRec(group_info=1, width=2, offset=0)
        ksm[10] = helper.XkbSymMapRec(group_info=3, width=2, offset=2)
        ksm[11] = helper.XkbSymMapRec(group_info=3, width=1, offset=8)
        ksm[12] = helper.XkbSymMapRec(group_info=3, width=2, offset=11)
        cmap = helper.XkbClientMapRec(num_syms=len(syms_list), syms=syms_arr, key_sym_map=ksm)
        desc = helper.XkbDescRec(min_key_code=8, max_key_code=12, map=helper.ctypes.pointer(cmap))

        devices = (helper.XIDeviceInfo * 3)(
            helper.XIDeviceInfo(deviceid=3, name=b"Virtual core keyboard", use=2),
            helper.XIDeviceInfo(deviceid=11, name=b"Virtual core XTEST keyboard", use=helper.XI_SLAVE_KEYBOARD),
            helper.XIDeviceInfo(deviceid=12, name=b"TigerVNC keyboard", use=helper.XI_SLAVE_KEYBOARD),
        )
        fake_x11 = mock.MagicMock()
        fake_x11.XOpenDisplay.return_value = 0x1234
        fake_x11.XkbGetMap.return_value = helper.ctypes.pointer(desc)

        fake_xi = mock.MagicMock()

        def query_dev(_d, _dev_id, n_ptr):
            n_ptr._obj.value = 3
            return devices

        fake_xi.XIQueryDevice.side_effect = query_dev

        def fake_cdll(name):
            return fake_x11 if name == "libX11.so.6" else fake_xi

        with mock.patch.object(helper.ctypes, "CDLL", side_effect=fake_cdll):
            lines = helper.spare_keys(mark, "0x10005433")
        self.assertEqual(lines, [
            "keycode   8 =",
            "keycode  10 = _ _ _ _ 0x10005433",
            "keycode  11 = _ _ _ _ 0x10005433",
        ])
        fake_x11.XkbGetMap.assert_called_once_with(0x1234, helper.XKB_KEY_SYMS_MASK, 11)
        fake_xi.XIFreeDeviceInfo.assert_called_once()
        fake_x11.XkbFreeKeyboard.assert_called_once()

        # Without libXi.so.6, fall back to XkbUseCoreKbd rather than crashing.
        fake_x11.XkbGetMap.reset_mock()

        def no_xi(name):
            if name == "libXi.so.6":
                raise OSError("missing libXi")
            return fake_x11

        with mock.patch.object(helper.ctypes, "CDLL", side_effect=no_xi):
            self.assertEqual(len(helper.spare_keys(mark, "0x10005433")), 3)
        fake_x11.XkbGetMap.assert_called_once_with(0x1234, helper.XKB_KEY_SYMS_MASK, helper.XKB_USE_CORE_KBD)

    def test_a_folder_in_tmp_from_another_account_is_refused(self):
        spec = importlib.util.spec_from_file_location("desktop_mcp", SERVER)
        server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)
        with tempfile.TemporaryDirectory() as tmp:
            server.SPACES = tmp
            with self.assertRaisesRegex(RuntimeError, "does not answer"):  # this user's, no service
                server.daemon({"op": "list"})
            with mock.patch("os.getuid", return_value=os.getuid() + 1), \
                    self.assertRaisesRegex(RuntimeError, "does not belong"):
                server.daemon({"op": "list"})


if __name__ == "__main__":
    unittest.main()
