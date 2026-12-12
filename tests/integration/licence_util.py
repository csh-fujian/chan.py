"""麦蕊证书读取与规范化（集成测试/手工验收共用）。

证书文件的常见形态是「厂商前缀 + 分隔符 + 纯证书」，例如
``mairui：XXXX`` 或 ``biyingapi:XXXX``；直接拼进 URL 会被服务端判为
「证书不存在」。本模块只做读取与剥离，不记录、不打印证书值。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

#: 环境变量名（与生产 ``CMairui`` 一致）。
LICENCE_ENV = "MAIRUI_LICENCE"

#: 厂商前缀：`mairui：` / `biyingapi:` 等，冒号可为全角或半角。
_PREFIX_RE = re.compile(r"^[^：:]*[：:]")

_HERE = Path(__file__).resolve()


def _candidate_paths() -> tuple[Path, ...]:
    """证书文件的候选路径：仓库根（含 worktree）与任务约定路径。"""
    candidates: list[Path] = []
    for depth in (2, 3, 4):
        try:
            candidates.append(_HERE.parents[depth] / "文件夹记录" / "lisence.md")
        except IndexError:
            continue
    candidates.extend(
        (
            Path("E:/CodingWork/01csh/文件夹记录/lisence.md"),
            Path("E:/CodingWork/01csh/chan.py/文件夹记录/lisence.md"),
        )
    )
    return tuple(dict.fromkeys(candidates))


#: 按优先级尝试的默认路径（可用 monkeypatch 替换）。
DEFAULT_LICENCE_PATHS = _candidate_paths()


def normalize_licence(raw: str | None) -> str:
    """剥离厂商前缀与首尾空白，返回纯证书。

    - ``"mairui：XXX"`` → ``"XXX"``
    - ``"biyingapi:XXX"`` → ``"XXX"``
    - ``"XXX"`` → ``"XXX"``
    """
    if not raw:
        return ""
    text = str(raw).lstrip("\ufeff").strip()
    return _PREFIX_RE.sub("", text).strip()


def read_licence(env_var: str = LICENCE_ENV) -> str:
    """读取并规范化证书：环境变量优先，其次按候选路径找 ``lisence.md`` 第一行。

    找不到时返回空串；绝不记录/打印证书内容。
    """
    from_env = normalize_licence(os.environ.get(env_var, ""))
    if from_env:
        return from_env

    for path in DEFAULT_LICENCE_PATHS:
        try:
            first_line = path.read_text(encoding="utf-8-sig").splitlines()[0]
        except (OSError, IndexError):
            continue
        value = normalize_licence(first_line)
        if value:
            return value
    return ""
