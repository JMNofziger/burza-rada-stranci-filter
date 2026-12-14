"""One GET of the HZZ listing page through PIA's Netherlands SOCKS proxy.

Prints REACHABLE, BLOCKED, or FAILED. The proxy login is never printed.
Daily collection stays on the runner's own network until this says REACHABLE.
"""

from __future__ import annotations

import os
import re
import sys
from typing import Callable
from urllib.parse import quote

import requests
from dotenv import load_dotenv

import config

PIA_SOCKS_HOST = "proxy-nl.privateinternetaccess.com"
PIA_SOCKS_PORT = 1080
LISTING_MARKER = "rblZupanija"
PROBE_TIMEOUT_SECONDS = 30
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_SOCKS_URL_RE = re.compile(r"socks5h?://\S+", re.I)


def build_socks_url(username: str, password: str) -> str:
    user = (username or "").strip()
    if not user or not password:
        raise ValueError("PIA SOCKS username and password are required")
    return (
        f"socks5h://{quote(user, safe='')}:{quote(password, safe='')}"
        f"@{PIA_SOCKS_HOST}:{PIA_SOCKS_PORT}"
    )


def redact(text: str, *secrets: str) -> str:
    """Strip proxy logins from a string before it can reach a log."""
    out = text or ""
    for secret in secrets:
        if not secret:
            continue
        out = out.replace(secret, "***")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret:
            out = out.replace(encoded, "***")
    out = _SOCKS_URL_RE.sub("socks5h://***", out)
    out = out.replace(PIA_SOCKS_HOST, "proxy-host")
    return out


def _page_title(body: str) -> str:
    match = _TITLE_RE.search(body or "")
    if not match:
        return ""
    return re.sub(r"\s+", " ", match.group(1)).strip()[:80]


def classify(status: int, body: str) -> str:
    if status == 200 and LISTING_MARKER in (body or ""):
        return "REACHABLE"
    return "BLOCKED"


def run_probe(get: Callable | None = None) -> dict:
    username = os.environ.get("PIA_SOCKS_USERNAME", "")
    password = os.environ.get("PIA_SOCKS_PASSWORD", "")
    proxy = build_socks_url(username, password)
    if get is None:
        session = requests.Session()
        session.trust_env = False
        session.headers["User-Agent"] = config.USER_AGENT
        get = session.get
    resp = get(
        config.LIST_URL,
        timeout=PROBE_TIMEOUT_SECONDS,
        proxies={"http": proxy, "https": proxy},
        allow_redirects=True,
    )
    body = resp.text or ""
    return {
        "verdict": classify(resp.status_code, body),
        "http_status": resp.status_code,
        "bytes": len(getattr(resp, "content", None) or body.encode("utf-8", errors="replace")),
        "marker": LISTING_MARKER if LISTING_MARKER in body else "missing",
        "title": _page_title(body),
        "host": "burzarada.hzz.hr",
    }


def format_report(result: dict) -> str:
    return (
        f"Netherlands proxy probe: {result['verdict']}\n"
        f"http_status: {result['http_status']}\n"
        f"bytes: {result['bytes']}\n"
        f"marker: {result['marker']}\n"
        f"title: {result['title']}\n"
        f"host: {result['host']}\n"
    )


def main() -> int:
    # Keep proxy URLs out of urllib3 retry warnings.
    import logging

    logging.getLogger("urllib3").setLevel(logging.CRITICAL)
    logging.getLogger("requests").setLevel(logging.CRITICAL)

    env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    load_dotenv(env_path, override=False)

    username = os.environ.get("PIA_SOCKS_USERNAME", "")
    password = os.environ.get("PIA_SOCKS_PASSWORD", "")
    try:
        if not username.strip() or not password:
            print(
                "Netherlands proxy probe: SKIPPED\n"
                "missing: PIA_SOCKS_USERNAME and PIA_SOCKS_PASSWORD\n"
                "Add both as GitHub Actions secrets. Do not paste them into chat.",
                file=sys.stderr,
            )
            return 2
        result = run_probe()
    except Exception as exc:
        message = redact(f"{type(exc).__name__}: {exc}", username, password)
        print(f"Netherlands proxy probe: FAILED\n{message}", file=sys.stderr)
        return 1

    report = redact(format_report(result), username, password)
    print(report, end="")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report)
    return 0 if result["verdict"] == "REACHABLE" else 1


if __name__ == "__main__":
    sys.exit(main())
