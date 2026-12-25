#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""共享的 Camoucat 浏览器启动器（C++ 层指纹伪装、GeoIP 对齐、诊断与代理脱敏）。"""

from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Any, Iterator
from urllib.parse import SplitResult, unquote, urlsplit

from scripts.common import PAGE_ERRORS, env_bool, log

_DIAG_JS = r"""
() => {
  const info = {
    webdriver: navigator.webdriver,
    vendor: null,
    renderer: null,
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
  };
  try {
    const c = document.createElement("canvas");
    const gl = c.getContext("webgl2") || c.getContext("webgl");
    if (gl) {
      const ext = gl.getExtension("WEBGL_debug_renderer_info");
      info.vendor = ext ? gl.getParameter(ext.UNMASKED_VENDOR_WEBGL) : gl.getParameter(gl.VENDOR);
      info.renderer = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : gl.getParameter(gl.RENDERER);
    } else {
      info.renderer = "NO_WEBGL";
    }
  } catch (e) {
    info.renderer = "ERR:" + e.message;
  }
  return info;
}
"""


def _format_netloc(parsed: SplitResult) -> str:
    host = parsed.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{host}:{parsed.port}" if parsed.port else host


def mask_proxy(proxy_url: str) -> str:
    """脱敏代理 URL 中的用户名与密码，防止日志泄露凭据。"""
    raw = (proxy_url or "").strip()
    if not raw:
        return ""
    has_scheme = "://" in raw
    parsed = urlsplit(raw if has_scheme else f"http://{raw}")
    if parsed.username is not None or parsed.password is not None:
        prefix = f"{parsed.scheme}://" if has_scheme else ""
        return f"{prefix}***@{_format_netloc(parsed)}"
    return raw


def build_proxy_config(proxy_url: str) -> dict[str, str] | None:
    """将 proxy URL 解析为 Camoucat/Playwright proxy 字典。"""
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    if parsed.scheme and (parsed.username is not None or parsed.password is not None):
        proxy: dict[str, str] = {"server": f"{parsed.scheme}://{_format_netloc(parsed)}"}
        if parsed.username is not None:
            proxy["username"] = unquote(parsed.username)
        if parsed.password is not None:
            proxy["password"] = unquote(parsed.password)
        return proxy
    return {"server": raw}


def _resolve_headless() -> bool | str:
    raw = os.environ.get("CAMOUCAT_HEADLESS", "virtual").strip().lower()
    if raw in ("virtual", "virtual-gpu"):
        return raw
    if raw in ("0", "false", "no", "off"):
        return False
    return True


def _print_diag(page: Any) -> None:
    try:
        diag = page.evaluate(_DIAG_JS)
        log(
            f"[diag] webdriver={diag['webdriver']} | tz={diag['tz']} | "
            f"webgl={diag['vendor']} / {diag['renderer']}"
        )
    except PAGE_ERRORS as exc:
        log(f"[diag] WebGL 诊断失败: {exc}")


@contextmanager
def open_browser_page(
    proxy_url: str = "",
    default_timeout_ms: int = 30_000,
) -> Iterator[tuple[Any, Any]]:
    """启动 Camoucat 并返回一个已配置超时与诊断信息的 (browser, page) 元组。"""
    from camoucat.sync_api import Camoucat

    print_exit_ip = env_bool("PRINT_EXIT_IP", default=True)
    humanize = env_bool("CAMOUCAT_HUMANIZE", default=True)
    os_name = os.environ.get("CAMOUCAT_OS", "").strip().lower() or "linux"
    proxy_cfg = build_proxy_config(proxy_url)

    geoip_env = os.environ.get("CAMOUCAT_GEOIP", "").strip()
    geoip = env_bool("CAMOUCAT_GEOIP", default=bool(proxy_cfg)) if geoip_env else bool(proxy_cfg)

    launch_kwargs: dict[str, Any] = {
        "headless": _resolve_headless(),
        "os": os_name,
        "humanize": humanize,
        "geoip": geoip,
    }
    if proxy_cfg:
        launch_kwargs["proxy"] = proxy_cfg

    with Camoucat(**launch_kwargs) as browser:
        page = browser.new_page()
        page.set_default_timeout(default_timeout_ms)

        diag_done = False
        if print_exit_ip:
            try:
                page.goto("https://api.ip.sb/ip", wait_until="domcontentloaded", timeout=15_000)
                exit_ip = (page.inner_text("body") or "").strip()
                log(f"[diag] 出口 IP: {exit_ip}")
                _print_diag(page)
                diag_done = True
            except PAGE_ERRORS as exc:
                log(f"[diag] 获取出口 IP 失败: {exc}")

        if not diag_done:
            try:
                page.goto("about:blank")
            except Exception:
                pass
            _print_diag(page)

        try:
            yield browser, page
        finally:
            try:
                page.close()
            except Exception:
                pass
