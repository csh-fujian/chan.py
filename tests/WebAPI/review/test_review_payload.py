# -*- coding: utf-8 -*-
"""每日复盘 payload 可注册段（Phase 6 Task 6.4）。

覆盖计划 Step 1 的 8 个用例：

1. 既有 7 键与内容不变；
2. 新增四段（情绪/板块资金/主线/风格）存在；
3. 单段读取失败不影响复盘生成；
4. 「只允许生成当日」语义不变；
5. LLM 失败保留模板且 ``llm_used=False``；
6. 推送 ``event_type`` / ``event_key`` / ``PUSH_BODY_LIMIT`` 不变；
7. prompt 仍是「整体塞紧凑 JSON」，新增段只进 payload；
8. 新增段带「状态判定/推断」标注与免责。
"""

from __future__ import annotations

import json
from datetime import date
from types import SimpleNamespace

import pytest

from WebAPI.disclaimer import DISCLAIMER, assert_no_forbidden
from WebAPI.notify import Message
from WebAPI.review import service

TODAY = date.today().isoformat()

# ---------------------------------------------------------------- 替身


class FakeManager:
    """数据源门面替身：与 ``test_service.FakeManager`` 同契约，保持自包含。"""

    def __init__(self):
        self.calls: list = []

    def get_index_quotes(self):
        self.calls.append("indices")
        return [
            {"name": "上证指数", "price": 3000.5, "change_pct": 0.5},
            {"name": "深证成指", "price": 10000.0, "change_pct": -0.2},
            {"name": "创业板指", "price": 2000.0, "change_pct": 1.1},
            {"name": "科创50", "price": 900.0, "change_pct": 0.8},
            {"name": "沪深300", "price": 3500.0, "change_pct": 0.1},
            {"name": "中证500", "price": 6000.0, "change_pct": 0.3},
        ]

    def get_breadth(self):
        self.calls.append("breadth")
        return dict(BREADTH)

    def get_limit_pool(self, date=None):
        self.calls.append(("limit_pool", date))
        return [
            {
                "code": f"sz.{index:06d}",
                "name": f"涨停{index}",
                "price": 10.0 + index,
                "change_pct": 10.0,
                "seal_amount": index * 1000.0,
                "streak": index % 3 + 1,
                "industry": "测试行业",
            }
            for index in range(1, 13)
        ]

    def get_sector_ranking(self, limit: int = 20):
        self.calls.append(("sectors", limit))
        return [
            {
                "code": f"BK{index:04d}",
                "name": f"板块{index}",
                "change_pct": float(index - 10),
                "leader": f"龙头{index}",
            }
            for index in range(1, 21)
        ]


class FakePredictionStore:
    """``prediction_store.list_events`` 替身：按 kind 返回当日事件。"""

    def __init__(self):
        self.events: dict[str, list[dict]] = {}
        self.fail_kinds: set[str] = set()
        self.calls: list[dict] = []

    def list_events(self, **kwargs):
        self.calls.append(dict(kwargs))
        kind = kwargs.get("kind")
        if kind in self.fail_kinds:
            raise RuntimeError(f"{kind} down")
        items = list(self.events.get(kind, []))
        return {"items": items, "total": len(items), "page": 1, "page_size": 20}


BREADTH = {
    "up": 3000,
    "down": 1500,
    "flat": 100,
    "limit_up": 50,
    "limit_down": 3,
    "total": 4600,
    "up_ratio": 0.6522,
    "median_change_pct": 0.35,
    "total_amount": 123456789000.0,
}

BREADTH_KEYS = (
    "up",
    "down",
    "flat",
    "up_ratio",
    "limit_up",
    "limit_down",
    "median_change_pct",
    "total_amount",
)

EXISTING_KEYS = (
    "trade_date",
    "market",
    "indices",
    "breadth",
    "limit_pool",
    "sectors",
    "news",
)

NEW_KEYS = ("sentiment", "sector_flow", "mainline", "style")


def _event(kind: str, **overrides) -> dict:
    event = {
        "kind": kind,
        "trade_date": TODAY,
        "target_type": "market",
        "target_key": "cn",
        "verdict": None,
        "score": None,
        "qual": None,
        "axes_json": {},
        "evidence_json": {},
        "status": "active",
    }
    event.update(overrides)
    return event


def _all_events() -> dict[str, list[dict]]:
    """四段各给一份当日事件（覆盖正常聚合路径）。"""
    return {
        "market_sentiment": [
            _event(
                "market_sentiment",
                verdict="升温",
                score=72,
                qual="较强",
                axes_json={
                    "cycle": "升温",
                    "broken_rate": 0.18,
                    "limit_up_count": 50,
                    "max_streak": 5,
                },
            )
        ],
        "sector_flow": [
            _event(
                "sector_flow",
                target_type="sector",
                target_key="BK0001",
                verdict="流入",
                axes_json={
                    "sector_name": "算力",
                    "sector_type": "concept",
                    "net_inflow": 100.0,
                    "change_pct": 3.2,
                    "streak_days": 3,
                },
            ),
            _event(
                "sector_flow",
                target_type="sector",
                target_key="BK0002",
                verdict="流出",
                axes_json={
                    "sector_name": "银行",
                    "sector_type": "csrc_industry",
                    "net_inflow": -50.0,
                    "change_pct": -1.1,
                    "streak_days": 0,
                },
            ),
            _event(
                "sector_flow",
                target_type="sector",
                target_key="BK0003",
                verdict="流入",
                axes_json={
                    "sector_name": "半导体",
                    "sector_type": "concept",
                    "net_inflow": 30.0,
                    "change_pct": 1.0,
                    "streak_days": 2,
                },
            ),
        ],
        "sector_mainline": [
            _event(
                "sector_mainline",
                target_type="sector",
                target_key="BK0001",
                verdict="主线",
                score=80,
                qual="强",
                axes_json={
                    "raw": {
                        "net_inflow": 100.0,
                        "change_pct": 3.2,
                        "cluster_limit_up": 5,
                    }
                },
                evidence_json={"sector_row": {"sector_name": "算力"}},
            ),
            _event(
                "sector_mainline",
                target_type="sector",
                target_key="BK0002",
                verdict="潜伏",
                score=55,
                axes_json={"raw": {"net_inflow": 20.0, "change_pct": -0.5}},
                evidence_json={"sector_row": {"sector_name": "银行"}},
            ),
        ],
        "market_style": [
            _event(
                "market_style",
                verdict="题材",
                score=75,
                qual="较强",
                axes_json={
                    "scores": {
                        "sentiment": 0.5,
                        "theme": 0.75,
                        "hedge": 0.2,
                        "earnings": None,
                    },
                    "top_dim": "theme",
                    "lead": 0.25,
                    "inferred_dims": {
                        "sentiment": False,
                        "theme": True,
                        "hedge": True,
                        "earnings": False,
                    },
                    "rule": "dominant",
                },
            )
        ],
    }


@pytest.fixture
def env(monkeypatch):
    """替换数据源 / 新闻 / 存储 / 推送 / 预测台账（不触网、不连 PG）。"""
    manager = FakeManager()
    store = FakePredictionStore()
    stored: dict = {}
    sent: list = []
    route_seen: list[str] = []

    def fake_upsert(
        trade_date,
        market="cn",
        payload=None,
        markdown="",
        llm_used=False,
        breadth=None,
    ):
        stored.update(
            trade_date=trade_date,
            market=market,
            payload=payload,
            markdown=markdown,
            llm_used=llm_used,
            breadth=breadth,
        )
        return {"review": {"id": 1}, "sentiment": {}}

    def fake_notify(message):
        sent.append(message)
        return [{"channel": "in_app", "status": "ok"}]

    monkeypatch.setattr(service, "get_manager", lambda: manager)
    monkeypatch.setattr(service.news_store, "list_news", lambda **kwargs: [])
    monkeypatch.setattr(
        service.review_store, "upsert_review_with_sentiment", fake_upsert
    )
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", True)
    monkeypatch.setattr(
        service.route_store,
        "has_ok_delivery",
        lambda event_key, today_only=True: route_seen.append(event_key) or False,
    )
    monkeypatch.setattr(
        service,
        "notifier",
        SimpleNamespace(Message=Message, notify=fake_notify),
    )
    monkeypatch.setattr(service.prediction_store, "list_events", store.list_events)
    return SimpleNamespace(
        manager=manager,
        store=store,
        stored=stored,
        sent=sent,
        route_seen=route_seen,
    )


# ---------------------------------------------------------------- 1. 既有 7 键


def test_existing_payload_keys_unchanged(env):
    result = service.generate(TODAY, use_llm=False)

    payload = env.stored["payload"]
    assert tuple(payload)[: len(EXISTING_KEYS)] == EXISTING_KEYS
    assert payload["trade_date"] == TODAY
    assert payload["market"] == "cn"

    # 指数按名称匹配，未列出的中证500 剔除。
    assert [row["name"] for row in payload["indices"]] == [
        "上证指数",
        "深证成指",
        "创业板指",
        "科创50",
        "沪深300",
    ]
    assert payload["indices"][0] == {
        "name": "上证指数",
        "price": 3000.5,
        "change_pct": 0.5,
    }

    # 广度键与数值口径原样（_breadth_lines 消费的 8 个键都在）。
    assert set(BREADTH_KEYS) <= set(payload["breadth"])
    assert payload["breadth"] == {key: float(value) for key, value in BREADTH.items()}
    lines = service._breadth_lines(payload["breadth"])
    assert "上涨 3000 / 下跌 1500 / 平盘 100" in lines[0]
    assert "涨停 50 / 跌停 3" in lines[1]

    # 涨停池 / 板块 / 新闻结构不变。
    assert len(payload["limit_pool"]) == 10
    assert [row["code"] for row in payload["limit_pool"]] == [
        f"sz.{index:06d}" for index in range(12, 2, -1)
    ]
    assert payload["sectors"]["top"][0]["name"] == "板块20"
    assert payload["sectors"]["bottom"][0]["name"] == "板块1"
    assert payload["news"] == []

    # 台账无当日事件时，新增四段为 None（只追加，不影响既有键）。
    for key in NEW_KEYS:
        assert payload[key] is None
    assert result["llm_used"] is False


# ---------------------------------------------------------------- 2. 四新段


def test_four_new_sections_present(env):
    env.store.events = _all_events()

    service.generate(TODAY, use_llm=False)

    payload = env.stored["payload"]

    sentiment = payload["sentiment"]
    assert sentiment["verdict"] == "升温"
    assert sentiment["score"] == 72
    assert sentiment["cycle"] == "升温"
    assert sentiment["limit_up_count"] == 50
    assert sentiment["max_streak"] == 5

    flow = payload["sector_flow"]
    assert flow["sector_count"] == 3
    assert [row["name"] for row in flow["inflow_top"]] == ["算力", "半导体"]
    assert [row["name"] for row in flow["outflow_top"]] == ["银行"]
    # 概念与行业分池汇总，不跨类型相加。
    assert flow["net_inflow_by_type"] == {
        "concept": pytest.approx(130.0),
        "csrc_industry": pytest.approx(-50.0),
    }

    mainline = payload["mainline"]
    assert mainline["candidate_count"] == 2
    assert mainline["verdict_counts"] == {"主线": 1, "潜伏": 1}
    assert [row["name"] for row in mainline["mainlines"]] == ["算力"]
    assert mainline["mainlines"][0]["net_inflow"] == pytest.approx(100.0)
    assert mainline["mainlines"][0]["cluster_limit_up"] == 5

    style = payload["style"]
    assert style["verdict"] == "题材"
    assert style["scores"]["theme"] == pytest.approx(0.75)
    assert style["scores"]["earnings"] is None
    assert style["top_dim"] == "theme"
    assert style["inferred_dims"]["theme"] is True

    # 取数口径：当日 + active。
    assert env.store.calls
    for call in env.store.calls:
        assert call["date_from"] == TODAY
        assert call["date_to"] == TODAY
        assert call["status"] == "active"


# ---------------------------------------------------------------- 3. 单段失败


def test_section_failure_does_not_break_generate(env):
    env.store.events = _all_events()
    env.store.fail_kinds.add("sector_flow")

    result = service.generate(TODAY, use_llm=False)

    payload = env.stored["payload"]
    assert payload["sector_flow"] is None
    # 其余三段不受影响。
    assert payload["sentiment"]["verdict"] == "升温"
    assert payload["mainline"]["verdict_counts"] == {"主线": 1, "潜伏": 1}
    assert payload["style"]["verdict"] == "题材"
    assert result["llm_used"] is False
    assert result["pushed"] is True
    assert result["markdown"]


# ---------------------------------------------------------------- 4. 仅当日


def test_only_today_still_enforced(env):
    with pytest.raises(ValueError, match="仅支持生成当日复盘"):
        service.generate("2026-12-04")
    with pytest.raises(ValueError, match="仅支持生成当日复盘"):
        service.generate("2999-01-01")
    with pytest.raises(ValueError):
        service.generate("not-a-date")

    # 日期守卫在取数之前：历史/未来日期不得读台账或写库。
    assert env.store.calls == []
    assert env.stored == {}


# ---------------------------------------------------------------- 5. LLM 失败


def test_llm_failure_keeps_template(env, monkeypatch):
    env.store.events = _all_events()

    def boom(*args, **kwargs):
        raise RuntimeError("llm down")

    monkeypatch.setattr(service.llm_client, "complete", boom)

    result = service.generate(TODAY)

    assert result["llm_used"] is False
    assert "大模型解读" not in result["markdown"]
    assert env.stored["llm_used"] is False
    assert env.stored["markdown"] == result["markdown"]
    # 模板仍完整渲染既有 7 段。
    assert "## 指数" in result["markdown"]
    assert "## 新闻" in result["markdown"]
    assert result["pushed"] is True


# ---------------------------------------------------------------- 6. 推送语义


def test_push_event_key_unchanged(env):
    env.store.events = _all_events()

    result = service.generate(TODAY, use_llm=False)

    event_key = f"review.daily:cn:{TODAY}"
    assert env.route_seen == [event_key]
    assert len(env.sent) == 1
    message = env.sent[0]
    assert message.event_type == "review.daily"
    assert message.title == f"{TODAY} 大盘复盘"
    assert message.context["event_key"] == event_key
    assert message.context["trade_date"] == TODAY
    assert message.context["market"] == "cn"
    assert message.body == result["markdown"][: service.PUSH_BODY_LIMIT]
    assert service.PUSH_BODY_LIMIT == 2000
    assert len(message.body) <= 2000


# ---------------------------------------------------------------- 7. prompt


def test_prompt_still_embeds_compact_json(env, monkeypatch):
    env.store.events = _all_events()
    seen: dict = {}

    def fake_complete(system, prompt, timeout, scene=None):
        seen.update(system=system, prompt=prompt, timeout=timeout, scene=scene)
        return "当日情绪升温。"

    monkeypatch.setattr(service.llm_client, "complete", fake_complete)

    result = service.generate(TODAY)

    assert result["llm_used"] is True
    payload = env.stored["payload"]
    compact = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    # 新增段只进 payload：整体仍是紧凑 JSON（无空格分隔）。
    assert compact in seen["prompt"]
    assert '"sentiment":{' in seen["prompt"]
    assert '"sector_flow":{' in seen["prompt"]
    assert '"mainline":{' in seen["prompt"]
    assert '"style":{' in seen["prompt"]
    assert '"trade_date": "{}"'.format(TODAY) not in seen["prompt"]
    # 口径与免责仍在。
    assert "状态判定" in seen["system"]
    assert "不提供买卖建议" in seen["system"]
    assert DISCLAIMER in seen["system"]
    assert "200" in seen["prompt"]
    assert "只解释数据" in seen["prompt"]
    assert seen["scene"] == "review"


# ---------------------------------------------------------------- 8. 标注


def test_new_sections_carry_inference_label(env):
    env.store.events = _all_events()

    service.generate(TODAY, use_llm=False)

    payload = env.stored["payload"]
    for key in NEW_KEYS:
        section = payload[key]
        assert isinstance(section, dict)
        assert "状态判定" in section["nature"]
        assert isinstance(section["inferred"], bool)
        assert section["disclaimer"] == DISCLAIMER

    # 情绪/资金/主线是状态判定；风格是推断（题材/避险恒为推断）。
    assert payload["sentiment"]["inferred"] is False
    assert payload["sector_flow"]["inferred"] is False
    assert payload["mainline"]["inferred"] is False
    assert payload["style"]["inferred"] is True
    assert "推断" in payload["style"]["nature"]
    assert payload["style"]["inferred_dims"]["theme"] is True
    assert payload["style"]["inferred_dims"]["hedge"] is True

    # 红线：payload 与 prompt 不得含禁用词。
    system, prompt = service.build_review_prompt(payload)
    assert_no_forbidden(json.dumps(payload, ensure_ascii=False))
    assert_no_forbidden(system)
    assert_no_forbidden(prompt)


@pytest.mark.parametrize(
    "section_name,kind",
    [
        ("sentiment", "market_sentiment"),
        ("sector_flow", "sector_flow"),
        ("mainline", "sector_mainline"),
        ("style", "market_style"),
    ],
)
def test_each_new_section_failure_is_isolated(env, section_name, kind):
    """四段各自独立失败：仅该段置空，其余段与复盘生成不受影响。"""
    env.store.events = _all_events()
    env.store.fail_kinds.add(kind)

    result = service.generate(TODAY, use_llm=False)

    payload = env.stored["payload"]
    assert payload[section_name] is None
    for other in ("sentiment", "sector_flow", "mainline", "style"):
        if other != section_name:
            assert payload[other] is not None
    assert result["llm_used"] is False
    assert result["pushed"] is True
    assert result["markdown"]


def test_day_events_fetches_all_pages(monkeypatch):
    """sector_flow 单日 >1000 行时必须分页取全（否则汇总静默丢尾部板块）。"""
    total = 1072
    calls: list[tuple[int, int]] = []

    def fake_list_events(**kwargs):
        page = int(kwargs.get("page") or 1)
        size = int(kwargs.get("page_size") or 20)
        calls.append((page, size))
        start = (page - 1) * size
        items = [{"id": i} for i in range(start, min(start + size, total))]
        return {"items": items, "total": total, "page": page, "page_size": size}

    monkeypatch.setattr(service.prediction_store, "list_events", fake_list_events)

    events = service._day_events("2026-12-11", "sector_flow")

    assert len(events) == total
    assert calls == [(1, service.EVENT_QUERY_LIMIT), (2, service.EVENT_QUERY_LIMIT)]
