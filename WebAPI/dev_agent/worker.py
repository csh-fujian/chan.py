# -*- coding: utf-8 -*-
"""代码任务独立 worker。

- 由 API 在确认提案后以 detached 进程拉起，不随 FastAPI 重启而中断；
- PostgreSQL advisory lock 保证全局单实例；取 ``confirmed/queued`` 队列顺序执行；
- 全程心跳；API 启动时清理心跳超时的 running 任务；
- 合并后调用 restart_helper 重启，失败回滚并重试旧版本。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import threading
from pathlib import Path

from ..wecom import identity
from . import coding_tools, git_ops, job_store, policy
from .coder import run_coding_agent

log = logging.getLogger("dev_agent.worker")

_ADVISORY_KEY = 742198311
_REPO_ROOT = Path(__file__).resolve().parents[2]
_HEARTBEAT_SECONDS = 30


# ---------------------------------------------------------------- 进程启动

def ensure_worker(job_id: int | None = None, backend_pid: int | None = None) -> None:
    """拉起 detached worker；拿不到锁的 worker 会自行退出。"""
    root = git_ops.module_root()
    log_dir = root / "Log"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"dev_worker_{job_id if job_id is not None else 'queue'}.log"
    env = dict(os.environ)
    env["CHAN_BACKEND_PID"] = str(int(backend_pid) if backend_pid else os.getpid())
    env.setdefault("PORT", "8001")
    log_file = open(log_path, "a", encoding="utf-8")  # noqa: SIM115
    try:
        subprocess.Popen(
            [sys.executable, "-m", "WebAPI.dev_agent.worker"],
            cwd=str(root),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
        )
    finally:
        log_file.close()


# ---------------------------------------------------------------- 锁 / 心跳

def _acquire_lock():
    """PostgreSQL session advisory lock；失败返回 None（另一 worker 在跑）。"""
    get_conn = getattr(job_store, "_get_pg_conn", None)
    if get_conn is None:
        return None
    conn = get_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (_ADVISORY_KEY,))
            row = cur.fetchone()
        conn.commit()
        if row and row[0]:
            return conn
    except Exception as e:  # noqa: BLE001
        log.warning("获取 worker advisory lock 失败: %s", e)
    try:
        conn.close()
    except Exception:  # noqa: BLE001
        pass
    return None


def _release_lock(conn) -> None:
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock(%s)", (_ADVISORY_KEY,))
        conn.commit()
    except Exception:  # noqa: BLE001
        log.warning("释放 advisory lock 失败", exc_info=True)
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


def _heartbeat_loop(job_id: int, stop: threading.Event) -> None:
    while not stop.wait(_HEARTBEAT_SECONDS):
        try:
            job_store.update_job(job_id, heartbeat_at=None)
        except Exception:  # noqa: BLE001
            log.warning("心跳更新失败 job=%s", job_id)


# ---------------------------------------------------------------- 通知 / 失败

def _secrets() -> list[str]:
    return coding_tools.collect_secret_values()


def _notify(job: dict, title: str, body: str) -> None:
    clean_body = coding_tools.redact_secrets(body, _secrets())
    try:
        job_store.enqueue_outbox(
            int(job["id"]), int(job["user_id"]), "dev.job", title, clean_body
        )
    except Exception:  # noqa: BLE001
        log.exception("写入结果通知失败 job=%s", job.get("id"))


def _fail(job: dict, error: str, summary: str = "") -> None:
    clean_error = coding_tools.redact_secrets(str(error or "未知错误"), _secrets())[:4000]
    clean_summary = coding_tools.redact_secrets(str(summary or "任务失败"), _secrets())[:4000]
    job_store.finish_job(
        int(job["id"]),
        status="failed",
        result_summary=clean_summary,
        error=clean_error,
    )
    _notify(
        job,
        f"代码任务 #{job['id']} 失败",
        f"**任务 #{job['id']}：{job.get('title') or ''}**\n\n"
        f"- 状态：失败\n- 原因：{clean_error}\n- 摘要：{clean_summary}\n"
        f"- 分支：{job.get('branch') or '（未创建）'}\n"
        "- 本次未合并/未重启（若已合并失败则见回滚结果）。",
    )


# ---------------------------------------------------------------- 授权

def _verify_runner(job: dict) -> str | None:
    """worker 执行前按 wecom_userid 重新读身份并校验硬编码授权。"""
    wecom_userid = str(job.get("wecom_userid") or "").strip()
    if not wecom_userid:
        return "缺少 wecom_userid，无法复核授权"
    try:
        user = identity.find_user_by_wecom_userid(wecom_userid)
    except Exception as e:  # noqa: BLE001
        return f"读取身份失败：{type(e).__name__}"
    if not user:
        return "发起人的企微身份不存在或已解绑"
    if int(user.get("id") or 0) != int(job.get("user_id") or 0):
        return "发起人身份不匹配"
    if not policy.is_super_admin(user, str(job.get("channel") or "")):
        return "发起人不再满足超级管理员授权条件"
    return None


# ---------------------------------------------------------------- 测试门

def _venv_python(root: Path) -> str:
    for candidate in (
        root / ".venv" / "bin" / "python",
        root / ".venv" / "Scripts" / "python.exe",
    ):
        if candidate.exists():
            return str(candidate)
    return sys.executable


def _checks_env(root: Path) -> dict[str, str]:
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
    for candidate in (root / ".venv" / "bin", root / ".venv" / "Scripts"):
        if candidate.exists():
            env["PATH"] = str(candidate) + os.pathsep + env.get("PATH", "")
            break
    return env


def _ci_timeout() -> int:
    try:
        return max(60, int(os.environ.get("DEV_CI_GATE_TIMEOUT_SECONDS", "1800")))
    except (TypeError, ValueError):
        return 1800


def run_ci_gate(worktree: Path, root: Path) -> dict:
    """在隔离工作树运行完整门禁；返回 ``{ok, exit_code, output}``。"""
    try:
        result = subprocess.run(
            ["bash", "Script/ci_gate.sh"],
            cwd=str(worktree),
            env=_checks_env(root),
            capture_output=True,
            text=True,
            timeout=_ci_timeout(),
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "exit_code": -1, "output": "门禁超时"}
    except OSError as e:
        return {"ok": False, "exit_code": -1, "output": f"门禁启动失败：{e}"}
    output = (result.stdout or "") + ("\n" + result.stderr if result.stderr else "")
    output = coding_tools.redact_secrets(output, _secrets())
    return {
        "ok": result.returncode == 0,
        "exit_code": result.returncode,
        "output": output[-6000:],
    }


# ---------------------------------------------------------------- 任务执行

def _code_change(job: dict, root: Path) -> None:
    job_id = int(job["id"])
    base_branch = str(job.get("base_branch") or "").strip()
    base_sha = str(job.get("base_sha") or "").strip()
    if not base_branch or not base_sha:
        try:
            base_branch = base_branch or git_ops.current_branch(root)
            base_sha = base_sha or git_ops.current_head(root)
        except Exception as e:  # noqa: BLE001
            _fail(job, f"无法确定基础分支/提交：{e}")
            return
        job_store.update_job(job_id, base_branch=base_branch, base_sha=base_sha)
    branch = str(job.get("branch") or "").strip() or git_ops.job_branch(job_id)
    try:
        worktree = git_ops.create_worktree(root, job_id, base_sha)
    except Exception as e:  # noqa: BLE001
        _fail(job, f"创建隔离工作树失败：{e}")
        return
    job_id = int(job["id"])
    job_store.update_job(
        job_id, branch=branch, worktree=str(worktree), stage="implementing"
    )
    log.info("任务 %s 工作树 %s 分支 %s", job_id, worktree, branch)

    tools = coding_tools.CodingTools(
        worktree,
        python_exe=_venv_python(root),
        secret_values=_secrets(),
    )
    try:
        coding = run_coding_agent(job, worktree, tools)
    except Exception as e:  # noqa: BLE001
        log.exception("编码 agent 异常 job=%s", job_id)
        _fail(job, f"编码 agent 异常：{type(e).__name__}: {e}")
        return
    if not coding.get("ok"):
        _fail(
            job,
            str(coding.get("error") or "编码未完成"),
            summary=str(coding.get("summary") or ""),
        )
        return

    job_store.update_job(job_id, stage="testing")
    gate = run_ci_gate(worktree, root)
    if not gate.get("ok"):
        _fail(
            job,
            f"测试门未通过（exit={gate.get('exit_code')}）\n{gate.get('output', '')[-1500:]}",
            summary=str(coding.get("summary") or ""),
        )
        return

    try:
        commit = git_ops.commit_all(
            worktree, f"wecom dev job #{job_id}: {job.get('title') or ''}"[:2000]
        )
    except Exception as e:  # noqa: BLE001
        _fail(job, f"提交失败：{e}", summary=str(coding.get("summary") or ""))
        return
    if not commit:
        _fail(job, "没有产生代码改动（工作树干净），不合并", summary=str(coding.get("summary") or ""))
        return
    job_store.update_job(job_id, commit_sha=commit, stage="merging")
    job["branch"] = branch
    job["commit_sha"] = commit

    merge = git_ops.merge_gate_and_merge(root, base_branch, base_sha, branch)
    if not merge.get("ok"):
        _fail(
            job,
            f"合并门未通过：{merge.get('error')}",
            summary=f"{coding.get('summary') or ''}\n改动保留在分支 {branch}（提交 {commit[:10]}）",
        )
        return
    merged_commit = str(merge.get("commit_sha") or commit)
    job_store.update_job(job_id, stage="restarting", commit_sha=merged_commit)

    # 懒导入，便于单测替换/隔离 requests 依赖
    from . import restart_helper

    restart = restart_helper.restart_backend(port=None)
    if restart.get("ok"):
        job_store.finish_job(
            job_id,
            status="done",
            result_summary=(
                f"已实现并合并：{coding.get('summary') or ''}\n"
                f"门禁：Script/ci_gate.sh 通过\n"
                f"分支：{branch}（提交 {merged_commit[:10]}）\n"
                "后端已重启并通过健康检查。"
            ),
            commit_sha=merged_commit,
            restart_status="ok",
        )
        _notify(
            job,
            f"代码任务 #{job_id} 完成",
            f"**任务 #{job_id}：{job.get('title') or ''}**\n\n"
            f"- 状态：已完成\n"
            f"- 分支：{branch}\n- 提交：{merged_commit[:12]}\n"
            f"- 门禁：Script/ci_gate.sh 通过\n"
            f"- 摘要：{coding.get('summary') or ''}\n"
            "- 后端已重启并通过健康检查。",
        )
        try:
            git_ops.remove_worktree(root, worktree)
        except Exception:  # noqa: BLE001
            log.warning("清理工作树失败 job=%s", job_id, exc_info=True)
        return

    # 重启失败：回滚部署分支到改动前提交，再启动旧版本
    restart_error = str(restart.get("error") or "重启失败")
    rollback = git_ops.rollback_main(root, base_sha)
    rollback_note = ""
    if rollback.get("ok"):
        restart2 = restart_helper.restart_backend(port=None)
        if restart2.get("ok"):
            rollback_note = "已回滚到改动前提交并重启旧版本"
        else:
            rollback_note = (
                f"已回滚到改动前提交，但旧版本重启仍失败：{restart2.get('error')}"
            )
    else:
        rollback_note = f"回滚失败：{rollback.get('error')}"
    job_store.finish_job(
        job_id,
        status="failed",
        result_summary=(
            f"合并后重启失败：{restart_error}\n{rollback_note}\n"
            f"改动保留在分支 {branch}（提交 {commit[:10]}）"
        ),
        error=str(restart_error)[:4000],
        commit_sha=merged_commit,
        restart_status="failed",
    )
    _notify(
        job,
        f"代码任务 #{job_id} 失败",
        f"**任务 #{job_id}：{job.get('title') or ''}**\n\n"
        f"- 状态：失败（重启失败）\n- 原因：{restart_error}\n"
        f"- 回滚：{rollback_note}\n"
        f"- 改动保留：分支 {branch}（提交 {commit[:10]}）\n"
        f"- 摘要：{coding.get('summary') or ''}",
    )


def _git_push(job: dict, root: Path) -> None:
    job_id = int(job["id"])
    try:
        branch_now = git_ops.current_branch(root)
    except Exception as e:  # noqa: BLE001
        _fail(job, f"读取当前分支失败：{e}")
        return
    target_branch = str(job.get("base_branch") or "").strip() or branch_now
    remote = str(job.get("remote") or "").strip() or "origin"
    result = git_ops.push_branch(root, remote, target_branch)
    if not result.get("ok"):
        _fail(job, f"推送未执行：{result.get('error')}")
        return
    commit = str(result.get("commit_sha") or "")
    job_store.finish_job(
        job_id,
        status="done",
        result_summary=(
            f"已推送到 {remote}/{target_branch}，提交 {commit[:10]}（非强制）。"
        ),
        commit_sha=commit,
        restart_status="",
    )
    _notify(
        job,
        f"推送任务 #{job_id} 完成",
        f"**推送任务 #{job_id}**\n\n"
        f"- 远端：{remote}\n- 分支：{target_branch}\n- 提交：{commit[:12]}\n"
        "- 方式：非强制推送",
    )


def process_job(job: dict, root: Path | None = None) -> str:
    """执行一个已领取（running）的任务，返回最终状态字符串（便于测试）。"""
    root = Path(root) if root is not None else git_ops.module_root()
    job_id = int(job["id"])
    denied = _verify_runner(job)
    if denied:
        _fail(job, f"授权复核失败：{denied}")
        return "failed"

    stop = threading.Event()
    heartbeat = threading.Thread(
        target=_heartbeat_loop, args=(job_id, stop), daemon=True
    )
    heartbeat.start()
    try:
        kind = str(job.get("kind") or "code_change")
        if kind == "git_push":
            _git_push(job, root)
        else:
            _code_change(job, root)
    except Exception as e:  # noqa: BLE001
        log.exception("任务执行异常 job=%s", job_id)
        _fail(job, f"任务执行异常：{type(e).__name__}: {e}")
    finally:
        stop.set()
    latest = job_store.get_job(job_id) or {}
    return str(latest.get("status") or "unknown")


# ---------------------------------------------------------------- 入口

def worker_main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    lock_conn = _acquire_lock()
    if lock_conn is None:
        log.info("已有 worker 持有锁或 PG 不可用，本进程退出")
        return 0
    try:
        while True:
            job = job_store.claim_next_job()
            if job is None:
                break
            log.info("领取任务 #%s kind=%s", job.get("id"), job.get("kind"))
            process_job(job)
    finally:
        _release_lock(lock_conn)
    return 0


if __name__ == "__main__":
    sys.exit(worker_main())
