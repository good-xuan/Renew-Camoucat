#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Lunes Betadash 自动登录保活脚本。"""

from __future__ import annotations

import logging
import re
import sys
from typing import Any

from scripts.common import (
    PAGE_ERRORS,
    RetryableTaskError,
    SiteContext,
    find_first_visible,
    get_body_text,
    get_current_url,
    log,
    run_site_task,
    wait_for_condition,
    wait_page_ready,
)
from scripts.turnstile import TurnstileStatus, solve_turnstile, wait_for_cf_challenge

SITE = "lunes"
DEFAULT_LOGIN_URL = "https://betadash.lunes.host/login"
NAV_TIMEOUT_MS = 60_000

HUMAN_CHECK_RE = re.compile(
    r"Verify you are human|需要验证|安全检查|review the security|Just a moment|Cloudflare|Turnstile",
    re.I,
)
LOGIN_URL_RE = re.compile(r"/login(?:\?|$|/)|/auth/login", re.I)
SUCCESS_RE = re.compile(
    r"Manage Servers|Create Server|Betadash|FREE SERVERS WILL BE DELETED|Dashboard|Announcements|Control Panel|Tap to open console|Logout|Sign out",
    re.I,
)
ERROR_TEXT_RE = re.compile(
    r"Complete the login verification|Invalid|incorrect|wrong|错误|失败|无效|不正确",
    re.I,
)

USER_SELECTORS = ('input[type="email"]', 'input[name="email"]', 'input[name="username"]', 'input[type="text"]')
PASS_SELECTORS = ('input[type="password"]', 'input[name="password"]')
LOGIN_BTN_KEYWORDS = ("sign in", "log in", "login", "登录")
_TS_REASON_MAP = {
    TurnstileStatus.LOAD_ERROR: "Turnstile 加载失败/被拦截",
    TurnstileStatus.NOT_RENDERED: "Turnstile 验证框未渲染",
    TurnstileStatus.FAIL: "Turnstile 未通过",
}
_RETRYABLE_TS = (TurnstileStatus.LOAD_ERROR, TurnstileStatus.NOT_RENDERED, TurnstileStatus.FAIL)


def find_login_button(page: Any) -> Any:
    btn = find_first_visible(page, ('button[type="submit"]',))
    if btn is not None:
        return btn
    try:
        btns = page.locator("button")
        for i in range(btns.count()):
            el = btns.nth(i)
            if not el.is_visible():
                continue
            if any(kw in (el.inner_text() or "").strip().lower() for kw in LOGIN_BTN_KEYWORDS):
                return el
    except PAGE_ERRORS:
        pass
    return None


def detect_error_message(page: Any, body_text: str) -> str:
    match = ERROR_TEXT_RE.search(body_text)
    if match:
        for line in body_text.splitlines():
            if ERROR_TEXT_RE.search(line) and len(line.strip()) > 1:
                return line.strip()[:200]
        return match.group(0)
    for sel in (".error-message", ".alert-error", ".text-danger", '[class*="error"]', '[class*="alert"]'):
        try:
            loc = page.locator(sel)
            for i in range(loc.count()):
                el = loc.nth(i)
                if el.is_visible():
                    txt = (el.inner_text() or "").strip()
                    if len(txt) > 1:
                        return txt[:200]
        except PAGE_ERRORS:
            continue
    return ""


def open_server_detail(page: Any) -> bool:
    """登录成功后尝试点击进入 Manage Server 详情页。"""
    selectors = (
        "xpath=//*[contains(translate(normalize-space(.), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'tap to open console')]/ancestor::*[self::a or self::button or @role='button' or contains(@class,'cursor-pointer')][1]",
        "xpath=//*[contains(translate(normalize-space(.), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz'), 'tap to open console')]",
        "a[href*='/server']",
    )
    for sel in selectors:
        try:
            loc = page.locator(sel)
            for i in range(loc.count()):
                el = loc.nth(i)
                if not el.is_visible():
                    continue
                el.scroll_into_view_if_needed(timeout=3000)
                try:
                    el.click(timeout=5000)
                except PAGE_ERRORS:
                    el.evaluate("node => node.click()")
                return wait_for_condition(
                    lambda: any(k in get_body_text(page) for k in ("NOW MANAGING", "Manage Server", "Head Home")),
                    timeout=8,
                    interval=0.5,
                )
        except PAGE_ERRORS:
            continue
    return False


def _run(ctx: SiteContext, page: Any) -> int:
    tag = str(ctx.attempt)

    def fail_or_retry(status: str, detail: str, shot_name: str, *, retryable: bool = False) -> int:
        if retryable and not ctx.is_final_attempt:
            raise RetryableTaskError(f"{status} | {detail}".strip(" |"))
        ctx.notify("❌", status, detail, page=page, shot_name=shot_name, with_cf=True)
        return 1

    log(f"🌐 打开: {ctx.login_url}")
    page.goto(ctx.login_url, wait_until="domcontentloaded", timeout=NAV_TIMEOUT_MS)
    wait_page_ready(page)

    if find_first_visible(page, USER_SELECTORS) is None and HUMAN_CHECK_RE.search(get_body_text(page)):
        def _cleared() -> bool:
            if find_first_visible(page, USER_SELECTORS) is not None:
                return True
            body = get_body_text(page).strip()
            return bool(body) and not HUMAN_CHECK_RE.search(body)

        if not wait_for_cf_challenge(page, _cleared, timeout=18, click_after=6, max_clicks=4, click_interval=6.0):
            return fail_or_retry("登录失败（整页人机验证未通过）", get_current_url(page), f"cf_{tag}", retryable=True)

    user_el = pass_el = None

    def _form_ready() -> bool:
        nonlocal user_el, pass_el
        user_el = find_first_visible(page, USER_SELECTORS)
        pass_el = find_first_visible(page, PASS_SELECTORS)
        return bool(user_el and pass_el)

    if not wait_for_condition(_form_ready, timeout=30, interval=0.5):
        return fail_or_retry("登录失败（未加载表单）", page.title(), f"load_{tag}", retryable=True)

    log("📧 填写邮箱和密码...")
    user_el.click()
    user_el.fill(ctx.email)
    pass_el.click()
    pass_el.fill(ctx.password)

    ts_status = solve_turnstile(
        page,
        detect_timeout=10,
        absent_result=TurnstileStatus.ABSENT,
        render_wait_sec=16,
        render_check_after=4,
        max_attempts=10,
        max_clicks=5,
        poll_ticks_after_click=16,
    )
    if ts_status in _TS_REASON_MAP:
        reason = _TS_REASON_MAP[ts_status]
        return fail_or_retry(
            f"登录失败（{reason}）",
            f"URL: {get_current_url(page)}",
            f"ts_{tag}",
            retryable=ts_status in _RETRYABLE_TS,
        )

    login_btn = find_login_button(page)
    if not login_btn:
        return fail_or_retry("登录失败（未找到登录按钮）", "", f"btn_{tag}", retryable=False)

    wait_for_condition(lambda: login_btn.is_enabled(), timeout=5, interval=0.3)

    old_url = get_current_url(page)
    log("🖱 提交登录...")
    login_btn.click()

    log("⏳ 等待跳转...")

    def _nav_done() -> bool:
        try:
            return get_current_url(page) != old_url and page.evaluate("() => document.readyState") == "complete"
        except PAGE_ERRORS:
            return False

    wait_for_condition(_nav_done, timeout=45, interval=0.5)
    wait_page_ready(page, timeout_ms=5_000)

    url = get_current_url(page)
    body_after = get_body_text(page)
    err_msg = detect_error_message(page, body_after)
    if err_msg and "verification" in err_msg.lower():
        return fail_or_retry("登录失败（验证未通过）", err_msg, f"err_{tag}", retryable=True)

    still_login = bool(LOGIN_URL_RE.search(url))
    if (not still_login and find_first_visible(page, PASS_SELECTORS) is None) or SUCCESS_RE.search(body_after):
        log("✅ 登录成功")
        detail_ok = open_server_detail(page)
        msg = "已进入详情页" if detail_ok else "登录成功（未确认进详情页）"
        ctx.notify("✅", "登录成功", msg, page=page, shot_name=f"ok_{tag}")
        return 0

    log("登录后未跳转且无明确成功标记", logging.WARNING)
    return fail_or_retry("登录失败", err_msg or f"URL: {url}", f"fail_{tag}", retryable=not err_msg)


def main() -> int:
    return run_site_task(
        SITE,
        "LUNES",
        _run,
        default_login_url=DEFAULT_LOGIN_URL,
        login_url_env="LUNES_LOGIN_URL",
        default_max_retries=2,
    )


if __name__ == "__main__":
    sys.exit(main())
