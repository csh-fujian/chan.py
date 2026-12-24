"""标的严格解析：别名/代码/精确名称命中，模糊多候选不猜测。"""

from __future__ import annotations

from WebAPI.chan_watch import service


def test_resolve_strict_index_alias():
    res = service.resolve_target_strict("创业板指")

    assert res["ok"] is True
    assert res["target"] == {
        "code": "sz.399006",
        "name": "创业板指",
        "target_type": "index",
    }


def test_resolve_strict_six_digit_code(monkeypatch):
    monkeypatch.setattr(
        service.stock_store, "get_stock", lambda code: {"name": "平安银行"}
    )

    res = service.resolve_target_strict("000001")

    assert res["ok"] is True
    assert res["target"]["code"] == "sz.000001"
    assert res["target"]["name"] == "平安银行"


def test_resolve_strict_full_code(monkeypatch):
    monkeypatch.setattr(
        service.stock_store, "get_stock", lambda code: {"name": "贵州茅台"}
    )

    res = service.resolve_target_strict("SH.600519")

    assert res["ok"] is True
    assert res["target"]["code"] == "sh.600519"
    assert res["target"]["target_type"] == "stock"


def test_resolve_strict_exact_name(monkeypatch):
    monkeypatch.setattr(
        service.stock_store,
        "list_stocks",
        lambda q="", page=1, page_size=10: {
            "items": [{"code": "sz.000062", "name": "深圳华强"}]
        },
    )

    res = service.resolve_target_strict("深圳华强")

    assert res["ok"] is True
    assert res["target"]["code"] == "sz.000062"


def test_resolve_strict_fuzzy_single_candidate_is_not_guessed(monkeypatch):
    monkeypatch.setattr(
        service.stock_store,
        "list_stocks",
        lambda q="", page=1, page_size=10: {
            "items": [{"code": "sz.000062", "name": "深圳华强"}]
        },
    )

    res = service.resolve_target_strict("华强")

    assert res["ok"] is False
    assert "精确匹配" in res["error"]
    assert res["candidates"][0]["code"] == "sz.000062"
    assert service.resolve_target("华强") is None


def test_resolve_strict_multiple_exact_candidates(monkeypatch):
    monkeypatch.setattr(
        service.stock_store,
        "list_stocks",
        lambda q="", page=1, page_size=10: {
            "items": [
                {"code": "sz.000001", "name": "同名"},
                {"code": "sh.600000", "name": "同名"},
            ]
        },
    )

    res = service.resolve_target_strict("同名")

    assert res["ok"] is False
    assert "多个标的" in res["error"]
    assert [c["code"] for c in res["candidates"]] == ["sz.000001", "sh.600000"]


def test_resolve_strict_not_found(monkeypatch):
    monkeypatch.setattr(
        service.stock_store,
        "list_stocks",
        lambda q="", page=1, page_size=10: {"items": []},
    )

    res = service.resolve_target_strict("不存在的标的")

    assert res["ok"] is False
    assert res["candidates"] == []
    assert "未找到" in res["error"]


def test_resolve_strict_empty_query():
    res = service.resolve_target_strict("  ")

    assert res["ok"] is False
    assert res["candidates"] == []
