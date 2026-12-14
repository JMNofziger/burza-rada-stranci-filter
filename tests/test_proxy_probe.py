from __future__ import annotations

import io
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote

import proxy_probe


class _Resp:
    def __init__(self, status: int, body: str):
        self.status_code = status
        self.text = body
        self.content = body.encode()


class BuildSocksUrlTests(unittest.TestCase):
    def test_encodes_reserved_characters(self):
        url = proxy_probe.build_socks_url("xuser", "p@ss:word")
        self.assertEqual(
            url,
            "socks5h://xuser:p%40ss%3Aword@proxy-nl.privateinternetaccess.com:1080",
        )
        self.assertNotIn("p@ss", url)

    def test_rejects_blank_login(self):
        with self.assertRaises(ValueError):
            proxy_probe.build_socks_url("  ", "secret")
        with self.assertRaises(ValueError):
            proxy_probe.build_socks_url("xuser", "")


class RedactTests(unittest.TestCase):
    def test_strips_raw_encoded_and_url(self):
        raw = "auth socks5h://xuser:p%40ss@proxy-nl.privateinternetaccess.com:1080 for xuser"
        cleaned = proxy_probe.redact(raw, "xuser", "p@ss")
        self.assertNotIn("xuser", cleaned)
        self.assertNotIn("p@ss", cleaned)
        self.assertNotIn("p%40ss", cleaned)
        self.assertNotIn("privateinternetaccess", cleaned)
        self.assertIn("socks5h://***", cleaned)


class ClassifyTests(unittest.TestCase):
    def test_listing_form_is_reachable(self):
        self.assertEqual(proxy_probe.classify(200, "<form>rblZupanija</form>"), "REACHABLE")

    def test_other_bodies_are_blocked(self):
        self.assertEqual(proxy_probe.classify(200, "<html>denied</html>"), "BLOCKED")
        self.assertEqual(proxy_probe.classify(403, "rblZupanija"), "BLOCKED")


class MainTests(unittest.TestCase):
    def test_missing_secrets_exits_2_without_a_request(self):
        with patch("proxy_probe.load_dotenv"), patch.dict(os.environ, {}, clear=True), patch(
            "proxy_probe.run_probe"
        ) as run_probe:
            err = io.StringIO()
            with redirect_stderr(err):
                code = proxy_probe.main()
        self.assertEqual(code, 2)
        self.assertIn("PIA_SOCKS_USERNAME", err.getvalue())
        self.assertIn("Do not paste", err.getvalue())
        run_probe.assert_not_called()

    def test_reachable_report_omits_the_password(self):
        body = "<html><title>Burza rada</title><input name='rblZupanija'></html>"
        session = _session_returning(_Resp(200, body))
        out = io.StringIO()
        with _pia_env(), patch("proxy_probe.load_dotenv"), patch(
            "proxy_probe.requests.Session", return_value=session
        ), redirect_stdout(out):
            code = proxy_probe.main()
        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("Netherlands proxy probe: REACHABLE", text)
        self.assertIn("marker: rblZupanija", text)
        self.assertNotIn("s3cret-value", text)
        proxy = session.get.call_args.kwargs["proxies"]["https"]
        self.assertTrue(proxy.startswith("socks5h://"))
        self.assertIn(quote("s3cret-value", safe=""), proxy)
        self.assertEqual(session.trust_env, False)
        self.assertEqual(session.get.call_args.args[0], proxy_probe.config.LIST_URL)

    def test_exception_is_redacted(self):
        session = _session_returning(None)
        session.get.side_effect = RuntimeError(
            "failed socks5h://xuser-unique:s3cret-value@proxy-nl.privateinternetaccess.com:1080"
        )
        err = io.StringIO()
        with _pia_env(), patch("proxy_probe.load_dotenv"), patch(
            "proxy_probe.requests.Session", return_value=session
        ), redirect_stderr(err):
            code = proxy_probe.main()
        text = err.getvalue()
        self.assertEqual(code, 1)
        self.assertIn("FAILED", text)
        self.assertIn("RuntimeError", text)
        self.assertNotIn("s3cret-value", text)
        self.assertNotIn("xuser-unique", text)
        self.assertNotIn("privateinternetaccess", text)


def _pia_env():
    return patch.dict(
        "os.environ",
        {"PIA_SOCKS_USERNAME": "xuser-unique", "PIA_SOCKS_PASSWORD": "s3cret-value"},
    )


def _session_returning(resp):
    session = Mock()
    session.trust_env = True
    session.headers = {}
    session.get.return_value = resp
    return session


class WorkflowTests(unittest.TestCase):
    def test_probe_is_manual_and_does_not_embed_a_login(self):
        text = (
            Path(__file__).resolve().parents[1] / ".github" / "workflows" / "proxy-probe.yml"
        ).read_text()
        self.assertIn("workflow_dispatch", text)
        self.assertNotIn("schedule:", text)
        self.assertNotIn("socks5h://", text)
        self.assertIn("secrets.PIA_SOCKS_USERNAME", text)
        self.assertIn("secrets.PIA_SOCKS_PASSWORD", text)
        self.assertNotIn("daily.yml", text)
