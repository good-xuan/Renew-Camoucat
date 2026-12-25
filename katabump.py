#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""KataBump 自动登录与服务器续期脚本。"""

from __future__ import annotations

import logging
import sys
import time
from enum import StrEnum
from typing import Any

from scripts.common import (
    PAGE_ERRORS,
    RetryableTaskError,
    SiteContext,
    TIMEOUT_ERRORS,
    append_cf_error,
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
from scripts.turnstile import (
    TurnstileStatus,
    has_turnstile,
    is_turnstile_load_error,
    solve_turnstile,
    wait_for_cf_challenge,
)

SITE = "katabump"
BASE_URL = "https://dashboard.katabump.com"


class ServerNavStatus(StrEnum):
    OK = "ok"
    WAIT = "wait"
    FAIL = "fail"


_IGNORED_ALERT_KEYWORDS = (
    "changing the server type",
    "更改服务器类型",
    "修改服务器类型",
    "reset your startup command",
    "启动命令和环境变量将重置",
)
_CANT_RENEW_KEYWORDS = (
    "can't renew",
    "cannot renew",
    "unable",
    "not yet",
    "未到",
    "还不能续期",
    "无法续期",
    "不能续期",
    "暂不能续期",
    "暂时无法续期",
)
_RENEWED_KEYWORDS = (
    "renewed",
    "success",
    "extended",
    "成功",
    "已续期",
)
_TS_REASON_MAP = {
    TurnstileStatus.LOAD_ERROR: "Turnstile 加载失败/被拦截",
    TurnstileStatus.NOT_RENDERED: "Turnstile 验证框未渲染（疑似网络超时）",
    TurnstileStatus.FAIL: "Turnstile 验证失败",
}


def js_fill_input(page: Any, selector: str, text: str) -> None:
    page.evaluate(
        """([sel, val]) => {
            const el = document.querySelector(sel);
            if (!el) return;
            const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
            setter ? setter.call(el, val) : (el.value = val);
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
        }""",
        [selector, text],
    )


def _is_ignored_alert(text: str) -> bool:
    low = text.lower()
    return any(kw in low for kw in _IGNORED_ALERT_KEYWORDS)


def _read_alerts(page: Any) -> list[str]:
    try:
        raw = (
            page.evaluate(
                """() =>
                Array.from(document.querySelectorAll('div.alert'))
                    .filter(el => {
                        const s = getComputedStyle(el);
                        if (s.display === 'none' || s.visibility === 'hidden' || parseFloat(s.opacity) === 0) {
                            return false;
                        }
                        return el.getClientRects().length > 0;
                    })
                    .map(el => (el.innerText || '').trim())
                    .filter(Boolean)
            """
            )
            or []
        )
    except PAGE_ERRORS:
        return []

    alerts: list[str] = []
    for txt in raw:
        norm = " ".join((txt or "").split())
        if norm and not _is_ignored_alert(norm):
            alerts.append(norm)
    return alerts


def _filter_new_alerts(cur_alerts: list[str], before_alerts: set[str]) -> list[str]:
    return [a for a in cur_alerts if a not in before_alerts]


def _is_logged_in(page: Any) -> bool:
    cur_url = get_current_url(page).split("?")[0].lower()
    title = get_title(page).lower()
    return cur_url.startswith(f"{BASE_URL.lower()}/dashboard") or "dashboard | katabump" in title


def _dismiss_cookie_banner(page: Any) -> None:
    try:
        btns = page.locator("button")
        for i in range(btns.count()):
            btn = btns.nth(i)
            try:
                if btn.is_visible() and (btn.inner_text() or "").strip().lower() in (
                    "accept",
                    "accept all",
                    "accept cookies",
                    "i accept",
                ):
                    btn.click()
                    time.sleep(0.5)
                    break
            except Exception:
                continue
    except PAGE_ERRORS:
        pass


def login(page: Any, ctx: SiteContext) -> tuple[bool, str]:
    login_url = f"{ctx.login_url.rstrip('/')}/auth/login"
    log(f"🌐 打开登录页面: {login_url}")
    try:
        page.goto(login_url, wait_until="domcontentloaded", timeout=60_000)
    except PAGE_ERRORS as exc:
        log(f"❌ 打开登录页失败: {exc}", logging.ERROR)
        save_screenshot(page, "login_load_fail.png")
        return False, append_cf_error(f"打开登录页失败: {str(exc)[:120]}", ctx.cf_errors)

    wait_page_ready(page)

    max_form_attempts = 2
    for form_attempt in range(1, max_form_attempts + 1):
        if form_attempt > 1:
            log(f"🔄 刷新登录页并重试（第 {form_attempt}/{max_form_attempts} 次）...")
            try:
                page.reload(wait_until="domcontentloaded", timeout=60_000)
            except Exception as exc:
                log(f"❌ 刷新登录页失败: {exc}", logging.ERROR)
                return False, append_cf_error(f"刷新登录页失败: {str(exc)[:120]}", ctx.cf_errors)
            wait_page_ready(page)

        wait_for_cf_challenge(
            page,
            lambda: ('name="email"' in get_page_source(page).lower()) or ('type="email"' in get_page_source(page).lower()),
            timeout=30,
            click_after=5,
            max_clicks=3,
            click_interval=8.0,
            parent_fallback=True,
        )

        email_loc = page.locator('input[type="email"], input[name="email"]').first
        try:
            email_loc.wait_for(state="visible", timeout=15_000)
        except TIMEOUT_ERRORS:
            log(f"❌ 页面未加载出登录表单 (URL: {get_current_url(page)}, Title: {get_title(page)})", logging.ERROR)
            save_screenshot(page, "login_load_fail.png")
            return False, append_cf_error(f"未加载登录表单 (Title: {get_title(page)})", ctx.cf_errors)

        _dismiss_cookie_banner(page)

        log("📧 填写账号密码...")
        js_fill_input(page, 'input[type="email"], input[name="email"]', ctx.email)
        time.sleep(1)
        js_fill_input(page, 'input[type="password"], input[name="password"]', ctx.password)
        time.sleep(3)

        log("⏳ 等待 Turnstile 验证框出现...")
        ts_found = False
        ts_load_err = False
        for sec in range(1, 11):
            if is_turnstile_load_error(page):
                ts_load_err = True
                log(f"❌ 第 {sec}s 检测到 Turnstile 无法加载", logging.ERROR)
                break
            if has_turnstile(page):
                ts_found = True
                log(f"✅ 检测到 Turnstile（{sec}s）")
                break
            time.sleep(1)

        if ts_load_err:
            if form_attempt < max_form_attempts:
                continue
            if not ctx.is_final_attempt:
                raise RetryableTaskError("Turnstile 加载失败/被拦截")
            save_screenshot(page, "login_turnstile_fail.png")
            return False, append_cf_error("Turnstile 加载失败/被拦截", ctx.cf_errors)

        if ts_found:
            ts_status = solve_turnstile(
                page,
                detect_timeout=0,
                render_wait_sec=12,
                render_check_after=2,
                max_attempts=12,
                max_clicks=6,
                poll_ticks_after_click=16,
                expand_first=True,
                parent_fallback=True,
            )
            if ts_status is not TurnstileStatus.OK:
                if ts_status in (TurnstileStatus.LOAD_ERROR, TurnstileStatus.NOT_RENDERED) and form_attempt < max_form_attempts:
                    continue
                reason = _TS_REASON_MAP.get(ts_status, "Turnstile 验证失败")
                if not ctx.is_final_attempt:
                    raise RetryableTaskError(reason)
                log(f"❌ 登录界面的 {reason}", logging.ERROR)
                save_screenshot(page, "login_turnstile_fail.png")
                return False, append_cf_error(reason, ctx.cf_errors)
        else:
            log("ℹ️ 未检测到 Turnstile")

        log("🖱️ 敲击回车提交表单...")
        pass_loc = page.locator('input[name="password"], input[type="password"]').first
        pass_loc.press("Enter")

        log("⏳ 等待登录跳转...")
        for _ in range(15):
            time.sleep(1)
            if _is_logged_in(page):
                log(f"✅ 登录成功！(URL: {get_current_url(page)}, Title: {get_title(page)})")
                return True, ""

        cur_url = get_current_url(page)
        cur_title = get_title(page)
        log(f"❌ 登录失败，页面未跳转。(URL: {cur_url}, Title: {cur_title})", logging.ERROR)
        save_screenshot(page, "login_failed.png")
        return False, append_cf_error(f"页面未跳转 (Title: {cur_title})", ctx.cf_errors)

    return False, append_cf_error("登录失败", ctx.cf_errors)


def _goto_server_detail(page: Any, ctx: SiteContext) -> ServerNavStatus:
    log("🖥️ 正在进入服务器续期页...")
    wait_page_ready(page)
    try:
        page.locator('div.alert, a[href*="/servers/edit"], table td a').first.wait_for(state="visible", timeout=8_000)
    except TIMEOUT_ERRORS:
        pass

    for alert_text in _read_alerts(page):
        if any(kw in alert_text.lower() for kw in _CANT_RENEW_KEYWORDS):
            log(f"ℹ️ 页面顶部提示: {alert_text}")
            if should_notify_skip():
                ctx.send_text("ℹ️", "未到续期时间", alert_text)
            else:
                log("ℹ️ TG_NOTIFY_ON_SKIP=false，跳过冷却期通知")
            return ServerNavStatus.WAIT

    selectors = (
        'a[href*="/servers/edit?id="]',
        'td a[href*="/servers/edit"]',
        'table a[href*="/servers/edit"]',
        "table td a",
    )
    see_link = None
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=8000)
            see_link = loc
            log(f"✅ 通过选择器找到链接: {sel}")
            break
        except PAGE_ERRORS:
            continue

    if see_link is None:
        log("⚠️ 选择器未命中，尝试文本匹配...", logging.WARNING)
        try:
            links = page.locator("a")
            for i in range(links.count()):
                a = links.nth(i)
                try:
                    if a.is_visible() and (a.inner_text() or "").strip().lower() in ("see", "查看"):
                        see_link = a
                        log("✅ 通过文本 'See/查看' 找到链接")
                        break
                except PAGE_ERRORS:
                    continue
        except Exception:
            pass

    if see_link is None:
        log(f"❌ 未找到 'See' 链接 (URL: {get_current_url(page)}, Title: {get_title(page)})", logging.ERROR)
        save_screenshot(page, "servers_page_fail.png")
        return ServerNavStatus.FAIL

    log("🖱️ 点击 'See' 进入服务器详情页...")
    see_link.click()
    wait_page_ready(page)
    try:
        page.locator('button[data-bs-target="#renew-modal"], button.btn.btn-outline-primary').first.wait_for(state="visible", timeout=10_000)
    except TIMEOUT_ERRORS:
        pass
    log(f"📄 当前页面: {get_current_url(page)}")
    return ServerNavStatus.OK


def _open_renew_modal(page: Any) -> bool:
    log("🔄 查找 Renew 按钮...")
    renew_btn = None
    for sel in ('button[data-bs-target="#renew-modal"]', "button.btn.btn-outline-primary"):
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=10_000)
            renew_btn = loc
            break
        except PAGE_ERRORS:
            continue

    if renew_btn is None:
        log("❌ 未找到 Renew 按钮", logging.ERROR)
        return False

    try:
        renew_btn.evaluate("el => el.scrollIntoView({ behavior: 'smooth', block: 'center' })")
    except PAGE_ERRORS:
        pass
    time.sleep(0.8)
    renew_btn.click()
    log("🖱️ 已点击 Renew 按钮，等待确认框...")

    try:
        page.locator("div.modal.show").first.wait_for(state="visible", timeout=10_000)
        log("✅ Renew 模态框已弹出")
        return True
    except Exception:
        log("⚠️ 模态框未弹出", logging.WARNING)
        save_screenshot(page, "renew_modal_fail.png")
        return False


def _submit_renew(
    page: Any,
    timeout: int = 60,
    before_alerts: set[str] | None = None,
) -> tuple[bool, list[str]]:
    baseline = before_alerts if before_alerts is not None else set(_read_alerts(page))

    log("🖱️ 点击模态框中的 Renew 按钮...")
    try:
        submit = page.locator("div.modal.show button.btn.btn-primary").first
        submit.wait_for(state="visible", timeout=10_000)
        if "verifying" not in (submit.inner_text() or "").lower():
            submit.click()
        else:
            log("⏳ 按钮已在验证中，跳过重复点击...")
    except Exception:
        page.evaluate(
            """() => {
            const m = document.querySelector('div.modal.show');
            if (!m) return;
            for (const b of m.querySelectorAll('button')) {
                const t = (b.textContent || '').trim().toLowerCase();
                if (/renew|续期/.test(t) && !t.includes('verifying')) {
                    b.click();
                    break;
                }
            }
        }"""
        )

    log(f"⏳ 等待验证与提交完成（最多 {timeout}s）...")
    last_btn_text = ""
    ts_hint_shown = False
    for sec in range(1, timeout + 1):
        time.sleep(1)

        new_alerts = _filter_new_alerts(_read_alerts(page), baseline)
        if new_alerts:
            log(f"✅ 检测到页面提示（{sec}s）")
            return True, new_alerts

        try:
            modal_open = bool(page.evaluate("() => document.querySelector('div.modal.show') !== null"))
        except Exception:
            modal_open = True
        if not modal_open:
            log(f"✅ Renew 模态框已关闭（{sec}s），等待结果提示...")
            wait_for_condition(lambda: bool(_filter_new_alerts(_read_alerts(page), baseline)), timeout=5, interval=0.5)
            return True, _filter_new_alerts(_read_alerts(page), baseline)

        if sec >= 5 and not ts_hint_shown:
            try:
                has_modal_ts = bool(
                    page.evaluate(
                        """() => {
                        const m = document.querySelector('div.modal.show');
                        return !!(m && m.querySelector('iframe[src*="challenges.cloudflare.com"]'));
                    }"""
                    )
                )
                if has_modal_ts:
                    log("ℹ️ 检测到模态框内存在 Turnstile iframe，等待其完成验证...")
                    ts_hint_shown = True
            except Exception:
                pass

        try:
            cur_text = (
                page.evaluate(
                    """() => {
                    const b = document.querySelector('div.modal.show button.btn.btn-primary');
                    return b ? (b.textContent || '').trim() : '';
                }"""
                )
                or ""
            )
        except Exception:
            cur_text = ""
        if cur_text and (cur_text != last_btn_text or sec % 5 == 0):
            log(f"   [{sec}s] 按钮状态: {cur_text}")
            last_btn_text = cur_text

    log("⚠️ 等待超时，模态框仍未关闭", logging.WARNING)
    return False, []


def _check_renew_result(
    page: Any,
    ctx: SiteContext,
    before_alerts: set[str] | None = None,
    detected_alerts: list[str] | None = None,
) -> None:
    log("📋 检查续期结果...")
    baseline = before_alerts or set()
    alerts = detected_alerts if detected_alerts else _filter_new_alerts(_read_alerts(page), baseline)
    if not alerts:
        wait_for_condition(lambda: bool(_filter_new_alerts(_read_alerts(page), baseline)), timeout=4, interval=0.5)
        alerts = _filter_new_alerts(_read_alerts(page), baseline)

    if alerts:
        alert_text = " | ".join(alerts)
        log(f"📩 有效页面提示: {alert_text}")
        low = alert_text.lower()
        if any(kw in low for kw in _CANT_RENEW_KEYWORDS):
            ctx.send_text("⏳", "未到续期时间", alert_text)
        elif any(kw in low for kw in _RENEWED_KEYWORDS):
            ctx.send_text("✅", "续期成功", alert_text)
        else:
            ctx.send_text("ℹ️", "续期操作已执行", alert_text)
    else:
        log("ℹ️ 未检测到续期相关的有效提示框（已保存截图 renew_result_check.png）")
        save_screenshot(page, "renew_result_check.png")
        ctx.send_text("ℹ️", "续期操作已执行", "未检测到明确提示")


def renew_server(page: Any, ctx: SiteContext) -> bool:
    status = _goto_server_detail(page, ctx)
    if status is ServerNavStatus.WAIT:
        return True
    if status is not ServerNavStatus.OK:
        ctx.send_text("❌", "续期失败", "未找到服务器详情入口")
        return False
    if not _open_renew_modal(page):
        ctx.send_text("❌", "续期失败", "未能打开续期确认弹窗")
        return False
    before_alerts = set(_read_alerts(page))
    submitted, new_alerts = _submit_renew(page, timeout=60, before_alerts=before_alerts)
    _check_renew_result(page, ctx, before_alerts=before_alerts, detected_alerts=new_alerts)
    return submitted


def _run(ctx: SiteContext, page: Any) -> int:
    ok, reason = login(page, ctx)
    if not ok:
        log("❌ 登录失败，终止后续续期操作。", logging.ERROR)
        ctx.send_text("❌", "登录失败", reason or "未知")
        return 1
    renew_ok = renew_server(page, ctx)
    log("✅ 脚本执行完毕。")
    return 0 if renew_ok else 1


def main() -> int:
    return run_site_task(
        SITE,
        "KATABUMP",
        _run,
        default_login_url=BASE_URL,
        notify_missing_creds=False,
    )


if __name__ == "__main__":
    sys.exit(main())
