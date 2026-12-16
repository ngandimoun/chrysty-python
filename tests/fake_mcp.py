"""A pretend robot's MCP server for tests/test_mcp.py (2026-12-15), as MCP's spec says a server answers: 2025-11-25 and
earlier with initialize, or 2026-07-28 without it (every request says its version in _meta). Run as a program it speaks
over its stdin and stdout (one JSON-RPC message a line), and writes what it was sent to --log:
    python tests/fake_mcp.py --mode classic --log calls.jsonl
"""
import argparse
import base64
import json
import struct
import sys
import threading
import zlib

TOOLS = [
    {"name": "go_to", "description": "Go to a named place",
     "inputSchema": {"type": "object", "properties": {"place": {"type": "string", "enum": ["kitchen", "door"], "description": "where"},
                                                      "speed": {"type": "number"}}, "required": ["place"]},
     "annotations": {"destructiveHint": False}},
    {"name": "get-battery", "title": "Battery", "description": "Battery percent", "inputSchema": {"type": "object", "properties": {}},
     "annotations": {"readOnlyHint": True}},
    {"name": "look", "description": "Take a photo", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
    {"name": "drop.box", "description": "Drop what it carries",
     "inputSchema": {"type": "object", "properties": {"gently": {"type": "boolean"}}}, "annotations": {"destructiveHint": True}},
    {"name": "wait_forever", "description": "A long task", "inputSchema": {"type": "object"}},
    {"name": "stop_robot", "description": "Stop all motion", "inputSchema": {"type": "object"}},
    {"name": "fail", "description": "Always fails", "inputSchema": {"type": "object"}},
    {"name": "count", "description": "Counts",
     "inputSchema": {"type": "object", "properties": {"n": {"type": "integer"}, "items": {"type": "array"}}, "required": ["n"]}},
    {"name": "exit", "description": "The server ends", "inputSchema": {"type": "object"}},
]
STATELESS = "2026-07-28"


def png(width=4, height=3, rgb=(20, 160, 60)):
    raw = (b"\x00" + bytes(rgb) * width) * height

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class FakeMcp:
    """What the server answers to one message (None: nothing, for a notification or a response). `mode`: classic
    (answers the version asked), old (always 2024-11-05), future (a version nobody speaks) or stateless (2026-07-28)."""

    def __init__(self, mode="classic"):
        self.mode = mode
        self.got = []  # every message, in order
        self.initialized = False
        self.cancelled = threading.Event()
        self.cancelled_ids = []
        self.ignore_cancels = False  # a server that never stops a call it was told to cancel
        self.stopped = 0
        self.lock = threading.Lock()

    def handle(self, message, on_wait=None):
        with self.lock:
            self.got.append(message)
        method, ident, params = message.get("method"), message.get("id"), message.get("params") or {}
        if method is None:
            return None  # the client's answer to our ping
        if ident is None:
            if method == "notifications/initialized":
                self.initialized = True
            elif method == "notifications/cancelled":
                self.cancelled_ids.append(params.get("requestId"))
                if not self.ignore_cancels:
                    self.cancelled.set()
            return None
        if method == "ping":
            return self._result(ident, {})
        if self.mode == "stateless":
            if method == "initialize":
                return self._error(ident, -32601, "Method not found: initialize")
            meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
            version = meta.get("io.modelcontextprotocol/protocolVersion")
            if version != STATELESS:
                return self._error(ident, -32022, "Unsupported protocol version", {"supported": [STATELESS], "requested": version})
            if not isinstance(meta.get("io.modelcontextprotocol/clientCapabilities"), dict):
                return self._error(ident, -32602, "clientCapabilities is required")
            if method == "server/discover":
                return self._result(ident, {"supportedVersions": [STATELESS], "capabilities": {"tools": {}},
                                            "_meta": {"io.modelcontextprotocol/serverInfo": {"name": "rover", "title": "Rover", "version": "2"}}})
        elif method == "initialize":
            version = {"classic": params.get("protocolVersion"), "old": "2024-11-05", "future": "2099-01-01"}[self.mode]
            return self._result(ident, {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                                        "serverInfo": {"name": "rover", "title": "Rover", "version": "1"}})
        elif not self.initialized:
            return self._error(ident, -32600, "initialize first")
        if method == "tools/list":
            if params.get("cursor") == "page-2":
                return self._result(ident, {"tools": TOOLS[4:]})
            return self._result(ident, {"tools": TOOLS[:4], "nextCursor": "page-2"})
        if method == "tools/call":
            return self._call(ident, params.get("name"), params.get("arguments") or {}, on_wait)
        return self._error(ident, -32601, f"Method not found: {method}")

    def _call(self, ident, name, arguments, on_wait):
        if name == "go_to":
            if arguments.get("place") not in ("kitchen", "door"):
                return self._error(ident, -32602, "Invalid params: place")
            text = f"at the {arguments['place']}" + (f" at {arguments['speed']:g} m/s" if "speed" in arguments else "")
            return self._content(ident, [{"type": "text", "text": text}])
        if name == "get-battery":
            return self._content(ident, [{"type": "text", "text": "77"}], structured={"percent": 77})
        if name == "look":
            return self._content(ident, [{"type": "text", "text": "the kitchen"},
                                         {"type": "image", "data": base64.b64encode(png()).decode(), "mimeType": "image/png"}])
        if name == "drop.box":
            return self._content(ident, [{"type": "text", "text": "put down" if arguments.get("gently") is True else "dropped"}])
        if name == "wait_forever":
            if on_wait:
                on_wait()
            self.cancelled.wait(10)
            return None if ident in self.cancelled_ids else self._content(ident, [{"type": "text", "text": "done waiting"}])
        if name == "stop_robot":
            with self.lock:
                self.stopped += 1
            return self._content(ident, [{"type": "text", "text": "stopped"}])
        if name == "fail":
            return self._content(ident, [{"type": "text", "text": "the gripper is stuck"}], error=True)
        if name == "count":
            n, items = arguments.get("n"), arguments.get("items", [])
            if not isinstance(n, int) or isinstance(n, bool) or not isinstance(items, list):
                return self._content(ident, [{"type": "text", "text": f"wrong types: {type(n).__name__}, {type(items).__name__}"}], error=True)
            return self._content(ident, [{"type": "text", "text": f"counted {n} and {len(items)} items"}])
        if name == "exit":
            sys.stdout.flush()
            raise SystemExit(0)
        return self._error(ident, -32602, f"Unknown tool: {name}")

    def _content(self, ident, content, structured=None, error=False):
        result = {"content": content, **({"structuredContent": structured} if structured is not None else {}),
                  **({"isError": True} if error else {})}
        return self._result(ident, result)

    def _result(self, ident, result):
        if self.mode == "stateless":
            result = {**result, "resultType": "complete"}
        return {"jsonrpc": "2.0", "id": ident, "result": result}

    @staticmethod
    def _error(ident, code, message, data=None):
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": code, "message": message, **({"data": data} if data else {})}}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="classic")
    parser.add_argument("--log", required=True)
    args = parser.parse_args()
    server = FakeMcp(args.mode)
    out_lock = threading.Lock()
    log = open(args.log, "a", encoding="utf-8")
    print("pretend rover: listening on stdin", file=sys.stderr, flush=True)

    def answer(message):
        try:
            reply = server.handle(message)
        except SystemExit:
            log.close()
            sys.stdout.flush()
            import os
            os._exit(0)
        if reply is not None:
            with out_lock:
                sys.stdout.write(json.dumps(reply) + "\n")
                sys.stdout.flush()

    for line in sys.stdin:
        message = json.loads(line)
        log.write(json.dumps(message) + "\n")
        log.flush()
        if message.get("method") == "tools/call":  # a call may take long: the cancel must still be read
            threading.Thread(target=answer, args=(message,), daemon=True).start()
        else:
            answer(message)
    log.close()


if __name__ == "__main__":
    main()
