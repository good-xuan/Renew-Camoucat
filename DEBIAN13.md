# 本地 Debian 13 运行说明

## 1. 安装系统依赖

Debian 13（Trixie）默认启用 PEP 668（禁止直接向系统 Python `pip install`），建议使用独立虚拟环境 `.venv`：

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends \
  python3 python3-venv python3-pip \
  xvfb libgl1-mesa-dri libgtk-3-0 libdbus-glib-1-2 libasound2t64 \
  ca-certificates curl unzip fonts-liberation
```

## 2. 部署项目与安装 Camoucat 浏览器

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
python3 -m camoucat fetch
chmod +x run_local.sh
```

## 3. 配置环境变量

```bash
cp .env.example .env
chmod 600 .env
nano .env
```

按需填写账号密码、Telegram 通知以及各站点代理（`*_NODE_LINK` 留空则回退全局 `NODE_LINK`，都留空则直连）。

## 4. 手动测试运行

```bash
./run_local.sh wispbyte
./run_local.sh bothosting
./run_local.sh katabump
./run_local.sh lunes
./run_local.sh discord
# 或顺序执行全部
./run_local.sh all
```

> 本地运行时 `scripts/start_xray_proxy.py` 会在 `.xray_tmp/xray` 保留已下载的 Xray 二进制，后续运行无需重复下载；脚本退出时会自动停止 Xray 并清理临时配置。

## 5. 配置 crontab 定时任务

执行 `crontab -e`，将 `/path/to/Renew-Camoucat` 替换为实际目录（时间与 GitHub Actions 一致，基于 UTC；若系统为北京时间请自行 +8 小时）：

```cron
CRON_TZ=UTC
15 21 */7 * * cd /path/to/Renew-Camoucat && ./run_local.sh wispbyte >> /tmp/wispbyte.log 2>&1
35 21 */3 * * cd /path/to/Renew-Camoucat && ./run_local.sh bothosting >> /tmp/bothosting.log 2>&1
0  22 */7 * * cd /path/to/Renew-Camoucat && ./run_local.sh discord >> /tmp/discord.log 2>&1
30 22 */2 * * cd /path/to/Renew-Camoucat && ./run_local.sh katabump >> /tmp/katabump.log 2>&1
50 22 */7 * * cd /path/to/Renew-Camoucat && ./run_local.sh lunes >> /tmp/lunes.log 2>&1
```
