#!/usr/bin/env bash
# 本地门禁：编译检查 → 静态检查 → 测试；任一步失败立即退出。
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

# R9：优先使用项目 venv（依赖齐全），否则回退 PATH 上的 python。
PY="python"
if [ -x ".venv/Scripts/python.exe" ]; then
    PY=".venv/Scripts/python.exe"
elif [ -x ".venv/bin/python" ]; then
    PY=".venv/bin/python"
fi

echo "[1/3] 编译检查: compileall"
"$PY" -m compileall -q App ChanAnalyse Data WebAPI Script

echo "[2/3] 静态检查: ruff"
RUFF_TARGETS=()
# Phase 3 顶层文件（不在上述目录内）也必须纳入静态检查。
for file in WebAPI/llm_client.py WebAPI/llm_usage_store.py WebAPI/llm_store.py WebAPI/llm_prompts.py WebAPI/config.py WebAPI/app.py; do
    if [ -f "$file" ]; then
        RUFF_TARGETS+=("$file")
    fi
done
# Phase 7 板块 K 线 / 板块缠论模块：Data/ 整个目录与 WebAPI/ 顶层未列名文件都不在
# 下方目录清单里，曾导致这些文件完全不被静态检查（计划里「ruff 通过」是空断言，
# eastmoney_kline.py 的 E741 就此漏网）。这里只补 Phase 7 自己的模块——
# Data/ 其余文件有 7 处与 Phase 7 无关的既有违规（gen_stock_list 的 F841、
# sync_stock_master / sync_stock_meta 因 sys.path 引导产生的 E402），整目录纳入
# 会让门禁变红；清理那些旧债应单独做，不与本轮混在一起。
for file in Data/eastmoney_sectors.py Data/eastmoney_kline.py Data/compute_sector_structure.py WebAPI/sector_chan_service.py WebAPI/sector_structure_store.py; do
    if [ -f "$file" ]; then
        RUFF_TARGETS+=("$file")
    fi
done
for dir in WebAPI/data WebAPI/signals WebAPI/alerts WebAPI/notify WebAPI/tasks WebAPI/screening WebAPI/news WebAPI/portfolio WebAPI/review WebAPI/routers Script tests; do
    if [ -d "$dir" ]; then
        RUFF_TARGETS+=("$dir")
    fi
done
# ruff 使用默认规则集（显式固定，避免不同 ruff 版本的默认集漂移）。
if [ "${#RUFF_TARGETS[@]}" -eq 0 ]; then
    echo "  跳过（目标目录尚不存在）"
else
    "$PY" -m ruff check --select E4,E7,E9,F "${RUFF_TARGETS[@]}"
fi

echo "[3/3] 测试: pytest"
"$PY" -m pytest -q
