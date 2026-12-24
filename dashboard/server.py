#!/usr/bin/env python3
"""Private workshop dashboard. Privileged actions run through a local Unix socket."""

import argparse
from collections import deque
from http import HTTPStatus
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import threading
import time
from urllib.parse import parse_qs, urlsplit

ASSETS = Path(__file__).resolve().parent
SOCKET = "/run/workshop-dashboard-host.sock"
TEAM_PATH = re.compile(r"/api/team/([1-4])/([a-z0-9-]{1,64})/(credentials|screen)")
FILES = {"/": ("index.html", "text/html"), "/app.js": ("app.js", "text/javascript"),
         "/style.css": ("style.css", "text/css"), "/mirror.js": ("mirror.js", "text/javascript"),
         "/vendor/guacamole-common-js-1.6.0.min.js":
             ("vendor/guacamole-common-js-1.6.0.min.js", "text/javascript")}
SESSION_LIFETIME = 8 * 60 * 60
ACTIONS = {"deploy": "Start workshop", "add": "Add team", "remove": "Remove team",
           "reset": "Reset VM", "destroy": "End workshop"}


def host_request(op, **data):
    message = (json.dumps({"op": op, **data}) + "\n").encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(1210 if op == "action" else 16)
        client.connect(SOCKET)
        client.sendall(message)
        with client.makefile("rb") as stream:
            line = stream.readline(524288)
    if not line.endswith(b"\n"):
        raise EOFError("Incomplete dashboard host reply.")
    try:
        result = json.loads(line)
    except (ValueError, RecursionError) as exc:
        raise OSError("Invalid dashboard host reply.") from exc
    if not isinstance(result, dict):
        raise OSError("Invalid dashboard host reply.")
    if "error" in result:
        if not isinstance(result["error"], str) or not result["error"]:
            raise OSError("Invalid dashboard host error.")
        raise ValueError(result["error"])
    return result


class Dashboard:
    def __init__(self, password):
        self.password = password
        self.lock = threading.Lock()
        self.sessions = {}
        self.failures = deque(maxlen=24)
        self.job = None

    def login(self, password):
        with self.lock:
            now = time.monotonic()
            while self.failures and self.failures[0] < now - 60:
                self.failures.popleft()
            if len(self.failures) >= 24:
                raise PermissionError("Too many sign-in attempts. Wait one minute.")
            if not isinstance(password, str) or not secrets.compare_digest(
                    password.encode(), self.password):
                self.failures.append(now)
                return None
            self.sessions = {key: value for key, value in self.sessions.items() if value[1] > now}
            if len(self.sessions) >= 64:
                del self.sessions[next(iter(self.sessions))]
            key, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            self.sessions[key] = (csrf, now + SESSION_LIFETIME)
            return key, csrf

    def session(self, key):
        with self.lock:
            stored = self.sessions.get(key)
            if stored and stored[1] > time.monotonic():
                return stored[0]
            self.sessions.pop(key, None)
            return None

    def logout(self, key):
        with self.lock:
            self.sessions.pop(key, None)

    def start_action(self, data):
        label = ACTIONS.get(data.get("action")) if isinstance(data.get("action"), str) else None
        if not label:
            raise ValueError("Unknown workshop action.")
        with self.lock:
            if self.job and self.job["state"] == "running":
                return False
            self.job = {"label": label, "state": "running"}
        threading.Thread(target=self.run_action, args=(data,), daemon=True).start()
        return True

    def run_action(self, data):
        job = {"label": ACTIONS[data["action"]], "state": "done"}
        try:
            host_request("action", **{key: value for key, value in data.items()
                                      if key in {"action", "name", "template", "teams", "slot",
                                                 "run", "username"}})
        except ValueError as exc:
            job.update(state="failed", error=str(exc))
        except (OSError, EOFError):
            job.update(state="failed", error="Peter did not report the result. Check the VM status.")
        with self.lock:
            self.job = job

    def state(self, csrf):
        result = host_request("state")
        with self.lock:
            job = self.job
        return {**result, "csrf": csrf, "job": job}


class Request(BaseHTTPRequestHandler):
    server_version = "WorkshopDashboard"

    def log_message(self, *args):
        pass  # Requests can contain administrative data.

    def respond(self, status, value, content_type="application/json", cookie=None):
        body = json.dumps(value).encode() if content_type == "application/json" else value
        self.send_response(status)
        self.send_header("Content-Type", content_type + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; img-src 'self' data: blob:; frame-ancestors 'none'; "
                         "object-src 'none'; base-uri 'none'; form-action 'self'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)

    def error(self, status, message):
        self.respond(status, {"error": message})

    def cookie(self, value, age):
        flags = "; Secure" if self.server.origin.startswith("https://") else ""
        return f"workshop_session={value}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict{flags}"

    def session_key(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
        except CookieError:
            return ""
        return cookie["workshop_session"].value if "workshop_session" in cookie else ""

    def allowed_request(self):
        if self.headers.get_all("Host") != [self.server.host_header]:
            self.error(HTTPStatus.MISDIRECTED_REQUEST, "Open the dashboard using its configured address.")
            return False
        login = self.server.tailscale_login
        if login and self.headers.get_all("Tailscale-User-Login") != [login]:
            self.error(HTTPStatus.FORBIDDEN, "This Tailscale account cannot access the dashboard.")
            return False
        return True

    def read_json(self):
        lengths = self.headers.get_all("Content-Length", [])
        if ("Transfer-Encoding" in self.headers or len(lengths) != 1
                or not re.fullmatch(r"[0-9]{1,4}", lengths[0]) or not 0 < int(lengths[0]) <= 8192
                or len(self.headers.get_all("Content-Type", [])) != 1
                or self.headers.get_content_type() != "application/json"):
            raise ValueError("Expected a small JSON request.")
        size = int(lengths[0])
        body = self.rfile.read(size)
        if len(body) != size:
            raise ValueError("Incomplete dashboard request.")
        try:
            data = json.loads(body)
        except (ValueError, RecursionError) as exc:
            raise ValueError("Invalid dashboard request.") from exc
        if not isinstance(data, dict):
            raise ValueError("Invalid dashboard request.")
        return data

    def do_GET(self):
        if not self.allowed_request():
            return
        if self.path in FILES:
            name, media = FILES[self.path]
            self.respond(HTTPStatus.OK, (ASSETS / name).read_bytes(), media)
            return
        app = self.server.dashboard
        csrf = app.session(self.session_key())
        if not csrf:
            self.error(HTTPStatus.UNAUTHORIZED, "Sign in to the officer dashboard.")
            return
        try:
            url = urlsplit(self.path)
            if url.path == "/api/state":
                self.respond(HTTPStatus.OK, app.state(csrf))
            elif match := TEAM_PATH.fullmatch(url.path):
                params = {"slot": int(match[1]), "username": match[2]}
                if match[3] == "screen":
                    query = parse_qs(url.query, strict_parsing=True, max_num_fields=2)
                    offset, = query.get("offset", ["0"])
                    token, = query.get("token", [None])
                    if not re.fullmatch(r"[0-9]{1,10}", offset):
                        raise ValueError("Invalid screen offset.")
                    params.update(offset=int(offset), token=token)
                self.respond(HTTPStatus.OK, host_request(match[3], **params))
            else:
                self.error(HTTPStatus.NOT_FOUND, "Page not found.")
        except ValueError as exc:
            self.error(HTTPStatus.BAD_REQUEST, str(exc))
        except (OSError, EOFError):
            self.error(HTTPStatus.SERVICE_UNAVAILABLE, "The workshop service on Peter is unavailable.")

    def do_POST(self):
        if not self.allowed_request():
            return
        if self.headers.get_all("Origin") != [self.server.origin]:
            self.error(HTTPStatus.FORBIDDEN, "Open the dashboard directly in your browser.")
            return
        app = self.server.dashboard
        try:
            data = self.read_json()
            if self.path == "/api/login":
                result = app.login(data.get("password"))
                if result:
                    key, csrf = result
                    self.respond(HTTPStatus.OK, {"csrf": csrf}, cookie=self.cookie(key, SESSION_LIFETIME))
                else:
                    self.error(HTTPStatus.UNAUTHORIZED, "Incorrect officer password.")
                return
            key = self.session_key()
            csrf = app.session(key)
            if not csrf:
                self.error(HTTPStatus.UNAUTHORIZED, "Sign in to the officer dashboard.")
                return
            supplied = self.headers.get_all("X-CSRF-Token", [])
            if len(supplied) != 1 or not secrets.compare_digest(csrf.encode(), supplied[0].encode()):
                self.error(HTTPStatus.FORBIDDEN, "Reload the dashboard and try again.")
                return
            if self.path == "/api/action":
                if app.start_action(data):
                    self.respond(HTTPStatus.ACCEPTED, {})
                else:
                    self.error(HTTPStatus.CONFLICT, "Another workshop action is in progress.")
            elif self.path == "/api/logout":
                app.logout(key)
                self.respond(HTTPStatus.OK, {}, cookie=self.cookie("", 0))
            else:
                self.error(HTTPStatus.NOT_FOUND, "Page not found.")
        except PermissionError as exc:
            self.error(HTTPStatus.TOO_MANY_REQUESTS, str(exc))
        except ValueError as exc:
            self.error(HTTPStatus.BAD_REQUEST, str(exc))
        except (OSError, EOFError):
            self.error(HTTPStatus.SERVICE_UNAVAILABLE, "The workshop service on Peter is unavailable.")


class Server(ThreadingHTTPServer):
    request_queue_size = 32

    def __init__(self, address, dashboard, tls=None, subnet=None, *, tailscale_host=None, tailscale_login=None):
        self.dashboard = dashboard
        self.tls = tls
        self.subnet = subnet
        self.slots = threading.BoundedSemaphore(32)
        self.tailscale_login = tailscale_login
        self.host_header = tailscale_host or f"{address[0]}:{address[1]}"
        self.origin = ("https://" if tls or tailscale_host else "http://") + self.host_header
        super().__init__(address, Request)

    def verify_request(self, request, client_address):
        return self.subnet is None or ipaddress.IPv4Address(client_address[0]) in self.subnet

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        request.settimeout(8)
        try:
            if self.tls:
                request = self.tls.wrap_socket(request, server_side=True)
            super().process_request_thread(request, client_address)
        except (OSError, ssl.SSLError):
            self.shutdown_request(request)
        finally:
            self.slots.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--lan")
    modes.add_argument("--tailscale", nargs=2, metavar=("HOST", "LOGIN"))
    args = parser.parse_args()
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    password = (credentials / "officer-password").read_bytes().strip()
    if len(password) < 12:
        raise ValueError("The officer password must contain at least 12 characters.")
    app = Dashboard(password)
    if args.tailscale:
        host, login = args.tailscale
        Server(("127.0.0.1", 18090), app, tailscale_host=host, tailscale_login=login).serve_forever()
        return
    local = Server(("127.0.0.1", 8090), app)
    if args.lan:
        address = ipaddress.IPv4Interface(args.lan)
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.minimum_version = ssl.TLSVersion.TLSv1_2
        tls.load_cert_chain(credentials / "tls.crt", credentials / "tls.key")
        lan = Server((str(address.ip), 8443), app, tls, address.network)
        threading.Thread(target=lan.serve_forever, daemon=True).start()
    local.serve_forever()


if __name__ == "__main__":
    main()
