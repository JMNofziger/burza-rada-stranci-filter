from __future__ import annotations

import io
import os
import re
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import unittest

import vpn_probe


SAMPLE_OVPN = """\
client
dev tun
proto udp
remote zagreb.privacy.network 1198
resolv-retry infinite
auth-user-pass
compress
verb 1
"""


class PrepareConfigTests(unittest.TestCase):
    def test_strips_compress_and_points_auth_at_a_file(self):
        text = vpn_probe.prepare_config(SAMPLE_OVPN, "/tmp/hzz-pia.auth")
        self.assertNotIn("\ncompress\n", f"\n{text}")
        self.assertIn("auth-user-pass /tmp/hzz-pia.auth", text)
        self.assertIn("resolv-retry 2", text)
        self.assertIn("data-ciphers AES-128-CBC", text)
        self.assertIn("ping-restart 120", text)
        self.assertNotIn("account-password", text)


class CommandTests(unittest.TestCase):
    def test_routes_only_the_hzz_address_and_omits_the_password(self):
        cmd = vpn_probe.openvpn_command("/tmp/hzz-croatia.ovpn", ["195.29.211.216"], "/tmp/log", "/tmp/pid")
        self.assertIn("--route-nopull", cmd)
        self.assertIn("195.29.211.216", cmd)
        self.assertNotIn("s3cret-value", cmd)
        joined = " ".join(cmd)
        self.assertNotIn("redirect-gateway", joined)


class InterpretLogTests(unittest.TestCase):
    def test_auth_up_and_pending(self):
        self.assertEqual(vpn_probe.interpret_log("AUTH_FAILED"), "auth")
        self.assertEqual(vpn_probe.interpret_log("SIGTERM[soft,auth-failure]"), "auth")
        self.assertEqual(
            vpn_probe.interpret_log("Initialization Sequence Completed"),
            "up",
        )
        self.assertEqual(vpn_probe.interpret_log("still connecting"), "pending")
        self.assertTrue(vpn_probe.route_uses_tun("195.29.211.216 via 10.8.0.1 dev tun0 src 10.8.0.2"))
        self.assertFalse(vpn_probe.route_uses_tun("195.29.211.216 via 1.2.3.4 dev eth0"))


class MainTests(unittest.TestCase):
    def test_missing_secrets_exits_2(self):
        err = io.StringIO()
        with patch("vpn_probe.load_dotenv"), patch.dict(os.environ, {}, clear=True), redirect_stderr(err):
            code = vpn_probe.main([])
        self.assertEqual(code, 2)
        self.assertIn("PIA_OPENVPN_USERNAME", err.getvalue())
        self.assertIn("starts with p", err.getvalue())
        self.assertIn("Do not paste", err.getvalue())

    def test_auth_failure_does_not_fetch_and_hides_the_password(self):
        err = io.StringIO()
        with _env(), patch("vpn_probe.load_dotenv"), patch("vpn_probe.os.path.exists", return_value=True), patch(
            "vpn_probe.resolve_ipv4", return_value=["195.29.211.216"]
        ), patch("vpn_probe.download_croatia_config", return_value=SAMPLE_OVPN), patch(
            "vpn_probe.start_openvpn"
        ), patch("vpn_probe.wait_for_openvpn", return_value="auth"), patch(
            "vpn_probe.stop_openvpn"
        ), patch("vpn_probe.fetch_listing") as fetch, redirect_stderr(err):
            code = vpn_probe.main([])
        text = err.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("AUTH_FAILED", text)
        self.assertNotIn("s3cret-value", text)
        fetch.assert_not_called()

    def test_reachable_report_omits_the_password(self):
        out = io.StringIO()
        result = {
            "verdict": "REACHABLE",
            "http_status": 200,
            "bytes": 12,
            "marker": "rblZupanija",
            "title": "Burza",
            "host": "burzarada.hzz.hr",
        }
        with _env(), patch("vpn_probe.load_dotenv"), patch("vpn_probe.os.path.exists", return_value=True), patch(
            "vpn_probe.resolve_ipv4", return_value=["195.29.211.216"]
        ), patch("vpn_probe.download_croatia_config", return_value=SAMPLE_OVPN), patch(
            "vpn_probe.start_openvpn"
        ), patch("vpn_probe.wait_for_openvpn", return_value="up"), patch(
            "vpn_probe.routes_via_tun", return_value=True
        ), patch("vpn_probe.fetch_listing", return_value=result), patch(
            "vpn_probe.stop_openvpn"
        ), redirect_stdout(out):
            code = vpn_probe.main([])
        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("Croatia VPN probe: REACHABLE", text)
        self.assertIn("profile: udp", text)
        self.assertNotIn("s3cret-value", text)


class ConnectTests(unittest.TestCase):
    def test_connect_leaves_the_tunnel_up_and_does_not_fetch(self):
        out = io.StringIO()
        with _env(), patch("vpn_probe.load_dotenv"), patch(
            "vpn_probe.bring_up", return_value="udp"
        ) as bring_up, patch("vpn_probe.fetch_listing") as fetch, patch(
            "vpn_probe.disconnect"
        ) as disconnect, redirect_stdout(out):
            code = vpn_probe.main(["connect"])
        self.assertEqual(code, 0)
        self.assertIn("Croatia VPN up: udp", out.getvalue())
        self.assertNotIn("s3cret-value", out.getvalue())
        bring_up.assert_called_once()
        fetch.assert_not_called()
        disconnect.assert_not_called()


class WorkflowTests(unittest.TestCase):
    def test_probe_is_manual_and_does_not_embed_a_login(self):
        text = (
            Path(__file__).resolve().parents[1] / ".github" / "workflows" / "vpn-probe.yml"
        ).read_text()
        self.assertIn("workflow_dispatch", text)
        self.assertNotIn("schedule:", text)
        self.assertNotIn("socks5h://", text)
        self.assertIn("secrets.PIA_OPENVPN_USERNAME", text)
        self.assertIn("secrets.PIA_OPENVPN_PASSWORD", text)
        self.assertNotIn("daily.yml", text)

    def test_scrape_jobs_use_the_tunnel_and_alerts_do_not(self):
        root = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        for name in ("daily.yml", "full-scrape.yml"):
            text = (root / name).read_text()
            self.assertLess(
                text.find("python vpn_probe.py connect"),
                text.find("python main.py smoke"),
                name,
            )
            self.assertIn("python vpn_probe.py disconnect", text, name)
            for header in re.findall(r"^  alert-[a-z]+:\n", text, re.M):
                body = _job_body(text, header)
                self.assertNotIn("vpn_probe", body, f"{name} {header}")
                self.assertNotIn("PIA_OPENVPN", body, f"{name} {header}")


def _job_body(text: str, header: str) -> str:
    rest = text.split(header, 1)[1]
    match = re.search(r"\n  [A-Za-z0-9-]+:\n", rest)
    return rest[: match.start()] if match else rest


def _env():
    return patch.dict(
        os.environ,
        {"PIA_OPENVPN_USERNAME": "p1234567", "PIA_OPENVPN_PASSWORD": "s3cret-value"},
    )
