"""复盘生成契约：模板优先、LLM 可选、存储与推送隔离（不触网、不触库）。"""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest

from WebAPI.notify import Message
from WebAPI.review import service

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

    def fake_upsert_review(trade_date, market="cn", payload=None, markdown="", llm_used=False):
        stored.update(
            trade_date=trade_date,
            market=market,
            payload=payload,
            markdown=markdown,
            llm_used=llm_used,
        )
        return {"id": 1, **stored}

    def fake_upsert_sentiment(trade_date, market="cn", breadth=None):
        sentiment.update(trade_date=trade_date, market=market, breadth=breadth)
        return {"trade_date": trade_date, "market": market, "breadth": breadth}

    def fake_list_news(**kwargs):
        news_calls.append(kwargs)
        return list(NEWS)

    monkeypatch.setattr(service, "get_manager", lambda: manager)
    monkeypatch.setattr(service.news_store, "list_news", fake_list_news)
    monkeypatch.setattr(service.review_store, "upsert_review", fake_upsert_review)
    monkeypatch.setattr(
        service.review_store, "upsert_sentiment", fake_upsert_sentiment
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

    result = service.generate("2026-12-05", use_llm=False)

    assert set(result) == {"trade_date", "market", "markdown", "llm_used", "pushed"}
    assert result["trade_date"] == "2026-12-05"
    assert result["market"] == "cn"
    assert result["llm_used"] is False
    assert result["pushed"] is True

    payload = env.stored["payload"]
    assert payload["trade_date"] == "2026-12-05"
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

    assert payload["breadth"] == BREADTH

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
    assert ("limit_pool", "2026-12-05") in env.manager.calls
    assert ("sectors", 20) in env.manager.calls

    # 存储：复盘 + 情绪快照。
    assert env.stored["trade_date"] == "2026-12-05"
    assert env.stored["market"] == "cn"
    assert env.stored["llm_used"] is False
    assert env.stored["markdown"] == result["markdown"]
    assert env.sentiment == {
        "trade_date": "2026-12-05",
        "market": "cn",
        "breadth": BREADTH,
    }

    # 模板正文：各区块齐全、纯文本（无 HTML 标签）。
    markdown = result["markdown"]
    for token in ("2026-12-05", "指数", "上证指数", "市场广度", "涨停池", "板块", "新闻"):
        assert token in markdown
    assert "<" not in markdown and ">" not in markdown

    # 推送：review.daily，正文截断到 2000 字符。
    assert len(sent) == 1
    message = sent[0]
    assert message.event_type == "review.daily"
    assert "2026-12-05" in message.title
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

    result = service.generate("2026-12-05")

    assert result["llm_used"] is False
    assert "大模型解读" not in result["markdown"]


def test_generate_degrades_when_llm_raises(env, fake_notifier, monkeypatch):
    notifier, sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)

    def boom(*args, **kwargs):
        raise RuntimeError("llm down")

    monkeypatch.setattr(service.llm_client, "complete", boom)

    result = service.generate("2026-12-05")

    assert result["llm_used"] is False
    assert "大模型解读" not in result["markdown"]
    assert result["pushed"] is True
    assert len(sent) == 1


def test_generate_appends_sanitized_llm_summary(env, fake_notifier, monkeypatch):
    notifier, _sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    seen: dict = {}

    def fake_complete(system, prompt, timeout):
        seen.update(system=system, prompt=prompt, timeout=timeout)
        return "市场普涨 <b>偏强</b>，留意量能变化。"

    monkeypatch.setattr(service.llm_client, "complete", fake_complete)

    result = service.generate("2026-12-05")

    assert result["llm_used"] is True
    assert "大模型解读" in result["markdown"]
    assert "市场普涨" in result["markdown"]
    # LLM 文本按纯文本处理，不得把标签带进 markdown。
    assert "<b>" not in result["markdown"]
    assert "偏强" in result["markdown"]

    # prompt 契约：只解释数据、不给买卖建议、200 字以内，且带紧凑 JSON。
    assert "不提供买卖建议" in seen["system"]
    assert "只解释数据" in seen["prompt"]
    assert "200" in seen["prompt"]
    assert '"trade_date": "2026-12-05"' in seen["prompt"] or (
        '"trade_date":"2026-12-05"' in seen["prompt"]
    )
    assert seen["timeout"] > 0

    assert env.stored["llm_used"] is True


def test_push_failure_does_not_fail_generate(env, fake_notifier, monkeypatch):
    notifier, _sent = fake_notifier(fail=True)
    monkeypatch.setattr(service, "notifier", notifier)

    result = service.generate("2026-12-05", use_llm=False)

    assert result["pushed"] is False
    assert result["markdown"]
    # 存储仍然完成（推送是最后一步，失败只降级 pushed）。
    assert env.stored["trade_date"] == "2026-12-05"
    assert env.sentiment["trade_date"] == "2026-12-05"


def test_generate_survives_empty_upstream(env, fake_notifier, monkeypatch):
    notifier, _sent = fake_notifier()
    monkeypatch.setattr(service, "notifier", notifier)
    env.manager.raises = True

    result = service.generate("2026-12-05", use_llm=False)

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

    compact = service.generate("20261204")
    assert compact["trade_date"] == "2026-12-04"

    with pytest.raises(ValueError):
        service.generate("not-a-date")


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

    service.generate("2026-12-05")

    codes = [row["code"] for row in env.stored["payload"]["limit_pool"]]
    assert codes == [f"sh.{index:06d}" for index in range(1, 11)]
