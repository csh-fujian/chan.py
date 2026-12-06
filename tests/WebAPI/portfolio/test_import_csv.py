"""组合 CSV 导入：解析、逐行校验、全有或全无写入与接口契约。

解析部分为纯函数（无需 PG）；服务/接口部分需要 ``TEST_PG_DSN``。
"""

from __future__ import annotations

import os

import httpx
import pytest

from tests.conftest import use_pg
from WebAPI import auth
from WebAPI.app import app
from WebAPI.portfolio import import_csv, portfolio_store, service

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")

requires_pg = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")

HEADER = "date,code,side,qty,price,fee,note\n"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# ---- 解析（纯函数） ----

def test_parse_valid_comma_rows_normalizes_fields():
    text = (
        "Date,Code,Side,Qty,Price,Fee,Note\n"
        "2026-01-05,600000,买,100,10.5,5,建仓\n"
        "2026/01/06,000001.sz,buy,200,20,0,\n"
    )

    parsed = import_csv.parse(text)

    assert parsed["errors"] == []
    rows = parsed["rows"]
    assert [row["line"] for row in rows] == [2, 3]

    first = rows[0]
    assert first["code"] == "sh.600000"
    assert first["side"] == "buy"
    assert first["qty"] == pytest.approx(100)
    assert first["price"] == pytest.approx(10.5)
    assert first["fee"] == pytest.approx(5)
    assert first["date"] == "2026-01-05"
    assert first["note"] == "建仓"

    second = rows[1]
    assert second["code"] == "sz.000001"
    assert second["date"] == "2026-01-06"
    assert second["note"] == ""


def test_parse_tab_bom_and_blank_lines():
    text = (
        "\ufeffdate\tcode\tside\tqty\tprice\tfee\tnote\r\n"
        "\r\n"
        "2026-01-05\t600000\t卖\t10\t11\t0\t\n"
        "   \r\n"
    )

    parsed = import_csv.parse(text)

    assert parsed["errors"] == []
    assert len(parsed["rows"]) == 1
    row = parsed["rows"][0]
    assert row["line"] == 3
    assert row["code"] == "sh.600000"
    assert row["side"] == "sell"


def test_parse_defaults_fee_and_note_when_optional_columns_missing():
    text = (
        HEADER
        + "2026-01-05,600000,buy,100,10\n"
        + "2026-01-06,600000,sell,50,12,2\n"
    )

    parsed = import_csv.parse(text)

    assert parsed["errors"] == []
    assert parsed["rows"][0]["fee"] == pytest.approx(0)
    assert parsed["rows"][0]["note"] == ""
    assert parsed["rows"][1]["fee"] == pytest.approx(2)


def test_parse_supports_quoted_fields_with_commas():
    text = (
        HEADER
        + '2026-01-05,600000,buy,100,10,0,"建仓, 含逗号"\n'
        + '2026-01-06,600000,sell,50,12,2,"备注 ""引号"""\n'
    )

    parsed = import_csv.parse(text)

    assert parsed["errors"] == []
    assert parsed["rows"][0]["note"] == "建仓, 含逗号"
    assert parsed["rows"][1]["note"] == '备注 "引号"'


def test_parse_unclosed_quote_reports_error_without_absorbing_following_rows():
    text = (
        HEADER
        + '2026-01-05,600000,buy,100,10,0,"未闭合\n'
        + "2026-01-06,000001,buy,100,20,0,后续行\n"
    )

    parsed = import_csv.parse(text)

    # 读取器在 EOF 才报错：行号落在畸形字段起始行，后续行不得被当作有效行。
    assert parsed["rows"] == []
    assert [error["line"] for error in parsed["errors"]] == [2]
    assert "CSV 解析失败" in parsed["errors"][0]["message"]


def test_parse_field_limit_error_is_reported_per_line():
    huge = "x" * 131073
    text = (
        HEADER
        + f'2026-01-05,600000,buy,100,10,0,"{huge}"\n'
        + "2026-01-06,000001,buy,100,20,0,后续行\n"
    )

    parsed = import_csv.parse(text)

    assert parsed["rows"] == []
    assert [error["line"] for error in parsed["errors"]] == [2]
    assert "CSV 解析失败" in parsed["errors"][0]["message"]


def test_parse_reports_each_invalid_row_with_line_number():
    text = (
        HEADER
        + "2026-13-01,600000,buy,100,10,0,坏日期\n"
        + "2026-01-05,600000,hold,100,10,0,坏方向\n"
        + "2026-01-05,not-a-code,buy,100,10,0,坏代码\n"
        + "2026-01-05,600000,buy,0,10,0,\n"
        + "2026-01-05,600000,buy,100,-1,0,\n"
        + "2026-01-05,600000,buy,100\n"
    )

    parsed = import_csv.parse(text)

    assert parsed["rows"] == []
    assert [error["line"] for error in parsed["errors"]] == [2, 3, 4, 5, 6, 7]
    assert all(error["message"] for error in parsed["errors"])


def test_parse_rejects_header_with_wrong_columns():
    parsed = import_csv.parse(
        "date,code,side,qty,price\n2026-01-05,600000,buy,1,1\n"
    )

    assert parsed["rows"] == []
    assert parsed["errors"][0]["line"] == 1
    assert "表头" in parsed["errors"][0]["message"]


def test_parse_empty_text_returns_error():
    parsed = import_csv.parse("\n   \n")

    assert parsed["rows"] == []
    assert parsed["errors"][0]["line"] == 1


def test_parse_keeps_valid_rows_when_other_rows_fail():
    parsed = import_csv.parse(
        HEADER
        + "2026-01-05,600000,buy,100,10,0,ok\n"
        + "bad-date,600000,buy,100,10,0,bad\n"
    )

    assert [row["line"] for row in parsed["rows"]] == [2]
    assert [error["line"] for error in parsed["errors"]] == [3]


# ---- 服务 / 接口（需要 PG） ----

def _account(name: str = "导入账户", initial_cash: float = 100000) -> dict:
    return portfolio_store.create_account(name, initial_cash=initial_cash)


def _buy(account_id: int, code: str, qty: float, price: float, day: str) -> dict:
    return service.add_trade(
        account_id,
        {
            "code": code,
            "side": "buy",
            "qty": qty,
            "price": price,
            "fee": 0,
            "traded_at": day,
        },
    )


@requires_pg
def test_import_dry_run_validates_without_writing(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "600000", 100, 10, "2026-01-05")

    csv_text = HEADER + "2026-01-06,600000,卖,40,12,1,减仓\n"

    result = service.import_csv_text(account["id"], csv_text, dry_run=True)

    assert result["dry_run"] is True
    assert result["valid"] == 1
    assert result["errors"] == []
    assert result["imported"] == 0

    trades = portfolio_store.list_all_trades(account["id"])
    assert len(trades) == 1
    positions = portfolio_store.list_positions(account["id"])
    assert positions[0]["qty"] == pytest.approx(100)


@requires_pg
def test_import_is_all_or_nothing_when_any_row_invalid(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "600000", 100, 10, "2026-01-05")

    csv_text = (
        HEADER
        + "2026-01-06,000001,buy,100,20,0,合法行\n"
        + "2026-01-06,600000,buy,0,10,0,非法数量\n"
    )

    result = service.import_csv_text(account["id"], csv_text)

    assert result["valid"] == 1
    assert [error["line"] for error in result["errors"]] == [3]
    assert result["imported"] == 0
    # 合法行也不能落库（全有或全无）。
    assert [trade["code"] for trade in portfolio_store.list_all_trades(account["id"])] == [
        "sh.600000"
    ]


@requires_pg
def test_import_header_only_rejected(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()

    with pytest.raises(ValueError, match="CSV 无数据行"):
        service.import_csv_text(account["id"], HEADER)


@requires_pg
def test_import_rejects_more_than_1000_rows(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()

    csv_text = HEADER + "".join(
        f"2026-01-05,600000,buy,1,10,0,{index}\n" for index in range(1001)
    )

    with pytest.raises(ValueError, match="最多导入 1000 行"):
        service.import_csv_text(account["id"], csv_text)


@requires_pg
def test_import_strict_ledger_failure_raises_unavailable_without_write(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "600000", 100, 10, "2026-01-05")

    def unavailable(_account_id: int):
        raise portfolio_store.StoreUnavailable("读取组合成交失败")

    original = portfolio_store.list_all_trades_strict
    monkeypatch.setattr(portfolio_store, "list_all_trades_strict", unavailable)

    csv_text = HEADER + "2026-01-06,000001,buy,100,20,0,新行\n"

    with pytest.raises(portfolio_store.StoreUnavailable):
        service.import_csv_text(account["id"], csv_text)

    monkeypatch.setattr(portfolio_store, "list_all_trades_strict", original)
    assert [trade["code"] for trade in portfolio_store.list_all_trades(account["id"])] == [
        "sh.600000"
    ]


@requires_pg
def test_import_oversell_checks_existing_and_prior_rows(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "600000", 100, 10, "2026-01-05")

    csv_text = (
        HEADER
        + "2026-01-06,600000,卖,60,11,0,先卖 60\n"
        + "2026-01-06,600000,卖,60,11,0,再卖 60 超量\n"
    )

    result = service.import_csv_text(account["id"], csv_text)

    assert result["valid"] == 1
    assert [error["line"] for error in result["errors"]] == [3]
    assert "卖出数量超过持仓" in result["errors"][0]["message"]
    assert result["imported"] == 0
    assert len(portfolio_store.list_all_trades(account["id"])) == 1


@requires_pg
def test_import_success_inserts_in_order_and_rebuilds_once(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "600000", 100, 10, "2026-01-05")

    rebuild_calls: list[int] = []
    original_replace = portfolio_store._replace_positions_cur

    def counted_replace(cur, account_id: int, rows: list[dict]) -> int:
        rebuild_calls.append(len(rows))
        return original_replace(cur, account_id, rows)

    monkeypatch.setattr(portfolio_store, "_replace_positions_cur", counted_replace)

    csv_text = (
        HEADER
        + "2026-01-06,600000,卖,40,12,1,减仓\n"
        + "2026-01-07,600000,buy,100,9,0,加仓\n"
    )

    result = service.import_csv_text(account["id"], csv_text)

    assert result["dry_run"] is False
    assert result["valid"] == 2
    assert result["errors"] == []
    assert result["imported"] == 2

    trades = portfolio_store.list_all_trades(account["id"])
    assert [trade["side"] for trade in trades] == ["buy", "sell", "buy"]
    assert [trade["traded_at"] for trade in trades] == [
        "2026-01-05",
        "2026-01-06",
        "2026-01-07",
    ]

    positions = portfolio_store.list_positions(account["id"])
    assert len(positions) == 1
    assert positions[0]["qty"] == pytest.approx(160)
    assert positions[0]["avg_cost"] == pytest.approx(9.375)
    assert rebuild_calls == [1]


@requires_pg
def test_import_rolls_back_bulk_insert_when_position_replace_fails(
    pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "600000", 100, 10, "2026-01-05")

    def failing_replace(cur, account_id: int, rows: list[dict]) -> int:
        raise RuntimeError("模拟持仓覆盖失败")

    monkeypatch.setattr(portfolio_store, "_replace_positions_cur", failing_replace)

    csv_text = (
        HEADER
        + "2026-01-06,000001,buy,100,20,0,一\n"
        + "2026-01-06,000002,buy,100,20,0,二\n"
    )

    with pytest.raises(RuntimeError):
        service.import_csv_text(account["id"], csv_text)

    # 成交插入与持仓覆盖同一事务：覆盖失败时整批成交回滚。
    assert [trade["code"] for trade in portfolio_store.list_all_trades(account["id"])] == [
        "sh.600000"
    ]
    positions = portfolio_store.list_positions(account["id"])
    assert [row["code"] for row in positions] == ["sh.600000"]
    assert positions[0]["qty"] == pytest.approx(100)


# ---- 接口 ----

@pytest.fixture
async def api_client():
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


@pytest.fixture
def admin_header():
    app.dependency_overrides[auth.get_current_user] = lambda: {
        "id": 1,
        "username": "admin",
        "nickname": "Admin",
        "role": "admin",
        "status": "active",
        "perms": ["menu:portfolio", "portfolio:manage"],
        "is_admin": True,
    }
    yield {"Authorization": "Bearer test-token"}
    app.dependency_overrides.pop(auth.get_current_user, None)


@pytest.fixture
def viewer_header():
    app.dependency_overrides[auth.get_current_user] = lambda: {
        "id": 2,
        "username": "viewer",
        "nickname": "Viewer",
        "role": "viewer",
        "status": "active",
        "perms": [],
        "is_admin": False,
    }
    yield {"Authorization": "Bearer test-token"}
    app.dependency_overrides.pop(auth.get_current_user, None)


@requires_pg
@pytest.mark.anyio
async def test_import_endpoint_returns_shape_and_respects_dry_run(
    api_client, admin_header, pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "600000", 100, 10, "2026-01-05")

    body = {
        "csv": HEADER + "2026-01-06,600000,卖,40,12,1,减仓\n",
        "dry_run": True,
    }
    resp = await api_client.post(
        f"/api/portfolio/accounts/{account['id']}/import",
        json=body,
        headers=admin_header,
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload == {
        "valid": 1,
        "errors": [],
        "imported": 0,
        "dry_run": True,
    }

    resp = await api_client.post(
        f"/api/portfolio/accounts/{account['id']}/import",
        json={**body, "dry_run": False},
        headers=admin_header,
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["imported"] == 1
    assert payload["dry_run"] is False
    assert len(portfolio_store.list_all_trades(account["id"])) == 2


@pytest.mark.anyio
async def test_import_endpoint_requires_manage_permission(api_client, viewer_header):
    resp = await api_client.post(
        "/api/portfolio/accounts/1/import",
        json={"csv": HEADER + "2026-01-06,600000,buy,100,10,0,\n"},
        headers=viewer_header,
    )

    assert resp.status_code == 403


@pytest.mark.anyio
async def test_import_endpoint_without_pg_returns_503(
    api_client, admin_header, monkeypatch
):
    monkeypatch.setattr(portfolio_store, "PG_DSN", "")
    monkeypatch.setattr(portfolio_store, "is_available", lambda: False)

    resp = await api_client.post(
        "/api/portfolio/accounts/1/import",
        json={"csv": HEADER + "2026-01-06,600000,buy,100,10,0,\n"},
        headers=admin_header,
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库未配置"


@pytest.mark.anyio
async def test_import_endpoint_configured_but_unreachable_returns_503(
    api_client, admin_header, monkeypatch
):
    monkeypatch.setattr(
        portfolio_store, "PG_DSN", "postgresql://configured/db"
    )
    monkeypatch.setattr(portfolio_store, "is_available", lambda: False)

    resp = await api_client.post(
        "/api/portfolio/accounts/1/import",
        json={"csv": HEADER + "2026-01-06,600000,buy,100,10,0,\n"},
        headers=admin_header,
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库不可达"


@requires_pg
@pytest.mark.anyio
async def test_import_endpoint_validates_body_and_data_rows(
    api_client, admin_header, pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    url = f"/api/portfolio/accounts/{account['id']}/import"

    resp = await api_client.post(url, json={"csv": 123}, headers=admin_header)
    assert resp.status_code == 422
    assert "csv" in resp.json()["detail"]

    resp = await api_client.post(url, json={"csv": HEADER}, headers=admin_header)
    assert resp.status_code == 422
    assert resp.json()["detail"] == "CSV 无数据行"

    resp = await api_client.post(
        url,
        json={"csv": HEADER + "".join(
            f"2026-01-05,600000,buy,1,10,0,{index}\n" for index in range(1001)
        )},
        headers=admin_header,
    )
    assert resp.status_code == 422
    assert "1000" in resp.json()["detail"]


@requires_pg
@pytest.mark.anyio
async def test_import_endpoint_field_limit_returns_row_error_not_500(
    api_client, admin_header, pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    huge = "x" * 131073

    resp = await api_client.post(
        f"/api/portfolio/accounts/{account['id']}/import",
        json={
            "csv": HEADER
            + f'2026-01-05,600000,buy,100,10,0,"{huge}"\n'
            + "2026-01-06,000001,buy,100,20,0,后续行\n"
        },
        headers=admin_header,
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["imported"] == 0
    assert [error["line"] for error in payload["errors"]] == [2]
    assert "CSV 解析失败" in payload["errors"][0]["message"]
    assert portfolio_store.list_all_trades(account["id"]) == []


@requires_pg
@pytest.mark.anyio
async def test_import_endpoint_missing_account_returns_404(
    api_client, admin_header, pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)

    resp = await api_client.post(
        "/api/portfolio/accounts/999999/import",
        json={"csv": HEADER + "2026-01-06,600000,buy,100,10,0,\n"},
        headers=admin_header,
    )

    assert resp.status_code == 404


@requires_pg
@pytest.mark.anyio
async def test_import_endpoint_all_or_nothing_on_parse_error(
    api_client, admin_header, pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "600000", 100, 10, "2026-01-05")

    resp = await api_client.post(
        f"/api/portfolio/accounts/{account['id']}/import",
        json={
            "csv": HEADER
            + "2026-01-06,000001,buy,100,20,0,合法行\n"
            + "2026-01-06,600000,buy,0,10,0,非法数量\n"
        },
        headers=admin_header,
    )

    assert resp.status_code == 200
    payload = resp.json()
    assert payload["valid"] == 1
    assert [error["line"] for error in payload["errors"]] == [3]
    assert payload["imported"] == 0
    assert [trade["code"] for trade in portfolio_store.list_all_trades(account["id"])] == [
        "sh.600000"
    ]


@requires_pg
@pytest.mark.anyio
async def test_import_endpoint_bulk_rolls_back_on_replace_failure(
    api_client, admin_header, pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    _buy(account["id"], "600000", 100, 10, "2026-01-05")

    def failing_replace(cur, account_id: int, rows: list[dict]) -> int:
        raise RuntimeError("模拟持仓覆盖失败")

    monkeypatch.setattr(portfolio_store, "_replace_positions_cur", failing_replace)

    resp = await api_client.post(
        f"/api/portfolio/accounts/{account['id']}/import",
        json={"csv": HEADER + "2026-01-06,000001,buy,100,20,0,新行\n"},
        headers=admin_header,
    )

    assert resp.status_code == 500
    assert [trade["code"] for trade in portfolio_store.list_all_trades(account["id"])] == [
        "sh.600000"
    ]


@requires_pg
@pytest.mark.anyio
async def test_import_endpoint_strict_ledger_failure_returns_503(
    api_client, admin_header, pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()

    def unavailable(_account_id: int):
        raise portfolio_store.StoreUnavailable("读取组合成交失败")

    monkeypatch.setattr(portfolio_store, "list_all_trades_strict", unavailable)
    monkeypatch.setattr(
        portfolio_store, "PG_DSN", "postgresql://configured/db"
    )
    monkeypatch.setattr(portfolio_store, "is_available", lambda: True)

    resp = await api_client.post(
        f"/api/portfolio/accounts/{account['id']}/import",
        json={"csv": HEADER + "2026-01-06,600000,buy,100,10,0,\n"},
        headers=admin_header,
    )

    assert resp.status_code == 503
    assert resp.json()["detail"] == "数据库不可达"


# ---- 可选 signal_event_id / 幂等导入 ----

def test_parse_optional_signal_event_id_column():
    text = (
        HEADER.rstrip("\n") + ",signal_event_id\n"
        "2026-01-05,600000,buy,100,10,0,建仓,42\n"
        "2026-01-06,600000,sell,40,12,0,减仓,\n"
    )

    parsed = import_csv.parse(text)

    assert parsed["errors"] == []
    assert parsed["rows"][0]["signal_event_id"] == 42
    assert parsed["rows"][1]["signal_event_id"] is None


def test_parse_rejects_non_integer_signal_event_id():
    text = HEADER + "2026-01-05,600000,buy,100,10,0,,abc\n"

    parsed = import_csv.parse(text)

    assert parsed["rows"] == []
    assert "signal_event_id" in parsed["errors"][0]["message"]


@requires_pg
def test_import_with_import_id_is_idempotent(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    csv_text = HEADER + "2026-01-06,600000,buy,100,10,0,一次\n"

    first = service.import_csv_text(
        account["id"], csv_text, import_id="upload-1"
    )
    second = service.import_csv_text(
        account["id"], csv_text, import_id="upload-1"
    )

    assert first["imported"] == 1
    assert second == {
        "duplicate": True,
        "valid": 0,
        "errors": [],
        "imported": 0,
    }
    assert len(portfolio_store.list_all_trades(account["id"])) == 1
    # 成交只记一次现金，重放不产生第二条。
    assert len(portfolio_store.list_cash(account["id"])) == 1


@requires_pg
def test_import_dry_run_does_not_claim_import_id(pg_conn, monkeypatch):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    csv_text = HEADER + "2026-01-06,600000,buy,100,10,0,先预检\n"

    checked = service.import_csv_text(
        account["id"], csv_text, dry_run=True, import_id="upload-2"
    )
    imported = service.import_csv_text(
        account["id"], csv_text, import_id="upload-2"
    )

    assert checked["imported"] == 0
    assert imported["imported"] == 1
    assert len(portfolio_store.list_all_trades(account["id"])) == 1


@requires_pg
@pytest.mark.anyio
async def test_import_same_id_different_content_returns_409(
    api_client, admin_header, pg_conn, monkeypatch
):
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()

    first = await api_client.post(
        f"/api/portfolio/accounts/{account['id']}/import",
        json={
            "csv": HEADER + "2026-01-06,600000,buy,100,10,0,一\n",
            "import_id": "same-id",
        },
        headers=admin_header,
    )
    assert first.status_code == 200

    second = await api_client.post(
        f"/api/portfolio/accounts/{account['id']}/import",
        json={
            "csv": HEADER + "2026-01-06,600000,buy,200,10,0,二\n",
            "import_id": "same-id",
        },
        headers=admin_header,
    )
    assert second.status_code == 409


@requires_pg
def test_import_claim_and_write_are_one_transaction(pg_conn, monkeypatch):
    """认领后写入失败 → import 行与成交/现金一起回滚；同 id 可重试成功。"""
    use_pg(monkeypatch, portfolio_store, pg_conn)
    account = _account()
    csv_text = HEADER + "2026-01-06,600000,buy,100,10,0,原子导入\n"

    def _import_rows() -> int:
        with pg_conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM portfolio_import WHERE account_id = %s",
                (account["id"],),
            )
            return int(cur.fetchone()[0])

    real_replace = portfolio_store._replace_positions_cur

    def _boom(_cur, _account_id, _rows):
        raise RuntimeError("模拟持仓覆盖失败")

    monkeypatch.setattr(portfolio_store, "_replace_positions_cur", _boom)

    with pytest.raises(RuntimeError, match="模拟持仓覆盖失败"):
        service.import_csv_text(
            account["id"], csv_text, import_id="atomic-1"
        )

    # 认领行随事务回滚，不会出现「已认领但没写入」的永久丢失。
    assert _import_rows() == 0
    assert portfolio_store.list_all_trades(account["id"]) == []
    assert portfolio_store.list_cash(account["id"]) == []

    monkeypatch.setattr(
        portfolio_store, "_replace_positions_cur", real_replace
    )
    retried = service.import_csv_text(
        account["id"], csv_text, import_id="atomic-1"
    )

    assert retried["imported"] == 1
    assert _import_rows() == 1
    assert len(portfolio_store.list_all_trades(account["id"])) == 1
    assert len(portfolio_store.list_cash(account["id"])) == 1

    replay = service.import_csv_text(
        account["id"], csv_text, import_id="atomic-1"
    )
    assert replay == {
        "duplicate": True,
        "valid": 0,
        "errors": [],
        "imported": 0,
    }
