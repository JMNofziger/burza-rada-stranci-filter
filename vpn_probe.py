"""One listing-page GET through a PIA Croatia OpenVPN tunnel.

Manual probe only. Daily collection stays on the runner network until this
prints REACHABLE. The OpenVPN login is never printed.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import zipfile
from io import BytesIO

import requests
from dotenv import load_dotenv

import config
import proxy_probe

PROFILES = (
    ("udp", "https://www.privateinternetaccess.com/openvpn/openvpn.zip"),
    ("tcp", "https://www.privateinternetaccess.com/openvpn/openvpn-tcp.zip"),
)
AUTH_PATH = "/tmp/hzz-pia.auth"
CONFIG_PATH = "/tmp/hzz-croatia.ovpn"
LOG_PATH = "/tmp/hzz-openvpn.log"
PID_PATH = "/tmp/hzz-openvpn.pid"
VPN_WAIT_SECONDS = 30


class TunnelFailure(Exception):
    def __init__(self, message: str, code: int = 1):
        super().__init__(message)
        self.code = code


def prepare_config(text: str, auth_path: str) -> str:
    """Keep a /32 to HZZ on the tunnel and leave the runner's other routes alone."""
    lines: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "compress" or stripped.startswith("compress "):
            continue
        if stripped == "resolv-retry infinite":
            lines.append("resolv-retry 2")
            continue
        if stripped == "auth-user-pass" or stripped.startswith("auth-user-pass "):
            lines.append(f"auth-user-pass {auth_path}")
            continue
        lines.append(line)
    lines.extend(
        [
            "data-ciphers AES-128-CBC",
            "data-ciphers-fallback AES-128-CBC",
            "connect-timeout 20",
            "connect-retry-max 1",
            "ping 30",
            "ping-restart 120",
            "",
        ]
    )
    return "\n".join(lines)


def openvpn_command(config_path: str, route_ips: list[str], log_path: str, pid_path: str) -> list[str]:
    cmd = [
        "openvpn",
        "--config",
        config_path,
        "--route-nopull",
        "--daemon",
        "--verb",
        "1",
        "--log",
        log_path,
        "--writepid",
        pid_path,
    ]
    for ip in route_ips:
        cmd.extend(["--route", ip, "255.255.255.255"])
    return cmd


def interpret_log(text: str) -> str:
    lowered = (text or "").lower()
    if "auth_failed" in lowered or "auth-failure" in lowered:
        return "auth"
    if "Initialization Sequence Completed" in (text or ""):
        return "up"
    if (
        "Options error" in (text or "")
        or "Cannot resolve host address" in (text or "")
        or "Exiting due to fatal" in (text or "")
    ):
        return "dead"
    return "pending"


def route_uses_tun(route_text: str) -> bool:
    return " dev tun" in (route_text or "")


def resolve_ipv4(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    return sorted({item[4][0] for item in infos})


def download_croatia_config(url: str) -> str:
    resp = requests.get(url, timeout=30)
    resp.raise_for_status()
    with zipfile.ZipFile(BytesIO(resp.content)) as archive:
        return archive.read("croatia.ovpn").decode("utf-8", errors="replace")


def write_auth_file(path: str, username: str, password: str) -> None:
    if any(char in username or char in password for char in "\r\n"):
        raise ValueError("PIA OpenVPN username and password must be a single line")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(username.strip() + "\n")
        handle.write(password + "\n")


def _sudo(cmd: list[str]) -> list[str]:
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        return ["sudo", *cmd]
    return cmd


def read_text(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except PermissionError:
        return subprocess.check_output(_sudo(["cat", path]), text=True)
    except FileNotFoundError:
        return ""


def start_openvpn(cmd: list[str]) -> None:
    subprocess.run(
        _sudo(cmd),
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )


def wait_for_openvpn(log_path: str, timeout: int = VPN_WAIT_SECONDS) -> str:
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = interpret_log(read_text(log_path))
        if status != "pending":
            return status
        time.sleep(1)
    return interpret_log(read_text(log_path))


def routes_via_tun(ips: list[str]) -> bool:
    for ip in ips:
        text = subprocess.check_output(["ip", "route", "get", ip], text=True)
        if not route_uses_tun(text):
            return False
    return True


def stop_openvpn(pid_path: str) -> None:
    try:
        pid = int(read_text(pid_path).strip())
    except ValueError:
        return
    subprocess.run(
        _sudo(["kill", str(pid)]),
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def fetch_listing() -> dict:
    session = requests.Session()
    session.trust_env = False
    session.headers["User-Agent"] = config.USER_AGENT
    resp = session.get(
        config.LIST_URL,
        timeout=proxy_probe.PROBE_TIMEOUT_SECONDS,
        allow_redirects=True,
    )
    body = resp.text or ""
    return {
        "verdict": proxy_probe.classify(resp.status_code, body),
        "http_status": resp.status_code,
        "bytes": len(getattr(resp, "content", None) or body.encode("utf-8", errors="replace")),
        "marker": proxy_probe.LISTING_MARKER if proxy_probe.LISTING_MARKER in body else "missing",
        "title": proxy_probe._page_title(body),
        "host": "burzarada.hzz.hr",
    }


def format_report(result: dict, profile: str) -> str:
    return (
        f"Croatia VPN probe: {result['verdict']}\n"
        f"profile: {profile}\n"
        f"hzz_route: tun\n"
        f"http_status: {result['http_status']}\n"
        f"bytes: {result['bytes']}\n"
        f"marker: {result['marker']}\n"
        f"title: {result['title']}\n"
        f"host: {result['host']}\n"
    )


def _log_excerpt(username: str, password: str) -> str:
    text = read_text(LOG_PATH).strip().splitlines()
    tail = "\n".join(text[-15:])
    return proxy_probe.redact(tail, username, password)


def _cleanup_secrets() -> None:
    for path in (AUTH_PATH, CONFIG_PATH):
        try:
            os.remove(path)
        except OSError:
            pass


def _quiet_logs() -> None:
    import logging

    logging.getLogger("urllib3").setLevel(logging.CRITICAL)
    logging.getLogger("requests").setLevel(logging.CRITICAL)


def _emit(report: str) -> None:
    print(report, end="" if report.endswith("\n") else "\n")
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report if report.endswith("\n") else report + "\n")


def bring_up(username: str, password: str) -> str:
    """Start the Croatia tunnel and return the profile name. Caller disconnects."""
    if not os.path.exists("/dev/net/tun"):
        raise TunnelFailure(
            "Croatia VPN probe: FAILED\n"
            "This runner has no /dev/net/tun, so OpenVPN cannot start."
        )
    try:
        route_ips = resolve_ipv4("burzarada.hzz.hr")
    except OSError as exc:
        raise TunnelFailure(f"Croatia VPN probe: FAILED\nDNS: {exc}") from exc

    failures: list[str] = []
    for name, url in PROFILES:
        try:
            prepared = prepare_config(download_croatia_config(url), AUTH_PATH)
            with open(CONFIG_PATH, "w", encoding="utf-8") as handle:
                handle.write(prepared)
            write_auth_file(AUTH_PATH, username, password)
            start_openvpn(openvpn_command(CONFIG_PATH, route_ips, LOG_PATH, PID_PATH))
            status = wait_for_openvpn(LOG_PATH)
            if status == "auth":
                stop_openvpn(PID_PATH)
                _cleanup_secrets()
                raise TunnelFailure(
                    "Croatia VPN probe: FAILED\n"
                    "OpenVPN rejected the login (AUTH_FAILED).\n"
                    "Use the PIA username that starts with p and the PIA account password.\n"
                    "The SOCKS username that starts with x will not work here."
                )
            if status != "up" or not routes_via_tun(route_ips):
                failures.append(f"{name}: tunnel not up\n{_log_excerpt(username, password)}")
                stop_openvpn(PID_PATH)
                continue
            return name
        except TunnelFailure:
            raise
        except Exception as exc:
            failures.append(
                proxy_probe.redact(
                    f"{name}: {type(exc).__name__}: {exc}",
                    username,
                    password,
                )
            )
            stop_openvpn(PID_PATH)
    _cleanup_secrets()
    raise TunnelFailure("Croatia VPN probe: FAILED\n" + "\n".join(failures))


def disconnect() -> None:
    stop_openvpn(PID_PATH)
    _cleanup_secrets()


def _load_credentials() -> tuple[str, str] | None:
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"), override=False)
    username = os.environ.get("PIA_OPENVPN_USERNAME", "")
    password = os.environ.get("PIA_OPENVPN_PASSWORD", "")
    if username.strip() and password:
        return username, password
    print(
        "Croatia VPN probe: SKIPPED\n"
        "missing: PIA_OPENVPN_USERNAME and PIA_OPENVPN_PASSWORD\n"
        "Use the PIA OpenVPN username (starts with p) and the PIA account password.\n"
        "That pair is not the SOCKS login. Add both as GitHub Actions secrets.\n"
        "Do not paste them into chat.",
        file=sys.stderr,
    )
    return None


def main(argv: list[str] | None = None) -> int:
    _quiet_logs()
    args = list(sys.argv[1:] if argv is None else argv)
    command = args[0] if args else "probe"
    if command == "disconnect":
        disconnect()
        return 0
    if command not in {"probe", "connect"}:
        print(f"Unknown command: {command}", file=sys.stderr)
        return 2
    creds = _load_credentials()
    if creds is None:
        return 2
    username, password = creds
    try:
        profile = bring_up(username, password)
    except TunnelFailure as exc:
        print(str(exc), file=sys.stderr)
        return exc.code
    if command == "connect":
        print(f"Croatia VPN up: {profile}")
        return 0
    try:
        try:
            result = fetch_listing()
        except Exception as exc:
            message = proxy_probe.redact(f"{type(exc).__name__}: {exc}", username, password)
            print(
                "Croatia VPN probe: FAILED\n"
                f"profile: {profile}\n"
                "The Croatia tunnel came up. The listing request still failed.\n"
                f"{message}",
                file=sys.stderr,
            )
            return 1
        report = proxy_probe.redact(format_report(result, profile), username, password)
        _emit(report)
        return 0 if result["verdict"] == "REACHABLE" else 1
    finally:
        disconnect()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
