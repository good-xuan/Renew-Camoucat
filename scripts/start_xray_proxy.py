#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地启动 Xray-core 代理并写入 GITHUB_ENV (IS_PROXY / PROXY_SERVER)。

支持协议:
  - vless:// (tcp/ws/xhttp/grpc + none/tls/reality + encryption/flow/pcs/pinSHA256)
  - trojan://
  - hysteria2:// / hy2:// (sni/alpn/pinSHA256/pcs/insecure)
  - http:// / https:// / socks5:// / socks:// (直接透传，不下载 Xray)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

WORK_DIR = Path(".xray_tmp")
XRAY_BIN = WORK_DIR / "xray"
CONFIG_FILE = WORK_DIR / "config.json"
PID_FILE = WORK_DIR / "xray.pid"
LOG_FILE = WORK_DIR / "xray.log"

def _parse_port(env_name: str, default: int) -> int:
    raw = os.getenv(env_name, "").strip()
    if not raw:
        return default
    try:
        port = int(raw)
        if 1 <= port <= 65535:
            return port
    except ValueError:
        pass
    raise ValueError(f"{env_name} 端口值无效: {raw!r}")


def _setup_logger() -> logging.Logger:
    lgr = logging.getLogger("renew_camoucat.xray")
    if not lgr.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("[%(asctime)s] %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S"))
        lgr.addHandler(handler)
        lgr.propagate = False
    level_name = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    lgr.setLevel(getattr(logging, level_name, logging.INFO))
    return lgr


logger = _setup_logger()
HTTP_PORT = _parse_port("XRAY_HTTP_PORT", 10809)
SOCKS_PORT = _parse_port("XRAY_SOCKS_PORT", 10808)
XRAY_VERSION = os.getenv("XRAY_VERSION", "").strip()

_ARCH_MAP = {
    "x86_64": "64",
    "amd64": "64",
    "aarch64": "arm64-v8a",
    "arm64": "arm64-v8a",
}
_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _is_truthy(val: str | None) -> bool:
    return (val or "").strip().lower() in _TRUTHY


def write_private_file(path: Path, content: str, mode: int = 0o600) -> None:
    """以受限权限（默认 0600）原子创建并写入文件，避免先宽权限创建再 chmod 的竞态窗口。"""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fp:
            fp.write(content)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    os.chmod(path, mode)


def detect_xray_asset() -> str:
    machine = platform.machine().lower()
    arch = _ARCH_MAP.get(machine)
    if not arch:
        raise RuntimeError(f"暂不支持的 CPU 架构: {machine}")
    return f"Xray-linux-{arch}.zip"


def write_github_env(kv: dict[str, str]) -> None:
    for k, v in kv.items():
        if "\n" in k or "\r" in k or "=" in k:
            raise ValueError(f"环境变量名包含非法字符: {k!r}")
        if "\n" in v or "\r" in v:
            raise ValueError(f"环境变量 {k} 包含非法换行符")
    env_file = os.getenv("GITHUB_ENV")
    if not env_file:
        for k, v in kv.items():
            shown = "***" if k == "PROXY_SERVER" and v else v
            logger.info("[env] %s=%s", k, shown)
        return
    with open(env_file, "a", encoding="utf-8") as fp:
        for k, v in kv.items():
            fp.write(f"{k}={v}\n")


def download(url: str, dest: Path) -> None:
    req = urllib.request.Request(url, headers={"User-Agent": "auto-renew-xray"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as out:
        out.write(resp.read())


def ensure_xray() -> None:
    if XRAY_BIN.exists() and os.access(XRAY_BIN, os.X_OK):
        return
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.chmod(0o700)

    asset = detect_xray_asset()
    base = (
        f"https://github.com/XTLS/Xray-core/releases/download/{XRAY_VERSION}/"
        if XRAY_VERSION
        else "https://github.com/XTLS/Xray-core/releases/latest/download/"
    )
    zip_path = WORK_DIR / asset
    dgst_path = WORK_DIR / f"{asset}.dgst"

    try:
        logger.info("下载 Xray-core: %s%s", base, asset)
        download(f"{base}{asset}", zip_path)
        download(f"{base}{asset}.dgst", dgst_path)

        dgst_text = dgst_path.read_text(encoding="utf-8", errors="ignore")
        match = re.search(r"SHA2-256\s*=\s*([0-9a-fA-F]{64})", dgst_text)
        if not match:
            raise RuntimeError("无法从 .dgst 文件解析 SHA2-256 校验值")
        expected_sha = match.group(1).lower()
        actual_sha = hashlib.sha256(zip_path.read_bytes()).hexdigest().lower()
        if actual_sha != expected_sha:
            raise RuntimeError(f"Xray ZIP SHA-256 校验失败: {actual_sha} != {expected_sha}")

        with zipfile.ZipFile(zip_path) as zf:
            zf.extract("xray", path=WORK_DIR)
        XRAY_BIN.chmod(0o755)
        logger.info("Xray-core 下载并校验完成")
    finally:
        zip_path.unlink(missing_ok=True)
        dgst_path.unlink(missing_ok=True)


def build_stream_settings(params: dict[str, str], host: str) -> dict[str, Any]:
    net_type = params.get("type", "tcp").lower()
    security = params.get("security", "none").lower()
    stream: dict[str, Any] = {"network": net_type, "security": security}

    if net_type == "ws":
        ws: dict[str, Any] = {"path": params.get("path", "/")}
        if params.get("host"):
            ws["host"] = params["host"]
        stream["wsSettings"] = ws
    elif net_type == "xhttp":
        xhttp: dict[str, Any] = {"path": params.get("path", "/")}
        if params.get("host"):
            xhttp["host"] = params["host"]
        if params.get("mode"):
            xhttp["mode"] = params["mode"]
        stream["xhttpSettings"] = xhttp
    elif net_type == "grpc":
        stream["grpcSettings"] = {
            "serviceName": params.get("serviceName", ""),
            "multiMode": params.get("mode", "") == "multi",
        }

    if security == "tls":
        tls: dict[str, Any] = {
            "serverName": params.get("sni") or params.get("host") or host,
            "fingerprint": params.get("fp", "chrome"),
        }
        if params.get("alpn"):
            tls["alpn"] = [x.strip() for x in params["alpn"].split(",") if x.strip()]
        pin = params.get("pcs") or params.get("pinSHA256") or params.get("pin")
        if pin:
            tls["pinnedPeerCertSha256"] = pin.replace(":", "").lower()
        if _is_truthy(params.get("allowInsecure")) or _is_truthy(params.get("insecure")):
            tls["allowInsecure"] = True
        stream["tlsSettings"] = tls
    elif security == "reality":
        stream["realitySettings"] = {
            "serverName": params.get("sni") or host,
            "fingerprint": params.get("fp", "chrome"),
            "publicKey": params.get("pbk", ""),
            "shortId": params.get("sid", ""),
            "spiderX": params.get("spx", ""),
        }

    return stream


def parse_outbound(link: str) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(link)
    scheme = parsed.scheme.lower()
    q = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
    host = parsed.hostname or ""
    port = parsed.port or 443
    user = urllib.parse.unquote(parsed.username or "")

    if not host:
        raise ValueError("NODE_LINK 缺少服务器地址")

    if scheme == "vless":
        settings: dict[str, Any] = {
            "address": host,
            "port": port,
            "id": user,
            "encryption": q.get("encryption", "none"),
        }
        if q.get("flow"):
            settings["flow"] = q["flow"]
        return {
            "protocol": "vless",
            "settings": settings,
            "streamSettings": build_stream_settings(q, host),
        }

    if scheme == "trojan":
        return {
            "protocol": "trojan",
            "settings": {
                "servers": [{"address": host, "port": port, "password": user}]
            },
            "streamSettings": build_stream_settings(q, host),
        }

    if scheme in ("hysteria2", "hy2"):
        tls: dict[str, Any] = {
            "serverName": q.get("sni") or host,
            "alpn": [x.strip() for x in q.get("alpn", "h3").split(",") if x.strip()],
        }
        pin = q.get("pinSHA256") or q.get("pcs") or q.get("pin")
        if pin:
            tls["pinnedPeerCertSha256"] = pin.replace(":", "").lower()
        if _is_truthy(q.get("insecure")) or _is_truthy(q.get("allowInsecure")):
            tls["allowInsecure"] = True

        return {
            "protocol": "hysteria",
            "settings": {
                "version": 2,
                "address": host,
                "port": port,
            },
            "streamSettings": {
                "network": "hysteria",
                "hysteriaSettings": {
                    "version": 2,
                    "auth": user,
                },
                "security": "tls",
                "tlsSettings": tls,
            },
        }

    raise ValueError(f"暂不支持通过 Xray 解析的协议: {scheme}://")


def build_xray_config(
    outbound: dict[str, Any],
    http_port: int = HTTP_PORT,
    socks_port: int = SOCKS_PORT,
) -> dict[str, Any]:
    return {
        "log": {"loglevel": "warning"},
        "inbounds": [
            {
                "listen": "127.0.0.1",
                "port": socks_port,
                "protocol": "socks",
                "settings": {"udp": True},
            },
            {
                "listen": "127.0.0.1",
                "port": http_port,
                "protocol": "http",
            },
        ],
        "outbounds": [outbound, {"protocol": "freedom", "tag": "direct"}],
    }


def wait_port(host: str, port: int, timeout_s: int = 10) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1):
                return
        except OSError:
            time.sleep(0.3)
    raise RuntimeError(f"Xray 未能在 {timeout_s}s 内监听 {host}:{port}")


def main() -> int:
    link = os.getenv("NODE_LINK", "").strip()
    if not link:
        logger.info("未设置 NODE_LINK，跳过代理配置（直连模式）")
        write_github_env({"IS_PROXY": "false", "PROXY_SERVER": ""})
        return 0

    scheme = urllib.parse.urlparse(link).scheme.lower()
    if scheme in ("http", "https", "socks", "socks5"):
        proxy_url = link.replace("socks://", "socks5://", 1) if scheme == "socks" else link
        if os.getenv("GITHUB_ENV"):
            print(f"::add-mask::{proxy_url}", flush=True)
        logger.info("检测到直连代理协议 (%s)，直接使用", scheme)
        write_github_env({"IS_PROXY": "true", "PROXY_SERVER": proxy_url})
        return 0

    ensure_xray()
    outbound = parse_outbound(link)
    config = build_xray_config(outbound, http_port=HTTP_PORT, socks_port=SOCKS_PORT)
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    WORK_DIR.chmod(0o700)
    write_private_file(CONFIG_FILE, json.dumps(config, indent=2), mode=0o600)

    check = subprocess.run(
        [str(XRAY_BIN), "run", "-test", "-c", str(CONFIG_FILE)],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if check.returncode != 0:
        if check.stdout:
            logger.error("%s", check.stdout.strip())
        if check.stderr:
            logger.error("%s", check.stderr.strip())
        raise RuntimeError("Xray 配置校验失败")

    log_fd = os.open(LOG_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(log_fd, "w", encoding="utf-8") as log_fp:
        proc = subprocess.Popen(
            [str(XRAY_BIN), "run", "-c", str(CONFIG_FILE)],
            stdout=log_fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    write_private_file(PID_FILE, str(proc.pid), mode=0o600)

    wait_port("127.0.0.1", HTTP_PORT, timeout_s=10)
    proxy_url = f"http://127.0.0.1:{HTTP_PORT}"
    logger.info("Xray 代理已就绪: %s (PID=%s)", proxy_url, proc.pid)
    write_github_env({"IS_PROXY": "true", "PROXY_SERVER": proxy_url})
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        logger.error("启动 Xray 代理失败: %s", exc)
        if LOG_FILE.exists():
            logger.error("%s", LOG_FILE.read_text(encoding="utf-8", errors="ignore")[-2000:])
        sys.exit(1)
