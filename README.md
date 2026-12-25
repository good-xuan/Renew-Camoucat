# Renew-Camoucat

单仓库集中管理 5 个自动登录/续期任务，统一基于 **Camoucat**（定制 Firefox 分支，C++ 层原生指纹伪装 + GeoIP 自动对齐出口 IP 时区/语言 + 内置虚拟显示），同时支持 **GitHub Actions** 与 **本地 Debian 13** 两种部署方式。

## 目录结构

```text
.
├── .github/workflows/
│   ├── _run-task.yml       # 可复用工作流（浏览器缓存、代理启停、并发控制与失败截图上传）
│   ├── ci.yml              # Push/PR 自动执行 Ruff、语法、YAML 校验与单元测试
│   ├── wispbyte.yml        # 每 7 天 UTC 21:15（北京时间 05:15）
│   ├── bothosting.yml      # 每 3 天 UTC 21:35（北京时间 05:35）
│   ├── discord.yml         # 每 7 天 UTC 22:00（北京时间 06:00）
│   ├── katabump.yml        # 每 2 天 UTC 22:30（北京时间 06:30）
│   ├── lunes.yml           # 每 7 天 UTC 22:50（北京时间 06:50）
│   └── keepalive.yml       # 每月 1 号 UTC 00:00 自动维护 .keepalive，防 60 天休眠
├── scripts/
│   ├── __init__.py
│   ├── browser.py          # 共享 Camoucat 启动器（virtual 虚拟显示、GeoIP、humanize、出口 IP、代理脱敏）
│   ├── common.py           # 共享工具（日志、脱敏、代理、Telegram 通知、页面/表单辅助、CF 调试日志）
│   ├── turnstile.py        # 共享 Cloudflare Turnstile 检测、展开、定位、点击与整页 CF 盾处理
│   └── start_xray_proxy.py # 本地 Xray 代理（vless/trojan/hy2/socks5/http + ARM64 支持 + SHA-256 校验）
├── tests/
│   └── test_core.py        # 核心工具、代理脱敏、Xray 解析与站点辅助函数单元测试
├── wispbyte.py
├── bothosting.py
├── discord.py
├── katabump.py
├── lunes.py
├── pyproject.toml          # 项目元信息、Ruff 与 pytest 配置
├── requirements.txt
├── run_local.sh            # 本地 Debian 13 启动脚本（自动加载 .env 与启停 Xray）
├── .env.example            # 本地环境变量模板
├── .gitignore
└── DEBIAN13.md             # 本地 Debian 13 部署与 crontab 说明
```

## 代理配置（按站点独立指定）

1. **站点专属 Secret**：`WISPBYTE_NODE_LINK` / `BOTHOSTING_NODE_LINK` / `DISCORD_NODE_LINK` / `KATABUMP_NODE_LINK` / `LUNES_NODE_LINK`
2. **全局默认 Secret**：`NODE_LINK`
3. 均留空则 **直连**

## Secrets 与 Variables

| 名称 | 类型 | 用途 | 必填 |
| --- | --- | --- | --- |
| `WISPBYTE_EMAIL` / `WISPBYTE_PASSWORD` | Secret | Wispbyte 账号密码 | 是（Wispbyte） |
| `BOTHOSTING_EMAIL` / `BOTHOSTING_PASSWORD` | Secret | Bot-hosting 账号密码 | 是（Bot-hosting） |
| `DISCORD_EMAIL` / `DISCORD_PASSWORD` | Secret | Discord 账号（邮箱/手机号）密码 | 是（Discord） |
| `KATABUMP_EMAIL` / `KATABUMP_PASSWORD` | Secret | KataBump 账号密码 | 是（KataBump） |
| `LUNES_EMAIL` / `LUNES_PASSWORD` | Secret | Lunes 账号密码 | 是（Lunes） |
| `TG_BOT_TOKEN` / `TG_CHAT_ID` | Secret | Telegram 通知（默认直连发送） | 否 |
| `*_NODE_LINK` / `NODE_LINK` | Secret | 专属代理 / 全局默认代理 | 否 |
| `XRAY_VERSION` | Variable | 固定 Xray-core 版本（留空用 `releases/latest`） | 否 |
| `LUNES_LOGIN_URL` | Variable | 自定义 Lunes 登录地址 | 否 |
| `DISCORD_LOGIN_URL` | Variable | 自定义 Discord 登录地址 | 否 |
| `CAMOUCAT_HEADLESS` | Variable | `virtual`（默认）/ `virtual-gpu` / `true` / `false` | 否 |
| `CAMOUCAT_GEOIP` | Variable | 是否启用 GeoIP 对齐（留空时：有代理自动 `true`，直连 `false`） | 否 |
| `CAMOUCAT_HUMANIZE` | Variable | 是否启用鼠标拟人化移动（默认 `true`） | 否 |
| `CAMOUCAT_OS` | Variable | 指纹 OS（默认 `linux`，与宿主机一致避免触发额外噪声） | 否 |
| `TG_USE_PROXY` | Variable | Telegram 通知是否走节点代理（默认 `false` 直连） | 否 |
| `PRINT_EXIT_IP` | Variable | 启动时是否打印浏览器出口 IP（默认 `true`，设 `false` 可隐藏） | 否 |
| `LOG_LEVEL` | Variable | 日志级别（默认 `INFO`，排查 Turnstile 坐标可设 `DEBUG`） | 否 |
| `TG_NOTIFY_ON_SKIP` | Variable | “未到续期时间”等跳过状态是否推送 Telegram（默认 `true`） | 否 |
| `TASK_MAX_RETRIES` | Variable | 可恢复异常的最大重试次数（默认 `1`，即最多运行 2 次） | 否 |

## 本地测试

```bash
python3 -m unittest discover -s tests -v
```

## Actions 版本

全部工作流统一使用：`actions/checkout@v7`、`actions/setup-python@v7`、`actions/cache@v6`、`actions/upload-artifact@v7`。
