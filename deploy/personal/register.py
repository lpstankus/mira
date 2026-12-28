"""Create a private GitHub App that delivers webhooks to this host, using GitHub's manifest flow."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import secrets
import subprocess
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
from urllib.request import Request, urlopen

ORIGIN = "http://127.0.0.1:8976"


def webhook_url() -> str:
    status = json.loads(subprocess.check_output(["tailscale", "status", "--json"], text=True))
    host = (status.get("Self") or {}).get("DNSName", "").rstrip(".")
    if status.get("BackendState") != "Running" or not host.endswith(".ts.net"):
        raise SystemExit("Connect this host to Tailscale with MagicDNS first")
    return f"https://{host}/github/webhook"


def manifest(webhook: str) -> dict:
    return {
        "name": f"Mira Reviews {secrets.token_hex(4)}",
        "url": "https://github.com/miracodeai/mira",
        "redirect_url": f"{ORIGIN}/callback",
        "public": False,
        "hook_attributes": {"url": webhook, "active": True},
        # GitHub always sends installation events. Pushes are left out because
        # the index is refreshed before each review.
        "default_events": [
            "pull_request",
            "issue_comment",
            "pull_request_review_comment",
            "repository",
        ],
        "default_permissions": {
            "contents": "read",
            "pull_requests": "write",
            "checks": "write",
            "issues": "read",
            "metadata": "read",
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--org", help="Organization to own the App (default: personal account)")
    args = parser.parse_args()
    if args.org and not re.fullmatch(r"[A-Za-z0-9-]+", args.org):
        parser.error("Expected an organization login")
    os.umask(0o077)
    root = Path(os.getenv("MIRA_STATE", "~/.local/share/mira-personal")).expanduser()
    root.mkdir(parents=True, exist_ok=True)
    key = root / "github.pem"
    env = root / "github.env"
    if key.exists() or env.exists():
        parser.error("An App is already configured. Existing credentials were left untouched.")
    webhook = webhook_url()
    author = int(subprocess.check_output(["gh", "api", "user", "--jq", ".id"], text=True))
    state = secrets.token_hex(32)
    owner = f"/organizations/{args.org}" if args.org else ""
    action = f"https://github.com{owner}/settings/apps/new?state={state}"
    value = html.escape(json.dumps(manifest(webhook)))
    done = False

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            # Callback URLs contain a single-use code.
            pass

        def do_GET(self):
            nonlocal done
            path = urlsplit(self.path)
            query = parse_qs(path.query)
            if self.headers.get("Host") != "127.0.0.1:8976":
                self.send_error(403)
                return
            if path.path == "/" + state:
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(
                    f'<form method="post" action="{action}">'
                    f'<input type="hidden" name="manifest" value="{value}">'
                    f"<button>Register private Mira App for {html.escape(args.org or 'my account')}</button>"
                    "</form>".encode()
                )
                return
            if path.path != "/callback" or query.get("state") != [state] or not query.get("code"):
                self.send_error(404)
                return
            code = quote(query["code"][0], safe="")
            request = Request(f"https://api.github.com/app-manifests/{code}/conversions", data=b"")
            with urlopen(request, timeout=30) as response:
                app = json.load(response)
            with key.open("x") as file:
                file.write(app["pem"])
            with env.open("x") as file:
                file.write(
                    f"MIRA_GITHUB_APP_ID={int(app['id'])}\n"
                    f"MIRA_GITHUB_AUTHOR_ID={author}\n"
                    f"MIRA_WEBHOOK_SECRET={app['webhook_secret']}\n"
                )
            done = True
            install = f"https://github.com/apps/{app['slug']}/installations/new"
            print(f"Install on selected repositories at {install}", flush=True)  # noqa: T201
            self.send_response(303)
            self.send_header("Location", install)
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()

    with HTTPServer(("127.0.0.1", 8976), Handler) as server:
        print(f"GitHub will deliver to {webhook}", flush=True)  # noqa: T201
        print(f"Review author ID {author}. Open {ORIGIN}/{state}", flush=True)  # noqa: T201
        end = time.monotonic() + 600
        while not done and time.monotonic() < end:
            server.timeout = max(0, end - time.monotonic())
            server.handle_request()
        if not done:
            raise SystemExit("Registration timed out")


if __name__ == "__main__":
    main()
