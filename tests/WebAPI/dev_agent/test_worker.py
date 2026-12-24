"""独立 worker：授权复核、隔离合并、测试门、重启回滚、推送与锁。"""

from __future__ import annotations

from types import SimpleNamespace

from WebAPI.dev_agent import restart_helper, worker


def _job(**over):
    job = {
        "id": 1,
        "kind": "code_change",
        "status": "running",
        "user_id": 7,
        "wecom_userid": "csh",
        "channel": "wecom",
        "title": "加个功能",
        "request_text": "给系统加个功能",
        "plan": "改 WebAPI",
        "validation": "跑测试",
        "base_branch": "main",
        "base_sha": "base123",
        "branch": "dev/wecom-1",
        "remote": "",
    }
    job.update(over)
    return job


def _patch_identity(monkeypatch, user=None):
    user = user or {
        "id": 7,
        "wecom_userid": "csh",
        "role": "admin",
        "is_admin": True,
        "enabled": True,
        "blocked": False,
    }
    monkeypatch.setattr(
        worker.identity, "find_user_by_wecom_userid", lambda wid: user
    )


def _patch_common(monkeypatch, tmp_path, *, coding=None, gate=None, merge=None, restart=None):
    _patch_identity(monkeypatch)
    events: dict = {"finish": [], "outbox": [], "update": [], "merge": []}
    wt = tmp_path / "wt"
    wt.mkdir(exist_ok=True)
    monkeypatch.setattr(worker, "_heartbeat_loop", lambda *a, **k: None)
    monkeypatch.setattr(worker, "_secrets", lambda: [])
    monkeypatch.setattr(worker, "run_coding_agent", lambda *a, **k: coding or {"ok": True, "summary": "done"})
    monkeypatch.setattr(
        worker.git_ops, "create_worktree", lambda root, job_id, base: wt
    )
    monkeypatch.setattr(worker.git_ops, "commit_all", lambda path, msg: "commit123")
    monkeypatch.setattr(
        worker.git_ops,
        "merge_gate_and_merge",
        lambda *a, **k: merge if merge is not None else {"ok": True, "commit_sha": "commit123"},
    )
    monkeypatch.setattr(
        worker.git_ops,
        "rollback_main",
        lambda root, base_sha: {"ok": True, "commit_sha": base_sha},
    )
    monkeypatch.setattr(worker.git_ops, "remove_worktree", lambda *a, **k: None)
    monkeypatch.setattr(
        worker, "run_ci_gate", lambda *a, **k: gate if gate is not None else {"ok": True, "exit_code": 0, "output": "ok"}
    )
    monkeypatch.setattr(
        worker.job_store,
        "update_job",
        lambda job_id, **fields: events["update"].append((job_id, fields)) or fields,
    )

    def _finish(job_id, **fields):
        events["finish"].append((job_id, fields))
        return fields

    monkeypatch.setattr(worker.job_store, "finish_job", _finish)
    monkeypatch.setattr(
        worker.job_store,
        "enqueue_outbox",
        lambda *a, **k: events["outbox"].append(a) or {"id": len(events["outbox"])},
    )
    monkeypatch.setattr(
        worker.job_store,
        "get_job",
        lambda job_id: {
            "id": job_id,
            "status": events["finish"][-1][1]["status"]
            if events["finish"]
            else "running",
        },
    )
    if restart is not None:
        monkeypatch.setattr(restart_helper, "restart_backend", restart)
    return events, wt


def test_code_change_success_merges_restarts_and_cleans_worktree(monkeypatch, tmp_path):
    events, wt = _patch_common(
        monkeypatch, tmp_path, restart=lambda **k: {"ok": True, "new_pid": 99}
    )
    removed: list = []
    monkeypatch.setattr(
        worker.git_ops, "remove_worktree", lambda root, path: removed.append(path)
    )

    status = worker.process_job(_job(), tmp_path)

    assert status == "done"
    assert events["finish"][0][1]["status"] == "done"
    assert events["finish"][0][1]["restart_status"] == "ok"
    assert events["merge"] == []  # merge_gate 被整体替换，由 finish 断言成功
    assert removed == [wt]
    assert any("完成" in str(x) for x in events["outbox"])


def test_code_change_coding_failure_does_not_merge(monkeypatch, tmp_path):
    events, _wt = _patch_common(
        monkeypatch,
        tmp_path,
        coding={"ok": False, "error": "模型失败", "summary": "部分"},
    )
    merged = []
    monkeypatch.setattr(
        worker.git_ops,
        "merge_gate_and_merge",
        lambda *a, **k: merged.append(1) or {"ok": True},
    )

    status = worker.process_job(_job(), tmp_path)

    assert status == "failed"
    assert events["finish"][0][1]["status"] == "failed"
    assert "模型失败" in events["finish"][0][1]["error"]
    assert merged == []


def test_code_change_gate_failure_does_not_merge(monkeypatch, tmp_path):
    events, _wt = _patch_common(
        monkeypatch,
        tmp_path,
        gate={"ok": False, "exit_code": 1, "output": "1 failed"},
    )
    merged = []
    monkeypatch.setattr(
        worker.git_ops,
        "merge_gate_and_merge",
        lambda *a, **k: merged.append(1) or {"ok": True},
    )

    status = worker.process_job(_job(), tmp_path)

    assert status == "failed"
    assert "测试门未通过" in events["finish"][0][1]["error"]
    assert merged == []


def test_merge_gate_dirty_main_reports_and_keeps_branch(monkeypatch, tmp_path):
    events, _wt = _patch_common(
        monkeypatch,
        tmp_path,
        merge={"ok": False, "error": "主工作区有未提交改动：a.txt"},
    )

    status = worker.process_job(_job(), tmp_path)

    assert status == "failed"
    assert "合并门未通过" in events["finish"][0][1]["error"]
    assert "dev/wecom-1" in events["outbox"][0][4]


def test_restart_failure_rolls_back_and_marks_failed(monkeypatch, tmp_path):
    events, _wt = _patch_common(monkeypatch, tmp_path)
    results = iter(
        [
            {"ok": False, "error": "健康检查超时"},
            {"ok": True, "new_pid": 100},
        ]
    )
    monkeypatch.setattr(restart_helper, "restart_backend", lambda **k: next(results))
    rolled: list = []
    monkeypatch.setattr(
        worker.git_ops,
        "rollback_main",
        lambda root, base_sha: rolled.append(base_sha) or {"ok": True},
    )

    status = worker.process_job(_job(), tmp_path)

    assert status == "failed"
    assert rolled == ["base123"]
    assert events["finish"][0][1]["status"] == "failed"
    assert events["finish"][0][1]["restart_status"] == "failed"
    body = events["outbox"][0][4]
    assert "回滚" in body


def test_restart_and_rollback_restart_both_fail(monkeypatch, tmp_path):
    events, _wt = _patch_common(monkeypatch, tmp_path)
    monkeypatch.setattr(
        restart_helper,
        "restart_backend",
        lambda **k: {"ok": False, "error": "健康检查超时"},
    )

    worker.process_job(_job(), tmp_path)

    body = events["outbox"][0][4]
    assert "旧版本重启仍失败" in body


def test_failure_notification_redacts_secrets(monkeypatch, tmp_path):
    events, _wt = _patch_common(
        monkeypatch,
        tmp_path,
        coding={
            "ok": False,
            "error": "上游错误 key=supersecret123",
            "summary": "摘要 supersecret123",
        },
    )
    monkeypatch.setattr(worker, "_secrets", lambda: ["supersecret123"])

    worker.process_job(_job(), tmp_path)

    body = events["outbox"][0][4]
    assert "supersecret123" not in body
    assert "***" in body
    assert "上游错误" in body


def test_authorization_revoked_fails_without_worktree(monkeypatch, tmp_path):
    events, _wt = _patch_common(monkeypatch, tmp_path)
    _patch_identity(
        monkeypatch,
        user={
            "id": 7,
            "wecom_userid": "csh",
            "role": "trader",
            "is_admin": False,
            "enabled": True,
            "blocked": False,
        },
    )
    created: list = []
    monkeypatch.setattr(
        worker.git_ops,
        "create_worktree",
        lambda *a, **k: created.append(1) or (_ for _ in ()).throw(AssertionError("不应创建")),
    )

    status = worker.process_job(_job(), tmp_path)

    assert status == "failed"
    assert events["finish"][0][1]["status"] == "failed"
    assert "授权" in events["finish"][0][1]["error"]
    assert created == []


def test_git_push_success_and_failure(monkeypatch, tmp_path):
    events, _wt = _patch_common(monkeypatch, tmp_path)
    monkeypatch.setattr(worker.git_ops, "current_branch", lambda root: "main")
    pushed: list = []

    def _push(root, remote, branch):
        pushed.append((remote, branch))
        return {"ok": True, "remote": remote, "branch": branch, "commit_sha": "abc"}

    monkeypatch.setattr(worker.git_ops, "push_branch", _push)

    status = worker.process_job(_job(kind="git_push"), tmp_path)

    assert status == "done"
    assert pushed == [("origin", "main")]
    assert events["finish"][0][1]["status"] == "done"

    events2, _ = _patch_common(monkeypatch, tmp_path)
    monkeypatch.setattr(
        worker.git_ops,
        "push_branch",
        lambda *a, **k: {"ok": False, "error": "落后远端"},
    )
    status2 = worker.process_job(_job(kind="git_push", id=2), tmp_path)
    assert status2 == "failed"
    assert "落后远端" in events2["finish"][0][1]["error"]


def test_worker_main_processes_queue_and_releases_lock(monkeypatch):
    lock = object()
    monkeypatch.setattr(worker, "_acquire_lock", lambda: lock)
    released: list = []
    monkeypatch.setattr(worker, "_release_lock", lambda conn: released.append(conn))
    jobs = [_job(id=1), _job(id=2)]
    claimed: list = []

    def _claim():
        claimed.append(1)
        return jobs.pop(0) if jobs else None

    processed: list = []
    monkeypatch.setattr(worker.job_store, "claim_next_job", _claim)
    monkeypatch.setattr(
        worker, "process_job", lambda job: processed.append(job["id"]) or "done"
    )

    assert worker.worker_main() == 0
    assert processed == [1, 2]
    assert released == [lock]


def test_worker_exits_when_lock_unavailable(monkeypatch):
    monkeypatch.setattr(worker, "_acquire_lock", lambda: None)
    monkeypatch.setattr(
        worker.job_store,
        "claim_next_job",
        lambda: (_ for _ in ()).throw(AssertionError("不应领任务")),
    )
    assert worker.worker_main() == 0


def test_ensure_worker_spawns_detached_with_pid_env(monkeypatch, tmp_path):
    captured = {}

    def fake_popen(cmd, **kwargs):
        captured["cmd"] = cmd
        captured.update(kwargs)
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(worker, "git_ops", SimpleNamespace(module_root=lambda: tmp_path))
    monkeypatch.setattr(worker.subprocess, "Popen", fake_popen)

    worker.ensure_worker(5, backend_pid=777)

    assert captured["cmd"][1:3] == ["-m", "WebAPI.dev_agent.worker"]
    assert captured["stdin"] is worker.subprocess.DEVNULL
    assert captured["start_new_session"] is True
    assert captured["env"]["CHAN_BACKEND_PID"] == "777"
