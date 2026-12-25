#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享的 Cloudflare Turnstile 检测、展开、定位与点击模块。"""

from __future__ import annotations

import logging
import random
import time
from enum import StrEnum
from typing import Any, Callable, Sequence

from scripts.common import PAGE_ERRORS, get_body_text, js_eval, log


class TurnstileStatus(StrEnum):
    OK = "ok"
    LOAD_ERROR = "load_error"
    MISSING = "missing"
    ABSENT = "absent"
    NOT_RENDERED = "not_rendered"
    FAIL = "fail"


DEFAULT_CAPTCHA_SELECTORS: tuple[tuple[str, str], ...] = (
    ('iframe[src*="challenges.cloudflare.com"]', "iframe"),
    ("div.cf-turnstile", "container"),
    ("div.auth-captcha", "container"),
)

_TS_LEN_JS = """
const el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '').length : -1;
"""

_TS_TOKEN_JS = """
try {
    if (window.turnstile && window.turnstile.getResponse) {
        const t = window.turnstile.getResponse();
        if (t) return t;
    }
} catch (e) {}
const el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""

_TS_EXISTS_JS = """
return document.querySelector(
    'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'
) !== null;
"""

_EXPAND_TS_JS = """
const ts = document.querySelector('input[name="cf-turnstile-response"]');
if (!ts) return 'no-turnstile';
let el = ts;
for (let i = 0; i < 20 && (el = el.parentElement); i++) {
    const s = getComputedStyle(el);
    if ([s.overflow, s.overflowX, s.overflowY].includes('hidden')) {
        el.style.overflow = 'visible';
    }
}
document.querySelectorAll('iframe[src*="challenges.cloudflare.com"]').forEach(f => {
    Object.assign(f.style, {
        width: '300px', height: '65px', minWidth: '300px',
        visibility: 'visible', opacity: '1'
    });
});
return 'done';
"""

_PARENT_BOX_JS = """
(doScroll) => {
    function findShadowIframe(root) {
        const ifs = root.querySelectorAll('iframe[src*="challenges.cloudflare.com"]');
        for (const f of ifs) {
            const r = f.getBoundingClientRect();
            if (r.width > 50 && r.height > 20) return f;
        }
        for (const el of root.querySelectorAll('*')) {
            if (el.shadowRoot) {
                const hit = findShadowIframe(el.shadowRoot);
                if (hit) return hit;
            }
        }
        return null;
    }
    const iframeHit = findShadowIframe(document);
    if (iframeHit) {
        if (doScroll) iframeHit.scrollIntoView({ block: 'center' });
        const r = iframeHit.getBoundingClientRect();
        return { x: r.x, y: r.y, width: r.width, height: r.height, source: 'iframe' };
    }
    const el = document.querySelector('input[name="cf-turnstile-response"]');
    let cur = el ? el.parentElement : null;
    let wideFallback = null;
    while (cur && cur !== document.body) {
        const r = cur.getBoundingClientRect();
        if (r.width >= 150 && r.height >= 40 && r.height <= 160) {
            if (r.width <= 450) {
                if (doScroll) cur.scrollIntoView({ block: 'center' });
                const r2 = cur.getBoundingClientRect();
                return { x: r2.x, y: r2.y, width: r2.width, height: r2.height, source: 'container' };
            }
            if (!wideFallback) wideFallback = cur;
        }
        cur = cur.parentElement;
    }
    if (wideFallback) {
        if (doScroll) wideFallback.scrollIntoView({ block: 'center' });
        const r2 = wideFallback.getBoundingClientRect();
        return { x: r2.x, y: r2.y, width: r2.width, height: r2.height, source: 'wide_container' };
    }
    return null;
}
"""

_SHADOW_COORDS_JS = """
function findWidget(root) {
    const els = root.querySelectorAll(
        'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]'
    );
    for (let i = 0; i < els.length; i++) {
        const r = els[i].getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return els[i];
    }
    const all = root.querySelectorAll('*');
    for (let j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
            const f = findWidget(all[j].shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
function boxFromTokenInput() {
    const el = document.querySelector('input[name="cf-turnstile-response"]');
    let cur = el ? el.parentElement : null;
    for (let k = 0; k < 6 && cur; k++) {
        const r = cur.getBoundingClientRect();
        if (r.width > 100 && r.width < 600 && r.height > 30 && r.height < 140) return cur;
        cur = cur.parentElement;
    }
    return null;
}
const hit = findWidget(document) || boxFromTokenInput();
if (!hit) return null;
hit.scrollIntoView({ block: 'center' });
const hr = hit.getBoundingClientRect();
return { cx: Math.round(hr.x + 30), cy: Math.round(hr.y + hr.height / 2), w: Math.round(hr.width), h: Math.round(hr.height) };
"""

_DIAG_DOM_JS = """
const out = [];
const ifr = document.querySelectorAll('iframe');
out.push('top-doc iframes: ' + ifr.length);
for (let i = 0; i < ifr.length; i++) {
    const r = ifr[i].getBoundingClientRect();
    out.push('iframe w=' + Math.round(r.width) + ' h=' + Math.round(r.height) + ' src=' + (ifr[i].src || '').slice(0, 90));
}
const ts = document.querySelectorAll('[class*="turnstile"], [id*="turnstile"], input[name="cf-turnstile-response"]');
out.push('turnstile-ish elements: ' + ts.length);
for (let j = 0; j < ts.length; j++) {
    const rr = ts[j].getBoundingClientRect();
    const cls = (typeof ts[j].className === 'string') ? ts[j].className : (ts[j].getAttribute('class') || '');
    out.push(' - ' + ts[j].tagName + ' class=' + cls + ' w=' + Math.round(rr.width) + ' h=' + Math.round(rr.height));
}
out.push('window.turnstile=' + (typeof window.turnstile) + ' readyState=' + document.readyState);
return out.join('\\n');
"""


def get_turnstile_len(page: Any) -> int:
    try:
        return int(js_eval(page, _TS_LEN_JS, -1))
    except (ValueError, TypeError):
        return -1


def get_turnstile_token(page: Any) -> str:
    token = js_eval(page, _TS_TOKEN_JS, "")
    return token if isinstance(token, str) else ""


def has_turnstile(page: Any) -> bool:
    return bool(js_eval(page, _TS_EXISTS_JS, False))


def is_turnstile_load_error(page: Any) -> bool:
    lower = get_body_text(page).lower()
    return "couldn't load" in lower or "turn off blockers" in lower


def wait_turnstile_present(page: Any, timeout: int = 12) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if has_turnstile(page):
            return True
        time.sleep(1)
    return False


def expand_turnstile(page: Any, attempts: int = 3) -> None:
    for _ in range(attempts):
        js_eval(page, _EXPAND_TS_JS, None)
        time.sleep(0.5)


def diag_turnstile_dom(page: Any) -> None:
    snap = js_eval(page, _DIAG_DOM_JS, "")
    for line in str(snap).splitlines():
        log(f"   [diag] {line}", logging.DEBUG)


def find_captcha_box(
    page: Any,
    selectors: Sequence[tuple[str, str]] = DEFAULT_CAPTCHA_SELECTORS,
    scroll: bool = False,
    parent_fallback: bool = False,
) -> tuple[dict[str, float] | None, str]:
    """查找可见的 Turnstile iframe 或容器边界框，返回 (box, source)。"""
    for sel, source in selectors:
        try:
            loc = page.locator(sel)
            for i in range(loc.count()):
                el = loc.nth(i)
                try:
                    if scroll:
                        el.scroll_into_view_if_needed(timeout=3000)
                    box = el.bounding_box()
                    if box and box["width"] > 20 and box["height"] > 20:
                        return box, source
                except PAGE_ERRORS:
                    continue
        except PAGE_ERRORS:
            continue

    if parent_fallback:
        try:
            rect = page.evaluate(_PARENT_BOX_JS, scroll)
            if rect:
                src = str(rect.get("source") or "container")
                box = {k: rect[k] for k in ("x", "y", "width", "height")}
                return box, src
        except PAGE_ERRORS:
            pass

    return None, ""


def compute_captcha_click(box: dict[str, float], source: str, attempt: int = 1) -> tuple[float, float]:
    """根据容器类型与宽度计算 Turnstile 复选框点击坐标；宽容器在重试时轮换左对齐/居中位置。"""
    cy = box["y"] + box["height"] / 2
    if source == "iframe" or box["width"] <= 450:
        return box["x"] + 28, cy
    # 宽容器（如 1316x71 整行）可能是左对齐或居中对齐，轮换尝试避免每次点在同一处空白
    left_x = box["x"] + 28
    center_x = box["x"] + max(28, (box["width"] - 300) / 2 + 28)
    cx = left_x if (attempt % 2 == 1) else center_x
    return cx, cy


def click_captcha_box(
    page: Any,
    box: dict[str, float],
    source: str,
    label: str = "点击验证框",
    attempt: int = 1,
) -> None:
    """按 Turnstile 复选框位置计算并执行鼠标点击。"""
    cx, cy = compute_captcha_click(box, source, attempt=attempt)
    log(f"🖱️ {label} ({source}): click=({cx:.1f}, {cy:.1f})")
    log(f"   box={box}", logging.DEBUG)
    page.mouse.click(cx, cy)


def click_turnstile_shadow(page: Any, locate_timeout: int = 10) -> bool:
    """支持 Shadow DOM 穿透定位的点击方式。"""
    coords = None
    deadline = time.monotonic() + locate_timeout
    while time.monotonic() < deadline:
        coords = js_eval(page, _SHADOW_COORDS_JS, None)
        if coords:
            break
        time.sleep(1)

    if not coords:
        log("⚠️ 无法定位 Turnstile 坐标（设置 LOG_LEVEL=DEBUG 可查看 DOM 诊断）", logging.WARNING)
        diag_turnstile_dom(page)
        return False

    cx, cy = int(coords["cx"]), int(coords["cy"])
    log(f"🖱️ 点击 Turnstile ({cx}, {cy}, size={coords.get('w')}x{coords.get('h')})")
    try:
        page.mouse.click(cx, cy)
        return True
    except PAGE_ERRORS as exc:
        log(f"⚠️ 点击失败: {exc}", logging.WARNING)
        return False


def solve_turnstile(
    page: Any,
    *,
    detect_timeout: int = 20,
    absent_result: TurnstileStatus = TurnstileStatus.MISSING,
    render_wait_sec: int = 16,
    render_check_after: int = 4,
    max_attempts: int = 10,
    max_clicks: int = 5,
    poll_ticks_after_click: int = 16,
    expand_first: bool = False,
    parent_fallback: bool = False,
    selectors: Sequence[tuple[str, str]] = DEFAULT_CAPTCHA_SELECTORS,
    min_token_len: int = 20,
) -> TurnstileStatus:
    """统一处理表单内 Turnstile，返回 TurnstileStatus 枚举。"""
    log("🔍 等待 Cloudflare Turnstile 挂载...")

    if detect_timeout > 0:
        for sec in range(1, detect_timeout + 1):
            if is_turnstile_load_error(page):
                log(f"❌ 第 {sec}s 检测到 Turnstile 无法加载（疑似被拦截或网络失败）", logging.ERROR)
                return TurnstileStatus.LOAD_ERROR
            ts_len = get_turnstile_len(page)
            if ts_len > min_token_len:
                log(f"✅ Turnstile 已静默通过（{sec}s, len={ts_len}）")
                return TurnstileStatus.OK
            if ts_len >= 0 or has_turnstile(page):
                log(f"⏳ 检测到 Turnstile（{sec}s），等待自动验证及渲染...")
                break
            time.sleep(1)
        else:
            if absent_result is TurnstileStatus.ABSENT:
                log("ℹ️ 未检测到 Turnstile 组件，继续提交")
            else:
                log(f"❌ {detect_timeout}s 内未检测到 Turnstile 字段，停止盲目提交", logging.ERROR)
            return absent_result
    else:
        time.sleep(2)
        if is_turnstile_load_error(page):
            log("❌ 检测到 Turnstile 无法加载（疑似被拦截或网络失败）", logging.ERROR)
            return TurnstileStatus.LOAD_ERROR
        ts_len = get_turnstile_len(page)
        if ts_len > min_token_len:
            log(f"✅ Turnstile 已静默通过（len={ts_len}）")
            return TurnstileStatus.OK

    if expand_first:
        expand_turnstile(page)

    for sec in range(1, render_wait_sec + 1):
        if is_turnstile_load_error(page):
            log(f"❌ 第 {sec}s 等待渲染时检测到 Turnstile 无法加载", logging.ERROR)
            return TurnstileStatus.LOAD_ERROR
        ts_len = get_turnstile_len(page)
        if ts_len > min_token_len:
            log(f"✅ Turnstile 已自动通过（len={ts_len}）")
            return TurnstileStatus.OK
        if sec >= render_check_after:
            box, source = find_captcha_box(page, selectors=selectors, scroll=False, parent_fallback=parent_fallback)
            if box:
                log(f"📦 验证框已渲染（{sec}s, source={source}, size={box['width']:.0f}x{box['height']:.0f}）")
                break
        time.sleep(1)

    clicks = 0
    for _ in range(max_attempts):
        if clicks >= max_clicks:
            break
        if is_turnstile_load_error(page):
            log("❌ 点击阶段检测到 Turnstile 无法加载", logging.ERROR)
            return TurnstileStatus.LOAD_ERROR
        ts_len = get_turnstile_len(page)
        if ts_len > min_token_len:
            log(f"✅ Turnstile 已通过（len={ts_len}）")
            return TurnstileStatus.OK

        box, source = find_captcha_box(page, selectors=selectors, scroll=True, parent_fallback=parent_fallback)
        if not box:
            log("⏳ 验证框暂未撑开（height<=20），等待 1s 后重试...")
            time.sleep(1)
            continue

        clicks += 1
        click_captcha_box(page, box, source, label=f"第 {clicks} 次尝试点击 Turnstile", attempt=clicks)

        for _ in range(poll_ticks_after_click):
            time.sleep(0.5)
            if is_turnstile_load_error(page):
                log("❌ 点击后检测到 Turnstile 无法加载", logging.ERROR)
                return TurnstileStatus.LOAD_ERROR
            ts_len = get_turnstile_len(page)
            if ts_len > min_token_len:
                log(f"✅ Turnstile 通过（第 {clicks} 次尝试, len={ts_len}）")
                return TurnstileStatus.OK

        log(f"⚠️ 第 {clicks} 次未通过，重试...", logging.WARNING)

    if clicks == 0:
        log("❌ Turnstile 验证框始终未渲染（height<=20），疑似网络超时", logging.ERROR)
        return TurnstileStatus.NOT_RENDERED

    log(f"❌ Turnstile {clicks} 次均失败（最终 token len={get_turnstile_len(page)}）", logging.ERROR)
    return TurnstileStatus.FAIL


def solve_turnstile_shadow(
    page: Any,
    timeout: int = 90,
    tag: str = "Turnstile",
    first_wait: int = 6,
) -> bool:
    """面向 Shadow DOM 嵌套场景（如弹窗 Turnstile）的周期性点击求解器。"""
    log(f"🛡️ 处理 {tag} 验证...")
    if get_turnstile_token(page):
        log(f"✅ {tag} 已静默通过")
        return True

    deadline = time.monotonic() + timeout
    next_click = time.monotonic() + first_wait
    clicks = 0
    while time.monotonic() < deadline:
        if is_turnstile_load_error(page):
            log(f"❌ {tag} 加载失败（疑似被拦截或网络错误）", logging.ERROR)
            return False
        if get_turnstile_token(page):
            log(f"✅ {tag} 已通过（已获取 token）")
            return True
        if time.monotonic() >= next_click:
            clicks += 1
            log(f"🖱️ 第 {clicks} 次点击 {tag} 验证框...")
            click_turnstile_shadow(page)
            next_click = time.monotonic() + 10 + random.uniform(0, 3)
        time.sleep(1.5)

    ok = bool(get_turnstile_token(page))
    log(f"{'✅' if ok else '❌'} {tag}{'已通过' if ok else '未通过'}", logging.INFO if ok else logging.ERROR)
    return ok


def wait_for_cf_challenge(
    page: Any,
    is_cleared: Callable[[], bool],
    *,
    timeout: int = 30,
    click_after: int = 5,
    max_clicks: int = 3,
    click_interval: float = 8.0,
    selectors: Sequence[tuple[str, str]] = DEFAULT_CAPTCHA_SELECTORS,
    parent_fallback: bool = False,
) -> bool:
    """等待并按需点击整页 Cloudflare 人机验证。"""
    log("⏳ 等待整页 Cloudflare 验证通过...")
    last_click_at = 0.0
    clicks = 0

    for sec in range(1, timeout + 1):
        if is_cleared():
            log(f"✅ 整页验证已通过（{sec}s）")
            return True

        now = time.monotonic()
        if sec >= click_after and clicks < max_clicks and (now - last_click_at) >= click_interval:
            box, source = find_captcha_box(page, selectors=selectors, scroll=True, parent_fallback=parent_fallback)
            if box:
                clicks += 1
                last_click_at = now
                click_captcha_box(page, box, source, label=f"第 {clicks} 次点击整页 CF 验证", attempt=clicks)

        time.sleep(1)

    cleared = is_cleared()
    if not cleared:
        log("⚠️ 整页 Cloudflare 验证可能未通过", logging.WARNING)
    return cleared
