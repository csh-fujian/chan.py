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
"$PY" -m compileall -q App ChanAnalyse Data WebAPI

echo "[2/3] 静态检查: ruff"
RUFF_TARGETS=()
for dir in WebAPI/signals WebAPI/alerts WebAPI/notify WebAPI/tasks tests; do
    if [ -d "$dir" ]; then
        RUFF_TARGETS+=("$dir")
    fi
done
# ruff 使用其默认规则集。
if [ "${#RUFF_TARGETS[@]}" -eq 0 ]; then
    echo "  跳过（目标目录尚不存在）"
else
    "$PY" -m ruff check "${RUFF_TARGETS[@]}"
fi

echo "[3/3] 测试: pytest"
"$PY" -m pytest -q
