"""A stand-in for a Mailpit container, run by gate/fake/docker.py with the container as its argument.

It keeps messages in the SQLite database MP_DATABASE names, in the mounted directory. Like a real upgrade, a version
moves the database's schema forward when it starts, and an older version can't open a newer one: a rollback that
doesn't put the data back doesn't work. $FAKE_DOCKER/broken.json lists tags whose health check fails, each on its own or
only under one restart policy, such as "v1.0.0 unless-stopped".
"""
import base64
import json
import os
import re
import signal
import socketserver
import sqlite3
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

container = json.loads(sys.argv[1])
environment = container["environment"]
tag = re.search(r":(v[0-9.]+)@", container["image"])[1]
schema = int("".join(f"{int(part):03}" for part in tag[1:].split(".")))


def inside(path):
    """Where a path in the container is on this machine."""
    for target, source in sorted(container["volumes"].items(), reverse=True):
        if path == target or path.startswith(target + "/"):
            return source + path[len(target):]
    sys.exit(f"{path} is not in a volume, so it would be lost")


signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
database = sqlite3.connect(inside(environment["MP_DATABASE"]), check_same_thread=False, isolation_level=None)
database.execute("PRAGMA journal_mode=WAL")
found = database.execute("PRAGMA user_version").fetchone()[0]
if found > schema:
    sys.exit(f"{tag}: the database has schema {found}, newer than {schema}")
database.execute("CREATE TABLE IF NOT EXISTS messages (subject TEXT)")
database.execute(f"PRAGMA user_version = {schema}")
password = None
if "MP_UI_AUTH_FILE" in environment:
    password = Path(inside(environment["MP_UI_AUTH_FILE"])).read_text().strip()
broken = {tag, f"{tag} {container['restart']}"} & set(
    json.loads((Path(os.environ["FAKE_DOCKER"]) / "broken.json").read_text()))


class Http(BaseHTTPRequestHandler):
    def do_GET(self):
        given = "Basic " + base64.b64encode((password or "").encode()).decode()
        if self.path in ("/livez", "/readyz"):
            self.answer(503 if broken else 200, "ok")
        elif password and self.headers.get("Authorization") != given:
            self.answer(401, "sign in")
        else:
            subjects = [row[0] for row in database.execute("SELECT subject FROM messages")]
            self.answer(200, {"version": tag, "label": environment["MP_LABEL"], "messages": subjects})

    def answer(self, status, body):
        body = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class Smtp(socketserver.StreamRequestHandler):
    """Just enough SMTP for smtplib.sendmail."""

    def handle(self):
        self.wfile.write(b"220 fake Mailpit\r\n")
        while line := self.rfile.readline():
            verb = line[:4].upper()
            if verb == b"DATA":
                self.wfile.write(b"354 go on\r\n")
                while (line := self.rfile.readline()) not in (b".\r\n", b""):
                    if line.lower().startswith(b"subject: "):
                        database.execute("INSERT INTO messages VALUES (?)", (line[9:].decode().strip(),))
            self.wfile.write(b"221 bye\r\n" if verb == b"QUIT" else b"250 ok\r\n")


class Tcp(socketserver.ThreadingTCPServer):
    allow_reuse_address = daemon_threads = True


http, smtp = container["ports"]
server = ThreadingHTTPServer(("127.0.0.1", int(http)), Http)
threading.Thread(target=Tcp(("127.0.0.1", int(smtp)), Smtp).serve_forever, daemon=True).start()
server.serve_forever()
