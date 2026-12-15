#!/usr/bin/env bash
# ============================================================================
# Script/init_mac.sh — 代码同步到 macOS 后的首次初始化（幂等，可重复执行）
# ============================================================================
# 覆盖 Phase 0–7 引入的全部数据侧依赖：
#   - Python ≥3.11 虚拟环境 + Script/requirements.txt（含 duckdb / psycopg2 / akshare）；
#   - PostgreSQL：建角色/建库 → WebAPI/init.sql（RBAC 种子 + chan_stable_prefix 等）
#     → 各 store 的惰性 DDL → update-mac.sql → update-win.sql（Windows 是参考基准库，
#     两侧变更都幂等，Mac 新库需要两边都应用才能与代码契约对齐）；
#   - DuckDB：Data/kl_store.duckdb（首次自动建库，建 kline 表/索引）；
#   - 交易日历（麦蕊证书可用时落 PG）；
#   - 可选示例行情（默认 8 只日线）→ PG stock 主数据 → 买卖点首算；
#   - 可选前端 npm 依赖与构建、可选全量门禁。
#
# 用法（在仓库根目录，或任意目录用绝对路径调用）：
#   bash Script/init_mac.sh                    # 依赖 + 库结构 + （有证书时）示例行情
#   bash Script/init_mac.sh --db-only          # 只初始化数据库结构，不联网拉行情
#   bash Script/init_mac.sh --with-data --source baostock   # 无麦蕊证书时用 BaoStock 示例
#   bash Script/init_mac.sh --full-data        # 全市场日线灌数（很慢，需二次确认）
#   bash Script/init_mac.sh --with-front       # 额外 npm ci && npm run build
#   bash Script/init_mac.sh --with-tests       # 额外跑 bash Script/ci_gate.sh
#   bash Script/init_mac.sh --install-prereqs  # 允许 brew 安装/启动 Python、PostgreSQL
#   bash Script/init_mac.sh --pg-dsn "host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres"
#   bash Script/init_mac.sh --licence "<麦蕊 36 位证书>"   # 也可先 export MAIRUI_LICENCE
#
# 退出码：0 成功（数据阶段个别失败只告警）；1 关键步骤失败；2 参数错误。
#
# 注意：
#   - 运行前先停掉后端/灌数进程：DuckDB 单文件只允许一个写进程；
#   - 脚本会把本机配置写入 Script/env.local.sh（已被 .gitignore 忽略），
#     start_backend.sh / sync_kl.sh / sync_stock_meta.sh 会自动加载它；
#   - 仓库索引里同时存在 Front/ 与 front/ 两种大小写路径（历史遗留）。macOS
#     默认卷大小写不敏感时无影响；若放在大小写敏感卷上，前端构建会缺文件。
# ============================================================================

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

LOG_DIR="$ROOT_DIR/Log"
mkdir -p "$LOG_DIR"
TS="$(date +%Y%m%d_%H%M%S)"
LOG_FILE="$LOG_DIR/init_mac_${TS}.log"

# ---- 本机私有环境变量（先加载，重跑时沿用上次的 PG_DSN / 证书） ----
if [ -f "$ROOT_DIR/Script/env.local.sh" ]; then
    # shellcheck disable=SC1091
    . "$ROOT_DIR/Script/env.local.sh"
fi
if [ -f "$ROOT_DIR/Script/wecom_env.local.sh" ]; then
    # shellcheck disable=SC1091
    . "$ROOT_DIR/Script/wecom_env.local.sh"
fi
PG_DSN="${PG_DSN:-}"
MAIRUI_LICENCE="${MAIRUI_LICENCE:-}"
CHAN_JWT_SECRET="${CHAN_JWT_SECRET:-}"

# ---- 默认值 ----
DO_DEPS=1
DO_DB=1
DO_DATA=auto          # auto=有证书就拉示例行情；0=不拉；1=拉
DO_FRONT=0
DO_TESTS=0
ALLOW_BREW=0
ASSUME_YES=0
FULL_DATA=0
WITH_META=0
WITH_SECTORS=0
SAMPLE=8
SOURCE=auto           # auto / mairui / baostock
DUCKDB_PATH="Data/kl_store.duckdb"

usage() {
    sed -n '2,33p' "$0" | sed 's/^# \{0,1\}//'
}

say()  { printf '[init_mac] %s\n' "$*"; }
warn() { printf '[init_mac] ⚠ %s\n' "$*" >&2; }
die()  { printf '[init_mac] ✗ %s\n' "$*" >&2; exit 1; }
step() { printf '\n[init_mac] ==== %s ====\n' "$*"; }

# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------
while [ $# -gt 0 ]; do
    case "$1" in
        --db-only|--no-data) DO_DATA=0 ;;
        --with-data) DO_DATA=1 ;;
        --full-data) DO_DATA=1; FULL_DATA=1 ;;
        --skip-deps) DO_DEPS=0 ;;
        --with-front) DO_FRONT=1 ;;
        --with-tests) DO_TESTS=1 ;;
        --with-meta) WITH_META=1 ;;
        --with-sectors) WITH_SECTORS=1 ;;
        --install-prereqs) ALLOW_BREW=1 ;;
        --yes|-y) ASSUME_YES=1 ;;
        --sample) shift; SAMPLE="${1:-8}" ;;
        --sample=*) SAMPLE="${1#*=}" ;;
        --source) shift; SOURCE="${1:-auto}" ;;
        --source=*) SOURCE="${1#*=}" ;;
        --pg-dsn) shift; PG_DSN="${1:-}" ;;
        --pg-dsn=*) PG_DSN="${1#*=}" ;;
        --licence) shift; MAIRUI_LICENCE="${1:-}" ;;
        --licence=*) MAIRUI_LICENCE="${1#*=}" ;;
        --duckdb) shift; DUCKDB_PATH="${1:-Data/kl_store.duckdb}" ;;
        --duckdb=*) DUCKDB_PATH="${1#*=}" ;;
        -h|--help) usage; exit 0 ;;
        *) printf '未知参数: %s\n' "$1" >&2; usage; exit 2 ;;
    esac
    shift
done

case "$SOURCE" in
    auto|mairui|baostock) ;;
    *) die "--source 只支持 auto / mairui / baostock（收到：${SOURCE}）" ;;
esac
case "$SAMPLE" in
    ''|*[!0-9]*) die "--sample 必须是正整数（收到：${SAMPLE}）" ;;
esac
[ "$SAMPLE" -gt 0 ] || die "--sample 必须大于 0"

# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
random_secret() {
    if command -v openssl >/dev/null 2>&1; then
        openssl rand -hex 16
    elif command -v shasum >/dev/null 2>&1; then
        printf '%s-%s-%s' "$(date +%s)" "$RANDOM" "$RANDOM" \
            | shasum -a 256 | cut -c1-32
    elif command -v sha256sum >/dev/null 2>&1; then
        printf '%s-%s-%s' "$(date +%s)" "$RANDOM" "$RANDOM" \
            | sha256sum | cut -c1-32
    else
        printf '%s-%s-%s' "$(date +%s)" "$RANDOM" "$RANDOM"
    fi
}

# 从 libpq conninfo / URI 中取 dbname
dsn_dbname() {
    local dsn="$1" rest
    case "$dsn" in
        postgresql://*|postgres://*)
            rest="${dsn#*://}"
            case "$rest" in
                */*)
                    rest="${rest#*/}"
                    printf '%s\n' "${rest%%\?*}"
                    ;;
                *) printf '\n' ;;
            esac
            ;;
        *)
            printf '%s\n' "$dsn" | sed -n 's/.*dbname=\([^ ]*\).*/\1/p'
            ;;
    esac
}

# 从 libpq conninfo / URI 中取 user（取不到返回空）
dsn_user() {
    local dsn="$1" rest
    case "$dsn" in
        postgresql://*|postgres://*)
            rest="${dsn#*://}"
            case "$rest" in
                *@*)
                    rest="${rest%%@*}"
                    printf '%s\n' "${rest%%:*}"
                    ;;
                *) printf '\n' ;;
            esac
            ;;
        *)
            printf '%s\n' "$dsn" | sed -n 's/.*user=\([^ ]*\).*/\1/p'
            ;;
    esac
}

# 把 DSN 的库名替换成 $2（尽量保留其它参数）
dsn_with_db() {
    local dsn="$1" db="$2"
    case "$dsn" in
        postgresql://*|postgres://*)
            local scheme="${dsn%%://*}://" rest="${dsn#*://}"
            local hostpart="${rest%%/*}" tail=""
            case "$rest" in *\?*) tail="?${rest#*\?}" ;; esac
            printf '%s%s/%s%s\n' "$scheme" "$hostpart" "$db" "$tail"
            ;;
        *)
            if printf '%s' "$dsn" | grep -q 'dbname='; then
                printf '%s\n' "$dsn" | sed "s/dbname=[^ ]*/dbname=$db/"
            else
                printf '%s dbname=%s\n' "$dsn" "$db"
            fi
            ;;
    esac
}

psql_ok() {
    psql -w -d "$1" -tAc 'SELECT 1' >/dev/null 2>&1
}

# ---------------------------------------------------------------------------
# 0. 预检
# ---------------------------------------------------------------------------
step "预检"
if [ "$(uname -s)" != "Darwin" ]; then
    warn "当前系统是 $(uname -s)，不是 macOS；脚本继续（Linux 同样适用，仅 brew 分支不适用）"
fi
say "仓库：$ROOT_DIR"
if git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    say "代码版本：$(git rev-parse --short HEAD) @ $(git rev-parse --abbrev-ref HEAD)"
    FRONT_LC="$(git ls-files | grep -c '^front/' || true)"
    FRONT_UC="$(git ls-files | grep -c '^Front/' || true)"
    if [ "$FRONT_LC" -gt 0 ] && [ "$FRONT_UC" -gt 0 ]; then
        if [ "$(git config --get core.ignorecase || true)" != "true" ]; then
            warn "仓库索引同时含 Front/ 与 front/，当前卷大小写敏感：前端会缺文件。"
            warn "建议改用 macOS 默认（大小写不敏感）卷，或先统一索引大小写再构建前端。"
        fi
    fi
else
    warn "当前目录不是 git 仓库（代码同步可能未完成）"
fi
if command -v pgrep >/dev/null 2>&1 \
    && pgrep -f "uvicorn WebAPI.main:app" >/dev/null 2>&1; then
    warn "检测到后端仍在运行：DuckDB 单写者会与初始化抢锁，建议先停止再重跑"
fi

# ---------------------------------------------------------------------------
# 1. 依赖
# ---------------------------------------------------------------------------
find_python() {
    local c
    for c in python3.13 python3.12 python3.11 python3; do
        if command -v "$c" >/dev/null 2>&1 \
            && "$c" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)' >/dev/null 2>&1; then
            printf '%s\n' "$c"
            return 0
        fi
    done
    return 1
}

if [ "$DO_DEPS" = 1 ]; then
    step "Python 依赖"
    PY_BOOT="$(find_python || true)"
    if [ -z "$PY_BOOT" ]; then
        if [ "$ALLOW_BREW" = 1 ] && command -v brew >/dev/null 2>&1; then
            say "未找到 Python ≥3.11，尝试 brew install python@3.12"
            brew install python@3.12
            PY_BOOT="$(find_python || true)"
        fi
    fi
    [ -n "$PY_BOOT" ] || die "未找到 Python ≥3.11。请安装：brew install python@3.12，或从 python.org 安装后重跑"

    if [ ! -x ".venv/bin/python" ] && [ ! -x ".venv/Scripts/python.exe" ]; then
        say "创建虚拟环境 .venv（${PY_BOOT}）"
        "$PY_BOOT" -m venv .venv
    else
        say "复用已有虚拟环境 .venv"
    fi

    PY=""
    if [ -x ".venv/bin/python" ]; then
        PY="$ROOT_DIR/.venv/bin/python"
    elif [ -x ".venv/Scripts/python.exe" ]; then
        PY="$ROOT_DIR/.venv/Scripts/python.exe"   # Windows(Git Bash) 复用
    fi
    [ -n "$PY" ] || die "虚拟环境创建后找不到解释器（.venv/bin 或 .venv/Scripts）"

    if ! "$PY" -c 'import fastapi, uvicorn, duckdb, psycopg2, pandas, numpy, akshare, bcrypt, requests, exchange_calendars' >/dev/null 2>&1; then
        say "安装 Script/requirements.txt（首次约 1–3 分钟）"
        "$PY" -m pip install --upgrade pip
        "$PY" -m pip install -r Script/requirements.txt
    else
        say "核心依赖已安装，跳过 pip（需要强制重装时删掉 .venv 再跑）"
    fi
    if [ "$DO_TESTS" = 1 ]; then
        "$PY" -m pip install -r Script/requirements-dev.txt
    fi
else
    PY=""
    if [ -x ".venv/bin/python" ]; then
        PY="$ROOT_DIR/.venv/bin/python"
    elif [ -x ".venv/Scripts/python.exe" ]; then
        PY="$ROOT_DIR/.venv/Scripts/python.exe"
    fi
    [ -n "$PY" ] || die "跳过依赖（--skip-deps）但 .venv 不存在"
fi
say "Python：$("$PY" -V 2>&1)"

# ---------------------------------------------------------------------------
# 2. PostgreSQL + 表结构
# ---------------------------------------------------------------------------
TARGET_DSN=""
if [ "$DO_DB" = 1 ]; then
    step "PostgreSQL 与表结构"

    if ! command -v psql >/dev/null 2>&1; then
        if [ "$ALLOW_BREW" = 1 ] && command -v brew >/dev/null 2>&1; then
            say "未找到 psql，尝试 brew install postgresql@16"
            brew install postgresql@16
            brew link --force postgresql@16 >/dev/null 2>&1 || true
        fi
    fi
    command -v psql >/dev/null 2>&1 || die "未找到 psql。请安装：brew install postgresql@16（或 --install-prereqs）"

    TARGET_DSN="${PG_DSN:-host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres}"
    DB_NAME="$(dsn_dbname "$TARGET_DSN")"
    DB_NAME="${DB_NAME:-chan}"
    DB_USER="$(dsn_user "$TARGET_DSN")"
    DB_USER="${DB_USER:-$(id -un)}"
    case "$DB_NAME" in
        ''|*[!A-Za-z0-9_]*) die "数据库名不合法：$DB_NAME" ;;
    esac
    case "$DB_USER" in
        ''|*[!A-Za-z0-9_]*) die "用户名不合法：$DB_USER" ;;
    esac

    # 目标库可能尚未创建，不能只用 pg_isready 判断「服务是否起来」：
    # 以 DSN 实际连通性为准；连不上再尝试拉起 brew 服务并轮询。
    if ! psql_ok "$TARGET_DSN"; then
        if [ "$ALLOW_BREW" = 1 ] && command -v brew >/dev/null 2>&1; then
            for formula in postgresql postgresql@18 postgresql@17 postgresql@16 postgresql@15 postgresql@14; do
                if brew list --formula "$formula" >/dev/null 2>&1; then
                    say "启动 brew 服务：$formula"
                    brew services start "$formula" >/dev/null 2>&1 || true
                    break
                fi
            done
        fi
        i=0
        while [ "$i" -lt 20 ]; do
            if psql_ok "$TARGET_DSN" \
                || psql_ok "$(dsn_with_db "$TARGET_DSN" postgres)" \
                || psql_ok "postgres"; then
                break
            fi
            sleep 1
            i=$((i + 1))
        done
    fi

    if psql_ok "$TARGET_DSN"; then
        say "PG 已可用：dbname=$DB_NAME user=$DB_USER"
    else
        # 目标库/角色缺失：找一个维护连接（优先同参数连 postgres 库，再退当前用户默认连接）
        ADMIN_DSN=""
        for cand in "$(dsn_with_db "$TARGET_DSN" postgres)" "postgres"; do
            if psql_ok "$cand"; then
                ADMIN_DSN="$cand"
                break
            fi
        done
        [ -n "$ADMIN_DSN" ] || die "无法连接 PostgreSQL。请确认服务已启动（brew services start postgresql@16，或 --install-prereqs 自动拉起）、DSN 正确、当前用户有权限"

        role_exists() {
            [ "$(psql -w -d "$ADMIN_DSN" -tAc "SELECT 1 FROM pg_roles WHERE rolname='$1'" | tr -d '[:space:]')" = "1" ]
        }
        if ! role_exists "$DB_USER"; then
            if [ "$DB_USER" = "postgres" ]; then
                say "创建本地开发角色 postgres（LOGIN SUPERUSER，密码 postgres）"
                psql -w -d "$ADMIN_DSN" -v ON_ERROR_STOP=1 -q \
                    -c "CREATE ROLE postgres LOGIN SUPERUSER PASSWORD 'postgres'"
            else
                die "角色 $DB_USER 不存在。请先创建该角色，或改用 --pg-dsn '... user=<已有角色> ...'"
            fi
        fi

        if [ "$(psql -w -d "$ADMIN_DSN" -tAc "SELECT 1 FROM pg_database WHERE datname='$DB_NAME'" | tr -d '[:space:]')" != "1" ]; then
            if role_exists "$DB_USER"; then
                say "创建数据库 ${DB_NAME}（OWNER ${DB_USER}）"
                psql -w -d "$ADMIN_DSN" -v ON_ERROR_STOP=1 -q \
                    -c "CREATE DATABASE \"$DB_NAME\" OWNER $DB_USER"
            else
                say "创建数据库 $DB_NAME"
                psql -w -d "$ADMIN_DSN" -v ON_ERROR_STOP=1 -q \
                    -c "CREATE DATABASE \"$DB_NAME\""
            fi
        fi
        psql_ok "$TARGET_DSN" || die "PG 连接仍失败：请检查 DSN / 认证配置（pg_hba.conf）"
        say "PG 已就绪：dbname=$DB_NAME user=$DB_USER"
    fi

    apply_sql() {
        local file="$1"
        [ -f "$file" ] || die "缺少 SQL 文件：$file"
        say "应用 $file"
        psql -w -d "$TARGET_DSN" -v ON_ERROR_STOP=1 -q -f "$file"
    }

    # 顺序很重要：
    #   init.sql  → 建 RBAC/chan_stable_prefix 等只在 SQL 里出现的表 + 种子账号
    #   init_db.py → 各 store 的惰性 DDL（chan_config / strategy_signal / notify_route...）
    #   update-mac/win.sql → 两侧机器各自的补列/回填/字典种子（都必须幂等后置）
    apply_sql "WebAPI/init.sql"
    say "执行惰性 DDL（各 store 建表）"
    PG_DSN="$TARGET_DSN" PYTHONPATH="$ROOT_DIR" "$PY" Script/init_db.py --duckdb "$DUCKDB_PATH"
    apply_sql "WebAPI/update-mac.sql"
    apply_sql "WebAPI/update-win.sql"
    say "校验关键表与种子数据"
    PG_DSN="$TARGET_DSN" PYTHONPATH="$ROOT_DIR" "$PY" Script/init_db.py \
        --duckdb "$DUCKDB_PATH" --verify --require-pg
    export PG_DSN="$TARGET_DSN"
else
    warn "跳过 PG（DO_DB=0）"
fi

# ---------------------------------------------------------------------------
# 3. 示例/全量行情（可选）
# ---------------------------------------------------------------------------
if [ "$DO_DATA" = auto ]; then
    if [ -n "$MAIRUI_LICENCE" ] || [ "$SOURCE" = "baostock" ]; then
        DO_DATA=1
    else
        DO_DATA=0
        warn "未配置 MAIRUI_LICENCE：默认只初始化库结构。"
        warn "需要示例行情可重跑：bash Script/init_mac.sh --with-data --source baostock"
    fi
fi

if [ "$DO_DATA" = 1 ]; then
    step "行情数据初始化"
    if [ "$SOURCE" = "auto" ]; then
        if [ -n "$MAIRUI_LICENCE" ]; then
            SOURCE="mairui"
        else
            SOURCE="baostock"
            warn "未配置 MAIRUI_LICENCE，改用 BaoStock 免费源（仅日线）"
        fi
    fi
    say "数据源：$SOURCE"

    if [ "$FULL_DATA" = 1 ] && [ "$ASSUME_YES" != 1 ]; then
        printf '[init_mac] 全市场灌数耗时长且会触发数据源限频，确认继续？[y/N] '
        read -r answer || answer=n
        case "$answer" in
            y|Y) ;;
            *) warn "已跳过全市场灌数"; FULL_DATA=0; DO_DATA=0 ;;
        esac
    fi
fi

if [ "$DO_DATA" = 1 ]; then
    export PYTHONPATH="$ROOT_DIR${PYTHONPATH:+:$PYTHONPATH}"
    if [ -n "$MAIRUI_LICENCE" ]; then
        export MAIRUI_LICENCE
    fi

    DATA_FAILED=0
    run_data_step() {
        local desc="$1"
        shift
        say "→ $desc"
        if "$@" 2>&1 | tee -a "$LOG_FILE"; then
            return 0
        fi
        warn "$desc 失败（不影响已完成的库结构；可稍后单独重跑该命令）"
        DATA_FAILED=1
        return 1
    }

    # 交易日历（有证书才真正联网；失败开放）
    run_data_step "交易日历落 PG" \
        "$PY" Script/init_db.py --calendar || true

    if [ "$FULL_DATA" = 1 ]; then
        POOL_CFG="Data/ingest_config.mac_all.json"
    else
        POOL_CFG="Data/ingest_config.mac_sample.json"
    fi

    GEN_OK=0
    if [ "$FULL_DATA" = 1 ]; then
        if run_data_step "生成全 A 灌数配置（${POOL_CFG}）" \
            "$PY" Data/gen_stock_list.py --source "$SOURCE" --output "$POOL_CFG"; then
            GEN_OK=1
        fi
    else
        if run_data_step "生成示例灌数配置（${SAMPLE} 只 → ${POOL_CFG}）" \
            "$PY" Data/gen_stock_list.py --source "$SOURCE" --limit "$SAMPLE" --output "$POOL_CFG"; then
            GEN_OK=1
        fi
    fi

    if [ "$GEN_OK" = 1 ] && [ -f "$POOL_CFG" ]; then
        run_data_step "灌 K 线（日线 QFQ → DuckDB）" \
            "$PY" Data/download_kl.py --config "$POOL_CFG" --sleep 0.5 || true

        run_data_step "PG stock 主数据（名称/上市日/涨跌停）" \
            "$PY" Data/sync_stock_master.py --source "$SOURCE" || true

        # 示例模式只补算本次灌数的标的：若本机已带一份大 DuckDB（例如从 Windows
        # 拷贝过来）而 PG 是新库，--limit 0 会把全库所有键一次性补算，耗时不可控。
        if [ "$FULL_DATA" = 1 ]; then
            run_data_step "买卖点索引首算（bsp_index / chan_snapshot，全量）" \
                "$PY" -m WebAPI.incremental_engine --catch-up --limit 0 || true
        else
            CATCHUP_CODES="$("$PY" - "$POOL_CFG" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    cfg = json.load(fh)
print(",".join(sorted({s["code"] for s in cfg.get("stocks", [])})))
PY
)"
            if [ -n "$CATCHUP_CODES" ]; then
                run_data_step "买卖点索引首算（bsp_index / chan_snapshot，示例标的）" \
                    "$PY" -m WebAPI.incremental_engine --catch-up --codes "$CATCHUP_CODES" || true
            else
                warn "灌数配置里没有股票代码：跳过买卖点首算"
            fi
        fi

        if [ "$WITH_META" = 1 ]; then
            META_ARGS=""
            for c in $("$PY" - "$POOL_CFG" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    cfg = json.load(fh)
print(" ".join(sorted({s["code"] for s in cfg.get("stocks", [])})))
PY
            ); do
                META_ARGS="$META_ARGS --code $c"
            done
            # shellcheck disable=SC2086
            if [ -n "$META_ARGS" ]; then
                run_data_step "股票元信息（AKShare，六域）" \
                    "$PY" Data/sync_stock_meta.py $META_ARGS --force || true
            else
                warn "灌数配置里没有股票代码：跳过元信息同步"
            fi
        fi

        if [ "$WITH_SECTORS" = 1 ]; then
            if [ "$SOURCE" = "mairui" ]; then
                if [ "$FULL_DATA" = 1 ]; then
                    run_data_step "板块归属（全市场成分）" \
                        "$PY" Data/sync_sector_map.py --kind constituents || true
                else
                    CODES_FILE="Data/_pool_mac_codes.txt"
                    "$PY" - "$POOL_CFG" "$CODES_FILE" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    cfg = json.load(fh)
codes = sorted({s["code"] for s in cfg.get("stocks", [])})
with open(sys.argv[2], "w", encoding="utf-8") as fh:
    fh.write("\n".join(codes) + ("\n" if codes else ""))
PY
                    run_data_step "板块归属（样本反查）" \
                        "$PY" Data/sync_sector_map.py --kind reverse --codes-file "$CODES_FILE" || true
                fi
            else
                warn "--with-sectors 需要麦蕊证书（板块接口），当前数据源 ${SOURCE}，已跳过"
            fi
        fi
    else
        warn "灌数配置未生成：跳过行情数据阶段"
        DATA_FAILED=1
    fi

    [ "$DATA_FAILED" = 0 ] || warn "行情数据阶段有失败项，详见 $LOG_FILE"
fi

# ---------------------------------------------------------------------------
# 4. 前端（可选）
# ---------------------------------------------------------------------------
if [ "$DO_FRONT" = 1 ]; then
    step "前端依赖与构建"
    FRONT_DIR=""
    if [ -f "Front/package.json" ]; then
        FRONT_DIR="Front"
    elif [ -f "front/package.json" ]; then
        FRONT_DIR="front"
    fi
    [ -n "$FRONT_DIR" ] || die "找不到前端目录（Front/ 或 front/ 下的 package.json）"
    command -v npm >/dev/null 2>&1 || die "未找到 npm。请安装 Node.js ≥18（brew install node）后重跑"

    say "前端目录：$FRONT_DIR"
    (
        cd "$FRONT_DIR"
        if [ -f package-lock.json ] && npm ci >/dev/null 2>&1; then
            say "npm ci 完成"
        else
            say "npm install"
            npm install
        fi
        say "npm run build"
        npm run build
    )
fi

# ---------------------------------------------------------------------------
# 5. 门禁（可选）
# ---------------------------------------------------------------------------
if [ "$DO_TESTS" = 1 ]; then
    step "全量门禁（compileall + ruff + pytest）"
    bash Script/ci_gate.sh
fi

# ---------------------------------------------------------------------------
# 6. 写入本机环境变量文件 + 总结
# ---------------------------------------------------------------------------
step "收尾"
ENV_FILE="$ROOT_DIR/Script/env.local.sh"
if [ ! -f "$ENV_FILE" ]; then
    if [ -z "$CHAN_JWT_SECRET" ]; then
        CHAN_JWT_SECRET="$(random_secret)"
    fi
    {
        printf '# 由 Script/init_mac.sh 生成（%s）。本机私有配置，勿提交。\n' "$TS"
        printf '# 可用 --pg-dsn / --licence 覆盖后重跑；也可手工编辑。\n'
        if [ -n "$TARGET_DSN" ]; then
            printf "export PG_DSN='%s'\n" "$TARGET_DSN"
        fi
        if [ -n "$MAIRUI_LICENCE" ]; then
            printf "export MAIRUI_LICENCE='%s'\n" "$MAIRUI_LICENCE"
        fi
        printf "export CHAN_JWT_SECRET='%s'\n" "$CHAN_JWT_SECRET"
        printf '# 可选项：LLM_BASE_URL / LLM_API_KEY / LLM_MODEL；企微 WECOM_* 见 start_backend.sh 头注释\n'
    } > "$ENV_FILE"
    chmod 600 "$ENV_FILE" 2>/dev/null || true
    say "已生成本机环境文件：Script/env.local.sh"
else
    say "复用已有本机环境文件：Script/env.local.sh（未覆盖）"
fi

cat <<'EOF'

下一步：
  1) 加载本机环境变量（新开终端也要执行一次）：
       source Script/env.local.sh
  2) 启动后端：
       bash Script/start_backend.sh
       健康检查：http://127.0.0.1:8001/api/health
  3) 启动前端（另开终端）：
       cd Front && npm run dev
       访问 http://localhost:5173，默认账号 admin / admin123
  4) 后续灌数/元信息同步：
       bash Script/sync_kl.sh
       bash Script/sync_stock_meta.sh

常用补充：
  - 只重建库结构：bash Script/init_mac.sh --db-only
  - 已同步代码但依赖/库都没变：重复执行本脚本即可（全幂等）
  - 全量门禁：bash Script/init_mac.sh --with-tests
EOF

say "完成。日志：$LOG_FILE"
