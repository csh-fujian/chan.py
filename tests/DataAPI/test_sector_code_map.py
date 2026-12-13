# -*- coding: utf-8 -*-
"""Task 7.5：麦蕊与东财板块码双向校验测试（不触网）。

覆盖计划里的 6 条顶点：同码直接通过、异码要求映射、未映射不丢弃、名称归一、
不自动模糊配对、双向报告。另加报告缺失侧与 DuckDB 分组读取的用例。
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

import Data.eastmoney_sectors as ems

_SCRIPT_PATH = Path(__file__).resolve().parents[2] / "Script" / "check_sector_code_map.py"
_spec = importlib.util.spec_from_file_location("check_sector_code_map", _SCRIPT_PATH)
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)


def _rows(pairs):
    return [{"code": code, "name": name} for code, name in pairs]


def test_identical_codes_pass_without_map():
    mairui = _rows([("BK0995", "华为昇腾"), ("BK0812", "贬值受益")])
    eastmoney = _rows([("BK0995", "华为昇腾"), ("BK0812", "贬值受益"), ("BK0001", "其他")])

    report = ems.compare_sector_codes(mairui, eastmoney)

    assert report["both_count"] == 2
    assert report["mairui_only"] == []
    assert report["needs_map"] is False
    assert report["unmapped"] == []
    assert report["coverage"] == 1.0
    assert report["name_match_rate"] == 1.0


def test_mismatch_requires_map():
    mairui = _rows([("BK0995", "华为昇腾"), ("GN0001", "新概念")])
    eastmoney = _rows([("BK0995", "华为昇腾")])

    report = ems.compare_sector_codes(mairui, eastmoney)

    assert report["needs_map"] is True
    assert [r["code"] for r in report["unmapped"]] == ["GN0001"]
    assert report["coverage"] == pytest.approx(0.5)


def test_unmapped_sectors_are_listed_not_dropped():
    mairui = _rows([("GN0001", "甲"), ("GN0002", "乙"), ("BK0995", "丙")])
    eastmoney = _rows([("BK0995", "丙")])

    report = ems.compare_sector_codes(mairui, eastmoney)

    assert {r["code"] for r in report["unmapped"]} == {"GN0001", "GN0002"}
    # 未映射项必须带名称，供人工确认——不能只剩码。
    assert {r["name"] for r in report["unmapped"]} == {"甲", "乙"}
    # 差集之外的交集不受影响。
    assert report["both_count"] == 1


def test_name_normalization():
    assert ems.normalize_sector_name(" 华为 昇腾 ") == "华为昇腾"
    assert ems.normalize_sector_name("华为昇腾概念") == "华为昇腾"
    # NFKC：全角字母与罗马数字统一。
    assert ems.normalize_sector_name("ＡＩ") == "AI"
    assert ems.normalize_sector_name("证券Ⅱ") == ems.normalize_sector_name("证券II")

    mairui = _rows([("BK0995", "华为昇腾概念"), ("BK0473", "证券Ⅱ")])
    eastmoney = _rows([("BK0995", "华为昇腾"), ("BK0473", "证券II")])

    report = ems.compare_sector_codes(mairui, eastmoney)
    assert report["name_mismatch"] == []
    assert report["name_match_rate"] == 1.0


def test_no_automatic_fuzzy_matching():
    # 名称完全相同但码不同：绝不允许按名称自动配对。
    mairui = _rows([("GN0001", "华为昇腾")])
    eastmoney = _rows([("BK0995", "华为昇腾")])

    report = ems.compare_sector_codes(mairui, eastmoney)

    assert report["needs_map"] is True
    assert [r["code"] for r in report["unmapped"]] == ["GN0001"]
    # 报告里不能出现任何"建议映射/自动映射"产物。
    for forbidden in ("mapping", "suggested_map", "auto_map", "map"):
        assert forbidden not in report
    # 反向差集也要报出来（东财有、麦蕊无），而不是被自动吃掉。
    assert [r["code"] for r in report["eastmoney_only"]] == ["BK0995"]


def test_both_directions_reported():
    mairui = _rows([("BK0995", "华为昇腾"), ("GN0001", "麦蕊独有")])
    eastmoney = _rows([("BK0995", "华为昇腾"), ("BK0002", "东财独有")])

    report = ems.compare_sector_codes(mairui, eastmoney)

    assert [r["code"] for r in report["mairui_only"]] == ["GN0001"]
    assert [r["code"] for r in report["eastmoney_only"]] == ["BK0002"]


def test_build_report_marks_missing_side():
    mairui = {"concept": _rows([("BK0995", "华为昇腾")])}
    eastmoney = {
        "concept": _rows([("BK0995", "华为昇腾")]),
        "industry": _rows([("BK0454", "塑料")]),
    }

    report = check.build_report(mairui, eastmoney)

    assert report["kinds"]["concept"]["available"] is True
    assert report["kinds"]["industry"]["available"] is False
    assert report["missing"] == ["industry"]
    # 一侧缺失 = 无法校验，不是「需人工建映射表」：不得产出任何映射结论，
    # 也不得把全部麦蕊板块塞进 unmapped（否则会误导人去建一张假映射表）。
    assert report["kinds"]["industry"]["needs_map"] is False
    assert report["kinds"]["industry"]["unmapped"] == []
    assert report["needs_map"] is False
    assert report["unmapped"] == []


def test_build_report_both_sides_missing_is_not_consistent():
    """两侧都空时既不能报「一致」，也不能报「需映射」，只能是无法校验。"""
    report = check.build_report({}, {})

    assert report["missing"] == ["concept", "industry"]
    assert report["needs_map"] is False
    assert report["unmapped"] == []


def test_build_report_eastmoney_missing_does_not_claim_mapping():
    """麦蕊有数据、东财一侧缺失：不得把「没取到」算成「麦蕊有东财无」。

    这是 M2 的关键方向：若只测「麦蕊为空」，`mairui_only` 天然为空，
    清空 needs_map/unmapped 的修复即使被删掉，用例也照样通过。
    """
    mairui = {"concept": _rows([("BK0995", "华为昇腾")])}
    eastmoney = {"concept": [], "industry": []}

    report = check.build_report(mairui, eastmoney)

    assert report["kinds"]["concept"]["available"] is False
    # 差集保留供排查，但不得升级成「需人工建映射表」的结论。
    assert [r["code"] for r in report["kinds"]["concept"]["mairui_only"]] == ["BK0995"]
    assert report["kinds"]["concept"]["needs_map"] is False
    assert report["kinds"]["concept"]["unmapped"] == []
    assert report["needs_map"] is False
    assert report["unmapped"] == []


def test_load_mairui_sectors_groups_types(tmp_path):
    duckdb = pytest.importorskip("duckdb")
    db = tmp_path / "kl.duckdb"
    conn = duckdb.connect(str(db))
    conn.execute(
        "CREATE TABLE sector_daily (sector_type VARCHAR, sector_code VARCHAR, "
        "sector_name VARCHAR)"
    )
    conn.executemany(
        "INSERT INTO sector_daily VALUES (?, ?, ?)",
        [
            ("concept", "BK0995", "华为昇腾"),
            ("csrc_industry", "BK0454", "塑料"),
            ("unknown_type", "BK9999", "忽略"),
            ("concept", "BK0995", "华为昇腾"),  # DISTINCT 去重
        ],
    )
    conn.close()

    grouped = check.load_mairui_sectors(str(db))

    assert grouped["concept"] == [{"code": "BK0995", "name": "华为昇腾"}]
    assert grouped["industry"] == [{"code": "BK0454", "name": "塑料"}]
    assert "unknown_type" not in grouped


def _write_cache(path: Path, kind: str, pairs) -> None:
    path.write_text(
        json.dumps({"kind": kind, "sectors": _rows(pairs)}, ensure_ascii=False),
        encoding="utf-8",
    )


def _make_db(path: Path) -> None:
    duckdb = pytest.importorskip("duckdb")
    conn = duckdb.connect(str(path))
    conn.execute(
        "CREATE TABLE sector_daily (sector_type VARCHAR, sector_code VARCHAR, "
        "sector_name VARCHAR)"
    )
    conn.executemany(
        "INSERT INTO sector_daily VALUES (?, ?, ?)",
        [("concept", "BK0995", "华为昇腾"), ("csrc_industry", "BK0454", "塑料")],
    )
    conn.close()


def test_main_exit_zero_when_consistent(tmp_path):
    db = tmp_path / "kl.duckdb"
    _make_db(db)
    concept = tmp_path / "concept.json"
    industry = tmp_path / "industry.json"
    _write_cache(concept, "concept", [("BK0995", "华为昇腾")])
    _write_cache(industry, "industry", [("BK0454", "塑料")])
    report = tmp_path / "report.json"

    code = check.main([
        "--db-path", str(db),
        "--concept-json", str(concept),
        "--industry-json", str(industry),
        "--report", str(report),
    ])

    assert code == 0
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["needs_map"] is False
    assert payload["unmapped"] == []


def test_main_exit_one_when_map_needed(tmp_path):
    db = tmp_path / "kl.duckdb"
    _make_db(db)
    concept = tmp_path / "concept.json"
    industry = tmp_path / "industry.json"
    _write_cache(concept, "concept", [("GN0001", "华为昇腾")])
    _write_cache(industry, "industry", [("BK0454", "塑料")])

    code = check.main([
        "--db-path", str(db),
        "--concept-json", str(concept),
        "--industry-json", str(industry),
    ])

    assert code == 1


def test_main_exit_two_when_data_missing(tmp_path):
    # DuckDB 不存在 + 东财缓存缺失 → 无法校验，必须显式失败而不是报「一致」。
    code = check.main([
        "--db-path", str(tmp_path / "missing.duckdb"),
        "--concept-json", str(tmp_path / "nope1.json"),
        "--industry-json", str(tmp_path / "nope2.json"),
    ])

    assert code == 2


def test_fetch_truncated_list_is_treated_as_missing(tmp_path, monkeypatch):
    """``--fetch`` 拿到截断列表（限流）必须按数据缺失处理，不能报「需人工映射」。

    ``fetch_sector_list`` 翻页中途失败会返回已取到的部分并置 ``complete=False``。
    若不检查 ``complete``，残缺列表会被当成东财侧全集，把「没取到」误报成
    「麦蕊有、东财无」——退出码 1 + 几百条假未映射清单。
    """
    db = tmp_path / "kl.duckdb"
    _make_db(db)
    report = tmp_path / "report.json"

    def _truncated(kind, **kwargs):
        stats = kwargs.get("stats")
        if stats is not None:
            stats["complete"] = False
            stats["total"] = 576
        return _rows([("BK0995", "华为昇腾")])

    monkeypatch.setattr(check, "fetch_sector_list", _truncated)

    code = check.main([
        "--db-path", str(db),
        "--concept-json", str(tmp_path / "nope1.json"),
        "--industry-json", str(tmp_path / "nope2.json"),
        "--fetch",
        "--report", str(report),
    ])

    assert code == 2
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["missing"] == ["concept", "industry"]
    assert payload["needs_map"] is False
    assert payload["unmapped"] == []


def test_fetch_complete_list_is_used(tmp_path, monkeypatch):
    """反向护栏：``complete=True`` 的现场拉取结果正常参与对照（别修过头）。"""
    db = tmp_path / "kl.duckdb"
    _make_db(db)
    report = tmp_path / "report.json"

    def _complete(kind, **kwargs):
        stats = kwargs.get("stats")
        if stats is not None:
            stats["complete"] = True
            stats["total"] = 1
        if kind == "concept":
            return _rows([("BK0995", "华为昇腾")])
        return _rows([("BK0454", "塑料")])

    monkeypatch.setattr(check, "fetch_sector_list", _complete)

    code = check.main([
        "--db-path", str(db),
        "--concept-json", str(tmp_path / "nope1.json"),
        "--industry-json", str(tmp_path / "nope2.json"),
        "--fetch",
        "--report", str(report),
    ])

    assert code == 0
    payload = json.loads(report.read_text(encoding="utf-8"))
    assert payload["missing"] == []
    assert payload["needs_map"] is False
