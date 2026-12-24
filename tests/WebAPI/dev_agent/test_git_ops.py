"""git 隔离工作树、合并门、回滚与非强制推送（临时 git 仓库）。"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from WebAPI.dev_agent import git_ops


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise AssertionError(f"git {args} failed: {result.stderr}")
    return (result.stdout or "").strip()


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init")
    _git(path, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(path, "config", "user.name", "test")
    _git(path, "config", "user.email", "test@example.com")
    (path / "a.txt").write_text("a\n", encoding="utf-8")
    _git(path, "add", "a.txt")
    _git(path, "commit", "-m", "init")
    return path


def _commit_worktree(repo: Path, job_id: int = 1) -> tuple[str, str, Path]:
    base_branch, base_sha = git_ops.base_state(repo)
    wt = git_ops.create_worktree(repo, job_id, base_sha)
    (wt / "b.txt").write_text("b\n", encoding="utf-8")
    git_ops.commit_all(wt, "add b")
    return base_branch, base_sha, wt


def test_worktree_merge_and_rollback_keeps_branch(repo):
    base_branch, base_sha, wt = _commit_worktree(repo)

    merge = git_ops.merge_gate_and_merge(repo, base_branch, base_sha, "dev/wecom-1")
    assert merge["ok"] is True
    assert (repo / "b.txt").exists()
    assert git_ops.current_head(repo) == merge["commit_sha"]

    rollback = git_ops.rollback_main(repo, base_sha)
    assert rollback["ok"] is True
    assert git_ops.current_head(repo) == base_sha
    assert not (repo / "b.txt").exists()
    # 任务分支保留
    branches = _git(repo, "branch", "--list", "dev/wecom-1")
    assert "dev/wecom-1" in branches
    # 工作树仍独立存在，未被回滚影响
    assert wt.exists()


def test_merge_gate_rejects_dirty_main(repo):
    base_branch, base_sha, _wt = _commit_worktree(repo)
    (repo / "a.txt").write_text("dirty\n", encoding="utf-8")

    merge = git_ops.merge_gate_and_merge(repo, base_branch, base_sha, "dev/wecom-1")

    assert merge["ok"] is False
    assert "未提交改动" in merge["error"]
    assert (repo / "a.txt").read_text(encoding="utf-8") == "dirty\n"
    assert not (repo / "b.txt").exists()


def test_merge_gate_rejects_moved_main(repo):
    base_branch, base_sha, _wt = _commit_worktree(repo)
    (repo / "c.txt").write_text("c\n", encoding="utf-8")
    _git(repo, "add", "c.txt")
    _git(repo, "commit", "-m", "user commit")

    merge = git_ops.merge_gate_and_merge(repo, base_branch, base_sha, "dev/wecom-1")

    assert merge["ok"] is False
    assert "已移动" in merge["error"]


def test_worktree_dirty_check_ignores_untracked(repo):
    base_branch, base_sha, _wt = _commit_worktree(repo)
    (repo / "untracked.txt").write_text("u\n", encoding="utf-8")

    merge = git_ops.merge_gate_and_merge(repo, base_branch, base_sha, "dev/wecom-1")

    assert merge["ok"] is True


def test_push_non_force_and_reject_dirty_or_behind(tmp_path, repo):
    remote = tmp_path / "remote.git"
    remote.mkdir()
    _git(remote, "init", "--bare")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-u", "origin", "main")
    _git(remote, "symbolic-ref", "HEAD", "refs/heads/main")

    pushed = git_ops.push_branch(repo, "origin", "main")
    assert pushed["ok"] is True

    # 非当前分支拒绝
    assert git_ops.push_branch(repo, "origin", "other")["ok"] is False

    # force 直接拒绝
    assert git_ops.push_branch(repo, "origin", "--force")["ok"] is False

    # 工作区脏拒绝
    (repo / "a.txt").write_text("dirty\n", encoding="utf-8")
    dirty = git_ops.push_branch(repo, "origin", "main")
    assert dirty["ok"] is False
    assert "未提交改动" in dirty["error"]
    _git(repo, "checkout", "--", "a.txt")

    # 远端领先（本地落后）拒绝
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", str(remote), str(clone))
    _git(clone, "config", "user.name", "remote")
    _git(clone, "config", "user.email", "remote@example.com")
    (clone / "r.txt").write_text("remote\n", encoding="utf-8")
    _git(clone, "add", "r.txt")
    _git(clone, "commit", "-m", "remote commit")
    _git(clone, "push", "origin", "main")

    behind = git_ops.push_branch(repo, "origin", "main")
    assert behind["ok"] is False
    assert "落后" in behind["error"]
