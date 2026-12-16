"""chrysty's MCP client (2026-12-15): a robot's own MCP server's tools as the device's commands, on a pretend server
(tests/fake_mcp.py) over a pipe and over Streamable HTTP, and the pretend line:
    cd mugen/devices/python && py -3 -m unittest -v tests.test_mcp
"""
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from chrysty import Device, mcp  # noqa: E402
from chrysty.protocol import read_frame  # noqa: E402
from .fake_mcp import TOOLS, FakeMcp, png  # noqa: E402
from .test_bridges import Program  # noqa: E402
from .test_device import FakeLine  # noqa: E402
from .test_mqtt import Inbox, do  # noqa: E402

FAKE = os.path.join(HERE, "fake_mcp.py")


def stdio_command(mode, log):
    return f'"{sys.executable}" "{FAKE}" --mode {mode} --log "{log}"'


def logged(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]
    except FileNotFoundError:
        return []


class FakeHttp:
    """The pretend server behind MCP's Streamable HTTP: sessions (classic), the version header, 202 for what isn't a
    request, answers as JSON or as an event stream (asking the client a ping first), DELETE, a bearer token."""

    def __init__(self, mode="classic", sse=False, token=None):
        self.mcp = FakeMcp(mode)
        self.sse, self.token = sse, token
        self.sessions = set()
        self.opened = 0  # sessions handed out
        self.headers = []  # (method, its headers, its id) for every POST
        self.deleted = []
        self.waiting = threading.Event()
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _plain(self, status, body=b""):
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def do_DELETE(self):  # noqa: N802
                owner.deleted.append(self.headers.get("Mcp-Session-Id"))
                owner.sessions.discard(self.headers.get("Mcp-Session-Id"))
                self._plain(200)

            def do_POST(self):  # noqa: N802
                if owner.token and self.headers.get("Authorization") != f"Bearer {owner.token}":
                    return self._plain(401)
                accept = self.headers.get("Accept") or ""
                if "application/json" not in accept or "text/event-stream" not in accept:
                    return self._plain(400, b"both kinds of answer must be accepted")
                message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                method = message.get("method")
                owner.headers.append((method, {name.lower(): value for name, value in self.headers.items()}, message.get("id")))
                session = self.headers.get("Mcp-Session-Id")
                version = self.headers.get("MCP-Protocol-Version")
                if owner.mcp.mode != "stateless":
                    if method != "initialize" or "id" not in message:
                        if session not in owner.sessions:
                            return self._plain(404 if session else 400)
                        # MCP: after initialize every POST says the version; an answer to a ping sent while the
                        # session was opening can't know it yet (no header: the server assumes)
                        if version != "2025-11-25" and not (method is None and version is None):
                            return self._plain(400, b"MCP-Protocol-Version")
                elif version != "2026-07-28":
                    return self._plain(400, b"MCP-Protocol-Version")
                reply = owner.mcp.handle(message, on_wait=owner.waiting.set)
                if reply is None:
                    return self._plain(202)
                body = json.dumps(reply).encode()
                if not owner.sse:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    if method == "initialize" and owner.mcp.mode != "stateless":
                        self.send_header("Mcp-Session-Id", owner.new_session())
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                if method == "initialize" and owner.mcp.mode != "stateless":
                    self.send_header("Mcp-Session-Id", owner.new_session())
                self.end_headers()
                ping = json.dumps({"jsonrpc": "2.0", "id": f"srv-{message.get('id')}", "method": "ping"})
                self.wfile.write(f"event: message\nid: 1\ndata: {ping}\n\n: a comment\n\n".encode())
                self.wfile.flush()
                time.sleep(0.05)
                self.wfile.write(f"event: message\nid: 2\ndata: {body.decode()}\n\n".encode())
                self.wfile.flush()
                self.close_connection = True

        class Server(http.server.ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, request, address):  # a client that went (a Stop) is no news
                if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
                    super().handle_error(request, address)

        self.server = Server(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def new_session(self):
        self.opened += 1
        self.sessions.add(f"s-{self.opened}")
        return f"s-{self.opened}"

    def methods(self):
        return [message.get("method") for message in self.mcp.got]

    def stop(self):
        self.mcp.cancelled.set()
        self.server.shutdown()
        self.server.server_close()


class McpTestCase(unittest.TestCase):
    def setUp(self):
        self.line = FakeLine()
        self.folder = tempfile.mkdtemp()
        self.log = os.path.join(self.folder, "calls.jsonl")
        self.said = []
        self.device = Device(code="K7Q-29F", name="Rover", line=self.line.url, key_file=os.path.join(self.folder, "rover.key"),
                             log=self.said.append)
        self.inbox = Inbox(self.line)
        self.client = None
        self.http = None

    def tearDown(self):
        self.device.close()
        if self.client:
            self.client.close()
        if self.http:
            self.http.stop()
        self.line.stop()
        shutil.rmtree(self.folder, ignore_errors=True)

    def open(self, transport, **options):
        self.client = mcp.McpClient(transport, self.said.append).open()
        self.robot = mcp.Robot(self.device, self.client, self.said.append, **options)
        self.robot.offer(self.client.tools())
        return self.robot

    def start(self):
        self.device.start()
        return self.inbox.hello()

    def until(self, test, what, seconds=5.0):
        deadline = time.monotonic() + seconds
        while not test():
            if time.monotonic() > deadline:
                raise AssertionError(f"never: {what}")
            time.sleep(0.02)


class StdioTest(McpTestCase):
    def test_a_robot_server_on_this_computer(self):
        self.open(mcp.StdioServer(stdio_command("classic", self.log), self.said.append))
        self.assertEqual(self.client.version, "2025-11-25")
        self.assertEqual(self.client.server.get("title"), "Rover")
        hello = self.start()
        commands = {c["name"]: c for c in hello["commands"]}
        self.assertEqual(list(commands), ["go_to", "get_battery", "look", "drop_box", "wait_forever", "stop_robot", "fail",
                                          "count", "exit"], "every page of tools, their names as the line takes them")
        self.assertEqual(commands["go_to"]["args"], ["place", "speed"])
        self.assertEqual(commands["go_to"]["about"],
                         "Go to a named place. place: where, one of kitchen, door; speed (optional): number")
        self.assertEqual((commands["go_to"]["risky"], commands["go_to"]["moves"]), (None, True), "not marked: chrysty's AI judges")
        self.assertEqual((commands["get_battery"]["risky"], commands["get_battery"]["moves"]), (False, False), "read only")
        self.assertEqual(commands["drop_box"]["risky"], True, "destructive: its owner's tap")
        methods = [m.get("method") for m in logged(self.log)]
        self.assertEqual(methods[:4], ["initialize", "notifications/initialized", "tools/list", "tools/list"])
        self.assertEqual(logged(self.log)[0]["params"],
                         {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "chrysty", "version": "1"}})
        self.assertTrue(any("mcp server: pretend rover: listening on stdin" in line for line in self.said), "its log, kept")

        do(self.line, "cmd-1", "go_to", place="kitchen", speed="0.4")
        self.assertEqual(self.inbox.done("cmd-1")["v"], "at the kitchen at 0.4 m/s")
        do(self.line, "cmd-2", "go_to", place="garden")
        self.assertEqual(self.inbox.done("cmd-2")["err"], "ValueError: place: one of kitchen, door")
        do(self.line, "cmd-2b", "go_to", speed="1")
        self.assertEqual(self.inbox.done("cmd-2b")["err"], "ValueError: place: needed")
        do(self.line, "cmd-3", "count", n="3", items='["a", "b"]')
        self.assertEqual(self.inbox.done("cmd-3")["v"], "counted 3 and 2 items", "values typed as its schema says")
        do(self.line, "cmd-4", "count", n="2.5")
        self.assertEqual(self.inbox.done("cmd-4")["err"], "ValueError: n: a whole number")
        do(self.line, "cmd-5", "fail")
        self.assertEqual(self.inbox.done("cmd-5")["err"], "RuntimeError: the gripper is stuck")
        do(self.line, "cmd-6", "get_battery")
        self.assertEqual(self.inbox.done("cmd-6")["v"], 77, "the line keeps a number as a number")
        do(self.line, "cmd-7", "look")
        self.assertEqual(self.inbox.done("cmd-7")["v"], "the kitchen (a photo)")
        frame = self.inbox.wait(lambda m: isinstance(m, tuple) and m[0] == "photo", "the photo")
        self.assertEqual(read_frame(frame[1])[1], png())
        do(self.line, "cmd-8", "drop_box", gently="true")
        self.assertEqual(self.inbox.done("cmd-8")["v"], "put down")
        call = [m for m in logged(self.log) if m.get("method") == "tools/call" and m["params"]["name"] == "drop.box"][0]
        self.assertEqual(call["params"]["arguments"], {"gently": True}, "its own name and a real true")

    def test_stop_cancels_the_call_and_calls_the_stop_tool(self):
        self.open(mcp.StdioServer(stdio_command("classic", self.log), self.said.append), stop_tool="stop_robot")
        self.start()
        do(self.line, "cmd-1", "wait_forever")
        self.inbox.wait(lambda m: isinstance(m, dict) and m.get("t") == "ack" and m.get("id") == "cmd-1", "cmd-1 taken")
        time.sleep(0.3)
        pressed = time.monotonic()
        self.line.send({"t": "stop", "by": "Maya"})
        done = self.inbox.done("cmd-1")
        self.assertEqual((done["ok"], done["err"]), (False, "stopped"))
        self.assertLess(time.monotonic() - pressed, 1.5, "at once, not when the tool ends")
        self.until(lambda: any(m.get("method") == "notifications/cancelled" for m in logged(self.log)), "MCP's cancel")
        call = [m for m in logged(self.log) if m.get("method") == "tools/call" and m["params"]["name"] == "wait_forever"][0]
        cancel = [m for m in logged(self.log) if m.get("method") == "notifications/cancelled"][0]
        self.assertEqual(cancel["params"], {"requestId": call["id"], "reason": "stopped in chrysty"})
        self.until(lambda: any(m.get("method") == "tools/call" and m["params"]["name"] == "stop_robot" for m in logged(self.log)),
                   "--stop's tool")

    def test_ask_and_only(self):
        self.open(mcp.StdioServer(stdio_command("classic", self.log), self.said.append), ask=["get-battery"],
                  only=["get-battery", "go_to"])
        commands = {c["name"]: c for c in self.start()["commands"]}
        self.assertEqual(list(commands), ["go_to", "get_battery"])
        self.assertEqual(commands["get_battery"]["risky"], True, "--ask wins over its server's mark")

    def test_readings_from_a_tool(self):
        self.open(mcp.StdioServer(stdio_command("classic", self.log), self.said.append))
        self.robot.reading("battery", "get-battery", "%")
        hello = self.start()
        self.assertEqual([(r["name"], r["unit"]) for r in hello["readings"]], [("battery", "%")])
        self.robot.read()
        self.inbox.reading("battery", 77)

    def test_older_and_unknown_versions(self):
        client = mcp.McpClient(mcp.StdioServer(stdio_command("old", self.log), self.said.append)).open()
        try:
            self.assertEqual(client.version, "2024-11-05")
            self.assertEqual(len(client.tools()), len(TOOLS))
        finally:
            client.close()
        client = mcp.McpClient(mcp.StdioServer(stdio_command("future", self.log), self.said.append))
        try:
            with self.assertRaises(mcp.McpError) as caught:
                client.open()
            self.assertIn("2099-01-01", str(caught.exception))
        finally:
            client.close()

    def test_the_newest_mcp_without_initialize(self):
        self.open(mcp.StdioServer(stdio_command("stateless", self.log), self.said.append))
        self.assertEqual(self.client.version, "2026-07-28")
        self.assertEqual(self.client.server.get("title"), "Rover")
        self.start()
        do(self.line, "cmd-1", "go_to", place="door")
        self.assertEqual(self.inbox.done("cmd-1")["v"], "at the door")
        sent = logged(self.log)
        self.assertEqual([m.get("method") for m in sent[:2]], ["initialize", "server/discover"])
        self.assertNotIn("notifications/initialized", [m.get("method") for m in sent])
        for message in sent[1:]:
            self.assertEqual(message["params"]["_meta"], {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                                                          "io.modelcontextprotocol/clientInfo": {"name": "chrysty", "version": "1"},
                                                          "io.modelcontextprotocol/clientCapabilities": {}}, message["method"])

    def test_the_server_ends_mid_call(self):
        self.open(mcp.StdioServer(stdio_command("classic", self.log), self.said.append))
        self.start()
        do(self.line, "cmd-1", "exit")
        done = self.inbox.done("cmd-1")
        self.assertEqual((done["ok"], done["err"]), (False, "RuntimeError: the robot's server stopped"))
        self.until(lambda: self.client.transport.closed.is_set(), "seen as stopped")
        do(self.line, "cmd-2", "get_battery")
        self.assertEqual(self.inbox.done("cmd-2")["err"], "RuntimeError: the robot's server isn't running")


class HttpTest(McpTestCase):
    def test_sessions_event_streams_and_pings(self):
        self.http = FakeHttp(sse=True)
        self.open(mcp.HttpServer(self.http.url))
        self.start()
        do(self.line, "cmd-1", "go_to", place="kitchen")
        self.assertEqual(self.inbox.done("cmd-1")["v"], "at the kitchen")
        do(self.line, "cmd-2", "look")
        self.assertEqual(self.inbox.done("cmd-2")["v"], "the kitchen (a photo)")
        first, *rest = self.http.headers
        self.assertEqual(first[0], "initialize")
        self.assertNotIn("mcp-session-id", first[1], "a new session asks without one")
        opening = [headers for method, headers, ident in rest if ident == "srv-1"]
        self.assertEqual([(h.get("mcp-session-id"), h.get("mcp-protocol-version")) for h in opening], [("s-1", None)],
                         "the ping while it opened: answered in the session, before a version was agreed")
        for method, headers, ident in rest:
            if ident != "srv-1":
                self.assertEqual((headers.get("mcp-session-id"), headers.get("mcp-protocol-version")), ("s-1", "2025-11-25"),
                                 method or ident)
        pongs = [m for m in self.http.mcp.got if "method" not in m and str(m.get("id", "")).startswith("srv-")]
        self.assertTrue(pongs and all(m["result"] == {} for m in pongs), "the server's pings answered")
        self.client.close()
        self.client = None
        self.assertEqual(self.http.deleted, ["s-1"], "the session ended when chrysty leaves")

    def test_plain_json_answers_and_a_session_the_server_ended(self):
        self.http = FakeHttp()
        self.open(mcp.HttpServer(self.http.url))
        self.start()
        self.http.sessions.clear()  # the server ended it: 404, then a new initialize and the same call again
        do(self.line, "cmd-1", "get_battery")
        self.assertEqual(self.inbox.done("cmd-1")["v"], 77)
        self.assertEqual(self.http.methods().count("initialize"), 2)
        self.assertEqual(self.http.headers[-1][1].get("mcp-session-id"), "s-2")

    def test_stop_ends_the_call_even_when_the_server_goes_on(self):
        self.http = FakeHttp(sse=True)
        self.http.mcp.ignore_cancels = True
        self.open(mcp.HttpServer(self.http.url))
        self.start()
        do(self.line, "cmd-1", "wait_forever")
        self.assertTrue(self.http.waiting.wait(5), "the call reached the server")
        pressed = time.monotonic()
        self.line.send({"t": "stop", "by": "Maya"})
        done = self.inbox.done("cmd-1")
        self.assertEqual((done["ok"], done["err"]), (False, "stopped"))
        self.assertLess(time.monotonic() - pressed, 1.5, "at once, whatever its server does")
        call = [m for m in self.http.mcp.got if m.get("method") == "tools/call"][0]
        self.until(lambda: call["id"] in self.http.mcp.cancelled_ids, "MCP's cancel, posted")

    def test_the_newest_mcp_over_http(self):
        self.http = FakeHttp(mode="stateless")
        self.open(mcp.HttpServer(self.http.url))
        self.assertEqual(self.client.version, "2026-07-28")
        self.start()
        do(self.line, "cmd-1", "go_to", place="door")
        self.assertEqual(self.inbox.done("cmd-1")["v"], "at the door")
        for method, headers, _ in self.http.headers:
            if method != "initialize":
                self.assertEqual(headers.get("mcp-protocol-version"), "2026-07-28", method)
                self.assertNotIn("mcp-session-id", headers)

    def test_a_token_from_the_environment(self):
        self.http = FakeHttp(token="robot-token-123")
        with self.assertRaises(mcp.McpError):
            mcp.McpClient(mcp.HttpServer(self.http.url)).open()
        client = mcp.McpClient(mcp.HttpServer(self.http.url, token="robot-token-123")).open()
        try:
            self.assertEqual(len(client.tools()), len(TOOLS))
        finally:
            client.close()

    def test_addresses(self):
        for url in ("ftp://robot/mcp", "robot.local:8000/mcp", "http:///mcp"):
            with self.assertRaises(ValueError):
                mcp.HttpServer(url)


class NamesAndValuesTest(unittest.TestCase):
    def test_names(self):
        taken = set()
        self.assertEqual([mcp._command_name(name, taken) for name in ("get-battery", "Get.Battery", "9lives", "drop box!", "é", "x" * 40)],
                         ["get_battery", "get_battery_2", "t_9lives", "drop_box", "t", "x" * 32])

    def test_values(self):
        self.assertEqual(mcp._typed("3", {"type": "integer"}, "n"), 3)
        self.assertEqual(mcp._typed(2.0, {"type": ["integer", "null"]}, "n"), 2)
        self.assertEqual(mcp._typed("1.5", {"type": "number"}, "x"), 1.5)
        self.assertEqual(mcp._typed("TRUE", {"type": "boolean"}, "b"), True)
        self.assertEqual(mcp._typed(0, {"type": "boolean"}, "b"), False)
        self.assertEqual(mcp._typed('{"a": 1}', {"type": "object"}, "o"), {"a": 1})
        self.assertEqual(mcp._typed(7, {"type": "string"}, "s"), "7")
        for value, schema in (("yes", {"type": "boolean"}), ("[1", {"type": "array"}), ("{}", {"type": "array"}),
                              ("nan", {"type": "number"}), ("c", {"type": "string", "enum": ["a", "b"]})):
            with self.assertRaises(ValueError):
                mcp._typed(value, schema, "v")

    def test_readings(self):
        self.assertEqual(mcp._reading_of({"structuredContent": {"percent": 77}, "content": []}), 77)
        self.assertEqual(mcp._reading_of({"content": [{"type": "text", "text": " 21.5 "}]}), 21.5)
        self.assertEqual(mcp._reading_of({"content": [{"type": "text", "text": "charging"}]}), "charging")
        self.assertIsNone(mcp._reading_of({"content": [{"type": "text", "text": "no"}], "isError": True}))
        self.assertIsNone(mcp._reading_of({"content": []}))


class McpCommandLineTest(unittest.TestCase):
    def test_the_program_offers_the_robots_tools(self):
        line = FakeLine()
        folder = tempfile.mkdtemp()
        log = os.path.join(folder, "calls.jsonl")
        program = Program(["mcp", "--run", stdio_command("classic", log), "--name", "Rover", "--line", line.url,
                           "--code", "K7Q-29F", "--key-file", os.path.join(folder, "rover.key"), "--ask", "go_to",
                           "--reading", "battery", "get-battery", "%", "--every", "1"])
        try:
            program.said("mcp: Rover (MCP 2025-11-25): go_to, get_battery, look, drop_box", timeout=15)
            inbox = Inbox(line)
            commands = {c["name"]: c for c in inbox.hello()["commands"]}
            self.assertEqual(commands["go_to"]["risky"], True)
            inbox.reading("battery", 77)
            do(line, "cmd-1", "go_to", place="door")
            self.assertEqual(inbox.done("cmd-1")["v"], "at the door")
        finally:
            program.stop()
            line.stop()
            shutil.rmtree(folder, ignore_errors=True)

    def test_one_server_and_only_one(self):
        program = Program(["mcp", "--code", "K7Q-29F"])
        try:
            program.said("give the robot's server")
            self.assertEqual(program.process.wait(timeout=10), 2)
        finally:
            program.stop()


if __name__ == "__main__":
    unittest.main()
