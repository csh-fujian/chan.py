# -*- coding: utf-8 -*-
"""编码代理的受限文件/检查工具（只在隔离 worktree 内工作）。

- 路径 resolve 后必须仍在 worktree 内；拒绝 .git、敏感环境文件、密钥文件、Log；
- 不提供任意 shell：run_checks 只映射到 compileall / ruff / pytest / ci_gate；
- 工具输出对已知秘密环境变量值做脱敏。
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from pathlib import Path
from typing import Any, Optional

MAX_READ_BYTES = 512_000
MAX_WRITE_CHARS = 200_000
MAX_LINES = 400
MAX_LIST = 200
MAX_SEARCH_MATCHES = 100

_SKIP_DIRS = {
    ".git",
    ".venv",
    ".worktrees",
    ".pytest_cache",
    "__pycache__",
    "node_modules",
    "dist",
    "Log",
}
_SECRET_NAME_RE = re.compile(
    r"(^\.env(\.|$)|^env\.local\.sh$|^wecom_env\.local|^env\.local\.bat$|"
    r"^lan_.*\.sh$|\.pem$|\.key$|\.p12$|\.pfx$)",
    re.IGNORECASE,
)
_SECRET_ENV_HINTS = (
    "SECRET",
    "API_KEY",
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "LICENCE",
    "LICENSE",
    "DSN",
    "WEBHOOK",
    "PRIVATE",
)


def collect_secret_values(env: Optional[dict[str, str]] = None) -> list[str]:
    """从环境变量收集需要脱敏的值（仅长度 >= 4，避免误替换短词）。"""
    source = env if env is not None else os.environ
    values: set[str] = set()
    for key, value in source.items():
        upper = str(key).upper()
        if any(hint in upper for hint in _SECRET_ENV_HINTS) and value:
            text = str(value)
            if len(text) >= 4:
                values.add(text)
    return sorted(values, key=len, reverse=True)


def redact_secrets(text: str, secrets: list[str]) -> str:
    """按已知秘密值替换脱敏。"""
    out = str(text or "")
    for secret in secrets or []:
        if secret and secret in out:
            out = out.replace(secret, "***")
    return out


class CodingTools:
    """一个 worktree 的工具集合；每次创建独立实例，不共享状态。"""

    def __init__(
        self,
        root: Path,
        *,
        python_exe: str,
        secret_values: Optional[list[str]] = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.python_exe = python_exe or "python"
        self.secrets = secret_values if secret_values is not None else collect_secret_values()
        self.finished = False
        self.finish_summary = ""

    # ---- 基础 ----

    def _redact(self, text: Any) -> str:
        return redact_secrets(str(text or ""), self.secrets)

    def _fail(self, message: str) -> str:
        return f"错误：{message}"

    def _relative_parts(self, path: Path) -> tuple[str, ...]:
        return path.relative_to(self.root).parts

    def _is_sensitive(self, path: Path) -> bool:
        try:
            parts = self._relative_parts(path)
        except ValueError:
            return True
        lowered = [p.lower() for p in parts]
        if ".git" in lowered:
            return True
        if any(
            name in _SKIP_DIRS and name not in (".git",) for name in parts[:1]
        ):
            return True
        if "Log" in parts:
            return True
        name = path.name
        if _SECRET_NAME_RE.search(name):
            return True
        if parts and parts[0] == "Script" and name.startswith("env."):
            return True
        if parts and parts[0] == "Script" and name.startswith("wecom_env"):
            return True
        return False

    def _guard(
        self, raw: str, *, allow_dir: bool = False, allow_missing: bool = False
    ) -> tuple[Optional[Path], str]:
        text = str(raw or "").strip()
        if not text:
            return None, "缺少路径"
        candidate = Path(text)
        if not candidate.is_absolute():
            candidate = self.root / candidate
        try:
            resolved = candidate.resolve()
        except OSError as e:
            return None, f"路径无效：{e}"
        try:
            resolved.relative_to(self.root)
        except ValueError:
            return None, f"路径在项目工作树之外：{text}"
        if self._is_sensitive(resolved):
            return None, f"拒绝访问敏感路径：{text}"
        if not allow_dir and not allow_missing and not resolved.is_file():
            return None, f"文件不存在：{text}"
        return resolved, ""

    def _iter_files(self, base: Path):
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [
                d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")
            ]
            for filename in filenames:
                path = Path(dirpath) / filename
                if self._is_sensitive(path):
                    continue
                yield path

    # ---- 工具 ----

    def list_files(self, pattern: str = "**/*") -> str:
        pat = str(pattern or "**/*").strip() or "**/*"
        if Path(pat).is_absolute() or ".." in Path(pat).parts:
            return self._fail("文件模式必须是工作树内的相对路径")
        matches: list[str] = []
        for path in self._iter_files(self.root):
            rel = path.relative_to(self.root).as_posix()
            if not fnmatch.fnmatch(rel, pat) and not fnmatch.fnmatch(path.name, pat):
                continue
            matches.append(rel)
            if len(matches) >= MAX_LIST:
                break
        if not matches:
            return f"没有匹配「{pat}」的文件。"
        lines = [f"匹配 {len(matches)} 个文件（最多显示 {MAX_LIST} 个）："]
        lines.extend(matches)
        return self._redact("\n".join(lines))

    def search_code(self, pattern: str, path: str = "") -> str:
        regex_text = str(pattern or "")
        if not regex_text:
            return self._fail("搜索模式不能为空")
        try:
            regex = re.compile(regex_text)
        except re.error as e:
            return self._fail(f"正则表达式无效：{e}")
        if str(path or "").strip():
            guarded, reason = self._guard(path, allow_dir=True)
            if guarded is None:
                return self._fail(reason)
            if guarded.is_file():
                files = [guarded]
            elif guarded.is_dir():
                files = list(self._iter_files(guarded))
            else:
                return self._fail(f"路径不存在：{path}")
        else:
            files = list(self._iter_files(self.root))
        hits: list[str] = []
        for file_path in files:
            try:
                if file_path.stat().st_size > MAX_READ_BYTES:
                    continue
                text = file_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if "\x00" in text[:2048]:
                continue
            for lineno, line in enumerate(text.splitlines(), start=1):
                if regex.search(line):
                    rel = file_path.relative_to(self.root).as_posix()
                    hits.append(f"{rel}:{lineno}: {line.strip()[:200]}")
                    if len(hits) >= MAX_SEARCH_MATCHES:
                        break
            if len(hits) >= MAX_SEARCH_MATCHES:
                break
        if not hits:
            return f"没有匹配「{regex_text}」的代码。"
        return self._redact("\n".join(hits))

    def read_file(self, path: str, start_line: int = 1, end_line: int = 0) -> str:
        file_path, reason = self._guard(path)
        if file_path is None:
            return self._fail(reason)
        try:
            if file_path.stat().st_size > MAX_READ_BYTES:
                return self._fail(f"文件过大（>{MAX_READ_BYTES} 字节），请用 search_code 定位")
            text = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return self._fail("不是可读的 UTF-8 文本文件")
        except OSError as e:
            return self._fail(f"读取失败：{e}")
        lines = text.splitlines()
        try:
            start = max(1, int(start_line or 1))
        except (TypeError, ValueError):
            start = 1
        try:
            end = int(end_line) if end_line else start + MAX_LINES - 1
        except (TypeError, ValueError):
            end = start + MAX_LINES - 1
        end = min(len(lines), max(end, start), start + MAX_LINES - 1)
        if start > len(lines):
            return f"文件只有 {len(lines)} 行，起始行 {start} 超出范围。"
        out = [f"{file_path.relative_to(self.root).as_posix()}（第 {start}-{end} 行 / 共 {len(lines)} 行）"]
        for idx in range(start, end + 1):
            out.append(f"{idx}: {lines[idx - 1]}")
        return self._redact("\n".join(out))

    def write_file(self, path: str, content: str) -> str:
        file_path, reason = self._guard(path, allow_missing=True)
        if file_path is None:
            return self._fail(reason)
        if not isinstance(content, str):
            return self._fail("content 必须是字符串")
        if len(content) > MAX_WRITE_CHARS:
            return self._fail(f"写入内容过长（>{MAX_WRITE_CHARS} 字符）")
        try:
            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(content, encoding="utf-8")
        except OSError as e:
            return self._fail(f"写入失败：{e}")
        return f"已写入 {file_path.relative_to(self.root).as_posix()}（{len(content)} 字符）"

    def replace_text(self, path: str, old: str, new: str) -> str:
        file_path, reason = self._guard(path)
        if file_path is None:
            return self._fail(reason)
        old_text = str(old or "")
        if not old_text:
            return self._fail("old 文本不能为空")
        try:
            text = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            return self._fail("不是可读的 UTF-8 文本文件")
        count = text.count(old_text)
        if count != 1:
            return self._fail(f"old 文本在文件中出现 {count} 次（必须恰好 1 次）")
        new_text = text.replace(old_text, str(new or ""), 1)
        if len(new_text) > MAX_WRITE_CHARS:
            return self._fail(f"写入内容过长（>{MAX_WRITE_CHARS} 字符）")
        try:
            file_path.write_text(new_text, encoding="utf-8")
        except OSError as e:
            return self._fail(f"写入失败：{e}")
        return f"已更新 {file_path.relative_to(self.root).as_posix()}"

    def _venv_env(self) -> dict[str, str]:
        env = dict(os.environ)
        for key in (
            "CHAN_BACKEND_PID",
            "PORT",
            "PG_DSN",
            "TEST_PG_DSN",
            "MAIRUI_LICENCE",
            "WECOM_BOT_ID",
            "WECOM_BOT_SECRET",
            "WECOM_GROUP_WEBHOOK",
            "CHAN_JWT_SECRET",
        ):
            env.pop(key, None)
        venv = self.root / ".venv"
        if not venv.exists():
            # 实际 venv 在主仓库；worker 会在调用前通过 python_exe 传入。
            # 不能 .resolve()，否则 macOS/Linux 上软链接会被解引用到系统 Python。
            venv_bin = Path(self.python_exe).parent
            if venv_bin.exists():
                env["PATH"] = str(venv_bin) + os.pathsep + env.get("PATH", "")
        else:
            for candidate in (venv / "bin", venv / "Scripts"):
                if candidate.exists():
                    env["PATH"] = str(candidate) + os.pathsep + env.get("PATH", "")
                    break
        return env

    def run_checks(self, kind: str = "", targets: list[str] | None = None) -> str:
        valid = {"ci", "compile", "ruff", "pytest"}
        check_kind = str(kind or "").strip().lower()
        if check_kind not in valid:
            return self._fail(
                "run_checks 的 kind 只能是 ci / compile / ruff / pytest；不接受任意命令"
            )
        target_list = [str(t) for t in (targets or []) if str(t).strip()]
        guarded: list[str] = []
        for target in target_list:
            resolved, reason = self._guard(
                target, allow_dir=True
            )
            if resolved is None:
                return self._fail(f"检查目标非法：{reason}")
            if not resolved.exists():
                return self._fail(f"检查目标不存在：{target}")
            guarded.append(
                resolved.relative_to(self.root).as_posix()
            )
        env = self._venv_env()
        if check_kind == "ci":
            cmd = ["bash", "Script/ci_gate.sh"]
            timeout = 1800
        else:
            if not guarded:
                guarded = ["WebAPI"] if check_kind in ("compile", "ruff") else ["tests/WebAPI"]
            module = {
                "compile": ["-m", "compileall", "-q"],
                "ruff": ["-m", "ruff", "check", "--select", "E4,E7,E9,F"],
                "pytest": ["-m", "pytest", "-q"],
            }[check_kind]
            cmd = [self.python_exe, *module, *guarded]
            timeout = 900
        try:
            result = subprocess.run(
                cmd,
                cwd=str(self.root),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return self._fail(f"检查超时（{timeout} 秒）：{check_kind}")
        except OSError as e:
            return self._fail(f"检查启动失败：{e}")
        output = (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")
        tail = output[-6000:]
        return self._redact(
            f"[{check_kind}] exit={result.returncode}\n{tail.strip() or '（无输出）'}"
        )

    def finish(self, summary: str = "") -> str:
        self.finished = True
        self.finish_summary = str(summary or "").strip()
        return "已记录完成摘要；系统接下来会运行完整门禁并决定是否合并。"


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出工作树内的文件（支持 glob 模式），用于定位相关模块。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "相对 glob 模式，如 **/*.py 或 tests/WebAPI/**/*.py",
                    }
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "按正则搜索工作树内的文本文件，返回 文件:行号:内容（最多 100 条）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "正则表达式"},
                    "path": {"type": "string", "description": "可选：限定文件或目录（相对路径）"},
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取工作树内文本文件（可指定起止行，默认最多 400 行）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径"},
                    "start_line": {"type": "integer", "description": "起始行（从 1 开始）"},
                    "end_line": {"type": "integer", "description": "结束行（含）"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "写入工作树内文件（整文件覆盖或新建）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "replace_text",
            "description": "在文件内用 new 替换恰好出现一次的 old 文本（精确修改用）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对路径"},
                    "old": {"type": "string", "description": "必须恰好出现一次的旧文本"},
                    "new": {"type": "string", "description": "新文本"},
                },
                "required": ["path", "old", "new"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_checks",
            "description": (
                "运行固定检查：kind=ci 跑 Script/ci_gate.sh；compile/ruff/pytest 可传 targets（相对路径）。"
                "不接受任意 shell 命令。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["ci", "compile", "ruff", "pytest"],
                    },
                    "targets": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "可选目标路径列表（compile/ruff/pytest）",
                    },
                },
                "required": ["kind"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "完成修改并提交摘要（随后由系统运行完整门禁）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string", "description": "修改摘要与已跑检查"}
                },
                "required": ["summary"],
            },
        },
    },
]


__all__ = [
    "CodingTools",
    "TOOL_SCHEMAS",
    "collect_secret_values",
    "redact_secrets",
]
