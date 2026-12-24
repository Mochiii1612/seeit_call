"""Does a Caddyfile change leave the agent's routes alone? Runs the real Caddy (Docker image
caddy:2.11.9, the server's version) twice: once with deploy/Caddyfile as git has it at REF, once
with the working copy's. A stand-in for the agent records every request that reaches it.
For each request below, what the caller gets back (status, headers, body) and what the agent
received (method, path, headers, body) must be identical under both, except the landing page's
own (GET or HEAD of /, /site/* and /help/* on callvilo.tech), which the new one serves from site/.

No network beyond this machine; nothing reaches the real agent (on the server or on :8080 here).

    python dev/check_caddy_routes.py [REF]     # REF: the Caddyfile to compare with, default HEAD
"""

from __future__ import annotations

import http.client
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
IMAGE = "caddy:2.11.9"
AGENT_PORT, OLD_PORT, NEW_PORT = 18090, 18081, 18082
SECRET = "test-vobiz-secret-0123456789"  # made up; the stand-in accepts only this
received: list[dict | None] = []
failures = 0


class Agent(BaseHTTPRequestHandler):
    """Answers like the agent: Vobiz's answer URL with XML naming the stream, else 401/404."""

    def handle_one(self) -> None:
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        received.append({"method": self.command, "path": self.path, "body": body.decode("latin-1"),
                         "headers": sorted((k.lower(), v) for k, v in self.headers.items())})
        path = self.path.split("?")[0]
        if path == f"/vobiz/answer/{SECRET}":
            status, kind = 200, "application/xml"
            text = (f'<?xml version="1.0" encoding="UTF-8"?><Response><Stream bidirectional="true">'
                    f'wss://{self.headers.get("host")}/vobiz/stream/{SECRET}?call=abc</Stream></Response>')
        elif path.startswith(("/vobiz/", "/exotel/")):
            status, kind, text = 401, "text/plain", "unauthorized\n"
        elif path == "/health":
            status, kind, text = 200, "application/json", '{"ok": true}'
        else:
            status, kind, text = 404, "text/plain", "this endpoint only accepts websockets\n"
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("x-from", "agent")
        self.send_header("content-length", str(len(text)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(text.encode())

    do_GET = do_POST = do_HEAD = do_PUT = handle_one

    def log_message(self, *args) -> None:
        pass


def local(caddyfile: str) -> str:
    """The same routes, on plain HTTP on this machine: no certificates, the agent's port moved."""
    text = re.sub(r"\n\ttls \{.*?\n\t\}", "", caddyfile, flags=re.S)  # the IP site's certificate profile
    text = re.sub(r"(?m)^([0-9a-z][^\s(]*) \{$", r"http://\1 {", text)  # site addresses, not (snippets)
    text = text.replace("127.0.0.1:8080", f"127.0.0.1:{AGENT_PORT}")
    text = text.replace("output file /var/log/caddy/access.log", "output file /tmp/access.log")
    return "{\n\tauto_https off\n\tadmin off\n\thttp_port PORT\n}\n\n" + text


def caddy(name: str, conf: Path, site: Path, port: int) -> str:
    conf.write_text(conf.read_text().replace("PORT", str(port)))
    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
    subprocess.run(["docker", "run", "-d", "--rm", "--name", name, "--network", "host",
                    "-v", f"{conf}:/etc/caddy/Caddyfile:ro", "-v", f"{site}:/srv/callvilo-site:ro", IMAGE],
                   check=True, capture_output=True)
    for _ in range(50):
        try:
            http.client.HTTPConnection("127.0.0.1", port, timeout=1).request("GET", "/")
            return name
        except OSError:
            time.sleep(0.2)
    logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True)
    raise SystemExit(f"{name} did not start:\n{logs.stdout}{logs.stderr}")


def ask(port: int, host: str, method: str, path: str, body: str = "", headers: dict | None = None) -> dict:
    before = len(received)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, body.encode() or None, {"Host": host, "User-Agent": "check", **(headers or {})})
    r = conn.getresponse()
    data = r.read().decode("utf-8", "replace")
    shown = sorted((k.lower(), v) for k, v in r.getheaders() if k.lower() not in ("date",))
    return {"status": r.status, "headers": shown, "body": data,
            "agent got": received[before] if len(received) > before else None}


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"\n{detail}" if detail != "" and not ok else ""))


FORM = {"Content-Type": "application/x-www-form-urlencoded"}
UPGRADE = {"Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
           "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ=="}
CALL = "CallUUID=abc&From=919800000000&To=918000000000&Direction=inbound"
SAME = [  # (host, method, path, body, headers): must be answered exactly as before
    ("callvilo.tech", "POST", f"/vobiz/answer/{SECRET}", CALL, FORM),
    ("callvilo.tech", "GET", f"/vobiz/answer/{SECRET}?{CALL}", "", {}),
    ("callvilo.tech", "POST", "/vobiz/answer/wrong-secret", CALL, FORM),
    ("callvilo.tech", "GET", f"/vobiz/stream/{SECRET}?call=abc", "", UPGRADE),
    ("callvilo.tech", "GET", f"/exotel/resolve/{SECRET}?CallSid=1", "", {}),
    ("callvilo.tech", "GET", "/exotel/stream", "", UPGRADE),
    ("callvilo.tech", "GET", "/health", "", {}),
    ("callvilo.tech", "GET", "/ops", "", {}),
    ("callvilo.tech", "GET", "/ops/live", "", {}),
    ("callvilo.tech", "POST", "/", "x=1", FORM),
    ("callvilo.tech", "GET", "/favicon.ico", "", {}),
    ("callvilo.tech", "GET", "/sitemap.xml", "", {}),
    ("callvilo.tech", "PUT", "/", "", {}),
    ("200-97-176-183.sslip.io", "POST", f"/vobiz/answer/{SECRET}", CALL, FORM),  # Vobiz's URL today
    ("200-97-176-183.sslip.io", "GET", "/", "", {}),
    ("200.97.176.183", "POST", f"/vobiz/answer/{SECRET}", CALL, FORM),
    ("200.97.176.183", "GET", "/", "", {}),
    ("www.callvilo.tech", "GET", "/vobiz/answer/x", "", {}),
]
LANDING = [("GET", "/"), ("HEAD", "/"), ("GET", "/site/landing.css"), ("GET", "/site/fonts/inter-latin.woff2"),
           ("GET", "/site/favicon.svg"), ("GET", "/site/voices/priya.wav"), ("GET", "/site/og.png"),
           ("GET", "/help/"), ("GET", "/help/manual.html"), ("GET", "/help/features.html"), ("GET", "/help/help.css"),
           ("GET", "/help/callvilo-user-manual.pdf"), ("GET", "/help/img/home.png"), ("GET", "/help/fonts/instrument-serif-latin.woff2")]


def main() -> None:
    ref = sys.argv[1] if len(sys.argv) > 1 else "HEAD"
    server = ThreadingHTTPServer(("127.0.0.1", AGENT_PORT), Agent)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        site = tmp / "site"
        subprocess.run(["bash", str(HERE / "deploy/install_site.sh")], env={"SITE": str(site), "PATH": "/usr/bin:/bin"},
                       check=True)
        old_text = subprocess.run(["git", "-C", str(HERE), "show", f"{ref}:./deploy/Caddyfile"],
                                  capture_output=True, text=True, check=True).stdout
        (tmp / "old").write_text(local(old_text))
        (tmp / "new").write_text(local((HERE / "deploy/Caddyfile").read_text()))
        for conf in ("old", "new"):
            (tmp / conf).chmod(0o644)
        site.chmod(0o755)
        names = [caddy("check-caddy-old", tmp / "old", site, OLD_PORT),
                 caddy("check-caddy-new", tmp / "new", site, NEW_PORT)]
        try:
            print(f"the agent's routes: deploy/Caddyfile at {ref} vs the working copy")
            for host, method, path, body, headers in SAME:
                old, new = ask(OLD_PORT, host, method, path, body, headers), ask(NEW_PORT, host, method, path, body, headers)
                shown = path.replace(SECRET, "<secret>")[:60]
                check(f"{method:4} {host}{shown}  -> {new['status']}"
                      f"{'' if new['agent got'] else ' (not sent to the agent)'}: identical", old == new,
                      json.dumps({"old": old, "new": new}, indent=1)[:3000])
                if path.startswith("/vobiz/answer/" + SECRET):
                    check("     and it is the answer XML, from the agent",
                          new["status"] == 200 and "<Stream" in new["body"] and new["agent got"] is not None
                          and new["agent got"]["body"] == body)

            print("\nthe landing page (new): served by Caddy, never by the agent")
            for method, path in LANDING:
                new = ask(NEW_PORT, "callvilo.tech", method, path)
                csp = dict(new["headers"]).get("content-security-policy", "")
                check(f"{method:4} callvilo.tech{path} -> {new['status']}, not sent to the agent", new["status"] == 200
                      and new["agent got"] is None and "default-src 'none'" in csp, new["status"])
            page = ask(NEW_PORT, "callvilo.tech", "GET", "/")["body"]
            check("Sign up free buttons, to Google sign-in on app.callvilo.tech",
                  page.count("Sign up free") >= 1 and 'href="https://app.callvilo.tech/login/google"' in page)
            scripts = re.findall(r'<script[^>]*src="([^"]+)"', page)
            check("only its own script, nothing from another site but app.callvilo.tech (and its own address, canonical)", len(scripts) == 1
                  and scripts[0].startswith("/site/assets/") and "<script>" not in page
                  and "script-src 'self'" in csp
                  and set(re.findall(r'(?:href|src)="(https?://[^"/]+)', page)) <= {"https://app.callvilo.tech", "https://callvilo.tech"})
            script = ask(NEW_PORT, "callvilo.tech", "GET", scripts[0]) if scripts else {"status": 0}
            check("the script is served from /site/assets/", script["status"] == 200, script["status"])
            missing = ask(NEW_PORT, "callvilo.tech", "GET", "/site/nothing-here.js")
            check("a missing landing file is a 404 from Caddy, not the agent", missing["status"] == 404
                  and missing["agent got"] is None)
        finally:
            for name in names:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True)
            server.shutdown()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
