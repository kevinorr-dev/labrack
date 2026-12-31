"""Reading from a real HTTP server: a whole answer, and one that ends too early."""
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from labrack import Failure, fetch

ANSWERS = {  # path: (headers, body)
    "/whole": ({"Content-Length": "7"}, b"content"),
    "/chunked": ({"Transfer-Encoding": "chunked"}, b"7\r\ncontent\r\n0\r\n\r\n"),
    "/short": ({"Content-Length": "5000"}, b"content"),
    "/chunk-missing": ({"Transfer-Encoding": "chunked"}, b"7\r\ncontent\r\n")}
SHA256 = "ed7002b439e9ac845f22357d822bac1444730fbdb6016d3ec9432297b9ec9f73"


class Http(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                headers, body = ANSWERS[self.path]
                self.send_response(200)
                for name, value in (headers | {"Connection": "close"}).items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass
        server = cls.enterClassContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.shutdown)
        cls.url = f"http://127.0.0.1:{server.server_port}"

    def test_answers(self):
        for path, problem in (("/whole", None), ("/chunked", None), ("/short", "7 of 5000 bytes came"),
                              ("/chunk-missing", "IncompleteRead")):
            with self.subTest(path), tempfile.TemporaryDirectory() as work:
                url, file = self.url + path, Path(work) / "file"
                if problem:
                    self.assertRaisesRegex(Failure, f"{path}: .*{problem}", fetch.get, fetch.Web(), url)
                    self.assertRaisesRegex(Failure, f"{path}: .*{problem}", fetch.download, fetch.Web(), url, file,
                                           SHA256)
                else:
                    self.assertEqual(fetch.get(fetch.Web(), url)[0], b"content")
                    fetch.download(fetch.Web(), url, file, SHA256)
                    self.assertEqual(file.read_bytes(), b"content")

    def test_nobody_answers(self):
        with patch.object(fetch, "ATTEMPTS", 1), self.assertRaisesRegex(Failure, "unreachable after 1 .*refused"):
            fetch.get(fetch.Web(), "http://127.0.0.1:1/")
