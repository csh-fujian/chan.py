#!/usr/bin/env bash
# ============================================================================
# Script/lan_win.sh — Windows 局域网接入启动脚本（Git Bash）
#
# 用法（在仓库任意目录均可）:
#   bash Script/lan_win.sh                              # 自动发现 Mac 并启动后端
#   bash Script/lan_win.sh --host 192.168.1.50 --token <token>
#   bash Script/lan_win.sh --no-start                   # 只探测并写入 Script/env.lan.sh
#   bash Script/lan_win.sh -- --reload                  # -- 之后参数透传给 start_backend.sh
#
# 选项:
#   --host <ip>         Mac 局域网 IP（也可用环境变量 MAC_HOST）
#   --port <n>          DuckDB 网关端口（默认沿用发现结果/8012）
#   --token <t>         LAN token（也可用环境变量 LAN_TOKEN）
#   --pg-dsn <dsn>      直接指定 Mac 的 PG_DSN（默认把本地 PG_DSN 的 host 换成 Mac IP）
#   --discovery-port <n> UDP 发现端口（默认 8013）
#   --no-start          只写 Script/env.lan.sh 并做连通性校验，不启动后端
#
# 说明:
#   - 生成 Script/env.lan.sh（gitignore，权限 600），含 CHAN_LAN_MODE=1、PG_DSN、
#     CHAN_DUCKDB_REMOTE_URL、CHAN_LAN_TOKEN；
#   - LAN 态下 start_backend.sh / sync_kl.sh / sync_stock_meta.sh 会自动加载它；
#     其它单独命令请先 `source Script/env.lan.sh`；
#   - 离网恢复本地：新开终端直接运行原有脚本（不要设置 CHAN_LAN_MODE）。
# ============================================================================

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

# 本机私有环境变量（PG_DSN 等；不存在时跳过）
if [ -f "$ROOT_DIR/Script/env.local.sh" ]; then
    # shellcheck disable=SC1091
    . "$ROOT_DIR/Script/env.local.sh"
fi

ENV_LAN="$ROOT_DIR/Script/env.lan.sh"

MAC_HOST="${MAC_HOST:-}"
CLI_HOST=""
CLI_PORT=""
CLI_TOKEN=""
CLI_PG_DSN=""
DISC_PORT="${CHAN_LAN_DISCOVERY_PORT:-8013}"
NO_START=0
PASSTHRU=()

usage() {
    cat <<'EOF'
Script/lan_win.sh — Windows 局域网接入启动脚本

  --host <ip>          Mac 局域网 IP（也可用环境变量 MAC_HOST）
  --port <n>           DuckDB 网关端口（默认 8012 或 UDP 发现结果）
  --token <t>          LAN token（也可用环境变量 LAN_TOKEN）
  --pg-dsn <dsn>       直接指定 Mac 的 PG_DSN（默认替换本地 PG_DSN 的 host）
  --discovery-port <n> UDP 发现端口（默认 8013）
  --no-start           只探测连通性并写入 Script/env.lan.sh，不启动后端
  -h, --help           显示帮助

  -- 之后的参数会透传给 Script/start_backend.sh（例如 -- --reload）
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --host) shift; CLI_HOST="${1:-}" ;;
        --host=*) CLI_HOST="${1#*=}" ;;
        --port) shift; CLI_PORT="${1:-}" ;;
        --port=*) CLI_PORT="${1#*=}" ;;
        --token) shift; CLI_TOKEN="${1:-}" ;;
        --token=*) CLI_TOKEN="${1#*=}" ;;
        --pg-dsn) shift; CLI_PG_DSN="${1:-}" ;;
        --pg-dsn=*) CLI_PG_DSN="${1#*=}" ;;
        --discovery-port) shift; DISC_PORT="${1:-}" ;;
        --discovery-port=*) DISC_PORT="${1#*=}" ;;
        --no-start) NO_START=1 ;;
        -h|--help) usage; exit 0 ;;
        --) shift; PASSTHRU=("$@"); break ;;
        *) printf '未知参数: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

say()  { printf '[lan_win] %s\n' "$*"; }
warn() { printf '[lan_win] ⚠ %s\n' "$*" >&2; }
die()  { printf '[lan_win] ✗ %s\n' "$*" >&2; exit 1; }

case "$DISC_PORT" in ''|*[!0-9]*) die "--discovery-port 必须是正整数（收到：$DISC_PORT）" ;; esac

if [ -x "$ROOT_DIR/.venv/bin/python" ]; then
    PY="$ROOT_DIR/.venv/bin/python"
elif [ -x "$ROOT_DIR/.venv/Scripts/python.exe" ]; then
    PY="$ROOT_DIR/.venv/Scripts/python.exe"
else
    die "未找到虚拟环境 .venv；请先按 Script/init_mac.sh 创建并安装依赖"
fi
export PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}"

# ---- 读取上次保存的配对信息（不存在则忽略）----
SAVED_HOST=""
SAVED_TOKEN=""
SAVED_URL=""
if [ -f "$ENV_LAN" ]; then
    SAVED_HOST="$( ( . "$ENV_LAN" >/dev/null 2>&1 || true; printf '%s' "${CHAN_LAN_HOST:-}" ) )"
    SAVED_TOKEN="$( ( . "$ENV_LAN" >/dev/null 2>&1 || true; printf '%s' "${CHAN_LAN_TOKEN:-}" ) )"
    SAVED_URL="$( ( . "$ENV_LAN" >/dev/null 2>&1 || true; printf '%s' "${CHAN_DUCKDB_REMOTE_URL:-}" ) )"
fi
SAVED_PORT=""
if [ -n "$SAVED_URL" ]; then
    case "$SAVED_URL" in
        *:*) SAVED_PORT="${SAVED_URL##*:}" ;;
    esac
fi

HOST=""
HOST_TRUST="explicit"
[ -n "$CLI_HOST" ] && HOST="$CLI_HOST"
[ -n "$HOST" ] || HOST="$MAC_HOST"

TOKEN="${CLI_TOKEN:-${LAN_TOKEN:-}}"
PORT="${CLI_PORT:-}"

HEALTH_URL=""
probe_url() {
    "$PY" -m WebAPI.lan_client health --url "$1" >/dev/null 2>&1
}

# 1) 明确指定或环境变量给了 host
if [ -n "$HOST" ]; then
    [ -n "$PORT" ] || PORT="${CHAN_LAN_DUCKDB_PORT:-8012}"
    HEALTH_URL="http://${HOST}:${PORT}"
    # 规格 §5.4 的 token 顺序：--token > LAN_TOKEN > 已保存 env.lan.sh。
    # 仅当目标 host 与上次保存的一致时才沿用保存的 token，避免把 token 发给另一台机器。
    if [ -z "$TOKEN" ] && [ -n "$SAVED_TOKEN" ] && [ "$SAVED_HOST" = "$HOST" ]; then
        TOKEN="$SAVED_TOKEN"
    fi
else
    # 2) 尝试沿用上次 env.lan.sh 中的 host（先探测是否可达）
    if [ -n "$SAVED_HOST" ]; then
        CAND_PORT="${SAVED_PORT:-8012}"
        CAND_URL="http://${SAVED_HOST}:${CAND_PORT}"
        if probe_url "$CAND_URL"; then
            HOST="$SAVED_HOST"
            HOST_TRUST="saved"
            [ -n "$PORT" ] || PORT="$CAND_PORT"
            [ -n "$TOKEN" ] || TOKEN="$SAVED_TOKEN"
            HEALTH_URL="$CAND_URL"
            say "沿用已保存的 Mac 地址：$HEALTH_URL"
        else
            warn "上次保存的 Mac 地址不可达（$CAND_URL），尝试 UDP 发现..."
        fi
    fi
    # 3) UDP 发现
    if [ -z "$HOST" ]; then
        say "正在局域网内发现 Mac DuckDB 网关（UDP $DISC_PORT）..."
        set +e
        DISCOVERED="$("$PY" -m WebAPI.lan_client discover --port "$DISC_PORT" --first 2>/dev/null)"
        DISC_RC=$?
        set -e
        if [ "$DISC_RC" != 0 ] || [ -z "$DISCOVERED" ]; then
            die "未发现 Mac 网关：请确认两台机器在同一局域网、Mac 已运行 bash Script/lan_mac.sh，且 Mac 防火墙放行 UDP $DISC_PORT；也可手动指定 --host <mac-ip>"
        fi
        read -r HOST DISC_PORT_2 <<< "$DISCOVERED"
        HOST_TRUST="discovered"
        PORT="${PORT:-${DISC_PORT_2:-8012}}"
        # UDP 发现无鉴权：只有发现到的 host 与上次保存的一致才沿用保存的 token，
        # 否则宁可提示输入（探测前还会比对 /health 的 token 指纹，见 lan_client）。
        if [ -z "$TOKEN" ] && [ "$SAVED_HOST" = "$HOST" ]; then
            TOKEN="$SAVED_TOKEN"
        fi
        HEALTH_URL="http://${HOST}:${PORT}"
        say "发现 Mac 网关：$HEALTH_URL"
        if [ "$SAVED_HOST" != "$HOST" ]; then
            warn "该地址来自 UDP 广播（未经认证）；请与 Mac 端 Script/lan_mac.sh 打印的 IP 核对后再继续"
        fi
    fi
fi

URL="http://${HOST}:${PORT}"

# ---- 网关健康检查与 token ----
set +e
HEALTH_JSON="$("$PY" -m WebAPI.lan_client health --url "$URL" 2>&1)"
HEALTH_RC=$?
set -e
if [ "$HEALTH_RC" != 0 ]; then
    die "无法连接 DuckDB 网关 ${URL}：${HEALTH_JSON}（确认 Mac 已运行 lan_mac.sh、端口 ${PORT} 未被防火墙拦截）"
fi

TOKEN_REQUIRED="$("$PY" -c 'import json,sys; print("1" if json.loads(sys.argv[1]).get("token_required") else "0")' "$HEALTH_JSON")"
if [ "$HOST_TRUST" = "discovered" ] && [ "$TOKEN_REQUIRED" != "1" ]; then
    die "发现到的网关未启用 token 鉴权，拒绝使用自动发现地址（可能是伪造应答）；请用 --host <mac-ip> 明确指定 Mac 地址"
fi
if [ "$TOKEN_REQUIRED" = "1" ] && [ -z "$TOKEN" ]; then
    if [ -t 0 ]; then
        printf '请输入 Mac 端显示的 LAN token: ' >&2
        read -r TOKEN || TOKEN=""
    fi
    [ -n "$TOKEN" ] || die "网关需要 LAN token：请通过 --token <token> 或环境变量 LAN_TOKEN 提供"
fi

if ! "$PY" -m WebAPI.lan_client probe-gateway --url "$URL" --token "$TOKEN"; then
    die "DuckDB 网关探测失败：请检查 token 是否正确（Mac 脚本会打印 LAN token）"
fi

# ---- PostgreSQL DSN 与连通性 ----
LOCAL_PG_DSN="${PG_DSN:-host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres}"
if [ -n "$CLI_PG_DSN" ]; then
    MAC_PG_DSN="$CLI_PG_DSN"
else
    MAC_PG_DSN="$("$PY" -m WebAPI.lan_client build-pg-dsn --base-dsn "$LOCAL_PG_DSN" --host "$HOST")" \
        || die "无法构造指向 Mac 的 PG_DSN（本机 PG_DSN 是否合法？也可用 --pg-dsn 直接指定）"
fi
if ! PG_DSN_PROBE="$MAC_PG_DSN" "$PY" -m WebAPI.lan_client probe-pg --dsn-env PG_DSN_PROBE; then
    die "PostgreSQL 探测失败：请确认 Mac PG 已允许局域网访问（可用 Mac 脚本打印的 PG_DSN 通过 --pg-dsn 传入），并检查用户名/口令、pg_hba.conf 与防火墙"
fi

# ---- 写入 Script/env.lan.sh ----
sq() {
    printf '%s' "$1" | sed "s/'/'\\\\''/g"
}
TMP_ENV="${ENV_LAN}.tmp.$$"
{
    printf '# 由 Script/lan_win.sh 生成（%s）。本机私有配置，勿提交。\n' "$(date '+%Y-%m-%d %H:%M:%S')"
    printf 'export CHAN_LAN_MODE=1\n'
    printf "export CHAN_LAN_HOST='%s'\n" "$(sq "$HOST")"
    printf "export CHAN_DUCKDB_REMOTE_URL='%s'\n" "$(sq "$URL")"
    printf "export CHAN_LAN_TOKEN='%s'\n" "$(sq "$TOKEN")"
    printf "export PG_DSN='%s'\n" "$(sq "$MAC_PG_DSN")"
} > "$TMP_ENV"
chmod 600 "$TMP_ENV" 2>/dev/null || true
mv "$TMP_ENV" "$ENV_LAN"

# 同内容的 .bat 版本：Script/start_backend.bat、sync_kl.bat、sync_stock_meta.bat
# 在 CHAN_LAN_MODE=1 时 call 它，否则这三个 Windows 启动器会静默写本地库。
ENV_LAN_BAT="$ROOT_DIR/Script/env.lan.bat"
TMP_BAT="${ENV_LAN_BAT}.tmp.$$"
bat_escape() {
    # 批处理里 % 需要写成 %%；值用 set "VAR=..." 包裹，& | < > ^ 在引号内安全
    printf '%s' "$1" | sed 's/%/%%/g'
}
{
    printf '@echo off\r\n'
    printf 'REM Generated by Script/lan_win.sh (%s). Private, do not commit.\r\n' "$(date '+%Y-%m-%d %H:%M:%S')"
    printf 'set "CHAN_LAN_MODE=1"\r\n'
    printf 'set "CHAN_LAN_HOST=%s"\r\n' "$(bat_escape "$HOST")"
    printf 'set "CHAN_DUCKDB_REMOTE_URL=%s"\r\n' "$(bat_escape "$URL")"
    printf 'set "CHAN_LAN_TOKEN=%s"\r\n' "$(bat_escape "$TOKEN")"
    printf 'set "PG_DSN=%s"\r\n' "$(bat_escape "$MAC_PG_DSN")"
} > "$TMP_BAT"
mv "$TMP_BAT" "$ENV_LAN_BAT"

MASKED_DSN="$(printf '%s' "$MAC_PG_DSN" | sed 's/password=[^ ]*/password=***/g')"
say "Mac 网关      : $URL"
say "PostgreSQL    : $MASKED_DSN"
say "已写入环境文件: Script/env.lan.sh（权限 600）、Script/env.lan.bat"

if [ "$NO_START" = 1 ]; then
    printf '\n[lan_win] 后续用法：\n'
    printf '  - 在本终端运行数据/补算脚本前先执行：source Script/env.lan.sh\n'
    printf '  - 启动局域网态后端：bash Script/lan_win.sh（不加 --no-start）或 CHAN_LAN_MODE=1 bash Script/start_backend.sh\n'
    printf '  - Windows 批处理入口：set CHAN_LAN_MODE=1 && Script\\start_backend.bat（会自动 call Script\\env.lan.bat）\n'
    printf '  - 离网回本地开发：新开终端直接运行原启动脚本（不要设置 CHAN_LAN_MODE）\n'
    exit 0
fi

export CHAN_LAN_MODE=1
# bash 3.2 在 set -u 下展开空数组会报 unbound variable，用 ${arr[@]+"${arr[@]}"} 兼容
exec bash "$ROOT_DIR/Script/start_backend.sh" ${PASSTHRU[@]+"${PASSTHRU[@]}"}
