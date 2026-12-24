# -*- coding: utf-8 -*-
"""代码任务的 git 操作（固定参数、无 shell 拼接、非强制）。

- 隔离实现：在部署分支的 base_sha 上创建 ``dev/wecom-<id>`` 分支与
  ``.worktrees/dev-<id>`` 工作树；
- 合并门：部署分支未移动、主工作区已跟踪文件干净、fast-forward 合并；
- 回滚：``reset --hard base_sha``（仅在确认合并后主工作区仍干净时调用）；
- 推送：仅非强制、只推当前分支，落后远端时拒绝。
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

log = logging.getLogger("dev_agent.git_ops")

_MODULE_ROOT = Path(__file__).resolve().parents[2]


def _run_git(
    args: list[str], cwd: Path, timeout: int = 300
) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _out(result: subprocess.CompletedProcess) -> str:
    return (result.stdout or "").strip()


def _err(result: subprocess.CompletedProcess) -> str:
    return (result.stderr or result.stdout or "").strip()


def current_branch(repo: Path) -> str:
    result = _run_git(["rev-parse", "--abbrev-ref", "HEAD"], repo)
    if result.returncode != 0:
        raise RuntimeError(f"读取当前分支失败：{_err(result)}")
    return _out(result)


def current_head(repo: Path) -> str:
    result = _run_git(["rev-parse", "HEAD"], repo)
    if result.returncode != 0:
        raise RuntimeError(f"读取当前提交失败：{_err(result)}")
    return _out(result)


def base_state(repo: Path) -> tuple[str, str]:
    return current_branch(repo), current_head(repo)


def dirty_tracked_files(repo: Path) -> list[str]:
    result = _run_git(
        ["status", "--porcelain", "--untracked-files=no"], repo
    )
    if result.returncode != 0:
        raise RuntimeError(f"读取工作区状态失败：{_err(result)}")
    files: list[str] = []
    for line in (result.stdout or "").splitlines():
        if line.strip():
            files.append(line[3:].strip() if len(line) > 3 else line.strip())
    return files


def worktree_path(repo: Path, job_id: int) -> Path:
    return repo / ".worktrees" / f"dev-{int(job_id)}"


def job_branch(job_id: int) -> str:
    return f"dev/wecom-{int(job_id)}"


def create_worktree(repo: Path, job_id: int, base_sha: str) -> Path:
    branch = job_branch(job_id)
    path = worktree_path(repo, job_id)
    if path.exists():
        # 上次失败留下的工作树：先尽力清理再重建。
        _run_git(["worktree", "remove", "--force", str(path)], repo)
        if path.exists():
            raise RuntimeError(f"工作树目录已存在且无法清理：{path}")
    result = _run_git(["worktree", "add", "-b", branch, str(path), base_sha], repo)
    if result.returncode != 0:
        raise RuntimeError(f"创建隔离工作树失败：{_err(result)}")
    return path


def remove_worktree(repo: Path, path: Path) -> None:
    result = _run_git(["worktree", "remove", "--force", str(path)], repo)
    if result.returncode != 0:
        log.warning("移除工作树失败 %s: %s", path, _err(result))
    _run_git(["worktree", "prune"], repo)


def commit_all(worktree: Path, message: str) -> str:
    """在隔离工作树提交全部改动；无改动返回空串。"""
    add = _run_git(["add", "-A"], worktree)
    if add.returncode != 0:
        raise RuntimeError(f"git add 失败：{_err(add)}")
    status = _run_git(["status", "--porcelain"], worktree)
    if not (status.stdout or "").strip():
        return ""
    commit = _run_git(
        [
            "-c",
            "user.name=wecom-dev",
            "-c",
            "user.email=wecom-dev@local",
            "commit",
            "-m",
            message,
        ],
        worktree,
    )
    if commit.returncode != 0:
        raise RuntimeError(f"git commit 失败：{_err(commit)}")
    return current_head(worktree)


def merge_gate_and_merge(
    repo: Path, base_branch: str, base_sha: str, branch: str
) -> dict:
    """主工作区干净 + 分支/HEAD 未移动才允许 fast-forward 合并。"""
    try:
        branch_now = current_branch(repo)
        head_now = current_head(repo)
        dirty = dirty_tracked_files(repo)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"读取主工作区状态失败：{e}"}
    if branch_now != base_branch:
        return {
            "ok": False,
            "error": f"部署分支已切换（当前 {branch_now}，任务基于 {base_branch}）",
        }
    if head_now != base_sha:
        return {
            "ok": False,
            "error": f"部署分支已移动（当前 {head_now[:10]}，任务基于 {base_sha[:10]}）",
        }
    if dirty:
        return {
            "ok": False,
            "error": "主工作区有未提交改动：" + "、".join(dirty[:10]),
            "dirty_files": dirty,
        }
    merge = _run_git(["merge", "--ff-only", branch], repo)
    if merge.returncode != 0:
        return {"ok": False, "error": f"合并失败：{_err(merge)}"}
    return {"ok": True, "commit_sha": current_head(repo)}


def rollback_main(repo: Path, base_sha: str) -> dict:
    """回滚部署分支到改动前提交（保留任务分支）。"""
    try:
        branch_now = current_branch(repo)
        dirty = dirty_tracked_files(repo)
        if dirty:
            return {
                "ok": False,
                "error": "回滚前主工作区不干净：" + "、".join(dirty[:10]),
            }
        result = _run_git(["reset", "--hard", base_sha], repo)
        if result.returncode != 0:
            return {"ok": False, "error": f"回滚失败：{_err(result)}"}
        return {"ok": True, "branch": branch_now, "commit_sha": base_sha}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"回滚异常：{e}"}


def check_pushable(
    repo: Path, remote: str, branch: str
) -> dict:
    """检查非强制推送前置条件；返回 ``{ok, error?, ahead?, behind?, ...}``。"""
    if not remote or remote.startswith("-"):
        return {"ok": False, "error": "远端名非法"}
    if not branch or branch.startswith("-"):
        return {"ok": False, "error": "分支名非法"}
    try:
        branch_now = current_branch(repo)
        if branch_now != branch:
            return {
                "ok": False,
                "error": f"只支持推送当前分支（当前 {branch_now}，请求 {branch}）",
            }
        dirty = dirty_tracked_files(repo)
        if dirty:
            return {
                "ok": False,
                "error": "工作区有未提交改动：" + "、".join(dirty[:10]),
                "dirty_files": dirty,
            }
        head = current_head(repo)
        remote_ref = f"refs/remotes/{remote}/{branch}"
        fetch = _run_git(["fetch", remote, branch], repo)
        if fetch.returncode == 0:
            counts = _run_git(
                ["rev-list", "--left-right", "--count", f"HEAD...{remote_ref}"],
                repo,
            )
            if counts.returncode == 0:
                parts = (counts.stdout or "").split()
                if len(parts) == 2:
                    ahead, behind = int(parts[0]), int(parts[1])
                    if behind > 0:
                        return {
                            "ok": False,
                            "error": (
                                f"本地分支落后远端 {behind} 个提交，"
                                "请先同步后再推送（不支持强制推送）"
                            ),
                            "ahead": ahead,
                            "behind": behind,
                        }
                    return {
                        "ok": True,
                        "head": head,
                        "ahead": ahead,
                        "behind": behind,
                    }
        else:
            # 远端分支不存在或 fetch 失败：若远端没有该分支，允许首次推送；
            # 若是连不上远端则 push 阶段会报错。
            log.info("fetch 未成功（可能是远端尚无此分支）：%s", _err(fetch))
        return {"ok": True, "head": head, "ahead": None, "behind": None}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"检查推送条件失败：{e}"}


def push_branch(repo: Path, remote: str, branch: str) -> dict:
    """非强制推送当前分支；成功返回远端/分支/提交号。"""
    if "--force" in (remote or "") or "--force" in (branch or ""):
        return {"ok": False, "error": "只支持非强制推送"}
    check = check_pushable(repo, remote, branch)
    if not check.get("ok"):
        return check
    result = _run_git(["push", remote, branch], repo, timeout=300)
    if result.returncode != 0:
        return {"ok": False, "error": f"推送失败：{_err(result)}"}
    return {
        "ok": True,
        "remote": remote,
        "branch": branch,
        "commit_sha": current_head(repo),
    }


def module_root() -> Path:
    return _MODULE_ROOT


def git_env() -> dict:
    """子进程环境（继承当前环境；不写入任何密钥到日志）。"""
    return dict(os.environ)
