#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""核心工具模块、Xray 配置解析、枚举与站点纯函数的单元测试。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import stat
import bothosting
import katabump
from scripts import browser, common, start_xray_proxy as xray, turnstile


class TestCommon(unittest.TestCase):
    def test_env_bool(self) -> None:
        with mock.patch.dict(os.environ, {"TEST_FLAG": "true"}, clear=False):
            self.assertTrue(common.env_bool("TEST_FLAG", False))
        with mock.patch.dict(os.environ, {"TEST_FLAG": "0"}, clear=False):
            self.assertFalse(common.env_bool("TEST_FLAG", True))
        with mock.patch.dict(os.environ, {"TEST_FLAG": "  "}, clear=False):
            self.assertTrue(common.env_bool("TEST_FLAG", True))

    def test_mask_email(self) -> None:
        self.assertEqual(common.mask_email(""), "未配置")
        self.assertEqual(common.mask_email("abcdef@example.com"), "ab****ef@example.com")
        self.assertEqual(common.mask_email("ab@example.com"), "a***@example.com")
        self.assertEqual(common.mask_email("13800138000"), "13****")

    def test_get_active_proxy(self) -> None:
        with mock.patch.dict(os.environ, {"IS_PROXY": "false", "PROXY_SERVER": "http://127.0.0.1:9999"}):
            self.assertEqual(common.get_active_proxy(), "")
        with mock.patch.dict(os.environ, {"IS_PROXY": "true", "PROXY_SERVER": "http://127.0.0.1:9999"}):
            self.assertEqual(common.get_active_proxy(), "http://127.0.0.1:9999")

    def test_append_cf_error(self) -> None:
        self.assertEqual(common.append_cf_error("boom", None), "boom")
        self.assertEqual(common.append_cf_error("boom", ["err1", "err2"]), "boom\nCF: err2")
        self.assertEqual(common.append_cf_error("", ["err1"]), "CF: err1")

    def test_run_site_task_missing_creds(self) -> None:
        with mock.patch.dict(os.environ, {"DEMO_EMAIL": "", "DEMO_PASSWORD": ""}, clear=False):
            rc = common.run_site_task("demo", "DEMO", lambda ctx, page: 0, notify_missing_creds=False)
            self.assertEqual(rc, 1)


    def test_should_notify_skip(self) -> None:
        with mock.patch.dict(os.environ, {"TG_NOTIFY_ON_SKIP": "false"}):
            self.assertFalse(common.should_notify_skip())
        with mock.patch.dict(os.environ, {"TG_NOTIFY_ON_SKIP": ""}):
            self.assertTrue(common.should_notify_skip())

    def test_run_site_task_retries_on_retryable_error(self) -> None:
        calls = []

        def flaky_runner(ctx: common.SiteContext, page: object) -> int:
            calls.append(ctx.attempt)
            if ctx.attempt == 1:
                raise common.RetryableTaskError("transient timeout")
            return 0

        fake_cm = mock.MagicMock()
        fake_cm.__enter__.return_value = (object(), object())
        fake_cm.__exit__.return_value = False
        with (
            mock.patch.dict(os.environ, {"DEMO_EMAIL": "a@b.com", "DEMO_PASSWORD": "pw"}, clear=False),
            mock.patch("scripts.browser.open_browser_page", return_value=fake_cm),
        ):
            rc = common.run_site_task("demo", "DEMO", flaky_runner, attach_cf=False, max_retries=1, retry_delay=0)
        self.assertEqual(rc, 0)
        self.assertEqual(calls, [1, 2])


class TestBrowserHelpers(unittest.TestCase):
    def test_mask_proxy(self) -> None:
        self.assertEqual(browser.mask_proxy(""), "")
        self.assertEqual(browser.mask_proxy("http://user:pass@1.2.3.4:8080"), "http://***@1.2.3.4:8080")
        self.assertEqual(browser.mask_proxy("socks5://user:p@ss@[::1]:1080"), "socks5://***@[::1]:1080")
        self.assertEqual(browser.mask_proxy("http://127.0.0.1:10809"), "http://127.0.0.1:10809")

    def test_build_proxy_config(self) -> None:
        self.assertIsNone(browser.build_proxy_config("  "))
        self.assertEqual(
            browser.build_proxy_config("http://user:p%40ss@127.0.0.1:8080"),
            {"server": "http://127.0.0.1:8080", "username": "user", "password": "p@ss"},
        )
        self.assertEqual(
            browser.build_proxy_config("http://127.0.0.1:10809"),
            {"server": "http://127.0.0.1:10809"},
        )

    def test_resolve_headless(self) -> None:
        with mock.patch.dict(os.environ, {"CAMOUCAT_HEADLESS": "virtual"}):
            self.assertEqual(browser._resolve_headless(), "virtual")
        with mock.patch.dict(os.environ, {"CAMOUCAT_HEADLESS": "false"}):
            self.assertIs(browser._resolve_headless(), False)
        with mock.patch.dict(os.environ, {"CAMOUCAT_HEADLESS": "true"}):
            self.assertIs(browser._resolve_headless(), True)


class TestXrayProxy(unittest.TestCase):
    def test_parse_vless_reality(self) -> None:
        link = (
            "vless://11111111-1111-1111-1111-111111111111@example.com:443"
            "?type=tcp&security=reality&sni=www.example.com&pbk=PUBKEY&sid=abcd&flow=xtls-rprx-vision"
        )
        out = xray.parse_outbound(link)
        self.assertEqual(out["protocol"], "vless")
        self.assertEqual(out["settings"]["flow"], "xtls-rprx-vision")
        self.assertEqual(out["streamSettings"]["security"], "reality")
        self.assertEqual(out["streamSettings"]["realitySettings"]["publicKey"], "PUBKEY")

    def test_parse_hysteria2(self) -> None:
        link = "hy2://secret@example.com:8443?sni=example.com&insecure=1&alpn=h3"
        out = xray.parse_outbound(link)
        self.assertEqual(out["protocol"], "hysteria")
        self.assertEqual(out["streamSettings"]["hysteriaSettings"]["auth"], "secret")
        self.assertTrue(out["streamSettings"]["tlsSettings"]["allowInsecure"])

    def test_parse_invalid_scheme(self) -> None:
        with self.assertRaises(ValueError):
            xray.parse_outbound("vmess://example.com:443")

    def test_write_github_env_rejects_injection(self) -> None:
        with tempfile.NamedTemporaryFile(mode="w+", delete=False) as tf:
            env_path = tf.name
        try:
            with mock.patch.dict(os.environ, {"GITHUB_ENV": env_path}):
                with self.assertRaises(ValueError):
                    xray.write_github_env({"IS_PROXY": "true\nEVIL=1"})
                xray.write_github_env({"IS_PROXY": "true", "PROXY_SERVER": "http://127.0.0.1:10809"})
            content = Path(env_path).read_text(encoding="utf-8")
            self.assertIn("IS_PROXY=true\n", content)
            self.assertIn("PROXY_SERVER=http://127.0.0.1:10809\n", content)
        finally:
            Path(env_path).unlink(missing_ok=True)


class TestEnumsAndSiteHelpers(unittest.TestCase):
    def test_enums_str_compat(self) -> None:
        self.assertEqual(turnstile.TurnstileStatus.OK, "ok")
        self.assertEqual(turnstile.TurnstileStatus.LOAD_ERROR, "load_error")
        self.assertEqual(katabump.ServerNavStatus.WAIT, "wait")

    def test_bothosting_dates_and_countdown(self) -> None:
        self.assertEqual(bothosting.format_countdown("02:15:30"), "2h15min")
        self.assertEqual(bothosting.format_countdown("00:45:00"), "45min")
        self.assertEqual(bothosting.normalize_date("12/5/2026"), "2026/12/05")
        self.assertEqual(bothosting.extract_expiry_date("Expires: 2026-12-31"), "2026-12-31")

    def test_katabump_alerts(self) -> None:
        self.assertTrue(katabump._is_ignored_alert("Changing the server type will wipe data"))
        self.assertFalse(katabump._is_ignored_alert("Server renewed successfully"))
        self.assertEqual(katabump._filter_new_alerts(["a", "b"], {"a"}), ["b"])

    def test_lunes_login_url_env_ignores_legacy(self) -> None:
        captured: list[str] = []

        def capture_runner(ctx: common.SiteContext, page: object) -> int:
            captured.append(ctx.login_url)
            return 0

        fake_cm = mock.MagicMock()
        fake_cm.__enter__.return_value = (object(), object())
        fake_cm.__exit__.return_value = False
        with (
            mock.patch.dict(
                os.environ,
                {
                    "LUNES_EMAIL": "a@b.com",
                    "LUNES_PASSWORD": "pw",
                    "LUNES_LOGIN_URL": "https://new.example/login",
                    "LOGIN_URL": "https://old.example/login",
                },
                clear=False,
            ),
            mock.patch("scripts.browser.open_browser_page", return_value=fake_cm),
        ):
            rc = common.run_site_task(
                "lunes",
                "LUNES",
                capture_runner,
                default_login_url="https://betadash.lunes.host/login",
                login_url_env="LUNES_LOGIN_URL",
                attach_cf=False,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(captured, ["https://new.example/login"])

        captured.clear()
        with (
            mock.patch.dict(
                os.environ,
                {
                    "LUNES_EMAIL": "a@b.com",
                    "LUNES_PASSWORD": "pw",
                    "LUNES_LOGIN_URL": "",
                    "LOGIN_URL": "https://old.example/login",
                },
                clear=False,
            ),
            mock.patch("scripts.browser.open_browser_page", return_value=fake_cm),
        ):
            rc = common.run_site_task(
                "lunes",
                "LUNES",
                capture_runner,
                default_login_url="https://betadash.lunes.host/login",
                login_url_env="LUNES_LOGIN_URL",
                attach_cf=False,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(captured, ["https://betadash.lunes.host/login"])

    def test_run_site_task_empty_and_invalid_max_retries(self) -> None:
        calls = []

        def flaky_runner(ctx: common.SiteContext, page: object) -> int:
            calls.append(ctx.attempt)
            if ctx.attempt < 3:
                raise common.RetryableTaskError("transient")
            return 0

        fake_cm = mock.MagicMock()
        fake_cm.__enter__.return_value = (object(), object())
        fake_cm.__exit__.return_value = False
        for bad_val in ("", "abc"):
            calls.clear()
            with (
                mock.patch.dict(
                    os.environ,
                    {"DEMO_EMAIL": "a@b.com", "DEMO_PASSWORD": "pw", "TASK_MAX_RETRIES": bad_val},
                    clear=False,
                ),
                mock.patch("scripts.browser.open_browser_page", return_value=fake_cm),
            ):
                rc = common.run_site_task(
                    "demo", "DEMO", flaky_runner, attach_cf=False, default_max_retries=2, retry_delay=0
                )
            self.assertEqual(rc, 0)
            self.assertEqual(calls, [1, 2, 3])

    def test_xray_write_private_file_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "config.json"
            xray.write_private_file(target, '{"ok": true}', mode=0o600)
            mode = stat.S_IMODE(target.stat().st_mode)
            self.assertEqual(mode, 0o600)
            self.assertEqual(target.read_text(encoding="utf-8"), '{"ok": true}')

    def test_xray_parse_port(self) -> None:
        with mock.patch.dict(os.environ, {"TEST_PORT": ""}):
            self.assertEqual(xray._parse_port("TEST_PORT", 10809), 10809)
        with mock.patch.dict(os.environ, {"TEST_PORT": "12345"}):
            self.assertEqual(xray._parse_port("TEST_PORT", 10809), 12345)
        with mock.patch.dict(os.environ, {"TEST_PORT": "70000"}):
            with self.assertRaises(ValueError):
                xray._parse_port("TEST_PORT", 10809)


if __name__ == "__main__":
    unittest.main()
