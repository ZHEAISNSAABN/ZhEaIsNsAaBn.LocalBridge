#!/usr/bin/env python3
"""HTTP body-size guard probes (unittest, loopback server, raw socket)."""
import socket
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from localbridge.git_lite import GitBridge, make_handler  # noqa: E402


class ContentLengthGuardTest(unittest.TestCase):
    """B9: negative/oversize/malformed Content-Length must not be read."""

    def setUp(self):
        bridge = GitBridge({}, set(), True)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(bridge))
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def _post_status(self, content_length: str) -> int:
        # Send headers only and keep the socket open: a handler that tries
        # to read an unbounded/negative body blocks here and times out.
        request = (
            "POST /git/check-ignore HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\n"
            f"Content-Length: {content_length}\r\n"
            "Connection: close\r\n\r\n"
        ).encode("ascii")
        with socket.create_connection(self.server.server_address,
                                      timeout=5) as sock:
            sock.sendall(request)
            response = sock.recv(4096)
        return int(response.split(b" ", 2)[1])

    def test_negative_content_length_rejected_without_read(self):
        self.assertEqual(self._post_status("-1"), 400)

    def test_oversize_content_length_rejected(self):
        self.assertEqual(self._post_status("1048577"), 413)

    def test_malformed_content_length_rejected(self):
        self.assertEqual(self._post_status("abc"), 400)


if __name__ == "__main__":
    unittest.main(verbosity=2)
