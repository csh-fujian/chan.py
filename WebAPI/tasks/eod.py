"""日终链路：自动灌数 → 信号同步 → 结果评估 → 日终预警（design D13）。

两段定时（本机本地时间，与 ``app._seconds_until`` / ``push_scheduler`` 同口径）：

1. ``KL_INGEST_AT``（默认 15:35）：灌当日日线。**默认自动灌数**（R17 不要求用户
   准备配置文件）：从 DuckDB 现有 K 线读出全部 ``K_DAY/QFQ`` 代码，生成临时配置
   交给 ``Data/download_kl.py``，``finally`` 删除。配置了 ``KL_INGEST_CONFIG``
   时以该文件覆盖自动生成逻辑（直接作为 ``--config``）。
2. ``EOD_POST_AT``（默认 17:00）：先看日线水位，当日无日线则建一条 ``eod_post``
   run 并置 ``skipped``，不跑后续；否则顺序执行 ``signal_sync`` → ``outcome_eval``
   → ``prediction_eval`` → ``alert_eod`` → ``market_review``。任一步失败只记日志 +
   发 ``task.failed`` 通知，不中断后续。

灌数脚本是独立子进程（BaoStock 会话/限频在脚本内），同步步骤用
``task_manager.record`` 落 ``task_run`` 台账；整段在 ``asyncio.to_thread`` 中执行，
不阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path

from ..alerts import alert_engine
from ..notify import notifier
from ..predictions import institution as institution_proxy
from ..predictions import outcome as prediction_outcome
from ..predictions import divergence, ebb, mainline, notify as prediction_notify
from ..predictions import sector_flow, sentiment
from ..predictions import style as market_style
from ..review import service as review_service
from ..signals import kl_reader, outcome, sync
from . import task_manager, task_store

log = logging.getLogger("eod.chain")

# 仓库根：脚本以相对路径 ``Data/download_kl.py`` 运行，cwd 必须是这里。
REPO_ROOT = Path(__file__).resolve().parents[2]

# ---- 环境变量（默认值见 brief；模块级常量便于测试替换）----
KL_INGEST_AT = os.environ.get("KL_INGEST_AT", "15:35")
EOD_POST_AT = os.environ.get("EOD_POST_AT", "17:00")
KL_INGEST_TIMEOUT_SECONDS = int(os.environ.get("KL_INGEST_TIMEOUT_SECONDS", "1800"))
# 单个快照脚本超时（Phase 2）：板块 576+496 行、因子 17 次 batch，600s 充裕。
SNAPSHOT_TIMEOUT_SECONDS = int(os.environ.get("SNAPSHOT_TIMEOUT_SECONDS", "600"))
KL_INGEST_CONFIG = os.environ.get("KL_INGEST_CONFIG", "")
# EOD_CHAIN_ENABLED=0 关闭整条日终链路（回滚手段：关调度即可）；
# 兼容 0/false/off/no（大小写不敏感）。
EOD_CHAIN_ENABLED = os.environ.get("EOD_CHAIN_ENABLED", "1").strip().lower() not in (
    "0",
    "false",
    "off",
    "no",
)

# 灌数临时配置的限频/会话参数：与 Data/ingest_config.example.json 及
# download_kl 默认值保持同一口径（脚本读不到的值会回退到自身默认）。
POLL_INTERVAL_SECONDS = 60
TRADING_SESSIONS = [["09:30", "11:30"], ["13:00", "15:00"]]
REQUEST_INTERVAL_SECONDS = 0.5
RETRY_ATTEMPTS = 3
MAX_CONSECUTIVE_FAILURES = 10

# 后链顺序（单步失败不中断）；每步显式接收当日日期，避免跨零点时用错日期。
# signal_sync 与常驻同步循环同口径：写入后必须分发新事件（通知 + 预警匹配），
# 否则日终首次发现的信号只会落库、不会通知。
def _run_signal_sync() -> dict:
    result = sync.sync_once()
    sync.dispatch_new_events(result.get("new") or [])
    return result


POST_STEPS = (
    ("signal_sync", lambda today: _run_signal_sync()),
    ("outcome_eval", lambda today: outcome.evaluate_due(today)),
    # 预测台账的 T+N 评估（Phase 3 Task 3.2）：紧跟信号结果评估，同样复用
    # signals/outcome.evaluate_signal；落独立的 prediction_outcome 表。
    ("prediction_eval", lambda today: prediction_outcome.evaluate_due(today)),
    ("alert_eod", lambda today: alert_engine.run_eod()),
    # Phase 2 日频底座快照（各自独立子进程；单步失败不中断后续）。
    # 顺序：市场 → 板块 → 资金 → 因子；复盘要读这些表，故在 market_review 之前。
    ("market_snapshot", lambda today: _run_snapshot_script("snapshot_market.py", today)),
    # 市场情绪判定（Phase 3 Task 3.3）：只读 market_daily，读取失败不写状态行。
    ("sentiment_judge", lambda today: sentiment.judge_and_persist(today)),
    ("sector_snapshot", lambda today: _run_snapshot_script("snapshot_sector.py", today)),
    (
        "money_flow_snapshot",
        lambda today: _run_snapshot_script("snapshot_money_flow.py", today),
    ),
    # 板块资金方向/持续性（Phase 3 Task 3.4）：读 sector_daily（+ money_flow 已有的
    # 个股资金流），读取失败不写状态行。
    ("sector_flow_judge", lambda today: sector_flow.judge_and_persist(today)),
    # 主线板块识别（Phase 4 Task 4.1）：五轴加权 + 资金/涨幅同向硬门槛；
    # 依赖 sector_daily + limit_pool_daily（Task 4.0），结构轴等 Phase 7.6。
    ("mainline_judge", lambda today: mainline.judge_and_persist(today)),
    # 市场风格判定（Phase 6 Task 6.1）：复用情绪判定 + 概念板块 + 涨停池，
    # 四维得分按「阈值 + 与次高差距」判主导；题材/避险显式标注推断。
    # 读取失败不写状态行。
    ("style_judge", lambda today: market_style.judge_and_persist(today)),
    # 主线退潮（Phase 4 Task 4.2）：只对当日判定为主线的板块生效；结构轴缺席时
    # 置信度封顶（Phase 7.6 接线后自动解除）。
    ("ebb_judge", lambda today: ebb.judge_and_persist(today)),
    # 分歧/分歧转一致（Phase 4 Task 4.3）：强制前后两日，缺任一日不写行。
    ("divergence_judge", lambda today: divergence.judge_and_persist(today)),
    # 当日新判定通知（Phase 4 Task 4.5）：退潮优先、当日去重、只走 notifier.notify。
    ("prediction_notify", lambda today: prediction_notify.notify_predictions(today)),
    ("factor_snapshot", lambda today: _run_snapshot_script("snapshot_factor.py", today)),
    # 龙虎榜机构席位明细（Phase 6 Task 6.2）：先落库，再按「当日 vs 已累积基线」
    # 产出客观判定；接口无历史回补通道，基线不足时 verdict=样本不足。
    (
        "institution_snapshot",
        lambda today: _run_snapshot_script("snapshot_institution.py", today),
    ),
    ("institution_judge", lambda today: institution_proxy.judge(today)),
    # 大盘复盘（模板 + 可选 LLM 摘要 + 推送）；失败只记日志，不中断链路。
    ("market_review", lambda today: review_service.generate(today)),
)


# ---------------------------------------------------------------- 时间


def _seconds_until(hhmm: str) -> float:
    """距下一次 hh:mm（本地时间）的秒数；非法时点回退 16:30。"""
    now = datetime.now()
    try:
        hour, minute = (int(x) for x in str(hhmm).split(":"))
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    except ValueError:
        log.warning("时间 %r 非法，回退 16:30", hhmm)
        target = now.replace(hour=16, minute=30, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


# ---------------------------------------------------------------- 灌数


def _db_path() -> str:
    """DuckDB 路径（与信号读取共用 WebAPI.config，测试可替换）。"""
    from ..config import DUCKDB_PATH

    return DUCKDB_PATH or ""


def _list_daily_codes() -> list[str] | dict:
    """库内已有 ``K_DAY/QFQ`` 的代码（去重升序）。

    库缺失/不可读/无匹配行时返回 ``{"skipped": ...}``：让 ``task_manager``
    把本次运行记为 skipped，而不是看起来成功的空跑。
    """
    from ..signals import kl_reader

    from ChanAnalyse.DataAPI.KLineStore import path_available

    db_path = _db_path()
    if not db_path or not path_available(db_path):
        log.warning("kl_ingest skipped: DuckDB 无 K_DAY/QFQ 股票（%s）", db_path)
        return {"skipped": "DuckDB 无 K_DAY/QFQ 股票"}

    codes = kl_reader.list_daily_codes()
    if not codes:
        log.warning("kl_ingest skipped: DuckDB 无 K_DAY/QFQ 股票（%s）", db_path)
        return {"skipped": "DuckDB 无 K_DAY/QFQ 股票"}
    return codes


def _build_ingest_config(codes: list[str], db_path: str) -> dict:
    """生成 ``Data/download_kl.py --config`` 兼容的配置（schema 同例配置）。"""
    return {
        "db_path": db_path,
        "begin": None,
        "end": None,
        "full": False,
        "chunk_days": None,
        "check_gaps": False,
        "poll_interval_seconds": POLL_INTERVAL_SECONDS,
        "trading_sessions": TRADING_SESSIONS,
        "request_interval_seconds": REQUEST_INTERVAL_SECONDS,
        "retry_attempts": RETRY_ATTEMPTS,
        "max_consecutive_failures": MAX_CONSECUTIVE_FAILURES,
        "defaults": {"autype": "QFQ"},
        "stocks": [
            {"code": code, "kl_types": ["K_DAY"], "autypes": ["QFQ"]}
            for code in codes
        ],
    }


def build_ingest_config(codes: list[str] | None = None) -> str:
    """写灌数临时配置并返回路径；调用方负责删除。

    ``codes`` 为空（None/[]）时沿用 DuckDB 现有 ``K_DAY/QFQ`` 全量代码；
    非空时只写这些代码。限频/会话键与例配置同一口径。
    """
    if not codes:
        listed = _list_daily_codes()
        codes = [] if isinstance(listed, dict) else listed

    config = _build_ingest_config(list(codes or []), _db_path())
    fd, path = tempfile.mkstemp(prefix="kl_ingest_", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(config, f, ensure_ascii=False)
    except Exception:
        # 写盘失败不留空临时文件
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    return path


def _ingest_env() -> dict[str, str]:
    """子进程环境：继承当前环境，并把仓库根放进 PYTHONPATH（已存在则不重复）。

    ``Data/download_kl.py`` 以文件方式运行，sys.path[0] 是 ``<repo>/Data``，
    不补 PYTHONPATH 时 import 不到 ``ChanAnalyse``。顺带固定子进程 stdio 编码，
    避免 Windows 管道下中文日志乱码。
    """
    env = dict(os.environ)
    repo = str(REPO_ROOT)
    inherited = os.environ.get("PYTHONPATH", "")
    parts = [part for part in inherited.split(os.pathsep) if part]
    if repo not in parts:
        parts.insert(0, repo)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _decode_tail(value) -> str:
    if not value:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")[-2000:]
    return str(value)[-2000:]


def _run_ingest_script(config_path: str) -> dict:
    """以子进程跑灌数脚本；非零退出/超时转 RuntimeError（带输出尾部）。"""
    cmd = [sys.executable, "Data/download_kl.py", "--config", config_path]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=KL_INGEST_TIMEOUT_SECONDS,
            env=_ingest_env(),
        )
    except subprocess.TimeoutExpired as e:
        tail = _decode_tail(e.stderr) or _decode_tail(e.stdout)
        raise RuntimeError(
            "灌数脚本超时（%ss）: %s%s"
            % (KL_INGEST_TIMEOUT_SECONDS, config_path, (": " + tail) if tail else "")
        ) from e

    result = {
        "returncode": proc.returncode,
        "stdout_tail": (proc.stdout or "")[-2000:],
        "stderr_tail": (proc.stderr or "")[-2000:],
    }
    if proc.returncode != 0:
        raise RuntimeError(
            "灌数脚本退出码 %s: %s"
            % (proc.returncode, result["stderr_tail"] or result["stdout_tail"])
        )
    return result


def _iso_date(value: date | str) -> str:
    """把 ``date`` / ``datetime`` / ISO 字符串统一成 ``YYYY-MM-DD``。

    ``run_post_chain(today: str)`` 的入参是调度器给的**字符串**
    （``date.today().isoformat()``），而测试与部分调用方传 ``date``。早期
    ``_run_snapshot_script`` 直接调 ``trade_date.isoformat()``，在真实日终链路
    中会 ``AttributeError``，使 5 个快照步骤全部在起子进程前失败（测试因
    ``_snapshot`` 被替身短路而未暴露）。此处统一兼容两种入参。
    """
    if hasattr(value, "isoformat"):
        return value.isoformat()[:10]
    return str(value)[:10]


def _run_snapshot_script(script: str, trade_date: date | str) -> dict:
    """以子进程跑 ``Data/snapshot_*.py``（Phase 2 日频底座快照）。

    脚本缺失时返回 ``{"skipped": ...}``（部署容错：快照脚本先于日终链路
    上线是常态，不能让 EOD 因缺脚本而整段失败）。脚本自身退出码非零则抛
    ``RuntimeError``，由 ``_run_post_steps`` 记日志 + 发 ``task.failed``，
    后续步骤继续。
    """
    path = REPO_ROOT / "Data" / script
    if not path.exists():
        log.warning("快照脚本缺失，跳过: %s", path)
        return {"skipped": f"{script} 不存在"}

    cmd = [sys.executable, str(path), "--date", _iso_date(trade_date)]
    db_path = _db_path()
    if db_path:
        cmd += ["--db-path", db_path]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=SNAPSHOT_TIMEOUT_SECONDS,
            env=_ingest_env(),
        )
    except subprocess.TimeoutExpired as e:
        tail = _decode_tail(e.stderr) or _decode_tail(e.stdout)
        raise RuntimeError(
            "快照脚本超时（%ss）: %s%s"
            % (SNAPSHOT_TIMEOUT_SECONDS, script, (": " + tail) if tail else "")
        ) from e

    result = {
        "returncode": proc.returncode,
        "stdout_tail": (proc.stdout or "")[-2000:],
        "stderr_tail": (proc.stderr or "")[-2000:],
    }
    if proc.returncode != 0:
        raise RuntimeError(
            "快照脚本退出码 %s: %s"
            % (proc.returncode, result["stderr_tail"] or result["stdout_tail"])
        )
    return result


def _codes_from_task_params(run_id: int) -> list[str] | None:
    """从 task_run.params 读 ``codes``（手动灌数）；无/异常时返回 None。"""
    if not run_id:
        return None
    try:
        run = task_store.get_run(run_id)
    except Exception:
        log.exception("读取灌数任务参数失败: id=%s", run_id)
        return None
    params = (run or {}).get("params") or {}
    codes = params.get("codes")
    if isinstance(codes, (list, tuple)):
        return [str(code) for code in codes if str(code or "").strip()]
    return None


def run_kl_ingest(run_id: int, codes: list[str] | None = None) -> dict:
    """灌当日日线；``codes`` 为空时用 DuckDB 代码表，否则只灌指定代码。

    手动灌数由路由提交 ``params={"codes": [...]}``，任务函数在此读取；
    显式传入 ``codes``（如测试）优先。
    """
    if KL_INGEST_CONFIG:
        return _run_ingest_script(KL_INGEST_CONFIG)

    if codes is None:
        codes = _codes_from_task_params(run_id)
    if not codes:
        codes = _list_daily_codes()
        if isinstance(codes, dict):
            return codes
    if not codes:
        return {"skipped": "无可灌数标的"}

    path = build_ingest_config(codes)
    try:
        log.info("灌数：%d 个标的，临时配置 %s", len(codes), path)
        return _run_ingest_script(path)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


# ---------------------------------------------------------------- 水位 / 后链


def has_today_daily_bar(today: str) -> bool:
    """当日日线是否已入库（``today`` 为 ``YYYY-MM-DD``）。"""
    return kl_reader.latest_daily_bar_date() == today


def _mark_post_skipped(reason: str) -> None:
    """记一条 skipped 的 eod_post run（params 与 error 各带原因，便于排查）。"""
    payload = {"skipped": reason}
    try:
        run_id = task_store.create_run("eod_post", payload)
        if run_id is not None:
            task_store.finish_run(
                run_id, "skipped", json.dumps(payload, ensure_ascii=False)
            )
    except Exception:
        log.exception("写入 eod_post skipped 记录失败")


def _notify_failure(kind: str, error: BaseException) -> None:
    """任务失败通知（无 owner：按 task.failed 路由广播）；通知自身失败只记日志。"""
    try:
        notifier.notify(
            notifier.Message(
                event_type="task.failed",
                title="后台任务失败：%s" % kind,
                body=str(error),
                context={"kind": kind, "error": str(error)},
            )
        )
    except Exception:
        log.exception("任务失败通知发送失败: %s", kind)


def _run_date_matches(run: dict, target_date: str) -> bool:
    """判断 task_run 记录是否归属 ``target_date``（优先 params.target_date，其次 started_at/ended_at）。"""
    params = run.get("params") or {}
    if isinstance(params, dict) and params.get("target_date") == target_date:
        return True
    for key in ("started_at", "ended_at"):
        ts = run.get(key)
        if ts is None:
            continue
        try:
            if datetime.fromtimestamp(float(ts) / 1000.0).date().isoformat() == target_date:
                return True
        except (TypeError, ValueError, OSError):
            continue
    return False


def _has_succeeded_on_date(kind: str, target_date: str) -> bool:
    """查询 ``kind`` 在 ``target_date`` 是否已有 ``succeeded`` 记录；查询失败返回 False。"""
    try:
        runs = task_store.list_runs(kind, "succeeded", 10)
    except Exception:
        log.exception("查询任务成功记录失败: kind=%s", kind)
        return False
    return any(_run_date_matches(run, target_date) for run in (runs or []))


def run_post_chain(today: str, *, skip_succeeded_today: bool = False) -> None:
    """日终后链：无当日日线则记 skipped；否则顺序执行且单步失败不中断。"""
    if not has_today_daily_bar(today):
        log.warning("当日（%s）无日线，跳过信号同步/结果评估/日终预警", today)
        _mark_post_skipped("当日无日线")
        return

    for kind, fn in POST_STEPS:
        if skip_succeeded_today and _has_succeeded_on_date(kind, today):
            log.info("日终链路步骤当日已成功，跳过: %s (%s)", kind, today)
            continue
        try:
            task_manager.record(
                kind, lambda run_id, _fn=fn, _today=today: _fn(_today)
            )
        except Exception as e:
            log.exception("日终链路步骤失败: %s", kind)
            _notify_failure(kind, e)


# ---------------------------------------------------------------- 循环


def _has_active_ingest() -> bool:
    """是否已有排队/运行中的 ``kl_ingest``；PG 不可用（list_runs 为 []）视为无。"""
    for status in ("queued", "running"):
        try:
            runs = task_store.list_runs("kl_ingest", status, 1)
        except Exception:
            # 查询失败不能阻塞定时灌数：按无活跃任务处理。
            log.exception("查询灌数任务状态失败: %s", status)
            continue
        if runs:
            return True
    return False


async def _run_scheduled_ingest(params: dict | None = None) -> bool:
    """到点/补跑灌数；已有排队/运行任务时跳过本次，避免与手动灌数并发写 DuckDB。"""
    if await asyncio.to_thread(_has_active_ingest):
        log.warning("已有灌数任务在排队或运行，跳过本次定时灌数")
        return False
    try:
        if params is None:
            await asyncio.to_thread(task_manager.record, "kl_ingest", run_kl_ingest)
        else:
            await asyncio.to_thread(
                task_manager.record, "kl_ingest", run_kl_ingest, params
            )
        return True
    except Exception as e:
        log.exception("日终链路步骤失败: kl_ingest")
        _notify_failure("kl_ingest", e)
        return False


async def eod_loop() -> None:
    """每日两段定时；关停时由 lifespan 取消（CancelledError 自然退出）。"""
    while True:
        await asyncio.sleep(_seconds_until(KL_INGEST_AT))
        await _run_scheduled_ingest()

        await asyncio.sleep(_seconds_until(EOD_POST_AT))
        try:
            await asyncio.to_thread(run_post_chain, date.today().isoformat())
        except Exception:
            # 链内单步已隔离；这里只兜住意外，避免整条定时循环退出。
            log.exception("日终后链意外失败")
