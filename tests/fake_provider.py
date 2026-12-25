"""A local HTTP stand-in for the provider API, for tests only.

It keeps servers in memory, records every request and has a few switches for
the failure cases of the lifecycle table (lost order, slow activation, hanging
delete). Nothing here ever talks to the real provider.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

SECRET_PASSWORD = "SECRET-PW-do-not-log"


@dataclass
class FakeProvider:
    """In-memory provider state plus switches for failure cases.

    Attributes:
        post_mode: "ok", "500_created" (answers 500 but the server appears),
            "500_lost" (answers 500, nothing appears), "429_created" (answers 429 but the
            server appears), "400" (refused).
        active_after_lists: number of listings a new server stays "Creating".
        appear_after_lists: number of listings before a new server is listed at all.
        delete_mode: "ok" (gone at the next listing), "hang" (accepted, never goes) or
            "500" (the call itself fails).
        balance: project balance returned by GET /project.
        redirect_to: when set, every request is answered with a 307 to this base URL.
        created_field: name of the creation-time field of a listed server ("" leaves it out).
        key_name: name of the one ssh key that is registered.
        seen_keys: value of the X-API-KEY header of every request that arrived.
        now: clock that stamps the creation time of a server.
    """

    post_mode: str = "ok"
    active_after_lists: int = 0
    appear_after_lists: int = 0
    delete_mode: str = "ok"
    balance: float = 100_000.0
    redirect_to: str = ""
    created_field: str = "created"
    key_name: str = "rent-buildbox"
    seen_keys: list[str] = field(default_factory=list)
    now: Callable[[], float] = time.time
    servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    requests: list[tuple[str, str, Any]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    _next: int = 0
    _httpd: ThreadingHTTPServer | None = None

    def add_server(self, name: str, state: str = "Active", created: float | None = None) -> str:
        """Put a server into the project directly (a foreign or late server)."""
        with self.lock:
            return self._add(name, state, 0, 0, created)

    def _add(self, name: str, state: str, hidden: int, creating: int, created: float | None = None) -> str:
        self._next += 1
        server_id = f"srv{self._next}"
        moment = time.gmtime(self.now() if created is None else created)
        self.servers[server_id] = {
            "id": server_id, "name": name, "state": state, "cpu": 16, "ram_mb": 32768,
            "created": time.strftime("%Y-%m-%dT%H:%M:%S", moment) + ".1234567Z",
            "nics": [{"ip_address": f"10.0.0.{self._next}"}], "login": "root", "password": SECRET_PASSWORD,
            "_hidden": hidden, "_creating": creating, "_doomed": False,
        }
        return server_id

    def count(self, method: str, prefix: str) -> int:
        """Number of recorded requests with this method whose path starts with prefix."""
        with self.lock:
            return sum(1 for m, p, _ in self.requests if m == method and p.startswith(prefix))

    def bodies(self, method: str, prefix: str) -> list[Any]:
        """Bodies of the recorded requests with this method and path prefix."""
        with self.lock:
            return [b for m, p, b in self.requests if m == method and p.startswith(prefix)]

    def names(self) -> list[str]:
        """Names of the servers that exist now."""
        with self.lock:
            return sorted(s["name"] for s in self.servers.values())

    def handle(self, method: str, path: str, body: Any) -> tuple[int, Any]:
        """Answer one request; returns HTTP status and JSON body."""
        with self.lock:
            self.requests.append((method, path, body))
            if method == "GET" and path == "/servers":
                listed = []
                for server_id in list(self.servers):
                    server = self.servers[server_id]
                    if server["_doomed"] and self.delete_mode == "ok":
                        del self.servers[server_id]
                        continue
                    if server["_hidden"] > 0:
                        server["_hidden"] -= 1
                        continue
                    if server["_creating"] > 0:
                        server["_creating"] -= 1
                    elif server["state"] == "Creating":
                        server["state"] = "Active"
                    shown = {k: v for k, v in server.items() if not k.startswith("_") and k != "created"}
                    if self.created_field and "created" in server:
                        shown[self.created_field] = server["created"]
                    listed.append(shown)
                return 200, {"servers": listed}
            if method == "POST" and path == "/servers":
                if self.post_mode == "400":
                    return 400, {"errors": [{"message": "refused"}]}
                if self.post_mode != "500_lost":
                    self._add(body["name"], "Creating", self.appear_after_lists, self.active_after_lists)
                if self.post_mode.startswith("500"):
                    return 500, {"errors": [{"message": "boom"}]}
                if self.post_mode.startswith("429"):
                    return 429, {"errors": [{"message": "slow down"}]}
                return 200, {"task_id": f"task{self._next}"}
            if method == "GET" and path.startswith("/tasks/"):
                return 200, {"task": {"id": path.rsplit("/", 1)[1], "is_completed": "Completed"}}
            if method == "GET" and path.startswith("/servers/"):
                server = self.servers.get(path.rsplit("/", 1)[1])
                return (200, {"server": server}) if server else (404, {})
            if method == "GET" and path == "/project":
                return 200, {"project": {"id": 1, "balance": self.balance}}
            if method == "GET" and path == "/ssh-keys":
                return 200, {"ssh_keys": [{"id": 77, "name": self.key_name}]}
            if method == "DELETE" and path.startswith("/servers/"):
                server_id = path.rsplit("/", 1)[1]
                if server_id not in self.servers:
                    return 404, {}
                if self.delete_mode == "500":
                    return 500, {}
                self.servers[server_id]["_doomed"] = True
                return 200, {}
            if method == "POST" and path.endswith("/power/off"):
                return 200, {"task_id": "off"}
            return 404, {}

    def start(self) -> str:
        """Start serving on a free local port; returns the base URL."""
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                if self.headers.get("X-API-KEY"):
                    with provider.lock:
                        provider.seen_keys.append(self.headers["X-API-KEY"])
                if provider.redirect_to:
                    self.send_response(307)
                    self.send_header("Location", provider.redirect_to + self.path.removeprefix("/api/v1"))
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not self.headers.get("X-API-KEY"):
                    status, answer = 401, {}
                else:
                    path = self.path.removeprefix("/api/v1")
                    status, answer = provider.handle(self.command, path, json.loads(raw) if raw else None)
                data = json.dumps(answer).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_DELETE = _serve

            def log_message(self, *args: Any) -> None:
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self._httpd.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self._httpd.server_address[1]}/api/v1"

    def stop(self) -> None:
        """Stop the HTTP server."""
        if self._httpd:
            self._httpd.shutdown()
            self._httpd.server_close()
