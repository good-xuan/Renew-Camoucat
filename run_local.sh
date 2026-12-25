#!/usr/bin/env bash
set -euo pipefail

# 用法: ./run_local.sh <wispbyte|bothosting|katabump|lunes|discord|all>

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

TARGET="${1:-}"
if [[ -z "$TARGET" ]]; then
  echo "用法: $0 <wispbyte|bothosting|katabump|lunes|discord|all>"
  exit 1
fi

# 激活虚拟环境（若存在）
if [[ -f "$SCRIPT_DIR/.venv/bin/activate" ]]; then
  # shellcheck disable=SC1091
  source "$SCRIPT_DIR/.venv/bin/activate"
fi

# 安全逐行解析 .env（避免 $、`、&、空格等特殊字符被 shell 解释执行）
load_env_file() {
  local env_path="$1"
  local line key val
  while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"
    # 跳过空行与注释
    [[ -z "${line//[[:space:]]/}" ]] && continue
    [[ "$line" =~ ^[[:space:]]*# ]] && continue
    # 支持可选 export 前缀
    line="${line#export }"
    [[ "$line" != *=* ]] && continue

    key="${line%%=*}"
    val="${line#*=}"
    # 去除 key 两端空白
    key="${key#"${key%%[![:space:]]*}"}"
    key="${key%"${key##*[![:space:]]}"}"
    [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] && continue

    # 去除首尾成对单/双引号（不展开内部变量）
    if [[ "$val" =~ ^\'(.*)\'$ ]]; then
      val="${BASH_REMATCH[1]}"
    elif [[ "$val" =~ ^\"(.*)\"$ ]]; then
      val="${BASH_REMATCH[1]}"
    fi

    export "${key}=${val}"
  done < "$env_path"
}

if [[ -f "$SCRIPT_DIR/.env" ]]; then
  load_env_file "$SCRIPT_DIR/.env"
else
  echo "[warn] 未找到 .env，将直接读取当前环境变量"
fi

cleanup_xray() {
  if [[ -f .xray_tmp/xray.pid ]]; then
    kill "$(cat .xray_tmp/xray.pid)" 2>/dev/null || true
    rm -f .xray_tmp/xray.pid
  fi
  rm -f .xray_tmp/config.json .xray_tmp/xray.log
}
trap cleanup_xray EXIT

run_one() {
  local site="$1"
  local script="${site}.py"
  local node_var=""

  case "$site" in
    wispbyte)   node_var="WISPBYTE_NODE_LINK" ;;
    bothosting) node_var="BOTHOSTING_NODE_LINK" ;;
    katabump)   node_var="KATABUMP_NODE_LINK" ;;
    lunes)      node_var="LUNES_NODE_LINK" ;;
    discord)    node_var="DISCORD_NODE_LINK" ;;
    *)
      echo "[error] 未知任务: $site"
      return 1
      ;;
  esac

  cleanup_xray

  local site_link="${!node_var:-}"
  export NODE_LINK="${site_link:-${NODE_LINK_GLOBAL:-${NODE_LINK:-}}}"

  local env_out
  env_out="$(mktemp)"
  export GITHUB_ENV="$env_out"

  echo "========== [$(date '+%F %T')] 开始任务: $site =========="
  python3 scripts/start_xray_proxy.py

  local is_proxy="false"
  local proxy_server=""
  while IFS='=' read -r k v; do
    case "$k" in
      IS_PROXY) is_proxy="$v" ;;
      PROXY_SERVER) proxy_server="$v" ;;
    esac
  done < "$env_out"
  rm -f "$env_out"
  unset GITHUB_ENV

  export IS_PROXY="$is_proxy"
  export PROXY_SERVER="$proxy_server"

  local rc=0
  python3 "$script" || rc=$?
  cleanup_xray
  echo "========== [$(date '+%F %T')] 结束任务: $site (rc=$rc) =========="
  return "$rc"
}

export NODE_LINK_GLOBAL="${NODE_LINK:-}"

if [[ "$TARGET" == "all" ]]; then
  final_rc=0
  for s in wispbyte bothosting katabump lunes discord; do
    run_one "$s" || final_rc=1
  done
  exit "$final_rc"
else
  run_one "$TARGET"
fi
