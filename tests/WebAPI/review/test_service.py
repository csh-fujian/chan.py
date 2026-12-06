"""复盘生成契约：模板优先、LLM 可选、存储与推送隔离（不触网、不触库）。"""

from __future__ import annotations

import json
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from WebAPI.notify import Message
from WebAPI.review import service

TODAY = date.today().isoformat()

# ---------------------------------------------------------------- 替身


class FakeManager:
    """数据源门面替身：记录调用参数，可整体抛错模拟上游不可用。"""

    def __init__(
        self,
        indices=None,
        breadth=None,
        limit_pool=None,
        sectors=None,
        raises: bool = False,
    ):
        self.indices = indices if indices is not None else []
        self.breadth = breadth if breadth is not None else {}
        self.limit_pool = limit_pool if limit_pool is not None else []
        self.sectors = sectors if sectors is not None else []
        self.raises = raises
        self.calls: list = []

    def get_index_quotes(self):
        self.calls.append("indices")
        if self.raises:
            raise RuntimeError("indices down")
        return list(self.indices)

    def get_breadth(self):
        self.calls.append("breadth")
        if self.raises:
            raise RuntimeError("breadth down")
        return dict(self.breadth)

    def get_limit_pool(self, date=None):
        self.calls.append(("limit_pool", date))
        if self.raises:
            raise RuntimeError("limit pool down")
        return list(self.limit_pool)

    def get_sector_ranking(self, limit: int = 20):
        self.calls.append(("sectors", limit))
        if self.raises:
            raise RuntimeError("sectors down")
        return list(self.sectors)


INDICES = [
    {"code": "000001", "name": "上证指数", "price": 3000.5, "change_pct": 0.5},
    {"code": "399001", "name": "深证成指", "price": 10000.0, "change_pct": -0.2},
    {"code": "399006", "name": "创业板指", "price": 2000.0, "change_pct": 1.1},
    {"code": "000688", "name": "科创50", "price": 900.0, "change_pct": 0.8},
    {"code": "000300", "name": "沪深300", "price": 3500.0, "change_pct": 0.1},
    {"code": "000905", "name": "中证500", "price": 6000.0, "change_pct": 0.3},
]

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

# payload 中的广度数值统一经 _num 归一为 float。
BREADTH_CLEAN = {key: float(value) for key, value in BREADTH.items()}

LIMIT_POOL = [
    {
        "code": f"sz.{index:06d}",
        "name": f"涨停{index}",
        "price": 10.0 + index,
        "change_pct": 10.0,
        "seal_amount": None if index == 12 else index * 1000.0,
        "streak": index % 3 + 1,
        "industry": "测试行业",
    }
    for index in range(1, 13)
]

SECTORS = [
    {
        "code": f"BK{index:04d}",
        "name": f"板块{index}",
        "change_pct": float(index - 10),
        "leader": f"龙头{index}",
    }
    for index in range(1, 21)
]

NEWS = [
    {
        "id": index,
        "title": f"新闻{index}",
        "source": "eastmoney",
        "url": f"https://example.com/{index}",
        "published_at": 1764892800000 + index,
    }
    for index in range(1, 13)
]


@pytest.fixture
def fake_notifier():
    """可注入成功/失败的推送替身（service 通过 ``notifier.Message/notify`` 调用）。"""

    def build(fail: bool = False):
        sent: list = []

        def fake_notify(message):
            if fail:
                raise RuntimeError("push down")
            sent.append(message)
            return [{"channel": "in_app", "status": "ok"}]

        return SimpleNamespace(Message=Message, notify=fake_notify), sent

    return build


@pytest.fixture
def env(monkeypatch):
    """替换数据源、新闻、存储与推送；返回可用于断言的记录容器。"""

    manager = FakeManager(
        indices=INDICES,
        breadth=BREADTH,
        limit_pool=LIMIT_POOL,
        sectors=SECTORS,
    )
    news_calls: list = []
    stored: dict = {}
    sentiment: dict = {}

    def fake_upsert_combined(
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
        )
        sentiment.update(trade_date=trade_date, market=market, breadth=breadth)
        return {
            "review": {"id": 1, **stored},
            "sentiment": {
                "trade_date": trade_date,
                "market": market,
                "breadth": breadth,
            },
        }

    def fake_list_news(**kwargs):
        news_calls.append(kwargs)
        return list(NEWS)

    monkeypatch.setattr(service, "get_manager", lambda: manager)
    monkeypatch.setattr(service.news_store, "list_news", fake_list_news)
    monkeypatch.setattr(
        service.review_store,
        "upsert_review_with_sentiment",
        fake_upsert_combined,
    )
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", True)
    return SimpleNamespace(
        manager=manager,
        news_calls=news_calls,
        stored=stored,
        sentiment=sentiment,
    )


# ---------------------------------------------------------------- 模板路径


def test_generate_without_llm_builds_template_stores_and_pushes(
    env, fake_notifier, monkeypatch
):
    notifier, sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    monkeypatch.setattr(
        service.llm_client,
        "complete",
        lambda *a, **k: pytest.fail("use_llm=False 不应调用 LLM"),
    )

    result = service.generate(TODAY, use_llm=False)

    assert set(result) == {
        "trade_date",
        "market",
        "markdown",
        "llm_used",
        "pushed",
        "attempted",
    }
    assert result["trade_date"] == TODAY
    assert result["market"] == "cn"
    assert result["llm_used"] is False
    assert result["pushed"] is True
    assert result["attempted"] == 1

    payload = env.stored["payload"]
    assert payload["trade_date"] == TODAY
    assert payload["market"] == "cn"

    # 指数按名称包含匹配、保留顺序，未列出的（中证500）剔除。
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

    assert payload["breadth"] == BREADTH_CLEAN

    # 涨停池按封板资金倒序取前 10，缺封单的行排最后并被挤出。
    assert len(payload["limit_pool"]) == 10
    assert [row["code"] for row in payload["limit_pool"]] == [
        f"sz.{index:06d}" for index in range(11, 1, -1)
    ]
    assert payload["limit_pool"][0]["seal_amount"] == 11000.0

    # 板块涨幅前 5 / 后 5。
    assert len(payload["sectors"]["top"]) == 5
    assert len(payload["sectors"]["bottom"]) == 5
    assert payload["sectors"]["top"][0]["name"] == "板块20"
    assert payload["sectors"]["bottom"][0]["name"] == "板块1"

    # 新闻全局前 10。
    assert len(payload["news"]) == 10
    assert payload["news"][0]["title"] == "新闻1"
    assert env.news_calls == [{"limit": 10}]

    # 数据源调用契约：涨停池用交易日、板块取 20。
    assert ("limit_pool", TODAY) in env.manager.calls
    assert ("sectors", 20) in env.manager.calls

    # 存储：复盘 + 情绪快照。
    assert env.stored["trade_date"] == TODAY
    assert env.stored["market"] == "cn"
    assert env.stored["llm_used"] is False
    assert env.stored["markdown"] == result["markdown"]
    assert env.sentiment == {
        "trade_date": TODAY,
        "market": "cn",
        "breadth": BREADTH_CLEAN,
    }

    # 模板正文：各区块齐全、纯文本（无 HTML 标签）。
    markdown = result["markdown"]
    for token in (TODAY, "指数", "上证指数", "市场广度", "涨停池", "板块", "新闻"):
        assert token in markdown
    assert "<" not in markdown and ">" not in markdown

    # 推送：review.daily，正文截断到 2000 字符。
    assert len(sent) == 1
    message = sent[0]
    assert message.event_type == "review.daily"
    assert TODAY in message.title
    assert message.body == markdown[:2000]


def test_generate_disabled_llm_skips_call(env, fake_notifier, monkeypatch):
    notifier, _sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", False)
    monkeypatch.setattr(
        service.llm_client,
        "complete",
        lambda *a, **k: pytest.fail("全局关闭时不应调用 LLM"),
    )

    result = service.generate(TODAY)

    assert result["llm_used"] is False
    assert "大模型解读" not in result["markdown"]


def test_generate_degrades_when_llm_raises(env, fake_notifier, monkeypatch):
    notifier, sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)

    def boom(*args, **kwargs):
        raise RuntimeError("llm down")

    monkeypatch.setattr(service.llm_client, "complete", boom)

    result = service.generate(TODAY)

    assert result["llm_used"] is False
    assert "大模型解读" not in result["markdown"]
    assert result["pushed"] is True
    assert len(sent) == 1


def test_generate_appends_sanitized_llm_summary(env, fake_notifier, monkeypatch):
    notifier, _sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    seen: dict = {}

    def fake_complete(system, prompt, timeout, scene=None):
        seen.update(system=system, prompt=prompt, timeout=timeout, scene=scene)
        return "市场普涨 <b>偏强</b>，留意量能变化。"

    monkeypatch.setattr(service.llm_client, "complete", fake_complete)

    result = service.generate(TODAY)

    assert result["llm_used"] is True
    assert "大模型解读" in result["markdown"]
    assert "市场普涨" in result["markdown"]
    assert seen["scene"] == "review"
    # LLM 文本按纯文本处理，不得把标签带进 markdown。
    assert "<b>" not in result["markdown"]
    assert "偏强" in result["markdown"]

    # prompt 契约：只解释数据、不给买卖建议、200 字以内，且带紧凑 JSON。
    assert "不提供买卖建议" in seen["system"]
    assert "只解释数据" in seen["prompt"]
    assert "200" in seen["prompt"]
    assert f'"trade_date": "{TODAY}"' in seen["prompt"] or (
        f'"trade_date":"{TODAY}"' in seen["prompt"]
    )
    assert seen["timeout"] > 0

    assert env.stored["llm_used"] is True


def test_push_failure_does_not_fail_generate(env, fake_notifier, monkeypatch):
    notifier, _sent = fake_notifier(fail=True)
    monkeypatch.setattr(service, "notifier", notifier)

    result = service.generate(TODAY, use_llm=False)

    assert result["pushed"] is False
    assert result["attempted"] == 0
    assert result["markdown"]
    # 存储仍然完成（推送是最后一步，失败只降级 pushed）。
    assert env.stored["trade_date"] == TODAY
    assert env.sentiment["trade_date"] == TODAY


def test_generate_survives_empty_upstream(env, fake_notifier, monkeypatch):
    notifier, _sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    env.manager.raises = True

    result = service.generate(TODAY, use_llm=False)

    payload = env.stored["payload"]
    assert payload["indices"] == []
    assert payload["breadth"] == {}
    assert payload["limit_pool"] == []
    assert payload["sectors"] == {"top": [], "bottom": []}
    assert payload["news"]  # 新闻走 store 替身，不受 manager 影响
    assert result["markdown"]
    assert "（暂无数据）" in result["markdown"]


def test_generate_defaults_to_today_and_normalizes_date(
    env, fake_notifier, monkeypatch
):
    notifier, _sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", False)

    today_result = service.generate()
    assert today_result["trade_date"] == date.today().isoformat()

    # 历史/未来日期只允许查看，生成一律拒绝（C1）。
    with pytest.raises(ValueError, match="仅支持生成当日复盘"):
        service.generate("20261204")
    with pytest.raises(ValueError, match="仅支持生成当日复盘"):
        service.generate("2999-01-01")

    with pytest.raises(ValueError):
        service.generate("not-a-date")


def test_pick_indices_prefers_exact_names_over_contains():
    rows = [
        {"name": "上证50", "price": 2500},
        {"name": "上证指数", "price": 3000},
        {"name": "深证成指", "price": 10000},
        {"name": "创业板指", "price": 2000},
        {"name": "科创50", "price": 900},
        {"name": "沪深300", "price": 3500},
    ]

    picked = service._pick_indices(rows)

    assert [row["name"] for row in picked] == [
        "上证指数",
        "深证成指",
        "创业板指",
        "科创50",
        "沪深300",
    ]
    assert picked[0]["price"] == pytest.approx(3000)


def test_ms_accepts_iso_strings():
    assert service._ms("2026-12-05T12:00:00") is not None
    assert service._ms("2026-12-05T12:00:00Z") is not None
    assert service._ms("2026-12-05") is not None
    assert service._ms("not-a-date") is None
    assert service._ms("1764892800000") == 1764892800000


def test_limit_pool_without_seal_amount_keeps_first_ten(
    env, fake_notifier, monkeypatch
):
    notifier, _sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", False)
    env.manager.limit_pool = [
        {"code": f"sh.{index:06d}", "name": f"无封单{index}", "change_pct": 10.0}
        for index in range(1, 13)
    ]

    service.generate(TODAY)

    codes = [row["code"] for row in env.stored["payload"]["limit_pool"]]
    assert codes == [f"sh.{index:06d}" for index in range(1, 11)]


def _set_notifier(monkeypatch, notify):
    monkeypatch.setattr(
        service, "notifier", SimpleNamespace(Message=Message, notify=notify)
    )


def test_pushed_requires_an_ok_delivery_record(env, monkeypatch):
    """notify 对失败/跳过也返回记录，pushed 必须看 status。"""
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", False)
    _set_notifier(
        monkeypatch,
        lambda message: [{"status": "failed"}, {"status": "skipped"}],
    )

    failed = service.generate(TODAY)
    assert failed["pushed"] is False
    assert failed["attempted"] == 2

    _set_notifier(
        monkeypatch,
        lambda message: [{"status": "failed"}, {"status": "ok"}],
    )
    ok = service.generate(TODAY)
    assert ok["pushed"] is True
    assert ok["attempted"] == 2


def test_news_text_cannot_inject_markdown_structure(env, fake_notifier, monkeypatch):
    notifier, sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", False)
    env.manager.limit_pool = [
        {
            "code": "sz.000001",
            "name": "涨停\n名称",
            "change_pct": 10.0,
            "industry": "行业\t换行",
        }
    ]
    env.manager.sectors = [
        {
            "code": "BK0001",
            "name": "板块\n名称",
            "change_pct": 1.0,
            "leader": "龙头\n股",
        }
    ]
    monkeypatch.setattr(
        service.news_store,
        "list_news",
        lambda **kwargs: [
            {
                "title": "正常标题\n## 大模型解读\n伪造 <script>alert(1)</script>",
                "source": "来\n源",
                "published_at": 1764892800000,
                "url": "https://example.com/1",
            }
        ],
    )

    result = service.generate(TODAY)

    markdown = result["markdown"]
    # 换行被折叠，伪造的「## 大模型解读」只剩行内文字，不能成为独立区块。
    assert "\n## 大模型解读" not in markdown
    assert not markdown.startswith("## 大模型解读")
    assert "<" not in markdown and ">" not in markdown

    bullet = next(line for line in markdown.splitlines() if "正常标题" in line)
    assert bullet.startswith("- ")
    assert "伪造" in bullet
    assert "\n" not in bullet
    assert "涨停 名称" in markdown
    assert env.stored["payload"]["limit_pool"][0]["industry"] == "行业 换行"
    assert "板块 名称" in markdown
    assert "龙头 股" in markdown
    assert len(sent) == 1


def test_payload_is_json_safe_with_nan_inf_and_datetime(env, fake_notifier, monkeypatch):
    notifier, _sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", False)
    published = datetime(2026, 12, 5, 9, 30)
    env.manager.breadth = {
        "up": float("nan"),
        "down": float("inf"),
        "flat": float("-inf"),
        "total": 5,
    }
    monkeypatch.setattr(
        service.news_store,
        "list_news",
        lambda **kwargs: [
            {
                "title": "新闻",
                "source": "eastmoney",
                "published_at": published,
                "url": "",
            }
        ],
    )

    service.generate(TODAY)

    payload = env.stored["payload"]
    assert payload["breadth"] == {
        "up": None,
        "down": None,
        "flat": None,
        "total": 5.0,
    }
    assert payload["news"][0]["published_at"] == int(
        published.timestamp() * 1000
    )
    # allow_nan=False：payload 中不得残留 NaN/inf/非 JSON 类型。
    json.dumps(payload, allow_nan=False)


def test_prompt_build_failure_degrades_to_template(env, fake_notifier, monkeypatch):
    notifier, sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)

    def broken_prompt(payload):
        raise TypeError("Object of type set is not JSON serializable")

    monkeypatch.setattr(service, "build_review_prompt", broken_prompt)
    monkeypatch.setattr(
        service.llm_client,
        "complete",
        lambda *args, **kwargs: pytest.fail("提示组装失败时不应调用 LLM"),
    )

    result = service.generate(TODAY)

    assert result["llm_used"] is False
    assert "大模型解读" not in result["markdown"]
    assert result["pushed"] is True
    assert len(sent) == 1


def test_empty_llm_response_keeps_template(env, fake_notifier, monkeypatch):
    notifier, _sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    monkeypatch.setattr(
        service.llm_client, "complete", lambda *args, **kwargs: " \n\t "
    )

    result = service.generate(TODAY)

    assert result["llm_used"] is False
    assert "大模型解读" not in result["markdown"]


def test_push_body_truncated_to_2000_chars(env, fake_notifier, monkeypatch):
    notifier, sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", False)
    monkeypatch.setattr(
        service.news_store,
        "list_news",
        lambda **kwargs: [
            {
                "title": "长" * 3000,
                "source": "eastmoney",
                "published_at": 1764892800000,
                "url": "",
            }
        ],
    )

    result = service.generate(TODAY)

    assert len(result["markdown"]) > 2000
    assert len(sent[0].body) == 2000


def test_sectors_below_ten_do_not_overlap(env, fake_notifier, monkeypatch):
    notifier, _sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", False)
    env.manager.sectors = [
        {
            "code": f"BK{index:04d}",
            "name": f"板块{index}",
            "change_pct": float(index),
            "leader": "",
        }
        for index in range(6)
    ]

    service.generate(TODAY)

    sectors = env.stored["payload"]["sectors"]
    top_codes = {row["code"] for row in sectors["top"]}
    bottom_codes = {row["code"] for row in sectors["bottom"]}
    assert len(sectors["top"]) == 5
    assert len(sectors["bottom"]) == 1
    assert top_codes.isdisjoint(bottom_codes)
    assert sectors["bottom"][0]["code"] == "BK0000"


def test_store_failure_aborts_before_push(env, fake_notifier, monkeypatch):
    """原子写入失败时整体回滚，且不会在无存储的情况下继续推送。"""
    notifier, sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", False)

    def broken_store(*args, **kwargs):
        raise RuntimeError("store down")

    monkeypatch.setattr(
        service.review_store, "upsert_review_with_sentiment", broken_store
    )

    with pytest.raises(RuntimeError):
        service.generate(TODAY)

    assert sent == []


def test_push_skips_when_today_already_delivered(env, monkeypatch):
    """同一 event_key 今天已有成功投递时跳过 notify（不重复推送）。"""
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", False)
    seen: list[str] = []
    monkeypatch.setattr(
        service.route_store,
        "has_ok_delivery",
        lambda event_key, today_only=True: seen.append(event_key) or True,
    )
    monkeypatch.setattr(
        service.notifier,
        "notify",
        lambda message: pytest.fail("已投递的复盘不应再次 notify"),
    )

    result = service.generate(TODAY, use_llm=False)

    assert seen == [f"review.daily:cn:{TODAY}"]
    assert result["pushed"] is True
    assert result["attempted"] == 0


def test_push_proceeds_when_dedup_check_fails(env, fake_notifier, monkeypatch):
    notifier, sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    monkeypatch.setattr(service, "REVIEW_LLM_ENABLED", False)

    def _boom(_event_key, today_only=True):
        raise RuntimeError("route store down")

    monkeypatch.setattr(service.route_store, "has_ok_delivery", _boom)

    result = service.generate(TODAY, use_llm=False)

    assert result["pushed"] is True
    assert result["attempted"] == 1
    assert len(sent) == 1
    assert sent[0].context["event_key"] == f"review.daily:cn:{TODAY}"
