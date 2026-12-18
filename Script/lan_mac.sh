#!/usr/bin/env bash
# ============================================================================
# Script/lan_mac.sh — Mac 局域网宿主启动脚本（PG 局域网接入 + DuckDB 网关）
#
# 用法（在仓库任意目录均可）:
#   bash Script/lan_mac.sh                 # 配置 PG 局域网接入并前台启动 DuckDB 网关
#   bash Script/lan_mac.sh --with-backend  # 后台启动网关后，再启动 Mac 本地后端
#   bash Script/lan_mac.sh --port 8012     # 指定 DuckDB 网关端口（默认 8012）
#   bash Script/lan_mac.sh --no-discovery  # 关闭 UDP 局域网发现（Windows 需手动 --host）
#   bash Script/lan_mac.sh --skip-pg-config  # 不改 PG 配置（假定已手动放通）
#   bash Script/lan_mac.sh --revert-pg     # 移除本脚本写入的 PG 局域网配置
#
# 说明:
#   - 本机私有配置写入 Script/env.lan.mac.sh（已 gitignore，权限 600）
#   - PG 配置幂等：listen_addresses='*'、pg_hba.conf 末尾追加带标记的网段规则
#     （改动前备份 pg_hba.conf.chan-lan.bak）
#   - Ctrl+C 停止前台网关；--with-backend 时退出会同时停止后台网关
#   - 需要本机已运行 PostgreSQL 且存在 .venv（先跑过 Script/init_mac.sh）
# ============================================================================

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

# 本机私有环境变量（PG_DSN / MAIRUI_LICENCE 等；不存在时跳过）
if [ -f "$ROOT_DIR/Script/env.local.sh" ]; then
    # shellcheck disable=SC1091
    . "$ROOT_DIR/Script/env.local.sh"
fi

# ---- 默认值与参数 ----
CLI_PORT=""
CLI_DISC_PORT=""
CLI_TOKEN=""
NO_DISCOVERY=0
SKIP_PG=0
WITH_BACKEND=0
REVERT_PG=0
BACKEND_ARGS=()

usage() {
    cat <<'EOF'
Script/lan_mac.sh — Mac 局域网宿主启动脚本

  --port <n>            DuckDB 网关端口（默认 8012）
  --discovery-port <n>  UDP 发现端口（默认 8013）
  --no-discovery        关闭 UDP 局域网发现
  --token <t>           指定 LAN token（默认沿用/生成 Script/env.lan.mac.sh 中的值）
  --skip-pg-config      不改 PostgreSQL 的 listen_addresses / pg_hba.conf
  --with-backend        后台启动 DuckDB 网关后，再启动 Mac 本地后端
  --revert-pg           移除本脚本写入的 PG 局域网配置并退出
  -h, --help            显示帮助

  -- 之后的参数会透传给 Script/start_backend.sh（配合 --with-backend 使用）
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --port) shift; CLI_PORT="${1:-}" ;;
        --port=*) CLI_PORT="${1#*=}" ;;
        --discovery-port) shift; CLI_DISC_PORT="${1:-}" ;;
        --discovery-port=*) CLI_DISC_PORT="${1#*=}" ;;
        --token) shift; CLI_TOKEN="${1:-}" ;;
        --token=*) CLI_TOKEN="${1#*=}" ;;
        --no-discovery) NO_DISCOVERY=1 ;;
        --skip-pg-config) SKIP_PG=1 ;;
        --with-backend) WITH_BACKEND=1 ;;
        --revert-pg) REVERT_PG=1 ;;
        -h|--help) usage; exit 0 ;;
        --) shift; BACKEND_ARGS=("$@"); break ;;
        *) printf '未知参数: %s\n' "$1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done

say()  { printf '[lan_mac] %s\n' "$*"; }
warn() { printf '[lan_mac] ⚠ %s\n' "$*" >&2; }
die()  { printf '[lan_mac] ✗ %s\n' "$*" >&2; exit 1; }

case "$(uname -s)" in
    Darwin) ;;
    *) warn "当前系统是 $(uname -s)，不是 macOS；脚本继续（仅 brew 分支不适用）" ;;
esac

# ---- 虚拟环境 / Python ----
if [ -x "$ROOT_DIR/.venv/bin/python" ]; then
    PY="$ROOT_DIR/.venv/bin/python"
elif [ -x "$ROOT_DIR/.venv/Scripts/python.exe" ]; then
    PY="$ROOT_DIR/.venv/Scripts/python.exe"
else
    die "未找到虚拟环境 .venv；请先执行 bash Script/init_mac.sh"
fi

# ---- 本机私有 LAN 配置（env.lan.mac.sh）----
ENV_LAN_MAC="$ROOT_DIR/Script/env.lan.mac.sh"
if [ -f "$ENV_LAN_MAC" ]; then
    # shellcheck disable=SC1091
    . "$ENV_LAN_MAC"
fi

random_secret() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 16
    elif command -v shasum >/dev/null 2>&1; then
        printf '%s-%s-%s' "$(date +%s)" "$RANDOM" "$RANDOM" | shasum -a 256 | cut -c1-32
    elif command -v sha256sum >/dev/null 2>&1; then
        printf '%s-%s-%s' "$(date +%s)" "$RANDOM" "$RANDOM" | sha256sum | cut -c1-32
    else
        printf '%s-%s-%s' "$(date +%s)" "$RANDOM" "$RANDOM"
    fi
}

TOKEN="${CHAN_LAN_TOKEN:-}"
[ -n "$CLI_TOKEN" ] && TOKEN="$CLI_TOKEN"
[ -n "$TOKEN" ] || TOKEN="$(random_secret)"

LAN_PORT="${CHAN_LAN_DUCKDB_PORT:-8012}"
[ -n "$CLI_PORT" ] && LAN_PORT="$CLI_PORT"
DISC_PORT="${CHAN_LAN_DISCOVERY_PORT:-8013}"
[ -n "$CLI_DISC_PORT" ] && DISC_PORT="$CLI_DISC_PORT"

case "$LAN_PORT" in ''|*[!0-9]*) die "--port 必须是正整数（收到：$LAN_PORT）" ;; esac
case "$DISC_PORT" in ''|*[!0-9]*) die "--discovery-port 必须是正整数（收到：$DISC_PORT）" ;; esac

sq() {
    # 单引号安全转义：值里含 ' 时不会破坏生成的 env 文件
    printf '%s' "$1" | sed "s/'/'\\\\''/g"
}

write_mac_env() {
    local tmp="${ENV_LAN_MAC}.tmp.$$"
    {
        printf '# 由 Script/lan_mac.sh 生成（%s）。本机私有配置，勿提交。\n' "$(date '+%Y-%m-%d %H:%M:%S')"
        printf "export CHAN_LAN_TOKEN='%s'\n" "$(sq "$TOKEN")"
        printf "export CHAN_LAN_DUCKDB_PORT='%s'\n" "$(sq "$LAN_PORT")"
        printf "export CHAN_LAN_PG_LISTEN_CHANGED='%s'\n" "$(sq "${LISTEN_CHANGED:-0}")"
    } > "$tmp"
    chmod 600 "$tmp" 2>/dev/null || true
    mv "$tmp" "$ENV_LAN_MAC"
    say "已写入本机 LAN 配置：Script/env.lan.mac.sh（权限 600）"
}
# 注意：write_mac_env 的调用放在 PG 配置之后（要记录是否改过 listen_addresses），
# 且 --revert-pg 分支不写配置，避免回滚时顺手换掉 token。

# ---- 定位局域网 IP ----
detect_lan_ip() {
    local iface ip
    if command -v ipconfig >/dev/null 2>&1; then
        for iface in en0 en1 en2 en3 en4; do
            ip="$(ipconfig getifaddr "$iface" 2>/dev/null || true)"
            if [ -n "$ip" ]; then
                printf '%s\n' "$ip"
                return 0
            fi
        done
    fi
    if command -v route >/dev/null 2>&1 && command -v ipconfig >/dev/null 2>&1; then
        iface="$(route -n get default 2>/dev/null | awk '/interface:/{print $2; exit}' || true)"
        if [ -n "$iface" ]; then
            ip="$(ipconfig getifaddr "$iface" 2>/dev/null || true)"
            if [ -n "$ip" ]; then
                printf '%s\n' "$ip"
                return 0
            fi
        fi
    fi
    if command -v ip >/dev/null 2>&1; then
        ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}' || true)"
        if [ -n "$ip" ]; then
            printf '%s\n' "$ip"
            return 0
        fi
    fi
    if command -v ifconfig >/dev/null 2>&1; then
        ip="$(ifconfig 2>/dev/null | awk '/inet / && $2 != "127.0.0.1" {print $2; exit}' || true)"
        if [ -n "$ip" ]; then
            printf '%s\n' "$ip"
            return 0
        fi
    fi
    return 1
}

if [ -n "${CHAN_LAN_IP:-}" ]; then
    LAN_IP="$CHAN_LAN_IP"
else
    LAN_IP="$(detect_lan_ip || true)"
fi
[ -n "$LAN_IP" ] || die "无法自动识别本机局域网 IP；请设置 CHAN_LAN_IP=<ip> 后重跑"

# ---- DSN 工具（psycopg2 parse_dsn/make_dsn 同时支持 key=value 与 URI）----
dsn_field() {
    "$PY" - "$1" "$2" <<'PY'
import sys
try:
    from psycopg2.extensions import parse_dsn
    print(parse_dsn(sys.argv[1]).get(sys.argv[2], ""))
except Exception:
    print("")
PY
}

build_lan_dsn() {
    "$PY" - "$1" "$2" "$3" <<'PY'
import sys
from psycopg2.extensions import make_dsn, parse_dsn
parts = parse_dsn(sys.argv[1] or "")
parts["host"] = sys.argv[2]
parts["password"] = sys.argv[3]
print(make_dsn(**parts))
PY
}

LOCAL_PG_DSN="${PG_DSN:-host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres}"
PG_USER="$(dsn_field "$LOCAL_PG_DSN" user)"
PG_USER="${PG_USER:-postgres}"
PG_DB="$(dsn_field "$LOCAL_PG_DSN" dbname)"
PG_DB="${PG_DB:-chan}"
PG_PORT="$(dsn_field "$LOCAL_PG_DSN" port)"
PG_PORT="${PG_PORT:-5432}"
PG_PASS="$(dsn_field "$LOCAL_PG_DSN" password)"
if [ -z "$PG_PASS" ]; then
    PG_PASS="${LAN_PG_PASSWORD:-}"
fi
if [ -z "$PG_PASS" ]; then
    if [ "$PG_USER" = "postgres" ]; then
        PG_PASS="postgres"
    else
        die "PG_DSN 未包含 password 且未设置 LAN_PG_PASSWORD；无法为局域网访问准备口令"
    fi
fi
case "$PG_USER" in ''|*[!A-Za-z0-9_]*) die "PG 用户名不合法：$PG_USER" ;; esac
case "$PG_DB" in ''|*[!A-Za-z0-9_]*) die "PG 数据库名不合法：$PG_DB" ;; esac
case "$PG_PORT" in ''|*[!0-9]*) die "PG 端口不合法：$PG_PORT" ;; esac
MAC_PG_DSN="$(build_lan_dsn "$LOCAL_PG_DSN" "$LAN_IP" "$PG_PASS")"

# 连接串里的口令不进进程命令行（ps 可见）：口令走 PGPASSWORD，DSN 去掉 password 字段。
strip_dsn_password() {
    "$PY" - "$1" <<'PY'
import sys
from psycopg2.extensions import make_dsn, parse_dsn
parts = parse_dsn(sys.argv[1] or "")
parts.pop("password", None)
print(make_dsn(**parts))
PY
}
LOCAL_PG_DSN_NOPASS="$(strip_dsn_password "$LOCAL_PG_DSN")"

psql_local() {
    PGPASSWORD="$PG_PASS" psql -w -d "$LOCAL_PG_DSN_NOPASS" -tAc "$1"
}

psql_admin() {
    PGPASSWORD="$PG_PASS" psql -w -d "$LOCAL_PG_DSN_NOPASS" "$@"
}

derive_cidr() {
    case "$1" in
        192.168.*) printf '192.168.0.0/16' ;;
        10.*) printf '10.0.0.0/8' ;;
        172.1[6-9].*|172.2[0-9].*|172.3[0-1].*) printf '172.16.0.0/12' ;;
        *) printf '%s.0/24' "$(printf '%s' "$1" | awk -F. '{print $1"."$2"."$3}')" ;;
    esac
}

update_hba() {
    local hba="$1" cidr="$2" mode="$3"
    "$PY" - "$hba" "$cidr" "$mode" <<'PY'
import os
import shutil
import sys
import tempfile

hba, cidr, mode = sys.argv[1], sys.argv[2], sys.argv[3]
start_marker = "# >>> chan-lan"
end_marker = "# <<< chan-lan"
with open(hba, "r", encoding="utf-8") as fh:
    original = fh.read().splitlines()
out = []
skip = False
for line in original:
    stripped = line.strip()
    if stripped == start_marker:
        skip = True
        continue
    if stripped == end_marker:
        skip = False
        continue
    if not skip:
        out.append(line)
if mode == "add":
    out.extend([start_marker, f"host    all    all    {cidr}    scram-sha-256", end_marker])
if out == original:
    print("unchanged")
    raise SystemExit(0)
bak = hba + ".chan-lan.bak"
if not os.path.exists(bak):
    shutil.copy2(hba, bak)
directory = os.path.dirname(hba) or "."
fd, tmp = tempfile.mkstemp(prefix=".chan-lan-hba-", dir=directory)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    fh.write("\n".join(out) + "\n")
shutil.copymode(hba, tmp)
os.replace(tmp, hba)
print("changed")
PY
}

restart_pg() {
    local data_dir="$1" psql_dir formula
    psql_dir="$(dirname "$(command -v psql)")"
    if [ -x "$psql_dir/pg_ctl" ]; then
        if "$psql_dir/pg_ctl" -D "$data_dir" -m fast restart >/dev/null 2>&1; then
            return 0
        fi
    fi
    if command -v pg_ctl >/dev/null 2>&1; then
        if pg_ctl -D "$data_dir" -m fast restart >/dev/null 2>&1; then
            return 0
        fi
    fi
    if command -v brew >/dev/null 2>&1; then
        formula="$(brew list --formula 2>/dev/null | grep '^postgresql' | head -n 1 || true)"
        if [ -n "$formula" ]; then
            if brew services restart "$formula" >/dev/null 2>&1; then
                return 0
            fi
        fi
    fi
    return 1
}

wait_pg_local() {
    local i=0
    while [ "$i" -lt 20 ]; do
        if psql_local "SELECT 1" >/dev/null 2>&1; then
            return 0
        fi
        sleep 1
        i=$((i + 1))
    done
    return 1
}

if [ "$REVERT_PG" = 1 ]; then
    command -v psql >/dev/null 2>&1 || die "未找到 psql"
    psql_local "SELECT 1" >/dev/null 2>&1 || die "无法连接本地 PostgreSQL（DSN：$LOCAL_PG_DSN_NOPASS）"
    DATA_DIR="$(psql_local "SHOW data_directory" | tr -d '\r' | sed 's/^ *//;s/ *$//')"
    HBA_FILE="$(psql_local "SHOW hba_file" | tr -d '\r' | sed 's/^ *//;s/ *$//')"
    [ -n "$HBA_FILE" ] || HBA_FILE="$DATA_DIR/pg_hba.conf"
    update_hba "$HBA_FILE" "" remove >/dev/null
    psql_admin -q -c "ALTER SYSTEM RESET listen_addresses" >/dev/null 2>&1 || warn "重置 listen_addresses 失败（可手动 ALTER SYSTEM RESET listen_addresses）"
    psql_admin -q -c "SELECT pg_reload_conf()" >/dev/null 2>&1 || true
    # listen_addresses 需要重启才生效；本脚本没改过它（记录为 0）时不必重启，
    # 避免回滚动作无谓地打断 Mac 上的其他连接。缺记录（旧配置文件）时仍重启。
    if [ "${CHAN_LAN_PG_LISTEN_CHANGED:-}" = "0" ]; then
        say "已移除 pg_hba 标记规则并重置 listen_addresses（本脚本未改过监听地址，无需重启）"
    elif restart_pg "$DATA_DIR" && wait_pg_local; then
        say "已恢复 PostgreSQL 本地监听配置（备份：$HBA_FILE.chan-lan.bak）"
    else
        warn "pg_hba 已移除标记规则，但重启 PostgreSQL 失败；请手动执行："
        warn "  pg_ctl -D \"$DATA_DIR\" -m fast restart"
    fi
    exit 0
fi

# ---- PostgreSQL 局域网接入 ----
if [ "$SKIP_PG" = 1 ]; then
    warn "已跳过 PG 配置（--skip-pg-config）；请自行确认 PG 已监听局域网且允许 $LAN_IP 连接"
else
    command -v psql >/dev/null 2>&1 || die "未找到 psql；请安装 PostgreSQL（brew install postgresql@16）"
    if ! psql_local "SELECT 1" >/dev/null 2>&1; then
        die "无法连接本地 PostgreSQL（DSN：$LOCAL_PG_DSN_NOPASS）；请先启动 PG 服务"
    fi

    PG_PASS_SQL="$(printf '%s' "$PG_PASS" | sed "s/'/''/g")"
    if ! psql_admin -v ON_ERROR_STOP=1 -q \
        -c "SET password_encryption = 'scram-sha-256'" \
        -c "ALTER ROLE $PG_USER WITH PASSWORD '$PG_PASS_SQL'" >/dev/null 2>&1; then
        warn "无法设置角色 $PG_USER 的口令（可能需要超级用户）；若远程认证失败请手动 ALTER ROLE"
    fi

    DATA_DIR="$(psql_local "SHOW data_directory" | tr -d '\r' | sed 's/^ *//;s/ *$//')"
    HBA_FILE="$(psql_local "SHOW hba_file" | tr -d '\r' | sed 's/^ *//;s/ *$//')"
    [ -n "$HBA_FILE" ] || HBA_FILE="$DATA_DIR/pg_hba.conf"
    [ -n "$DATA_DIR" ] || die "无法读取 PostgreSQL data_directory"

    LISTEN_ADDR="$(psql_local "SHOW listen_addresses" | tr -d '\r' | sed 's/^ *//;s/ *$//')"
    LISTEN_CHANGED=0
    if [ "$LISTEN_ADDR" != "*" ] && [ "$LISTEN_ADDR" != "0.0.0.0" ]; then
        psql_admin -v ON_ERROR_STOP=1 -q \
            -c "ALTER SYSTEM SET listen_addresses = '*'" \
            || die "设置 listen_addresses='*' 失败（需要超级用户权限）；可手动修改 postgresql.conf"
        LISTEN_CHANGED=1
        say "已设置 listen_addresses='*'（需重启 PostgreSQL）"
    fi

    CIDR="$(derive_cidr "$LAN_IP")"
    if [ "$(update_hba "$HBA_FILE" "$CIDR" add)" = "changed" ]; then
        say "已向 pg_hba.conf 追加局域网规则：$CIDR → scram-sha-256（已备份 .chan-lan.bak）"
        psql_admin -q -c "SELECT pg_reload_conf()" >/dev/null 2>&1 || true
    else
        say "pg_hba.conf 已包含相同的局域网规则（$CIDR）"
    fi

    if [ "$LISTEN_CHANGED" = 1 ]; then
        say "正在重启 PostgreSQL 以应用 listen_addresses..."
        if ! restart_pg "$DATA_DIR" || ! wait_pg_local; then
            die "重启 PostgreSQL 失败；请手动执行：pg_ctl -D \"$DATA_DIR\" -m fast restart（或 brew services restart postgresql@16）"
        fi
    fi

    if ! PGPASSWORD="$PG_PASS" psql -w -h "$LAN_IP" -p "$PG_PORT" -U "$PG_USER" -d "$PG_DB" \
        -tAc "SELECT 1" >/dev/null 2>&1; then
        warn "经局域网地址连接 PG 自测失败（$LAN_IP:$PG_PORT）：请检查"
        warn "  1) PostgreSQL 已重启并监听 *（SHOW listen_addresses）"
        warn "  2) pg_hba.conf 含规则：host all all $CIDR scram-sha-256"
        warn "  3) macOS 防火墙放行 psql/postgres 入站"
        warn "  4) 角色 $PG_USER 口令为 8 位以上且与服务端 password_encryption 匹配"
        exit 1
    fi
    say "PostgreSQL 局域网接入就绪：$PG_USER@$LAN_IP:$PG_PORT/$PG_DB"
fi

# PG 配置完成后再落盘（要记录是否改过 listen_addresses，供 --revert-pg 判断是否需要重启）
write_mac_env

# ---- DuckDB 网关 ----
HEALTH_URL="http://127.0.0.1:${LAN_PORT}/health"
GATEWAY_ALREADY=0
if "$PY" -c "import requests,sys; r=requests.get(sys.argv[1], timeout=1); sys.exit(0 if r.status_code==200 else 1)" "$HEALTH_URL" >/dev/null 2>&1; then
    GATEWAY_ALREADY=1
    say "DuckDB 网关已在端口 $LAN_PORT 运行（沿用现有进程）"
else
    if "$PY" -c "import socket,sys; s=socket.socket(); s.settimeout(1); sys.exit(0 if s.connect_ex(('127.0.0.1', int(sys.argv[1]))) == 0 else 1)" "$LAN_PORT" >/dev/null 2>&1; then
        die "端口 $LAN_PORT 已被其他进程占用；请换一个未被占用的端口：bash Script/lan_mac.sh --port 8022"
    fi
fi

export PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}"
export DUCKDB_PATH="${DUCKDB_PATH:-$ROOT_DIR/Data/kl_store.duckdb}"
export CHAN_LAN_TOKEN="$TOKEN"
export CHAN_LAN_DUCKDB_PORT="$LAN_PORT"
export CHAN_LAN_PG_PORT="$PG_PORT"
if [ "$NO_DISCOVERY" = 1 ]; then
    export CHAN_LAN_DISCOVERY=0
else
    export CHAN_LAN_DISCOVERY_PORT="$DISC_PORT"
fi

if [ ! -f "$DUCKDB_PATH" ]; then
    warn "DuckDB 文件不存在：$DUCKDB_PATH（读写操作将自动创建；建议先在 Mac 上灌数）"
fi

say "Mac 局域网 IP : $LAN_IP"
say "DuckDB 网关   : http://$LAN_IP:$LAN_PORT"
say "PostgreSQL    : $MAC_PG_DSN"
say "LAN token     : $TOKEN"
printf '\n[lan_mac] 在 Windows（Git Bash）执行：\n  MAC_HOST=%s LAN_TOKEN=%s bash Script/lan_win.sh\n\n' "$LAN_IP" "$TOKEN"

start_gateway_foreground() {
    exec "$PY" -m uvicorn WebAPI.lan_gateway:app --host 0.0.0.0 --port "$LAN_PORT"
}

if [ "$WITH_BACKEND" != 1 ]; then
    if [ "$GATEWAY_ALREADY" = 1 ]; then
        say "不重复启动网关；按 Ctrl+C 退出本脚本不会停止已在运行的网关"
        exit 0
    fi
    say "前台启动 DuckDB 网关（Ctrl+C 停止）..."
    start_gateway_foreground
fi

LOG_DIR="$ROOT_DIR/Log"
mkdir -p "$LOG_DIR"
GW_PID=""
if [ "$GATEWAY_ALREADY" = 1 ]; then
    say "复用已在端口 $LAN_PORT 运行的 DuckDB 网关"
else
    LOG_FILE="$LOG_DIR/lan_gateway_$(date +%Y%m%d_%H%M%S).log"
    say "后台启动 DuckDB 网关（日志：$LOG_FILE）..."
    "$PY" -m uvicorn WebAPI.lan_gateway:app --host 0.0.0.0 --port "$LAN_PORT" >"$LOG_FILE" 2>&1 &
    GW_PID=$!
    cleanup_gateway() {
        [ -n "$GW_PID" ] && kill "$GW_PID" 2>/dev/null || true
    }
    trap cleanup_gateway EXIT INT TERM

    READY=0
    i=0
    while [ "$i" -lt 20 ]; do
        if "$PY" -c "import requests,sys; r=requests.get(sys.argv[1], timeout=1); sys.exit(0 if r.status_code==200 else 1)" "$HEALTH_URL" >/dev/null 2>&1; then
            READY=1
            break
        fi
        sleep 0.5
        i=$((i + 1))
    done
    [ "$READY" = 1 ] || die "DuckDB 网关启动失败，详见日志：$LOG_FILE"
fi

say "启动 Mac 本地后端..."
set +e
# bash 3.2（macOS 自带）在 set -u 下展开空数组会报 unbound variable，
# 用 ${arr[@]+"${arr[@]}"} 兼容旧版 bash。
bash "$ROOT_DIR/Script/start_backend.sh" ${BACKEND_ARGS[@]+"${BACKEND_ARGS[@]}"}
BACKEND_RC=$?
set -e
exit "$BACKEND_RC"
