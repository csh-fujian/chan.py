# -*- coding: utf-8 -*-
"""远程 DuckDB 连接代理（Windows 开发机通过 LAN 网关访问 Mac 的 DuckDB）。

仅当设置 ``CHAN_DUCKDB_REMOTE_URL`` 且连接路径规范化后等于项目目标库路径
（``DUCKDB_PATH`` 环境变量；未设置时为仓库根 ``Data/kl_store.duckdb``）时启用；
``tmp_path`` 测试库与自定义 ``--db-path`` 仍走本地连接。

协议：每次 ``execute`` 将 ``{sql, params, read_only, registers}`` 以
pickle(protocol=4) POST 到 ``{url}/rpc``；结果支持 ``fetchall/fetchone/fetchdf``。
"""

from __future__ import annotations

import os
import pickle

import pandas as pd
import requests

READ_TIMEOUT_DEFAULT = 30.0
WRITE_TIMEOUT_DEFAULT = 180.0


class RemoteDuckDBError(RuntimeError):
    """远程 DuckDB 网关调用失败（连接错误、鉴权/HTTP 错误或服务端 SQL 错误）。"""


def remote_url() -> str:
    return os.environ.get("CHAN_DUCKDB_REMOTE_URL", "").strip()


def _repo_root() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def target_db_path() -> str:
    raw = os.environ.get("DUCKDB_PATH", "").strip()
    if raw:
        return os.path.abspath(raw)
    return os.path.join(_repo_root(), "Data", "kl_store.duckdb")


def _canonical(path: str) -> str:
    """把库路径规范化为可比较的绝对路径。

    相对路径按**仓库根**解析而不是按当前工作目录：``DEFAULT_DB_PATH`` 是
    相对串（``Data/kl_store.duckdb``），若按 CWD 解析，从子目录运行脚本时
    会匹配不上目标库而静默落回本地库——这正是设计要避免的「假装远程」。
    """
    if not os.path.isabs(path):
        path = os.path.join(_repo_root(), path)
    return os.path.normcase(os.path.abspath(path))


def is_remote_for(db_path: str) -> bool:
    """该连接路径是否应走远程网关。

    只重定向项目目标库，避免测试临时库或自定义路径被静默转发到 Mac。
    """
    if not remote_url() or not db_path or db_path == ":memory:":
        return False
    return _canonical(db_path) == _canonical(target_db_path())


def _timeout(read_only: bool) -> float:
    default = READ_TIMEOUT_DEFAULT if read_only else WRITE_TIMEOUT_DEFAULT
    name = (
        "CHAN_DUCKDB_REMOTE_TIMEOUT_READ"
        if read_only
        else "CHAN_DUCKDB_REMOTE_TIMEOUT_WRITE"
    )
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


class RemoteDuckDBResult:
    """远程执行结果，提供与 duckdb result 兼容的取数方法。"""

    def __init__(self, columns, rows):
        self._columns = list(columns or [])
        self._rows = [tuple(row) for row in (rows or [])]

    @property
    def description(self):
        if not self._columns:
            return None
        return [(col, None, None, None, None, None, None) for col in self._columns]

    def fetchall(self):
        return list(self._rows)

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchdf(self):
        if not self._columns:
            return pd.DataFrame()
        return pd.DataFrame(self._rows, columns=self._columns)


class RemoteDuckDBConnection:
    """把 DuckDB 连接操作转发到 Mac 端 LAN 网关的薄代理。"""

    def __init__(
        self,
        url: str,
        read_only: bool = False,
        token: str | None = None,
        timeout: float | None = None,
    ):
        self._url = url.rstrip("/")
        self._read_only = bool(read_only)
        self._token = os.environ.get("CHAN_LAN_TOKEN", "") if token is None else token
        self._timeout = timeout
        self._registered: dict[str, pd.DataFrame] = {}
        self._closed = False

    def register(self, name: str, df: pd.DataFrame) -> None:
        self._registered[name] = df

    def unregister(self, name: str) -> None:
        self._registered.pop(name, None)

    def execute(self, sql: str, params=None) -> RemoteDuckDBResult:
        if self._closed:
            # 与本地 duckdb 连接一致：关闭后再用要报错，而不是静默发 RPC。
            raise RemoteDuckDBError("DuckDB 远程连接已关闭")
        payload = {
            "sql": sql,
            "params": [] if params is None else params,
            "read_only": self._read_only,
            "registers": dict(self._registered),
        }
        headers = {"Content-Type": "application/octet-stream"}
        if self._token:
            headers["X-Chan-Lan-Token"] = self._token
        try:
            resp = requests.post(
                f"{self._url}/rpc",
                data=pickle.dumps(payload, protocol=4),
                headers=headers,
                timeout=(
                    self._timeout
                    if self._timeout is not None
                    else _timeout(self._read_only)
                ),
            )
        except requests.RequestException as exc:
            raise RemoteDuckDBError(
                f"无法连接 DuckDB 网关 {self._url}：{exc}"
            ) from exc
        if resp.status_code != 200:
            raise RemoteDuckDBError(
                f"DuckDB 网关返回 HTTP {resp.status_code}：{resp.text[:300]}"
            )
        try:
            outcome = pickle.loads(resp.content)
        except Exception as exc:  # noqa: BLE001
            raise RemoteDuckDBError(f"DuckDB 网关响应无法解析：{exc}") from exc
        if not isinstance(outcome, dict):
            raise RemoteDuckDBError("DuckDB 网关响应格式异常")
        if not outcome.get("ok"):
            error_type = outcome.get("error_type") or "Error"
            error = outcome.get("error") or "unknown error"
            raise RemoteDuckDBError(f"{error_type}: {error}")
        return RemoteDuckDBResult(
            outcome.get("columns") or [], outcome.get("rows") or []
        )

    def close(self) -> None:
        self._closed = True
        self._registered.clear()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
