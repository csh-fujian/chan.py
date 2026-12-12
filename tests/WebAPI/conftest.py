"""tests/WebAPI 共享夹具。

DuckDB 相关用例一律只写 ``tmp_path`` 下的临时库文件：不触网、不连 PG、
不碰默认库 ``Data/kl_store.duckdb``。
"""

from __future__ import annotations

import pytest


@pytest.fixture
def tmp_db_path(tmp_path) -> str:
    """临时 DuckDB 单文件路径。"""
    return str(tmp_path / "t.duckdb")
