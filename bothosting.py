#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bot-hosting 自动登录与免费计划续期脚本。"""

from __future__ import annotations

import logging
import re
import sys
import time
from typing import Any

from scripts.common import (
    PAGE_ERRORS,
    RetryableTaskError,
    SiteContext,
    TIMEOUT_ERRORS,
    append_cf_error,
    get_body_text,
    get_current_url,
    get_page_source,
    get_title,
    log,
    run_site_task,
    save_screenshot,
    should_notify_skip,
    wait_for_condition,
    wait_page_ready,
)
from scripts.turnstile import solve_turnstile_shadow, wait_turnstile_present

SITE = "bot-hosting"
BASE_URL = "https://bot-hosting.net"
DATE_RE = r"(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})"
COOLDOWN_RE = re.compile(r"(?:Renewal cooldown|Renew in)\s+(\d{1,2}:\d{2}:\d{2})", re.I)
LOGIN_ERR_RE = re.compile(
    r"(wrong[^\n]{0,80}|invalid[^\n]{0,80}|incorrect[^\n]{0,80}|captcha[^\n]{0,80}|too many[^\n]{0,80})",
    re.I,
)
FATAL_LOGIN_ERR_RE = re.compile(
    r"(wrong\s+(?:email|password|credentials)|invalid\s+(?:email|password|credentials)|incorrect\s+(?:email|password|credentials))",
    re.I,
)


def _set_input_exact(page: Any, loc: Any, value: str, name: str) -> None:
    """精确写入输入框；若 Camoucat 输入后长度或内容不一致，用原生 setter 兜底并触发事件。"""
    loc.click()
    loc.fill("")
    loc.fill(value)
    cur = loc.input_value()
    if cur == value:
        return

    diff_idx = next(
        (i for i, (a, b) in enumerate(zip(cur, value)) if a != b),
        min(len(cur), len(value)),
    )
    log(
        f"[diag] {name} fill 不一致: dom={len(cur)} vs env={len(value)}, first_diff_idx={diff_idx}",
        logging.WARNING,
    )
    page.evaluate(
        """([el, val]) => {
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            setter.call(el, val);
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }""",
        [loc.element_handle(), value],
    )
    after = loc.input_value()
    log(f"[diag] {name} setter 修正后: match={after == value} (dom={len(after)}, env={len(value)})")


def _extract_login_error(text: str) -> str:
    clean = " ".join((text or "").split())
    match = LOGIN_ERR_RE.search(clean)
    if match:
        return match.group(1).strip()
    return clean[-200:] if len(clean) > 200 else clean


def format_notification(status: str, extra: str = "", error: str = "", expiry_date: str = "") -> str:
    parts = [status]
    if expiry_date:
        parts.append(f"📅 到期时间: {expiry_date}")
    if extra:
        parts.append(extra)
    if error:
        parts.append(f"⚠️ 错误信息: {error}")
    return "\n".join(parts)


def format_countdown(countdown_str: str) -> str:
    try:
        h, m, _ = countdown_str.split(":")
        h_int, m_int = int(h), int(m)
        return f"{h_int}h{m_int}min" if h_int > 0 else f"{m_int}min"
    except ValueError:
        return countdown_str


def normalize_date(date_str: str) -> str:
    parts = date_str.split("/")
    if len(parts) == 3:
        if len(parts[2]) == 4:  # MM/DD/YYYY
            return f"{parts[2]}/{int(parts[0]):02d}/{int(parts[1]):02d}"
        if len(parts[0]) == 4:  # YYYY/MM/DD
            return f"{parts[0]}/{int(parts[1]):02d}/{int(parts[2]):02d}"
    return date_str


def extract_expiry_date(text: str) -> str | None:
    for pattern in (r"[Ee]xpires\s*[:\-]?\s*" + DATE_RE, DATE_RE):
        match = re.search(pattern, text)
        if match:
            return normalize_date(match.group(1))
    return None


def get_expiry_from_dom(page: Any) -> str | None:
    for selector in ("span.st-meta", ".st-meta", '[class*="st-meta"]'):
        try:
            loc = page.locator(selector).first
            if loc.count() > 0:
                txt = (loc.inner_text() or "").strip()
                match = re.search(DATE_RE, txt)
                if match:
                    return normalize_date(match.group(1))
        except PAGE_ERRORS:
            pass
    return None


def _get_expiry(page: Any, body_text: str, html_source: str) -> str | None:
    """优先从 DOM 与可见正文提取到期日期，最后才回退到原始 HTML 源码。"""
    return get_expiry_from_dom(page) or extract_expiry_date(body_text) or extract_expiry_date(html_source)


def find_outer_renew_button(page: Any) -> tuple[Any, str, str | None]:
    """返回 (locator, button_text, countdown_text) 元组。"""
    selectors = (
        'button:has-text("Renew free plan")',
        "button.btn.btn-primary.btn-sm",
        '[class*="btn btn-primary btn-sm"]',
    )
    for sel in selectors:
        try:
            loc = page.locator(sel)
            for i in range(loc.count()):
                el = loc.nth(i)
                try:
                    if not el.is_visible():
                        continue
                    txt = (el.inner_text() or "").strip()
                    match = COOLDOWN_RE.search(txt)
                    if match:
                        return None, txt, match.group(1)
                    if "Renew" in txt:
                        return el, txt, None
                except PAGE_ERRORS:
                    continue
        except PAGE_ERRORS:
            continue
    return None, "", None


def _login(page: Any, ctx: SiteContext) -> tuple[bool, str, bool]:
    """返回 (ok, error_msg, retryable)。"""
    try:
        base = ctx.login_url.rstrip("/")
        log(f"🌐 访问 {base}/login")
        page.goto(f"{base}/login", wait_until="domcontentloaded", timeout=60_000)
        wait_page_ready(page)

        email_loc = page.locator('input[type="email"]').first
        pass_loc = page.locator('input[type="password"]').first
        continue_btn = page.locator('button[type="submit"]').first

        if email_loc.count() > 0 and email_loc.is_visible():
            log("📧 填写邮箱...")
            _set_input_exact(page, email_loc, ctx.email, "email")

        if pass_loc.count() == 0 or not pass_loc.is_visible():
            continue_btn.wait_for(state="visible", timeout=15_000)
            continue_btn.click()

        email_loc.wait_for(state="visible", timeout=20_000)
        if (email_loc.input_value() or "") != ctx.email:
            log("📧 填写邮箱...")
            _set_input_exact(page, email_loc, ctx.email, "email")

        pass_loc.wait_for(state="visible", timeout=20_000)
        log(f"🔑 填写密码... (pw_len={len(ctx.password)})")
        _set_input_exact(page, pass_loc, ctx.password, "password")

        if wait_turnstile_present(page):
            if not solve_turnstile_shadow(page, timeout=90, tag="登录 Turnstile", first_wait=6):
                log("⚠️ 登录界面的 Turnstile 验证未通过，继续尝试提交...", logging.WARNING)
        else:
            log("ℹ️ 未检测到 Turnstile")

        submit_btn = page.locator('button[type="submit"]').first
        wait_for_condition(lambda: submit_btn.is_enabled(), timeout=5, interval=0.3)
        time.sleep(0.8)
        dom_email = email_loc.input_value()
        dom_pw = pass_loc.input_value()
        log(
            f"[diag] email_match={dom_email == ctx.email} (dom={len(dom_email)}, env={len(ctx.email)}) | "
            f"pw_match={dom_pw == ctx.password} (dom={len(dom_pw)}, env={len(ctx.password)})"
        )
        save_screenshot(page, "bot_before_submit.png")
        submit_btn.click()
        log("🖱️ 提交登录按钮")

        # 等待离开 /login 或页面出现明确错误提示，避免提前 goto /dash/billings 掩盖真实错误
        detected_err = ""

        def _login_settled() -> bool:
            nonlocal detected_err
            if "/login" not in get_current_url(page):
                return True
            err = _extract_login_error(get_body_text(page))
            if err and LOGIN_ERR_RE.search(err):
                detected_err = err
                return True
            return False

        wait_for_condition(_login_settled, timeout=25, interval=0.5)
        post_login_url = get_current_url(page)
        left_login = "/login" not in post_login_url
        log(f"🔎 提交后 URL: {post_login_url} (left_login={left_login})")
        if not left_login:
            err_hint = detected_err or _extract_login_error(get_body_text(page))
            log(f"❌ 提交登录后仍停留在登录页，错误提示: {err_hint}", logging.ERROR)
            save_screenshot(page, "bot_login_stuck.png")
            retryable = not bool(FATAL_LOGIN_ERR_RE.search(err_hint))
            return False, err_hint or "仍停留在登录页", retryable

        wait_page_ready(page, timeout_ms=10_000)

        page.goto(f"{base}/dash/billings", wait_until="domcontentloaded", timeout=60_000)
        wait_page_ready(page)
        current_url = get_current_url(page)
        log(f"📝 当前URL: {current_url}, Title: {get_title(page)}")

        if "/dash/billings" in current_url and "/login" not in current_url and "error=" not in current_url:
            log("✅ Password 登录成功，当前已到达账单页")
            return True, "", False

        save_screenshot(page, "bot_login_fail.png")
        log(f"❌ Password 登录后仍未到达账单页，当前URL: {current_url}", logging.ERROR)
        return False, "Password 登录后未到达账单页", True
    except PAGE_ERRORS as exc:
        log(f"❌ Password 登录过程异常: {type(exc).__name__}: {str(exc)[:150]}", logging.ERROR)
        return False, f"Password 登录异常: {type(exc).__name__}", True


def _execute_renew(page: Any, ctx: SiteContext, outer_btn: Any, current_expiry: str | None) -> int:
    log("🔄 点击外部续期按钮，等待验证窗口...")
    try:
        time.sleep(2)
        outer_btn.click()
        time.sleep(10)
        try:
            page.locator('div[role="dialog"]').first.wait_for(state="visible", timeout=15_000)
        except PAGE_ERRORS:
            pass
    except PAGE_ERRORS as exc:
        log(f"❌ 点击外部按钮失败: {exc}", logging.ERROR)
        ctx.send_text("ℹ️", "续期通知", format_notification("❌ 续期失败", error="点击外部续期按钮出错"))
        return 1

    if wait_turnstile_present(page):
        if not solve_turnstile_shadow(page, timeout=90, tag="弹窗 Turnstile", first_wait=6):
            if not ctx.is_final_attempt:
                raise RetryableTaskError("弹窗 Turnstile 验证未通过")
            log("❌ Turnstile 验证最终未通过，脚本退出", logging.ERROR)
            ctx.send_text(
                "ℹ️",
                "续期通知",
                format_notification("❌ 续期失败", error=append_cf_error("Turnstile 验证未通过", ctx.cf_errors)),
            )
            return 1
    else:
        log("ℹ️ 未检测到 Turnstile")

    log("⏳ 等待续期按钮可用并点击...")
    try:
        modal_btn = page.locator('div[role="dialog"] button.btn-primary').first
        modal_btn.wait_for(state="visible", timeout=10_000)
        wait_for_condition(lambda: modal_btn.is_enabled(), timeout=8, interval=0.5)
        log(f"🖱️ 准备点击弹窗按钮: {(modal_btn.inner_text() or '').strip()!r}")
        modal_btn.click()
        log("✅ 已点击续期按钮")
    except PAGE_ERRORS as exc:
        log(f"⚠️ 续期按钮点击失败: {exc}", logging.WARNING)

    modal_closed = False
    for sec in range(1, 21):
        time.sleep(1)
        try:
            dialog = page.locator('div[role="dialog"]')
            if dialog.count() == 0 or not dialog.first.is_visible():
                modal_closed = True
                log(f"✅ 续期弹窗已关闭（{sec}s）")
                break
        except PAGE_ERRORS:
            modal_closed = True
            break

    if not modal_closed:
        try:
            dialog_txt = (page.locator('div[role="dialog"]').first.inner_text() or "").strip()
            log(f"⚠️ 弹窗 20s 后仍未关闭，内容: {dialog_txt[:200]}", logging.WARNING)
        except PAGE_ERRORS:
            pass

    save_screenshot(page, "bot_after_click.png")

    page.reload(wait_until="domcontentloaded", timeout=60_000)
    log("⏳ 等待新的过期时间...")
    wait_page_ready(page)
    try:
        page.locator('span.st-meta, button:has-text("Renew"), button:has-text("cooldown")').first.wait_for(
            state="visible", timeout=15_000
        )
    except PAGE_ERRORS:
        pass

    new_body = get_body_text(page)
    new_source = get_page_source(page)
    new_expiry = _get_expiry(page, new_body, new_source)
    log(f"🔎 到期日期对比: 原={current_expiry} -> 新={new_expiry}")

    save_screenshot(page, "bot_after_reload.png")

    new_match = COOLDOWN_RE.search(new_body + "\n" + new_source)
    if new_match:
        new_countdown = new_match.group(1)
        log(f"✅ 续期成功！新的倒计时: {new_countdown}")
        if new_expiry:
            log(f"📅 新的到期日期: {new_expiry}")
        ctx.send_text(
            "ℹ️",
            "续期通知",
            format_notification(
                "✅ 续期成功",
                extra=f"⏱️ 可续期时间: {format_countdown(new_countdown)}后",
                expiry_date=new_expiry or "（未获取到）",
            ),
        )
        return 0

    if new_expiry and new_expiry != current_expiry:
        log(f"✅ 续期成功，到期日期已更新为: {new_expiry}")
        ctx.send_text(
            "ℹ️",
            "续期通知",
            format_notification("✅ 续期成功", extra="到期日期已更新", expiry_date=new_expiry),
        )
        return 0

    log("⚠️ 续期结果未知，到期日期未变化，请手动检查", logging.WARNING)
    ctx.send_text(
        "ℹ️",
        "续期通知",
        format_notification(
            "⚠️ 续期可能未成功",
            extra="请登录后台检查",
            expiry_date=current_expiry or "（未获取到）",
        ),
    )
    return 1


def _run(ctx: SiteContext, page: Any) -> int:
    ok, login_err, retryable = _login(page, ctx)
    if not ok:
        if retryable and not ctx.is_final_attempt:
            raise RetryableTaskError(login_err or "Password 登录未到达账单页")
        ctx.send_text(
            "ℹ️",
            "续期通知",
            format_notification("❌ 登录失败", error=append_cf_error(login_err or "Password 登录失败", ctx.cf_errors)),
        )
        return 1

    try:
        page.locator('span.st-meta, button:has-text("Renew"), button:has-text("cooldown")').first.wait_for(state="visible", timeout=10_000)
    except TIMEOUT_ERRORS:
        pass
    current_expiry = _get_expiry(page, get_body_text(page), get_page_source(page))
    if current_expiry:
        log(f"📅 当前到期日期: {current_expiry}")
    else:
        log("⚠️ 未能提取当前到期日期", logging.WARNING)

    outer_btn, btn_text, countdown_text = find_outer_renew_button(page)
    if outer_btn is not None:
        log(f"✅ 续期按钮可用: '{btn_text}'")
        rc = _execute_renew(page, ctx, outer_btn, current_expiry)
        log("🏁 脚本执行完毕")
        return rc

    if countdown_text:
        friendly = format_countdown(countdown_text)
        log(f"⏳ 未到续期时间，倒计时: {countdown_text} ({friendly})")
        if should_notify_skip():
            ctx.send_text(
                "ℹ️",
                "续期通知",
                format_notification(
                    "⏳ 未到续期时间",
                    extra=f"⏱️ 可续期时间: {friendly}后",
                    expiry_date=current_expiry or "（未获取到）",
                ),
            )
        else:
            log("ℹ️ TG_NOTIFY_ON_SKIP=false，跳过冷却期通知")
        log("🏁 脚本执行完毕")
        return 0

    log("ℹ️ 未找到续期按钮或倒计时，状态未知", logging.WARNING)
    ctx.send_text(
        "ℹ️",
        "续期通知",
        format_notification(
            "⚠️ 续期状态未知",
            extra="未找到续期按钮或倒计时，请手动检查",
            expiry_date=current_expiry or "（未获取到）",
        ),
    )
    return 1


def main() -> int:
    return run_site_task(
        SITE,
        "BOTHOSTING",
        _run,
        default_login_url=BASE_URL,
        notify_missing_creds=False,
    )


if __name__ == "__main__":
    sys.exit(main())
