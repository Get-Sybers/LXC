"""Stand in for the GitLab REST API calls lxc_gitlab_mirror's `reader` makes.

One group, one bot, and the access tokens the bot issues, in memory. Every token
asked for is appended to the journal, one JSON object per line.

Usage: python3 -I gitlab_stand_in.py CERTIFICATE KEY BOT_TOKEN JOURNAL
"""
from __future__ import annotations

import json
import ssl
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

CERTIFICATE, KEY, BOT, JOURNAL = sys.argv[1:]
API = "/api/v4"
TOKENS: dict[str, dict] = {}


class GitLab(BaseHTTPRequestHandler):
    """The three calls, and the revocation the scenario itself makes."""

    def answer(self, status: int, content: dict | None = None) -> None:
        body = b"" if content is None else json.dumps(content).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def holder(self) -> dict | None:
        """The token the caller shows, when it still works."""
        token = TOKENS.get(self.headers.get("PRIVATE-TOKEN", ""))
        return token if token and token["active"] else None

    def do_GET(self) -> None:  # pylint: disable=invalid-name
        token = self.holder()
        if token is None:
            self.answer(401, {"message": "401 Unauthorized"})
        elif self.path == f"{API}/personal_access_tokens/self":
            self.answer(200, token)
        elif self.path.split("?")[0] == f"{API}/groups/mirror":
            self.answer(200, {"full_path": "mirror"})
        else:
            self.answer(404, {"message": "404 Not Found"})

    def do_POST(self) -> None:  # pylint: disable=invalid-name
        if self.headers.get("PRIVATE-TOKEN") != BOT:
            self.answer(401, {"message": "401 Unauthorized"})
            return
        if self.path != f"{API}/groups/mirror/access_tokens":
            self.answer(404, {"message": "404 Not Found"})
            return
        asked = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with open(JOURNAL, "a", encoding="utf-8") as journal:
            journal.write(json.dumps(asked) + "\n")
        token = f"stand-in-reader-{len(TOKENS) + 1}"
        TOKENS[token] = {**asked, "active": True, "revoked": False}
        self.answer(201, {**TOKENS[token], "token": token})

    def do_DELETE(self) -> None:  # pylint: disable=invalid-name
        token = self.holder()
        if token is None or self.path != f"{API}/personal_access_tokens/self":
            self.answer(401, {"message": "401 Unauthorized"})
            return
        token.update(active=False, revoked=True)
        self.answer(204)


server = HTTPServer(("127.0.0.1", 8443), GitLab)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(CERTIFICATE, KEY)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
