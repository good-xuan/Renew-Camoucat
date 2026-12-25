#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wispbyte 自动登录保活脚本。"""

from __future__ import annotations

import logging
import sys
from typing import Any

from scripts.common import (
    PAGE_ERRORS,
    RetryableTaskError,
    SiteContext,
    TIMEOUT_ERRORS,
    get_body_text,
    get_current_url,
    log,
    run_site_task,
    submit_form,
    wait_for_condition,
    wait_page_ready,
)
from scripts.turnstile import TurnstileStatus, solve_turnstile

SITE = "wispbyte"
LOGIN_URL = "https://wispbyte.com/client/login"
_CAPTCHA_SELECTORS = (
    ("div.auth-captcha", "container"),
    ('iframe[src*="challenges.cloudflare.com"]', "iframe"),
)
_TS_REASON_MAP = {
    TurnstileStatus.LOAD_ERROR: "Turnstile 加载失败/被拦截",
    TurnstileStatus.MISSING: "未检测到 Turnstile 组件",
    TurnstileStatus.NOT_RENDERED: "Turnstile 验证框未渲染（疑似网络超时）",
    TurnstileStatus.FAIL: "Turnstile 未通过",
}


def is_logged_in(page: Any) -> bool:
    clean = get_current_url(page).split("?")[0].rstrip("/").lower()
    auth_suffixes = ("/login", "/register", "/forgot-password", "/reset-password")
    if "wispbyte.com/client" in clean and not clean.endswith(auth_suffixes):
        return True
    body = get_body_text(page)
    return "Your servers" in body and "Create server" in body


def dismiss_not_now(page: Any) -> None:
    """尝试关闭登录后的推广弹窗（Not now），没有则静默跳过。"""
    try:
        btn = page.get_by_role("button", name="Not now")
        if btn.count() > 0 and btn.first.is_visible(timeout=2000):
            btn.first.click()
            log("🖱 已点击弹窗 'Not now'")
            try:
                btn.first.wait_for(state="hidden", timeout=3_000)
            except PAGE_ERRORS:
                pass
    except PAGE_ERRORS:
        pass


def _run(ctx: SiteContext, page: Any) -> int:
    log(f"🌐 打开: {ctx.login_url}")
    page.goto(ctx.login_url, wait_until="domcontentloaded", timeout=60_000)
    wait_page_ready(page)

    max_form_attempts = 2
    ts_status = TurnstileStatus.FAIL
    pass_loc = None

    for form_attempt in range(1, max_form_attempts + 1):
        if form_attempt > 1:
            log(f"🔄 刷新页面并重试（第 {form_attempt}/{max_form_attempts} 次）...")
            page.reload(wait_until="domcontentloaded", timeout=60_000)
            wait_page_ready(page)

        if "request blocked" in (page.title() or "").lower():
            ctx.notify("❌", "登录失败（WAF 拦截）", page.title(), page=page, shot_name="blocked", with_cf=True)
            return 1

        email_loc = page.locator('input[type="email"], input[name="email"]').first
        try:
            email_loc.wait_for(state="visible", timeout=25_000)
        except TIMEOUT_ERRORS:
            ctx.notify("❌", "登录失败（未加载表单）", page.title(), page=page, shot_name="load_fail", with_cf=True)
            return 1

        log("📧 填写邮箱和密码...")
        email_loc.click()
        email_loc.fill(ctx.email)
        pass_loc = page.locator('input[type="password"], input[name="password"]').first
        pass_loc.click()
        pass_loc.fill(ctx.password)
        ts_status = solve_turnstile(
            page,
            detect_timeout=20,
            absent_result=TurnstileStatus.MISSING,
            render_wait_sec=16,
            render_check_after=4,
            max_attempts=10,
            max_clicks=5,
            poll_ticks_after_click=16,
            selectors=_CAPTCHA_SELECTORS,
        )
        if ts_status is TurnstileStatus.OK:
            break
        if ts_status in (
            TurnstileStatus.LOAD_ERROR,
            TurnstileStatus.MISSING,
            TurnstileStatus.NOT_RENDERED,
        ) and form_attempt < max_form_attempts:
            continue
        break

    if ts_status is not TurnstileStatus.OK:
        reason = _TS_REASON_MAP.get(ts_status, "Turnstile 未通过")
        if not ctx.is_final_attempt and ts_status in (
            TurnstileStatus.LOAD_ERROR,
            TurnstileStatus.NOT_RENDERED,
            TurnstileStatus.FAIL,
        ):
            raise RetryableTaskError(f"{reason} (URL: {get_current_url(page)})")
        ctx.notify(
            "❌",
            f"登录失败（{reason}）",
            f"URL: {get_current_url(page)}",
            page=page,
            shot_name="ts_fail",
            with_cf=True,
        )
        return 1

    log("🖱 提交登录...")
    submit_form(page, pass_loc=pass_loc)

    log("⏳ 等待跳转...")
    if wait_for_condition(lambda: is_logged_in(page), timeout=45, interval=1.0):
        wait_page_ready(page, timeout_ms=5_000)
        dismiss_not_now(page)
        ctx.notify("✅", "登录成功", page=page, shot_name="ok")
        return 0

    log("登录超时未跳转", logging.ERROR)
    ctx.notify(
        "❌",
        "登录失败（未跳转）",
        f"Title: {page.title()}\nURL: {get_current_url(page)}",
        page=page,
        shot_name="fail",
        with_cf=True,
    )
    return 1


def main() -> int:
    return run_site_task(SITE, "WISPBYTE", _run, default_login_url=LOGIN_URL)


if __name__ == "__main__":
    sys.exit(main())
