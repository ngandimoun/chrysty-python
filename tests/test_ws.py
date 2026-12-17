"""The WebSocket client when a TLS connection says "not now" (simulation tests 2026-12-17: on Windows, a reading sent
by one thread while the line thread read the same TLS connection made the read fail with WinError 10035, and the line
dropped for 6 s). Read and sent again, never a lost line; a send that really fails drops the connection whole."""

import os
import socket
import ssl
import struct
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from chrysty.ws import Closed, WebSocket  # noqa: E402

WOULD_BLOCK = BlockingIOError(10035, "A non-blocking socket operation could not be completed immediately")


class FlakySocket:
    """A connected socket that says "not now" to its first reads and sends, as a TLS connection does when another
    thread uses it at the same time. Its fileno is a real socket's (select needs one), always ready."""

    def __init__(self, incoming=b"", reads_refused=1, sends_refused=1, send_error=None):
        self.incoming = bytearray(incoming)
        self.sent = bytearray()
        self.reads_refused, self.sends_refused, self.send_error = reads_refused, sends_refused, send_error
        self.sends = 0
        self._pair = socket.socketpair()
        self._pair[1].sendall(b"x")  # its end is readable and writable: select never waits on it

    def fileno(self):
        return self._pair[0].fileno()

    def settimeout(self, seconds):
        pass

    def recv(self, size):
        if self.reads_refused:
            self.reads_refused -= 1
            raise WOULD_BLOCK
        data = bytes(self.incoming[:size])
        del self.incoming[:size]
        if not data:
            raise socket.timeout("timed out")
        return data

    def sendall(self, data):
        self.sends += 1
        if self.send_error is not None:
            raise self.send_error
        if self.sends_refused:
            self.sends_refused -= 1
            raise ssl.SSLWantWriteError(3, "The operation did not complete (write)")
        self.sent += data

    def shutdown(self, how):
        pass

    def close(self):
        for end in self._pair:
            end.close()


def websocket(sock, tls=True):
    """A WebSocket on a socket already open (no handshake)."""
    ws = WebSocket.__new__(WebSocket)
    ws.sock, ws.tls, ws.buffer = sock, tls, bytearray()
    ws.protocol, ws.closed, ws.why = "", False, ""
    ws._parts, ws._part_op = [], None
    import threading
    ws.lock = threading.Lock()
    return ws


def unmasked(frame):
    """(opcode, payload) of one masked client frame."""
    size = frame[1] & 0x7F
    at = 2
    if size == 126:
        size, at = struct.unpack(">H", frame[2:4])[0], 4
    mask = frame[at:at + 4]
    payload = bytes(b ^ mask[i % 4] for i, b in enumerate(frame[at + 4:at + 4 + size]))
    return frame[0] & 0x0F, payload


class NotNowTest(unittest.TestCase):
    def test_a_read_that_says_not_now_is_read_again(self):
        sock = FlakySocket(incoming=b"\x81\x05hello", reads_refused=2)
        ws = websocket(sock)
        self.assertEqual(ws.recv(1.0), (0x1, b"hello"))
        self.assertFalse(ws.closed)
        sock.close()

    def test_a_send_that_says_not_now_is_sent_again_whole_once(self):
        sock = FlakySocket(sends_refused=1)
        ws = websocket(sock)
        ws.send_text("hi")
        self.assertEqual(sock.sends, 2)
        self.assertEqual(unmasked(bytes(sock.sent)), (0x1, b"hi"))
        self.assertFalse(ws.closed)
        sock.close()

    def test_a_send_that_fails_drops_the_connection_whole(self):
        sock = FlakySocket(incoming=b"\x81\x02ok", reads_refused=0, send_error=ConnectionResetError(10054, "reset"))
        ws = websocket(sock)
        with self.assertRaises(Closed) as caught:
            ws.send_text("hi")
        self.assertIn("a send failed", caught.exception.reason)
        self.assertTrue(ws.closed)
        with self.assertRaises(Closed) as read:  # the reader hears why, and the line opens again
            ws.recv(0.5)
        self.assertIn("a send failed", read.exception.reason)
        sock.close()

    def test_a_plain_connection_never_sends_a_frame_twice(self):
        sock = FlakySocket(sends_refused=1)
        ws = websocket(sock, tls=False)  # part of the frame may be out: sent again, it would be there twice
        with self.assertRaises(Closed):
            ws.send_text("hi")
        self.assertEqual(sock.sends, 1)
        sock.close()


if __name__ == "__main__":
    unittest.main()
