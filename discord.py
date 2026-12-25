#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Discord 自动登录保活脚本。"""

from __future__ import annotations

import sys
import time
from typing import Any

from scripts.common import (
    PAGE_ERRORS,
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

SITE = "discord"
DEFAULT_LOGIN_URL = "https://discord.com/login"


def is_logged_in(page: Any) -> bool:
    clean = get_current_url(page).split("?")[0].rstrip("/").lower()
    return "discord.com/channels" in clean or clean.endswith("/app")


def _detect_blocker(page: Any) -> tuple[str, str] | None:
    """检测常见的登录阻碍状态，返回 (status, shot_name) 或 None。"""
    try:
        frames = page.locator('iframe[src*="hcaptcha.com"]')
        for i in range(frames.count()):
            if frames.nth(i).is_visible(timeout=500):
                return ("登录失败（触发 hCaptcha 人机验证）", "captcha")
    except PAGE_ERRORS:
        pass

    try:
        mfa_input = page.locator(
            'input[autocomplete="one-time-code"], input[placeholder*="6-digit"], input[aria-label*="6-digit"]'
        ).first
        if mfa_input.count() > 0 and mfa_input.is_visible(timeout=500):
            return ("登录失败（需要 2FA 双重验证）", "2fa")
    except PAGE_ERRORS:
        pass

    body = get_body_text(page).lower()
    if "login or password is invalid" in body:
        return ("登录失败（账号或密码错误）", "invalid_cred")
    if "new login location" in body or "verify by email" in body or "check your email" in body:
        return ("登录失败（需要邮箱验证新登录地点）", "verify_email")
    if "two-factor authentication" in body or "enter discord auth/backup code" in body or "enter a 6-digit" in body:
        return ("登录失败（需要 2FA 双重验证）", "2fa")
    if "account has been disabled" in body or "suspended" in body:
        return ("登录失败（账号已被禁用或受限）", "disabled")
    if "are you human" in body or "verify you are human" in body:
        return ("登录失败（触发人机验证）", "captcha")
    return None


def _run(ctx: SiteContext, page: Any) -> int:
    log(f"🌐 打开: {ctx.login_url}")
    page.goto(ctx.login_url, wait_until="domcontentloaded", timeout=60_000)
    wait_page_ready(page)
    wait_for_condition(
        lambda: is_logged_in(page) or page.locator('input[name="email"], input[type="email"]').count() > 0,
        timeout=15,
        interval=0.5,
    )

    if is_logged_in(page):
        ctx.notify("✅", "登录成功（已保持登录）", page=page, shot_name="ok")
        return 0

    email_loc = page.locator('input[name="email"], input[type="email"]').first
    try:
        email_loc.wait_for(state="visible", timeout=25_000)
    except TIMEOUT_ERRORS:
        ctx.notify(
            "❌",
            "登录失败（未加载登录表单）",
            f"Title: {page.title()}\nURL: {get_current_url(page)}",
            page=page,
            shot_name="load_fail",
        )
        return 1

    log("📧 填写账号和密码...")
    email_loc.click()
    email_loc.fill(ctx.email)
    pass_loc = page.locator('input[name="password"], input[type="password"]').first
    pass_loc.click()
    pass_loc.fill(ctx.password)
    log("🖱 提交登录...")
    submit_form(page, pass_loc=pass_loc)

    log("⏳ 等待跳转或状态响应...")
    last_blocker = None
    for sec in range(1, 46):
        time.sleep(1)
        if is_logged_in(page):
            log(f"✅ 登录成功（{sec}s）")
            wait_page_ready(page, timeout_ms=5_000)
            ctx.notify("✅", "登录成功", page=page, shot_name="ok")
            return 0

        if sec >= 3:
            blocker = _detect_blocker(page)
            if blocker:
                last_blocker = blocker
                if blocker[1] in ("invalid_cred", "verify_email", "2fa", "disabled") or sec >= 12:
                    ctx.notify("❌", blocker[0], f"URL: {get_current_url(page)}", page=page, shot_name=blocker[1])
                    return 1

    if last_blocker:
        ctx.notify("❌", last_blocker[0], f"URL: {get_current_url(page)}", page=page, shot_name=last_blocker[1])
        return 1

    ctx.notify(
        "❌",
        "登录失败（未跳转）",
        f"Title: {page.title()}\nURL: {get_current_url(page)}",
        page=page,
        shot_name="fail",
    )
    return 1


def main() -> int:
    return run_site_task(
        SITE,
        "DISCORD",
        _run,
        default_login_url=DEFAULT_LOGIN_URL,
        login_url_env="DISCORD_LOGIN_URL",
        attach_cf=False,
    )


if __name__ == "__main__":
    sys.exit(main())
