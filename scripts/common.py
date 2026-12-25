#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享工具模块：logging、环境变量、脱敏、代理、Telegram 通知、页面辅助与任务启动器。"""

from __future__ import annotations

import logging
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo

import requests

BJ_TZ = ZoneInfo("Asia/Shanghai")
DEFAULT_PROXY_SERVER = "http://127.0.0.1:10809"
ARTIFACTS_DIR = Path(".artifacts")
_TRUTHY = frozenset({"1", "true", "yes", "on"})


class RetryableTaskError(RuntimeError):
    """可恢复的任务异常（如代理抖动、页面超时或 CF 临时失败），触发 run_site_task 重试。"""


class _BeijingFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=BJ_TZ)
        if datefmt:
            return dt.strftime(datefmt)
        return dt.strftime("%Y-%m-%d %H:%M:%S %Z")


def _setup_logger() -> logging.Logger:
    lgr = logging.getLogger("renew_camoucat")
    if not lgr.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(_BeijingFormatter("[%(asctime)s] %(levelname)s %(message)s"))
        lgr.addHandler(handler)
        lgr.propagate = False
    level_name = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
    lgr.setLevel(getattr(logging, level_name, logging.INFO))
    return lgr


logger = _setup_logger()


def log(msg: str, level: int = logging.INFO) -> None:
    logger.log(level, msg)


try:
    from playwright.sync_api import Error as _PlaywrightError
    from playwright.sync_api import TimeoutError as _PlaywrightTimeoutError

    PAGE_ERRORS: tuple[type[BaseException], ...] = (
        _PlaywrightTimeoutError,
        _PlaywrightError,
        TimeoutError,
        OSError,
        RuntimeError,
    )
    TIMEOUT_ERRORS: tuple[type[BaseException], ...] = (_PlaywrightTimeoutError, TimeoutError)
except ImportError:
    PAGE_ERRORS = (TimeoutError, OSError, RuntimeError)
    TIMEOUT_ERRORS = (TimeoutError,)


def wait_for_condition(
    predicate: Callable[[], bool],
    *,
    timeout: float,
    interval: float = 0.5,
) -> bool:
    """轮询条件直到为真或超时，替代盲目 time.sleep()。"""
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(min(interval, max(0.05, deadline - time.monotonic())))


def wait_page_ready(page: Any, timeout_ms: int = 10_000) -> None:
    """尽量等待页面进入稳定状态（DOM 就绪 + 尽力等待 load），超时不抛出异常。"""
    for state in ("domcontentloaded", "load"):
        try:
            page.wait_for_load_state(state, timeout=timeout_ms)
        except TIMEOUT_ERRORS:
            break
        except PAGE_ERRORS:
            break


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUTHY


def now_str() -> str:
    return datetime.now(BJ_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


def mask_email(email: str) -> str:
    if not email:
        return "未配置"
    if "@" not in email:
        return f"{email[:2]}****" if len(email) > 2 else "****"
    name, domain = email.split("@", 1)
    if len(name) > 4:
        return f"{name[:2]}****{name[-2:]}@{domain}"
    return f"{name[0]}***@{domain}" if len(name) > 1 else f"***@{domain}"


def should_notify_skip() -> bool:
    """控制“未到续期时间”等跳过状态是否发送 Telegram 通知。"""
    return env_bool("TG_NOTIFY_ON_SKIP", default=True)


def get_active_proxy() -> str:
    if not env_bool("IS_PROXY", default=False):
        return ""
    return os.environ.get("PROXY_SERVER", "").strip() or DEFAULT_PROXY_SERVER


@dataclass(frozen=True)
class SiteContext:
    """单个站点任务运行时的不可变上下文。"""

    site: str
    email: str
    password: str
    login_url: str
    proxy_url: str
    cf_errors: list[str]
    attempt: int = 1
    max_attempts: int = 1

    @property
    def is_final_attempt(self) -> bool:
        return self.attempt >= self.max_attempts

    def notify(
        self,
        icon: str,
        status: str,
        detail: str = "",
        *,
        page: Any = None,
        shot_name: str = "result",
        log_icon: str | None = None,
        with_cf: bool = False,
    ) -> bool:
        return notify_with_shot(
            self.site,
            self.site,
            icon,
            status,
            detail=detail,
            account=self.email,
            page=page,
            cf_errors=self.cf_errors if with_cf else None,
            shot_name=shot_name,
            log_icon=log_icon,
        )

    def send_text(self, icon: str, status: str, detail: str = "") -> bool:
        return send_tg(self.site, icon, status, detail=detail, account=self.email)


def run_site_task(
    site: str,
    env_prefix: str,
    runner: Callable[[SiteContext, Any], int],
    *,
    default_login_url: str = "",
    login_url_env: str = "",
    attach_cf: bool = True,
    notify_missing_creds: bool = True,
    max_retries: int | None = None,
    default_max_retries: int = 1,
    retry_delay: float = 5.0,
) -> int:
    """统一的任务启动骨架：读环境变量 -> 校验凭据 -> 挂载代理与 CF 监听 -> 启动浏览器 -> 可恢复错误重试 -> 异常兜底通知。"""
    from scripts.browser import mask_proxy, open_browser_page

    email = os.environ.get(f"{env_prefix}_EMAIL", "").strip()
    password = os.environ.get(f"{env_prefix}_PASSWORD", "")
    login_url = (
        (os.environ.get(login_url_env, "").strip() or default_login_url)
        if login_url_env
        else default_login_url
    )

    if not email or not password:
        msg = f"{env_prefix}_EMAIL 或 {env_prefix}_PASSWORD 未设置"
        log(f"❌ {msg}", logging.ERROR)
        if notify_missing_creds:
            send_tg(site, "❌", "登录失败（未配置账号密码）", detail=msg, account=email)
        return 1

    if max_retries is None:
        raw_retries = os.environ.get("TASK_MAX_RETRIES", "").strip()
        if not raw_retries:
            max_retries = max(0, default_max_retries)
        else:
            try:
                max_retries = max(0, int(raw_retries))
            except ValueError:
                log(f"⚠️ TASK_MAX_RETRIES={raw_retries!r} 无效，回退为 {default_max_retries}", logging.WARNING)
                max_retries = max(0, default_max_retries)

    proxy_url = get_active_proxy()
    if proxy_url:
        log(f"🔗 挂载代理: {mask_proxy(proxy_url)}")
    else:
        log("🌐 未使用代理，直连访问")

    total_attempts = max_retries + 1
    last_err = ""
    for attempt in range(1, total_attempts + 1):
        if attempt > 1:
            log(f"🔄 [{site}] 第 {attempt - 1}/{max_retries} 次重试（等待 {retry_delay:.0f}s）...")
            time.sleep(retry_delay)

        ctx = SiteContext(
            site=site,
            email=email,
            password=password,
            login_url=login_url,
            proxy_url=proxy_url,
            cf_errors=[],
            attempt=attempt,
            max_attempts=total_attempts,
        )

        log(f"🚀 [{site}] 启动 Camoucat (Firefox)（第 {attempt}/{total_attempts} 次）...")
        try:
            with open_browser_page(proxy_url=proxy_url) as (_, page):
                if attach_cf:
                    attach_cf_debug_logs(page, ctx.cf_errors)
                return runner(ctx, page)
        except (RetryableTaskError, *PAGE_ERRORS) as exc:
            last_err = append_cf_error(str(exc)[:200], ctx.cf_errors) if attach_cf else str(exc)[:200]
            if attempt < total_attempts:
                log(f"⚠️ 检测到可恢复异常: {exc}，准备重试...", logging.WARNING)
                continue
            log(f"💥 运行异常（已达最大重试次数）: {exc}", logging.ERROR)
            ctx.send_text("❌", "运行异常", last_err)
            return 1
        except Exception as exc:
            err_text = append_cf_error(str(exc)[:200], ctx.cf_errors) if attach_cf else str(exc)[:200]
            log(f"💥 运行异常: {exc}", logging.ERROR)
            ctx.send_text("❌", "运行异常", err_text)
            return 1

    return 1

def send_tg(
    site: str,
    icon: str,
    status: str,
    detail: str = "",
    account: str = "",
    screenshot_path: str | None = None,
) -> bool:
    token = os.environ.get("TG_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TG_CHAT_ID", "").strip()
    if not token or not chat_id:
        log("⚠️ Telegram 未配置，跳过通知", logging.WARNING)
        return False

    lines = [f"🌐 {site} 通知", "", f"{icon} {status}"]
    if account:
        lines.append(f"👤 账号: {mask_email(account)}")
    lines.append(f"⏱ 时间: {now_str()}")
    if detail:
        lines.append(f"📝 {detail}")
    text = "\n".join(lines)

    tg_use_proxy = env_bool("TG_USE_PROXY", default=False)
    proxy_url = get_active_proxy() if tg_use_proxy else ""
    proxies = {"http": proxy_url, "https": proxy_url} if proxy_url else None

    try:
        if screenshot_path and Path(screenshot_path).is_file():
            caption = text if len(text) <= 900 else text[:897] + "..."
            with open(screenshot_path, "rb") as fp:
                resp = requests.post(
                    f"https://api.telegram.org/bot{token}/sendPhoto",
                    data={"chat_id": chat_id, "caption": caption},
                    files={"photo": ("result.png", fp, "image/png")},
                    proxies=proxies,
                    timeout=15,
                )
        else:
            resp = requests.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text},
                proxies=proxies,
                timeout=10,
            )
        resp.raise_for_status()
        log("✅ Telegram 通知已发送")
        return True
    except requests.RequestException as exc:
        safe_err = str(exc).replace(token, "***")
        log(f"❌ Telegram 发送失败: {safe_err}", logging.ERROR)
        return False


def take_screenshot(page: Any, prefix: str, name: str) -> str | None:
    if page is None:
        return None
    ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
    shot = str(ARTIFACTS_DIR / f"{prefix}_{name}.png")
    try:
        page.screenshot(path=shot)
        return shot
    except PAGE_ERRORS as exc:
        log(f"⚠️ 截图失败: {exc}", logging.WARNING)
        return None


def save_screenshot(page: Any, path: str) -> None:
    if page is None:
        return
    target = Path(path)
    if not target.is_absolute() and target.parent == Path("."):
        ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        target = ARTIFACTS_DIR / target.name
    try:
        page.screenshot(path=str(target))
    except PAGE_ERRORS as exc:
        log(f"⚠️ 截图失败 ({path}): {exc}", logging.WARNING)


def append_cf_error(detail: str, cf_errors: Sequence[str] | None) -> str:
    if not cf_errors:
        return detail
    last_err = cf_errors[-1][:180]
    return f"{detail}\nCF: {last_err}" if detail else f"CF: {last_err}"


def notify_with_shot(
    site: str,
    prefix: str,
    icon: str,
    status: str,
    detail: str = "",
    account: str = "",
    page: Any = None,
    cf_errors: Sequence[str] | None = None,
    shot_name: str = "result",
    log_icon: str | None = None,
) -> bool:
    shown_icon = log_icon or icon
    log(f"{shown_icon} {status}" + (f" | {detail.replace(chr(10), ' ')}" if detail else ""))
    tg_detail = append_cf_error(detail, cf_errors)
    shot = take_screenshot(page, prefix, shot_name)
    sent = send_tg(site, icon, status, tg_detail, account=account, screenshot_path=shot)
    if shot:
        if sent:
            Path(shot).unlink(missing_ok=True)
        else:
            log(f"📎 截图已保留: {shot}")
    return sent


def js_eval(page: Any, script_body: str, default: Any = None) -> Any:
    """执行包裹在箭头函数中的 JS 代码片段，异常或返回 None 时回退到 default。"""
    try:
        result = page.evaluate(f"() => {{ {script_body} }}")
        return default if result is None else result
    except PAGE_ERRORS:
        return default


def get_current_url(page: Any) -> str:
    try:
        return page.evaluate("() => window.location.href") or page.url
    except PAGE_ERRORS:
        return page.url


def get_title(page: Any) -> str:
    try:
        return page.title() or ""
    except PAGE_ERRORS:
        return ""


def get_body_text(page: Any) -> str:
    try:
        return page.evaluate("() => document.body ? document.body.innerText : ''") or ""
    except PAGE_ERRORS:
        return ""


def get_page_source(page: Any) -> str:
    try:
        return page.content() or ""
    except PAGE_ERRORS:
        return ""


def find_first_visible(page: Any, selectors: Sequence[str]) -> Any:
    """按顺序查找第一个可见元素。"""
    for sel in selectors:
        try:
            loc = page.locator(sel)
            for i in range(loc.count()):
                el = loc.nth(i)
                try:
                    if el.is_visible():
                        return el
                except PAGE_ERRORS:
                    continue
        except PAGE_ERRORS:
            continue
    return None


def submit_form(
    page: Any,
    pass_loc: Any = None,
    submit_selector: str = 'button[type="submit"]',
    wait_seconds: int = 5,
) -> None:
    """等待提交按钮可用并点击，找不到可见按钮时回退到密码框回车。"""
    submit_btn = page.locator(submit_selector).first
    if submit_btn.count() > 0 and submit_btn.is_visible():
        wait_for_condition(lambda: submit_btn.is_enabled(), timeout=wait_seconds, interval=0.3)
        submit_btn.click()
    elif pass_loc is not None:
        pass_loc.press("Enter")
    else:
        raise RuntimeError("未找到可见提交按钮且未提供密码输入框定位器")


def attach_cf_debug_logs(page: Any, errors: list[str], max_entries: int = 20) -> None:
    """监听并缓存 Cloudflare Turnstile 网络层错误日志。"""

    def record(msg: str) -> None:
        log(f"🚫 {msg}", logging.WARNING)
        if len(errors) >= max_entries:
            errors.pop(0)
        errors.append(msg)

    def on_request_failed(req: Any) -> None:
        if "cloudflare.com" in req.url or "turnstile" in req.url:
            record(f"CF 请求失败: {req.url} -> {req.failure}")

    def on_response(resp: Any) -> None:
        if ("cloudflare.com" in resp.url or "turnstile" in resp.url) and resp.status >= 400:
            record(f"CF 响应异常: {resp.status} {resp.url}")

    page.on("requestfailed", on_request_failed)
    page.on("response", on_response)
