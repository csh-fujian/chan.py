# -*- coding: utf-8 -*-
"""
企微消息处理管线 — 身份 / 会话 / 限流 / 命令 / 去重 / 问答（design §5.1、§8.4、§8.5）。

处理顺序（ruling，勿随意调整）：
    身份解析（未命中自动建档 + 通知管理员）
    → touch_identity（刷新 last_seen_at / chat_id）
    → 每用户串行闸（排队深度 3）
    → 开/取会话
    → 角色限流
    → 封禁/停用检查
    → 落用户消息（wecom_msg_id 唯一索引去重，None = 回调重发静默丢弃）
    → 命令（不走 LLM）
    → 非文本固定回复
    → pipeline.run（流式转发）
    → 交互日志

为什么先开会话再限流：限流回复也要落一条 assistant 行，需要 session_id。
为什么用户消息在命令分派前落库：插入成功才代表「这条消息被受理」，重复
MsgId 由 `append_user_message` 返回 None 判定；命令（含 `新话题`）也必须先过
这道闸，否则回调重发会把刚建的会话再关一次，且命令消息不会留在会话记录里。
落库之后各分支共用同一行，不再二次插入。

阻塞 IO：DAO 与工具都是同步 psycopg2 调用，统一丢进 `asyncio.to_thread`，
避免卡住事件循环；同用户串行由模块级 `asyncio.Lock` 保证。
"""

import asyncio
import functools
import inspect
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional

from ..agents import pipeline
from ..agents.tools.chan_structure import search_stock
from ..agents.tools.monitor import add_watchlist, remove_watchlist
from ..meta_sync import normalize_code
from . import identity, session_store
from . import settings as wecom_settings
from .interaction_log import log_event

log = logging.getLogger("wecom.handler")

CHANNEL = "wecom"

# 回复回调：(text, is_stream_chunk, req_id)；空 text + stream=False 表示流结束
ReplyFn = Callable[[str, bool, str], Awaitable[None]]
NotifyAdminsFn = Callable[[str], Awaitable[None]]

# ---- 固定文案（设计 §8.3 / §8.5 / §7.3）----
PERMISSION_TEXT = "这个操作需要交易员权限，请联系管理员。"
RATE_LIMIT_TEXT = "问得太快了，歇一会儿再来"
BUSY_TEXT = "前面的还在算，稍等"
NON_TEXT_TEXT = "目前我只看得懂文字，请把问题发文字给我～"
NEW_TOPIC_TEXT = "好的，我们重新开始"
BLOCKED_TEXT = "账号已停用，请联系管理员。"
ASK_CODE_TEXT = "请提供 6 位股票代码（如 000001 / sh.600000）。"
ERROR_TEXT = "服务暂时不可用，请稍后再试。"

HELP_TEXT = """【我能做什么】
- 缠论走势与买卖点解读：如「看看平安银行」「分析 600000 30分钟结构」「解释下缠论三买」
- 重画缠论 K 线图直发聊天框：如「画一下科创50的30分钟K线图」「看看平安银行近60天的日线图」
- 市场行情与专题分析（自动调用对应 SKILL）：如「当前是什么市场行情」「主线板块和龙头是谁」「题材退潮期怎么应对」
- 盘中缠论走势监测（支持批量名称/代码）：如「绑定 浙大网新，华胜天成，泰嘉股份 缠论监测」「查看我的缠论监测」「取消泰嘉股份的监测」
- 找市场机会：如「最近的二买」「今天有哪些买点」
- 看共享监控自选：如「现在监控哪些票」「把 000001 加到自选」（自选修改需交易员权限）
- 重置当前对话：如「开启新话题 / 重置会话」（会话每日 24:00 也会自动重置）"""

WELCOME_TEXT = (
    "你好，我是小缠～可以问我个股结构、缠论理论、市场阶段/主线龙头/退潮期分析，或绑定个股盘中缠论监测。"
    "发「帮助」看全部。"
)

# ---- 命令正则（整句匹配，命令不走 LLM）----
_HELP_RE = re.compile(r"^(帮助|help|？|\?)$", re.IGNORECASE)
_NEW_TOPIC_RE = re.compile(r"^(新话题|重置)$")
_CHAN_WATCH_BIND_PATTERNS = (
    (re.compile(r"^(?:绑定|开启|添加)\s*(.+?)\s*(?:的)?\s*缠论(?:走势)?(?:监测|监控)$"), False),
    (re.compile(r"^(?:监控|监测|加入监控|加入监测|绑定监控|绑定监测)\s+(.+)$"), True),
    (re.compile(r"^(?:把|将)\s*(.+?)\s*(?:加入|添加到?)\s*(?:缠论)?(?:走势)?(?:监测|监控)$"), False),
    (re.compile(r"^(.+?)\s*(?:加入|添加到?)\s*(?:缠论)?(?:走势)?(?:监测|监控)$"), False),
)
_CHAN_WATCH_UNBIND_PATTERNS = (
    (re.compile(r"^(?:解绑|取消|关闭|删除)\s*(.+?)\s*(?:的)?\s*缠论(?:走势)?(?:监测|监控)$"), False),
    (re.compile(r"^(?:取消监控|取消监测|移出监控|移出监测|解绑监控|解绑监测)\s+(.+)$"), True),
    (re.compile(r"^(?:把|将)?\s*(.+?)\s*(?:移出|取消|解绑)\s*(?:缠论)?(?:走势)?(?:监测|监控)$"), False),
)
_NON_TARGET_KEYWORDS = (
    "判断", "是否", "背离", "背驰", "分析", "结构", "走势", "买点", "卖点",
    "怎么", "如何", "为什么", "哪些", "什么", "吗", "?", "？",
)


def _looks_like_target_list(raw: str) -> bool:
    """判定开放式「监控/监测 <参数>」是否像纯标的清单（防止误拦截大模型分析问句）。"""
    from ..chan_watch import service as watch_service

    text = (raw or "").strip()
    if not text or any(kw in text for kw in _NON_TARGET_KEYWORDS):
        return False
    tokens = watch_service.split_targets(text)
    return bool(tokens) and all(len(tok) <= 16 for tok in tokens)


_CHAN_WATCH_LIST_RE = re.compile(
    r"^(?:(?:查看|列出|我的)\s*(?:缠论(?:走势)?)?(?:监测|监控)(?:列表)?|(?:缠论(?:走势)?)(?:监测|监控)(?:列表)?|(?:监测|监控)列表)$"
)
_WATCHLIST_RE = re.compile(r"^自选\s*(加|删)\s+(.+)$")
_CODE_RE = re.compile(r"(?:sh|sz|bj)\.\d{6}", re.IGNORECASE)

# ---- 每用户串行：锁 + 排队计数 ----
_MAX_PENDING = 3
_USER_LOCKS: dict[int, asyncio.Lock] = {}
_PENDING: dict[int, int] = {}


@dataclass
class Frame:
    """一条企微入站消息（与 SDK 解耦的统一结构）。

    `chat_id` 用于刷新 wecom_identity.chat_id（主动消息需要它）；SDK 没有
    该字段时留空，`touch_identity` 只更新活跃时间。
    """

    userid: str
    display_name: str
    msg_type: str
    text: str
    msg_id: str
    req_id: str
    chat_id: str = ""


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _elapsed_ms(started: float) -> int:
    """单调时钟起点 → 毫秒整数。"""
    return int(round((time.monotonic() - started) * 1000))


async def _db(func: Callable[..., Any], *args, **kwargs) -> Any:
    """在线程中执行阻塞 DAO/工具调用（psycopg2 不阻塞事件循环）。"""
    if kwargs:
        return await asyncio.to_thread(functools.partial(func, **kwargs), *args)
    return await asyncio.to_thread(func, *args)


async def _safe_reply(reply: ReplyFn, text: str, req_id: str) -> None:
    """发送失败只记日志（不写正文），不影响管线收尾。"""
    try:
        await reply(text, False, req_id)
    except Exception:
        log.warning("回复发送失败: req_id=%s", req_id, exc_info=True)


def _lock_for(user_id: int) -> asyncio.Lock:
    """取（必要时创建）该用户的串行锁；同一事件循环内无 await，天然原子。"""
    lock = _USER_LOCKS.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _USER_LOCKS[user_id] = lock
    return lock


def _dec_pending(user_id: int, lock: Optional[asyncio.Lock]) -> None:
    """释放排队名额；无人排队时回收锁对象，避免锁表随用户数无限增长。"""
    remaining = _PENDING.get(user_id, 1) - 1
    if remaining > 0:
        _PENDING[user_id] = remaining
        return
    _PENDING.pop(user_id, None)
    # 已无等待者才回收（有等待者时 pending 仍 > 0，上面已返回）
    if lock is not None and not lock.locked():
        _USER_LOCKS.pop(user_id, None)


# ---------------------------------------------------------------------------
# SDK frame 适配
# ---------------------------------------------------------------------------

def _pick(obj: Any, names: tuple[str, ...], default: Any = None) -> Any:
    """从 dict 或对象上按候选字段名取第一个非空值。"""
    if obj is None:
        return default
    for name in names:
        value = obj.get(name) if isinstance(obj, dict) else getattr(obj, name, None)
        if value is not None and value != "":
            return value
    return default


def frame_from_sdk(raw: Any) -> Frame:
    """企微 SDK 回包 → Frame 的最佳努力适配。

    **假设**（SDK 1.0.2 的真实字段名待 Task 8 实测后在此一处收紧）：
    - 发送者：`from` / `sender`（dict 或对象）下的 `userid` / `user_id` / `id`，
      也接受顶层的 `userid` / `user_id`；
    - 消息 id：`msg_id` / `msgid` / `message_id` / `id`；
    - 请求 id：`req_id` / `reqid` / `request_id`，缺失时回退 msg_id（回复必须带 req_id）；
    - 文本：`text` 为字符串，或 `text.content` / `content`；
    - 类型：`msg_type` / `message_type` / `type`，缺省 `text`；
    - 群聊/会话：`chat_id` / `chatid` / `room_id`；也兼容外层包一层 `data`。
    字段缺失时给出空串，绝不抛异常。
    """
    body = _pick(raw, ("data",), default=None)

    def pick(names: tuple[str, ...], default: Any = None) -> Any:
        value = _pick(raw, names, default=None)
        if value is None:
            value = _pick(body, names, default=None)
        return default if value is None else value

    sender = pick(("from", "sender"))
    userid = (
        _pick(sender, ("userid", "user_id", "id"), default=None)
        or pick(("userid", "user_id"), default="")
    )
    display_name = (
        _pick(sender, ("name", "user_name", "display_name"), default=None)
        or pick(("user_name", "display_name", "name"), default=None)
        or userid
    )
    msg_type = str(pick(("msg_type", "message_type", "type"), default="text") or "text")

    text_raw = pick(("text", "content"))
    if isinstance(text_raw, str):
        text = text_raw
    elif isinstance(text_raw, (dict,)) or (
        text_raw is not None and not isinstance(text_raw, (bytes,))
    ):
        # text 可能是 {"content": "..."} 之类的子结构
        text = _pick(text_raw, ("content", "text"), default="")
        text = text if isinstance(text, str) else ""
    else:
        text = ""
    if msg_type != "text":
        # 图片/语音等的 text 子结构不是正文
        text = ""

    msg_id = str(pick(("msg_id", "msgid", "message_id", "id"), default="") or "")
    req_id = str(
        pick(("req_id", "reqid", "request_id"), default=None) or msg_id or ""
    )
    chat_id = str(pick(("chat_id", "chatid", "room_id", "roomid"), default="") or "")

    return Frame(
        userid=str(userid or ""),
        display_name=str(display_name or ""),
        msg_type=msg_type,
        text=text,
        msg_id=msg_id,
        req_id=req_id,
        chat_id=chat_id,
    )


# ---------------------------------------------------------------------------
# 身份 / 会话 / 落库辅助
# ---------------------------------------------------------------------------

async def _resolve_user(
    frame: Frame, notify_admins: Optional[NotifyAdminsFn]
) -> dict:
    """解析身份；未命中则自动建档并通知管理员（通知失败只记日志）。"""
    user = await _db(identity.find_user_by_wecom_userid, frame.userid)
    if user is not None:
        return user

    user = await _db(identity.auto_provision, frame.userid, frame.display_name)
    log_event(
        "identity_created",
        user_id=user.get("id"),
        wecom_userid=frame.userid,
        display_name=frame.display_name or "",
        role=user.get("role"),
    )
    log.info("企微自动建档: userid=%s user_id=%s", frame.userid, user.get("id"))

    if notify_admins is not None:
        name = frame.display_name or frame.userid
        try:
            result = notify_admins("%s 已开通问答" % name)
            if inspect.isawaitable(result):
                await result
        except Exception:
            log.exception("通知管理员失败: wecom_userid=%s", frame.userid)
    return user


async def _touch_identity(user_id: int, chat_id: str) -> None:
    """刷新身份活跃时间；属观测数据，失败不阻断问答。"""
    try:
        await _db(identity.touch_identity, user_id, chat_id)
    except Exception:
        log.warning("刷新企微身份活跃时间失败: user_id=%s", user_id)


async def _open_session(user_id: int) -> dict:
    """取最近的 open 会话；没有则新建。"""
    session = await _db(session_store.get_open_session, user_id, CHANNEL)
    if session is None:
        session = await _db(session_store.create_session, user_id, CHANNEL)
    return session


async def _persist_assistant(
    session_id: int,
    user_id: int,
    *,
    content: str,
    agent: Optional[str],
    intent: Optional[str],
    status: str,
    req_id: str,
    latency_ms: Optional[int] = None,
) -> None:
    """落一条 assistant 行；失败只记日志（回复已经发给用户）。"""
    try:
        await _db(
            session_store.append_assistant_message,
            session_id,
            user_id,
            CHANNEL,
            content,
            agent,
            intent,
            None,  # confidence
            None,  # entities
            None,  # tool_calls
            None,  # tokens_in
            None,  # tokens_out
            latency_ms,
            status,
            None,  # error
            req_id or None,
        )
    except Exception:
        log.exception("assistant 消息落库失败: session=%s", session_id)


def _log_message(
    frame: Frame,
    *,
    user_id: Optional[int],
    session_id: Optional[int],
    agent: Optional[str],
    intent: Optional[str],
    status: str,
    started: float,
    text_len: int = 0,
    confidence: Optional[float] = None,
    entities: Optional[dict] = None,
    tools: Optional[list] = None,
    tokens_in: Optional[int] = None,
    tokens_out: Optional[int] = None,
    level: str = "info",
) -> None:
    """交互日志统一出口（绝不写消息正文，只写长度与元数据）。"""
    log_event(
        "message",
        level=level,
        user_id=user_id,
        wecom_userid=frame.userid,
        req_id=frame.req_id,
        session_id=session_id,
        msg_type=frame.msg_type,
        agent=agent,
        intent=intent,
        confidence=confidence,
        entities=entities,
        tools=tools,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        latency_ms=_elapsed_ms(started),
        status=status,
        text_len=text_len,
    )


# ---------------------------------------------------------------------------
# 限流
# ---------------------------------------------------------------------------

async def _rate_limit_hit(
    user_id: int, role: str, is_admin: bool
) -> Optional[dict]:
    """未超限 → None；超限 → {"window": ..., 计数与阈值}（None 表示不限）。"""
    limit = await _db(wecom_settings.role_limit, role, is_admin) or {}
    per_minute = limit.get("per_minute")
    per_day = limit.get("per_day")

    if per_minute is not None:
        recent = await _db(session_store.count_recent, user_id, 60)
        if recent >= int(per_minute):
            return {"window": "per_minute", "per_minute": per_minute, "recent": recent}
    if per_day is not None:
        today = await _db(session_store.count_today, user_id)
        if today >= int(per_day):
            return {"window": "per_day", "per_day": per_day, "today": today}
    return None


# ---------------------------------------------------------------------------
# 命令
# ---------------------------------------------------------------------------

async def _resolve_stock_code(token: str) -> tuple[Optional[str], Optional[str]]:
    """token → `(code, hint)`：先归一代码，失败再按名称搜索。

    - 代码可归一 / 搜索命中**唯一**代码 → `(code, None)`；
    - 搜索命中多个**不同**代码（重名歧义）→ `(None, 候选列表文本)`，
      由调用方原样回复，绝不替用户挑第一个；
    - 未命中 → `(None, None)`。
    """
    code = normalize_code(token)
    if code:
        return code, None

    found = await _db(search_stock, token)
    found = found if isinstance(found, str) else ""
    # 同一代码重复出现（如列表重复）不算歧义，按去重后的不同代码计数
    distinct: list[str] = []
    for match in _CODE_RE.findall(found):
        normalized = match.lower()
        if normalized not in distinct:
            distinct.append(normalized)
    if len(distinct) == 1:
        return distinct[0], None
    if len(distinct) > 1:
        return None, found
    return None, None


_REPLY_AGENT = "command"


async def _handle_command(
    kind: str,
    match: Optional[re.Match],
    frame: Frame,
    reply: ReplyFn,
    user: dict,
    session: dict,
    started: float,
    text_len: int,
) -> dict:
    """执行命令（不走 LLM），回复并落 assistant 行；返回（可能已更换的）会话。"""
    user_id = int(user["id"])
    role = str(user.get("role") or "viewer")
    is_admin = role.lower() == "admin" or bool(user.get("is_admin"))

    if kind == "help":
        content = HELP_TEXT
    elif kind == "new_topic":
        # 关闭旧会话并立即新开，后续消息进入全新上下文
        await _db(session_store.close_session, session["id"])
        session = await _db(session_store.create_session, user_id, CHANNEL)
        content = NEW_TOPIC_TEXT
    elif kind == "chan_watch_bind":
        from ..chan_watch import service as watch_service

        target = (match.group(1) if match else "").strip()
        res = await _db(watch_service.bind_targets, user_id, target)
        succeeded = res.get("succeeded") or []
        failed = res.get("failed") or []
        if len(succeeded) == 1 and not failed:
            sub = succeeded[0]
            periods_str = "/".join(sub["periods"])
            content = (
                f"已绑定「{sub['name']}（{sub['code']}）」盘中缠论监测。\n"
                f"- 监测时段：交易日 09:30-15:00\n"
                f"- 分析周期：{periods_str}\n"
                f"- 预警规则：5m 仅推预测缠论买卖点；15m/30m/60m 推 {sub['pct_threshold']:.1f}% 涨跌幅、买卖点、中枢进出、非涨跌停同向笔背驰"
            )
        elif succeeded:
            lines = [f"已批量绑定 {len(succeeded)} 只标的的盘中缠论监测（09:30-15:00，5m/15m/30m/60m）："]
            for sub in succeeded:
                lines.append(f"- ✅ {sub['name']}（{sub['code']}）")
            if failed:
                lines.append("")
                lines.append(f"以下 {len(failed)} 项未匹配到：")
                for fail in failed:
                    lines.append(f"- ❌ {fail['query']}：{fail['error']}")
            content = "\n".join(lines)
        elif failed:
            content = "\n".join(fail["error"] for fail in failed)
        else:
            content = str(res.get("error") or "绑定失败")
    elif kind == "chan_watch_unbind":
        from ..chan_watch import service as watch_service

        target = (match.group(1) if match else "").strip()
        res = await _db(watch_service.unbind_targets, user_id, target)
        succeeded = res.get("succeeded") or []
        failed = res.get("failed") or []
        if len(succeeded) == 1 and not failed:
            item = succeeded[0]
            content = f"已解绑「{item['name']}（{item['code']}）」的缠论监测，后续不再推送该标的盘中预警。"
        elif succeeded:
            lines = [f"已批量解绑 {len(succeeded)} 只标的的缠论监测，后续不再推送："]
            for item in succeeded:
                lines.append(f"- ✅ {item['name']}（{item['code']}）")
            if failed:
                lines.append("")
                for fail in failed:
                    lines.append(f"- ❌ {fail['error']}")
            content = "\n".join(lines)
        elif failed:
            content = "\n".join(fail["error"] for fail in failed)
        else:
            content = str(res.get("error") or "解绑失败")
    elif kind == "chan_watch_list":
        from ..chan_watch import service as watch_service

        res = await _db(watch_service.list_targets, user_id)
        items = res.get("items") or []
        if not items:
            content = "当前未绑定任何缠论监测标的。"
        else:
            lines = [f"当前共有 {len(items)} 个盘中缠论监测标的（09:30-15:00，5m/15m/30m/60m）："]
            for it in items:
                tag = "指数" if it["target_type"] == "index" else "个股"
                lines.append(
                    f"- [{tag}] {it['name']}（{it['code']}） 阈值 {it['pct_threshold']:.1f}%"
                )
            content = "\n".join(lines)
    else:  # watchlist
        action = match.group(1)  # 加 / 删
        token = match.group(2).strip()
        code, hint = await _resolve_stock_code(token)
        if not code:
            # 重名歧义 → 回候选列表；完全没找到 → 索要 6 位代码
            content = hint or ASK_CODE_TEXT
        elif not (is_admin or role.lower() in ("trader", "admin")):
            content = PERMISSION_TEXT
        else:
            func = add_watchlist if action == "加" else remove_watchlist
            content = await _db(func, code, role)
            if not isinstance(content, str):
                content = str(content)

    await _safe_reply(reply, content, frame.req_id)
    await _persist_assistant(
        session["id"],
        user_id,
        content=content,
        agent=_REPLY_AGENT,
        intent="command",
        status="ok",
        req_id=frame.req_id,
        latency_ms=_elapsed_ms(started),
    )
    _log_message(
        frame,
        user_id=user_id,
        session_id=session["id"],
        agent=_REPLY_AGENT,
        intent="command",
        status="ok",
        started=started,
        text_len=text_len,
    )
    return session


def _match_command(text: str) -> Optional[tuple[str, Optional[re.Match]]]:
    """快捷命令正则已停用：所有企微文本提问均直接交由大模型智能体（结合 SKILL 与工具）理解并执行。"""
    _ = text
    return None


# ---------------------------------------------------------------------------
# 单条消息处理（已持有该用户锁）
# ---------------------------------------------------------------------------

async def _process(
    frame: Frame, reply: ReplyFn, user: dict, started: float
) -> None:
    """串行处理一条已受理的消息（会话 / 限流 / 封禁 / 命令 / 非文本 / 问答）。"""
    user_id = int(user["id"])
    role = str(user.get("role") or "viewer")
    is_admin = role == "admin" or bool(user.get("is_admin"))
    text = (frame.text or "").strip()

    # 1) 会话先建：限流回复也要有 session_id 可落库
    session = await _open_session(user_id)

    # 2) 封禁 / 停用先于限流：被停用的账号应收到「账号已停用」，
    #    而不是被限流句误导成「问得太快」。
    if user.get("blocked") or user.get("enabled") is False:
        await _safe_reply(reply, BLOCKED_TEXT, frame.req_id)
        log_event(
            "blocked",
            user_id=user_id,
            wecom_userid=frame.userid,
            req_id=frame.req_id,
            reason="blocked" if user.get("blocked") else "disabled",
        )
        return

    # 3) 角色限流（per_minute / per_day 为 None → 不限）
    hit = await _rate_limit_hit(user_id, role, is_admin)
    if hit is not None:
        await _safe_reply(reply, RATE_LIMIT_TEXT, frame.req_id)
        await _persist_assistant(
            session["id"],
            user_id,
            content=RATE_LIMIT_TEXT,
            agent=None,
            intent="rate_limited",
            status="rate_limited",
            req_id=frame.req_id,
            latency_ms=_elapsed_ms(started),
        )
        log_event(
            "rate_limited",
            user_id=user_id,
            wecom_userid=frame.userid,
            req_id=frame.req_id,
            session_id=session["id"],
            **hit,
        )
        _log_message(
            frame,
            user_id=user_id,
            session_id=session["id"],
            agent=None,
            intent="rate_limited",
            status="rate_limited",
            started=started,
            text_len=len(text),
        )
        return

    # 4) 落用户消息 = 受理该消息；MsgId 重复（回调重发）→ 静默结束。
    #    命令 / 非文本 / 问答共用这一行，后续分支不再二次插入。
    if frame.msg_type == "text":
        content = text
        stored_type = "text"
    else:
        content = frame.text or "（%s）" % (frame.msg_type or "非文本")
        stored_type = frame.msg_type or "unknown"
    row = await _db(
        session_store.append_user_message,
        session["id"],
        user_id,
        CHANNEL,
        content,
        stored_type,
        frame.msg_id or None,
        frame.req_id or None,
    )
    if row is None:
        log.info(
            "企微消息去重（未处理）: wecom_userid=%s msg_id=%s",
            frame.userid,
            frame.msg_id,
        )
        return

    # 5) 不再走正则快捷命令拦截，全部文本消息交由大模型智能体 + 工具/SKILL 管线处理

    # 6) 非文本：固定回复（用户行已在上面落库，msg_type 为真实类型）
    if frame.msg_type != "text":
        await _safe_reply(reply, NON_TEXT_TEXT, frame.req_id)
        await _persist_assistant(
            session["id"],
            user_id,
            content=NON_TEXT_TEXT,
            agent=None,
            intent="non_text",
            status="ok",
            req_id=frame.req_id,
            latency_ms=_elapsed_ms(started),
        )
        _log_message(
            frame,
            user_id=user_id,
            session_id=session["id"],
            agent=None,
            intent="non_text",
            status="ok",
            started=started,
            text_len=len(content),
        )
        return

    # 7) 跑问答管线：增量按顺序转发，结束后发空文本信号流结束。
    #    记录是否真的发出过增量：若管线返回了固定文案却没有走增量（例如线程级
    #    超时、clarify/disabled 兜底），用落库正文补发一次，避免用户收到空白回复。
    emitted = {"any": False}

    async def on_delta(delta: str) -> None:
        if delta:
            emitted["any"] = True
        await reply(delta, True, frame.req_id)

    try:
        result = await pipeline.run(user, session, text, on_delta=on_delta)
    except Exception:
        log.exception("企微问答管线异常: user_id=%s", user_id)
        await _safe_reply(reply, ERROR_TEXT, frame.req_id)
        emitted["any"] = True  # 已直接回复错误文案，不再重复补发
        result = {
            "message": {"status": "error", "agent": None, "intent": "error"},
            "route": None,
        }

    message = (result or {}).get("message") or {}
    route = (result or {}).get("route")
    final_status = message.get("status") or "ok"

    if not emitted["any"]:
        content = message.get("content")
        if content:
            try:
                await reply(str(content), True, frame.req_id)
            except Exception:
                log.warning("兜底回复发送失败: req_id=%s", frame.req_id, exc_info=True)

    await _safe_reply(reply, "", frame.req_id)
    _log_message(
        frame,
        user_id=user_id,
        session_id=session["id"],
        agent=message.get("agent") or getattr(route, "agent_key", None),
        intent=message.get("intent"),
        status=final_status,
        started=started,
        text_len=len(text),
        confidence=message.get("confidence"),
        entities=message.get("entities"),
        tools=message.get("tool_calls"),
        tokens_in=message.get("tokens_in"),
        tokens_out=message.get("tokens_out"),
        level="error" if final_status == "error" else "info",
    )


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

async def handle_message(
    frame: Frame,
    reply: ReplyFn,
    notify_admins: Optional[NotifyAdminsFn] = None,
) -> None:
    """处理一条企微入站消息（身份 / 排队 / 串行 / 管线）。"""
    started = time.monotonic()
    try:
        user = await _resolve_user(frame, notify_admins)
        user_id = int(user["id"])
        await _touch_identity(user_id, frame.chat_id)

        # 排队深度（含正在处理的那一条）：>3 直接回忙，不落库
        pending = _PENDING.get(user_id, 0) + 1
        _PENDING[user_id] = pending
        if pending > _MAX_PENDING:
            _dec_pending(user_id, None)
            await _safe_reply(reply, BUSY_TEXT, frame.req_id)
            _log_message(
                frame,
                user_id=user_id,
                session_id=None,
                agent=None,
                intent="queue_full",
                status="queue_full",
                started=started,
                text_len=len(frame.text or ""),
            )
            return

        lock = _lock_for(user_id)
        try:
            async with lock:
                await _process(frame, reply, user, started)
        finally:
            _dec_pending(user_id, lock)
    except Exception:
        # 兜底：DB 不可用等，不给用户抛栈；正文不进日志
        log.exception(
            "处理企微消息失败: wecom_userid=%s req_id=%s", frame.userid, frame.req_id
        )
        await _safe_reply(reply, ERROR_TEXT, frame.req_id)
        log_event(
            "message",
            level="error",
            wecom_userid=frame.userid,
            req_id=frame.req_id,
            msg_type=frame.msg_type,
            intent="error",
            status="error",
            latency_ms=_elapsed_ms(started),
        )


async def handle_enter_chat(frame: Frame, reply: ReplyFn) -> None:
    """进入会话的静态欢迎语（5 秒内，不走 LLM）。"""
    await _safe_reply(reply, WELCOME_TEXT, frame.req_id)
