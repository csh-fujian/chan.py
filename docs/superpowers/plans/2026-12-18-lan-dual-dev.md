# 局域网双机开发态 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让同局域网的 Windows 开发机通过 Mac 端 DuckDB 网关与局域网 PG 透明读写 Mac 的 PostgreSQL 与 DuckDB，并交付 `lan_mac.sh` / `lan_win.sh` 两个启动脚本；离网时保持现有本地模式不变。

**Architecture:** Mac 端运行 `WebAPI/lan_gateway.py`（FastAPI，复用 `KLineStore` 短连接与锁重试）暴露 `/rpc` 与 UDP 发现；Windows 端在 `KLineStore._connect` 一层增加 `RemoteDuckDBConnection`，按环境变量把指向项目默认 DuckDB 路径的连接透明转发为 HTTP RPC，PG 通过局域网 `PG_DSN` 直连。远程开关只对目标默认库路径生效，测试与自定义路径不受影响。

**Tech Stack:** Python 3.11+、FastAPI/uvicorn、requests、pickle protocol 4、psycopg2、pandas、DuckDB、Bash 3.2 兼容脚本（Mac）、Git Bash（Windows）。

**Spec:** `docs/superpowers/specs/2026-12-18-lan-dual-dev-design.md`

## Global Constraints

- 非局域网模式零影响：未设置 `CHAN_DUCKDB_REMOTE_URL` 时行为与当前完全一致。
- 远程重定向仅在 `CHAN_DUCKDB_REMOTE_URL` 非空 **且** `db_path` 规范化绝对路径等于项目目标库路径（`DUCKDB_PATH` 环境变量；未设置时为仓库根 `Data/kl_store.duckdb`）且 `db_path != ":memory:"` 时生效。
- 不做运行期自动回退；Mac 不可达时抛 `RemoteDuckDBError`，读路径失败开放沿用现有逻辑。
- `WebAPI/` 与 `Data/` 下不得出现裸 `duckdb.connect(`（现有测试 `tests/WebAPI/test_duckdb_unified_reader.py` 钉住）；网关通过 `KLineStore._connect_local` 访问本地库。
- 网关端口默认 8012，UDP 发现端口 8013，PG 端口默认 5432；token 通过 `X-Chan-Lan-Token` 请求头传递。
- 环境变量名：`CHAN_DUCKDB_REMOTE_URL`、`CHAN_LAN_TOKEN`、`CHAN_LAN_MODE`、`CHAN_LAN_HOST`、`CHAN_LAN_DUCKDB_PORT`、`CHAN_LAN_PG_PORT`、`CHAN_LAN_DISCOVERY_PORT`。
- 私有文件 `Script/env.lan.mac.sh`、`Script/env.lan.sh`、`Script/env.lan.bat` 均须 gitignore，shell 文件权限 600。
- `lan_mac.sh` 保持 bash 3.2 兼容（不用数组关联、`${var,,}` 等 bash 4+ 特性）；不修改 ChanAnalyse 缠论内核。
- 测试只写 `tmp_path` 临时库，不触网、不连 PG、不碰 `Data/kl_store.duckdb`。

## Review Focus

1. LAN 环境变量导出后在终端运行 pytest / 自定义 `--db-path` 脚本：应只写临时/自定义本地库，绝不能把测试数据写进 Mac 库（Target-path 匹配 + 专门测试）。
2. 网关未配 token / token 错误 / token 带空白：未授权请求必须 401，`/health` 不泄露 token。
3. 通过 RPC 写入的 DataFrame 含 `None`/`NaN`/缺列/多列：pickle 往返与 DuckDB 列对齐后读回值正确。
4. 远端错误（坏 SQL、不可达地址）：客户端抛出带原始错误文本的 `RemoteDuckDBError`，不静默成功或生成本地库。
5. 并发写与读写混用：网关写请求持全局锁串行、服务端连接走 `KLineStore._connect_local` 锁重试；读请求不被写锁阻塞到死锁。

---

### Task 1: DuckDB HTTP 网关（`WebAPI/lan_gateway.py`）

**Files:**
- Create: `WebAPI/lan_gateway.py`
- Modify: `tests/DataAPI/conftest.py`（新增 `gateway_server` 夹具）
- Test: `tests/DataAPI/test_lan_gateway.py`

**Interfaces:**
- Consumes: `ChanAnalyse.DataAPI.KLineStore.KLineStore._connect_local(db_path, read_only)`（本任务先直接调用现有 `KLineStore._connect`，Task 2 改名后同步切换）。
- Produces: `app: FastAPI`；`GET /health` → `{"ok": True, "service": "chan-lan-duckdb", "version": 1, "token_required": bool, "pid": int}`；`POST /rpc` 接收 pickle `{"sql": str, "params": list|None, "read_only": bool, "registers": dict[str, DataFrame]}`，返回 pickle `{"ok": True, "columns": list[str], "rows": list[tuple]}` 或 `{"ok": False, "error_type": str, "error": str}`。
- 夹具 `gateway_server`：接收 `(tmp_db_path, token, monkeypatch)` 等价参数，启动临时端口 uvicorn 线程，yield `{"url": str, "token": str, "db_path": str}` 并清理环境与线程。

- [ ] **Step 1: 在 `tests/DataAPI/conftest.py` 增加 `gateway_server` 夹具**

用 `socket` 取空闲端口、`uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))` 在线程运行；启动前设置 `DUCKDB_PATH=<tmp db>`、`CHAN_LAN_TOKEN`、`CHAN_LAN_DISCOVERY=0`，轮询 `GET /health` 就绪；teardown 设置 `server.should_exit = True` 并 join。提供 `token` 参数默认空串（空 = 不鉴权）。

- [ ] **Step 2: 写失败测试 `tests/DataAPI/test_lan_gateway.py`**

```python
def test_health_reports_service_and_token_required(gateway_server):
    r = requests.get(f"{gateway_server['url']}/health", timeout=3)
    assert r.status_code == 200 and r.json()["service"] == "chan-lan-duckdb"
    assert r.json()["token_required"] is True
    assert gateway_server["token"] not in r.text

def test_rpc_rejects_missing_and_wrong_token(gateway_server):
    body = pickle.dumps({"sql": "SELECT 1", "params": [], "read_only": True, "registers": {}})
    assert requests.post(f"{gateway_server['url']}/rpc", data=body, timeout=3).status_code == 401
    r = requests.post(f"{gateway_server['url']}/rpc", data=body, headers={"X-Chan-Lan-Token": "bad"}, timeout=3)
    assert r.status_code == 401

def test_rpc_executes_select_with_register(gateway_server):
    # 发 pickle 请求：CREATE TABLE IF NOT EXISTS ... -> register df -> INSERT -> SELECT，断言 rows 与列名
```

- [ ] **Step 3: 运行测试确认失败**

Run: `PYTHONPATH=. /e/CodingWork/01csh/chan.py/.venv/Scripts/python.exe -m pytest tests/DataAPI/test_lan_gateway.py -q`
Expected: FAIL（`WebAPI.lan_gateway` 不存在 / 导入失败）

- [ ] **Step 4: 实现 `WebAPI/lan_gateway.py`**

要点：动态读取 env（`_token()`、`_db_path()`、`_discovery_port()`）；`/rpc` 用 `hmac.compare_digest` 校验 token；写请求（`read_only=False`）在模块级 `threading.Lock` 内执行；服务端连接用 `KLineStore._connect_local`（若尚未改名则调用 `KLineStore._connect`，Task 2 完成后改为 `_connect_local`），`conn.register` 每个入参 DataFrame；取 `result.description` 列名与 `result.fetchall()`；异常封包 `ok=False` 返回 HTTP 200；`/health` 不返回 token。lifespan 启动/停止 UDP 发现线程（`CHAN_LAN_DISCOVERY=0` 或端口 0 时跳过）：收到 `b"CHAN_LAN_DISCOVER"` 回 JSON `{"service": "chan-lan", "version": 1, "duckdb_port": ..., "pg_port": ...}`；绑定失败只记 warning 不崩溃应用。

- [ ] **Step 5: 运行测试确认通过**

Run: 同上 pytest；Expected: PASS（3 tests）

- [ ] **Step 6: Commit**

```bash
git add WebAPI/lan_gateway.py tests/DataAPI/conftest.py tests/DataAPI/test_lan_gateway.py docs/superpowers/specs/2026-12-18-lan-dual-dev-design.md
git commit -m "feat(lan): add DuckDB HTTP gateway for LAN remote access"
```

---

### Task 2: 远程连接代理 + KLineStore/DuckStore 集成 + 存在性检查统一

**Files:**
- Create: `ChanAnalyse/DataAPI/RemoteDuckDB.py`
- Modify: `ChanAnalyse/DataAPI/KLineStore.py`（`_connect` 包装 / `_connect_local`、模块级与类级 `path_available`、`__init__` 回退条件）
- Modify: `ChanAnalyse/DataAPI/DuckStore.py:274`（`_unavailable` 用 `path_available`）
- Modify: `WebAPI/lan_gateway.py`（改用 `KLineStore._connect_local`）
- Modify: `tests/conftest.py`（autouse 清 LAN 远程环境变量）
- Modify（`os.path.exists(...DuckDB...)` → `path_available(...)`）：`WebAPI/bsp_store.py:744,767,797,820`、`WebAPI/chan_service.py:100,182,217`、`WebAPI/monitor_store.py:408,789,907,1124`、`WebAPI/stock_store.py:1917`、`WebAPI/incremental_engine.py:114`、`WebAPI/routers/stocks.py:47`、`WebAPI/screening/factors.py:33`、`WebAPI/signals/kl_reader.py:37,53,65`、`WebAPI/strategy_engines/bsp_reader.py:115`、`WebAPI/strategy_engines/scheduler.py:48`、`WebAPI/strategy_engines/vol_breakout.py:62`、`WebAPI/strategy_engines/vp_entry/engine.py:57`、`WebAPI/tasks/eod.py:163`、`Data/compute_sector_structure.py:70`、`Data/snapshot_factor.py:384,409`、`Data/snapshot_money_flow.py:645`
- Test: `tests/DataAPI/test_remote_duckdb.py`

**Interfaces:**
- Produces:
  - `RemoteDuckDB.remote_url() -> str`
  - `RemoteDuckDB.is_remote_for(db_path: str) -> bool`
  - `RemoteDuckDB.RemoteDuckDBError(RuntimeError)`
  - `RemoteDuckDB.RemoteDuckDBConnection(url: str, read_only: bool = False, token: str | None = None)`，方法 `register(name, df)`、`unregister(name)`、`execute(sql, params=None) -> RemoteDuckDBResult`、`close()`、上下文管理器
  - `KLineStore.path_available(db_path: str) -> bool` 及模块级 `path_available(db_path: str) -> bool`（远程启用且匹配目标路径时为 True，否则 `os.path.exists(db_path)`）
  - `KLineStore._connect_local(db_path: str, read_only: bool)`（原本地连接实现）；`KLineStore._connect(db_path, read_only)` 远程匹配时返回 `RemoteDuckDBConnection(remote_url(), read_only=read_only)`，否则委托 `_connect_local`
- Consumes: Task 1 网关 `/rpc` 封包格式。

- [ ] **Step 1: 写失败测试 `tests/DataAPI/test_remote_duckdb.py`**

覆盖（使用 Task 1 的 `gateway_server` 夹具 + `monkeypatch.setenv("CHAN_DUCKDB_REMOTE_URL", url)`、`setenv("DUCKDB_PATH", tmp_db_path)`、`setenv("CHAN_LAN_TOKEN", token)`）：
```python
def test_klinestore_remote_roundtrip_lands_in_gateway_db(gateway_server, tmp_db_path, monkeypatch):
    # 含 source=None 的 bar 行；KLineStore(tmp_db_path) upsert -> query 读回一致；
    # 删掉远程 env 后本地 KLineStore._connect_local(tmp_db_path, read_only=True) 能读到同一行
def test_duckstore_remote_upsert_and_query(gateway_server, tmp_db_path, monkeypatch):
    # DuckStore(tmp_db_path) upsert market_daily 行（含 None 列）-> query 读回
def test_non_target_path_stays_local_when_remote_enabled(gateway_server, tmp_path, tmp_db_path, monkeypatch):
    # DUCKDB_PATH=tmp_db_path，但 KLineStore(other.db) 写的是本地 other.db，网关库无 kline 行
def test_remote_error_propagates(gateway_server, tmp_db_path, monkeypatch):
    # KLineStore(tmp_db_path).execute("SELECT * FROM no_such_table") 抛 RemoteDuckDBError
def test_path_available_remote_and_local(gateway_server, tmp_db_path, tmp_path, monkeypatch):
    # 远程开启时 path_available(不存在的 tmp_db_path) 为 True；path_available(other) 为 False
def test_local_mode_unchanged(tmp_db_path, monkeypatch):
    # 未设 CHAN_DUCKDB_REMOTE_URL 时本地写读正常
```
并在 `tests/conftest.py` 增加 autouse fixture：`monkeypatch.delenv` 清除 `CHAN_DUCKDB_REMOTE_URL` / `CHAN_LAN_TOKEN` / `CHAN_LAN_MODE`（raising=False），隔绝 LAN 终端环境污染。

- [ ] **Step 2: 运行测试确认失败**

Run: `PYTHONPATH=. /e/CodingWork/01csh/chan.py/.venv/Scripts/python.exe -m pytest tests/DataAPI/test_remote_duckdb.py -q`
Expected: FAIL（`RemoteDuckDB` 模块不存在）

- [ ] **Step 3: 实现 `ChanAnalyse/DataAPI/RemoteDuckDB.py`**

要点：`remote_url()` 读 `CHAN_DUCKDB_REMOTE_URL.strip()`；`_target_db_path()` 读 `DUCKDB_PATH` env，否则仓库根 `Data/kl_store.duckdb`（由 `__file__` 上溯三级）；`is_remote_for` 用 `os.path.normcase(os.path.abspath(...))` 比较；`RemoteDuckDBConnection.execute` 以 `pickle.dumps(payload, protocol=4)` POST `{url.rstrip('/')}/rpc`，headers 含 `X-Chan-Lan-Token`（若 token 非空），timeout 读 30s/写 180s（支持 `CHAN_DUCKDB_REMOTE_TIMEOUT_READ/WRITE` 正浮点覆盖），非 200 或 `ok=false` 抛 `RemoteDuckDBError`；`RemoteDuckDBResult` 提供 `fetchall()/fetchone()/fetchdf()`（`fetchdf` 用 `pd.DataFrame(rows, columns=columns)`）。

- [ ] **Step 4: 接入 `KLineStore` / `DuckStore` 并替换存在性检查**

`KLineStore`：原 `_connect` 改名 `_connect_local`；新 `_connect` 先查 `RemoteDuckDB.is_remote_for(db_path)`；`__init__` 只读回退条件改用 `path_available(db_path)`；模块级函数 + 类静态方法 `path_available`。注意不要在 `KLineStore` 顶层 import `RemoteDuckDB` 造成循环（在函数内延迟导入）。`DuckStore._unavailable` 用 `KLineStore.path_available`。对所有列出的调用点改为 `path_available(...)`/`KLineStore.path_available(...)`（用全量 `grep -rn "os.path.exists" WebAPI ChanAnalyse/DataAPI Data | grep -i "duck\|kl_store\|db_path\|db)"` 复核）。网关改用 `KLineStore._connect_local`。

- [ ] **Step 5: 运行测试确认通过**

Run: 新测试 + 既有 `tests/DataAPI/test_kline_store.py tests/DataAPI/test_duck_store.py tests/WebAPI/test_duckdb_unified_reader.py tests/WebAPI/test_kline_readonly_lock.py`
Expected: 全部 PASS（尤其不得出现裸 `duckdb.connect` 相关失败）

- [ ] **Step 6: Commit**

```bash
git add ChanAnalyse/DataAPI/RemoteDuckDB.py ChanAnalyse/DataAPI/KLineStore.py ChanAnalyse/DataAPI/DuckStore.py WebAPI/ Data/ tests/DataAPI/test_remote_duckdb.py tests/conftest.py tests/DataAPI/conftest.py
# 只包含本任务改动的文件，勿把其他未提交文件带入
git commit -m "feat(lan): route DuckDB connections to remote gateway in LAN mode"
```

---

### Task 3: Windows 侧客户端工具（`WebAPI/lan_client.py`）

**Files:**
- Create: `WebAPI/lan_client.py`
- Test: `tests/WebAPI/test_lan_client.py`

**Interfaces:**
- Produces:
  - `discover_hosts(port: int = 8013, timeout: float = 2.0, targets: tuple[str, ...] = ("255.255.255.255",)) -> list[dict]`，返回 `[{"host": sender_ip, "service": ..., "version": ..., "duckdb_port": int, "pg_port": int}, ...]`（过滤 `service == "chan-lan"`）
  - `gateway_health(base_url: str, timeout: float = 3.0) -> dict`
  - `probe_duckdb(base_url: str, token: str = "", timeout: float = 5.0) -> None`（通过 `RemoteDuckDBConnection(base_url, read_only=True, token=token).execute("SELECT 1")`）
  - `check_pg(dsn: str, timeout: int = 3) -> None`（失败抛含原始错误的 `RuntimeError`）
  - `build_remote_pg_dsn(base_dsn: str, host: str) -> str`（用 `psycopg2.extensions.parse_dsn` / `make_dsn`，保留其余字段并替换 host）
  - CLI：`python -m WebAPI.lan_client discover [--port N] [--first]`（`--first` 输出 `"<host> <duckdb_port>"`）；`probe-gateway --url URL [--token T]`；`probe-pg --dsn DSN`；`build-pg-dsn --base-dsn DSN --host IP`；失败退出码非 0 并打印中文提示。

- [ ] **Step 1: 写失败测试 `tests/WebAPI/test_lan_client.py`**

```python
def test_build_remote_pg_dsn_keyword_and_uri():
    from psycopg2.extensions import parse_dsn
    out = build_remote_pg_dsn("host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres", "192.168.1.5")
    assert parse_dsn(out) == {"host": "192.168.1.5", "port": "5432", "dbname": "chan", "user": "postgres", "password": "postgres"}
    out2 = build_remote_pg_dsn("postgresql://u:p@127.0.0.1:5432/chan", "192.168.1.5")
    assert parse_dsn(out2)["host"] == "192.168.1.5" and parse_dsn(out2)["dbname"] == "chan"

def test_discover_hosts_reads_gateway_udp_response():
    # 起线程 UDP socket 绑 127.0.0.1 随机端口，收到 CHAN_LAN_DISCOVER 回 JSON；
    # discover_hosts(port, timeout=1.0, targets=("127.0.0.1",)) 返回一项且 duckdb_port 正确

def test_probe_gateway_raises_on_unreachable():
    with pytest.raises(RuntimeError): probe_duckdb("http://127.0.0.1:1", token="x", timeout=1.0)
```

- [ ] **Step 2: 运行确认失败**

Run: `PYTHONPATH=. /e/CodingWork/01csh/chan.py/.venv/Scripts/python.exe -m pytest tests/WebAPI/test_lan_client.py -q`
Expected: FAIL（模块不存在）

- [ ] **Step 3: 实现 `WebAPI/lan_client.py`**

注意：`parse_dsn` 对 key=value 输出 dict 可能不含 password 顺序要求；`make_dsn(**parts)` 生成 key=value 字符串（顺序 `host port dbname user password` 按固定拼接或 `make_dsn` 输出顺序不保证——测试若断言完整字符串可用解析后字段比较或按 parse 后的 dict 断言，实现与测试保持一致）。UDP 发现 socket 设 `SO_BROADCAST` 与超时，收集响应直到超时。

- [ ] **Step 4: 运行确认通过**

Run: 同上 pytest；Expected: PASS

- [ ] **Step 5: Commit**

```bash
git add WebAPI/lan_client.py tests/WebAPI/test_lan_client.py
git commit -m "feat(lan): add LAN client discovery and connectivity probes"
```

---

### Task 4: Mac 宿主脚本（`Script/lan_mac.sh`）

**Files:**
- Create: `Script/lan_mac.sh`（chmod +x）
- Modify: `.gitignore`（追加 `Script/env.lan*.sh`、`Script/env.lan*.bat`）

**Interfaces:**
- Consumes: `WebAPI/lan_gateway.py`（uvicorn 启动）、`Script/env.local.sh`（PG_DSN）、`Script/start_backend.sh`（`--with-backend`）。
- Produces: `Script/env.lan.mac.sh`（`CHAN_LAN_TOKEN`、`CHAN_LAN_DUCKDB_PORT`）；命令行选项 `--port`、`--discovery-port`、`--no-discovery`、`--skip-pg-config`、`--with-backend`、`--revert-pg`、`--help`。

- [ ] **Step 1: 实现脚本（bash 3.2 兼容）**

按设计 §5.3：加载 `env.local.sh`、定位 venv python、解析 DSN 字段（用 venv python + `psycopg2.extensions.parse_dsn`/`make_dsn` 读写 PG_DSN，含 URI 与 key=value）、检测 LAN IP（`CHAN_LAN_IP` 可覆盖）、生成/加载 `Script/env.lan.mac.sh`（chmod 600）、PG 局域网配置（`ALTER SYSTEM SET listen_addresses='*'`、必要时 `pg_ctl`/`brew services` 重启、`ALTER ROLE ... PASSWORD`、幂等追加 hba 标记块并备份 `.chan-lan.bak`、`pg_reload_conf`、局域网 IP 自测；`--revert-pg` 删除标记块并 RESET）、端口占用检查、打印配对信息（含 PG_DSN 替换 host、网关 URL、token、Windows 命令），默认前台 `exec uvicorn WebAPI.lan_gateway:app --host 0.0.0.0 --port "$PORT"`，`--with-backend` 后台起网关、等 `/health` 就绪后运行 `bash Script/start_backend.sh` 并在结束时清理网关。

- [ ] **Step 2: 验证语法与帮助输出**

Run: `bash -n Script/lan_mac.sh && bash Script/lan_mac.sh --help | head -20`
Expected: 语法检查退出 0，帮助文本含全部选项

- [ ] **Step 3: Commit**

```bash
git add Script/lan_mac.sh .gitignore
git commit -m "feat(lan): add macOS LAN host startup script"
```

---

### Task 5: Windows 接入脚本与现有启动脚本接线

**Files:**
- Create: `Script/lan_win.sh`（chmod +x）、`Script/lan_win.bat`
- Modify: `Script/start_backend.sh`、`Script/sync_kl.sh`、`Script/sync_stock_meta.sh`（env.local.sh 后按 `CHAN_LAN_MODE=1` 加载 `Script/env.lan.sh`）

**Interfaces:**
- Consumes: `WebAPI/lan_client.py` CLI、`Script/start_backend.sh`。
- Produces: `Script/env.lan.sh`（`CHAN_LAN_MODE=1`、`CHAN_LAN_HOST`、`CHAN_DUCKDB_REMOTE_URL`、`CHAN_LAN_TOKEN`、`PG_DSN`）；`lan_win.sh` 选项 `--host`、`--port`、`--token`、`--pg-dsn`、`--no-start`、`--help`、`--` 后透传。

- [ ] **Step 1: 实现 `Script/lan_win.sh` 与 `Script/lan_win.bat`**

按设计 §5.4：加载 `env.local.sh`；解析既有 `env.lan.sh` 中保存的 host/token；解析顺序 `--host`/`MAC_HOST` > 已保存 host（先 probe 网关可达才沿用）> UDP 发现（`lan_client discover --first`）；端口默认 8012；token 缺失且 `/health` 报 `token_required` 时 TTY 提示输入否则报错；网关 `probe-gateway`、PG DSN 用 `build-pg-dsn` 后 `probe-pg`；原子写 `Script/env.lan.sh`（chmod 600）；`--no-start` 打印后续提示退出；否则 `export CHAN_LAN_MODE=1` 并 `bash Script/start_backend.sh` 透传参数。`.bat` 寻找 Git Bash 转调 `lan_win.sh %*`。

- [ ] **Step 2: 修改现有脚本接线**

在 `Script/start_backend.sh` 加载 `env.local.sh` 之后、`sync_kl.sh` 与 `sync_stock_meta.sh` 加载 `env.local.sh` 之后加入：
```bash
if [ "${CHAN_LAN_MODE:-0}" = "1" ] && [ -f "Script/env.lan.sh" ]; then
    . "Script/env.lan.sh"
fi
```
（`start_backend.sh` 用 `$SCRIPT_DIR/Script/env.lan.sh` 绝对路径。）确保不设置 `CHAN_LAN_MODE` 时行为不变。

- [ ] **Step 3: 验证语法与本机冒烟**

Run: `bash -n Script/lan_win.sh Script/start_backend.sh Script/sync_kl.sh Script/sync_stock_meta.sh`
Expected: 全部退出 0
本机冒烟（用临时 DuckDB 启动网关 + 本机 PG 若可用）：在后台用 `DUCKDB_PATH=<tmp.duckdb> CHAN_LAN_TOKEN=smoketest CHAN_LAN_DISCOVERY=0 <venv python> -m uvicorn WebAPI.lan_gateway:app --host 127.0.0.1 --port 18012` 启动网关，运行 `bash Script/lan_win.sh --host 127.0.0.1 --port 18012 --token smoketest --pg-dsn "<本机可达 PG DSN>" --no-start`，确认生成 `Script/env.lan.sh` 且能 `source` 后 `CHAN_DUCKDB_REMOTE_URL` 正确；若本机 PG 不可达，验证网关探测成功并确认脚本在 PG 探测失败时给出提示退出非 0。之后删除临时网关进程与生成的 `env.lan.sh`。

- [ ] **Step 4: Commit**

```bash
git add Script/lan_win.sh Script/lan_win.bat Script/start_backend.sh Script/sync_kl.sh Script/sync_stock_meta.sh
git commit -m "feat(lan): add Windows LAN client startup script and env wiring"
```

---

### Task 6: 回归验证与收尾

**Files:**
- 无新增业务文件（如有测试/文档修补按实际提交）。

- [ ] **Step 1: 运行重点测试**

Run: `PYTHONPATH=. /e/CodingWork/01csh/chan.py/.venv/Scripts/python.exe -m pytest tests/DataAPI tests/WebAPI/test_duckdb_unified_reader.py tests/WebAPI/test_kline_readonly_lock.py tests/WebAPI/test_lan_client.py tests/DataAPI/test_lan_gateway.py tests/DataAPI/test_remote_duckdb.py -q`
Expected: PASS（按约定不跑全库、不触网）

- [ ] **Step 2: 静态检查**

Run（在 worktree 根目录，用主 worktree venv 解释器）：
`/e/CodingWork/01csh/chan.py/.venv/Scripts/python.exe -m ruff check --select E4,E7,E9,F WebAPI/lan_gateway.py WebAPI/lan_client.py ChanAnalyse/DataAPI/RemoteDuckDB.py ChanAnalyse/DataAPI/KLineStore.py ChanAnalyse/DataAPI/DuckStore.py tests/DataAPI/test_lan_gateway.py tests/DataAPI/test_remote_duckdb.py tests/WebAPI/test_lan_client.py`
Expected: 通过（无 E/F 违规）

- [ ] **Step 3: 全量门禁（如耗时允许）**

Run: `bash Script/ci_gate.sh`（worktree 无 `.venv` 时可将 `.venv` 指向主工作树或设置 PYTHONPATH；若环境受限记录实际结果）
Expected: compileall + ruff + pytest 全绿；若失败，定位属于本次改动的问题并修复。

- [ ] **Step 4: 最终提交与状态汇报**

- 确认 `git status` 仅包含本分支改动，无主工作树 bsp 未提交内容混入；
- 汇报：本机已验证项、真机跨机验收（Mac + Windows 同局域网）待做项、使用步骤（Mac 跑 `bash Script/lan_mac.sh`，Windows 按配对命令跑 `bash Script/lan_win.sh`）。
