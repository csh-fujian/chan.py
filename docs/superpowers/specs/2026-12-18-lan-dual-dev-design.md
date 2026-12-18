# 局域网双机开发态（Mac 数据宿主 + Windows 远程访问）设计

日期：2026-12-18
状态：已按方案 A 获批，待实现

## 1. 背景与意图

本项目由两人共同开发：一人用 macOS，一人用 Windows。macOS 上的
PostgreSQL 与 DuckDB 数据更完整。两人在同一局域网时，Windows 侧开发
（后端服务、灌数、补算、同步脚本）需要：

- 读取的数据来自 Mac 的 PostgreSQL 与 DuckDB；
- 在 Windows 上写入/更新的数据直接落到 Mac 的 PostgreSQL 与 DuckDB
  （即 Windows 侧所有读写都指向 Mac，Mac 侧数据就是唯一数据源）；
- 不在同一局域网时，两台机器各自使用现有的本地启动方式，互不影响。

交付物：两个启动脚本——Mac 局域网宿主脚本与 Windows 局域网接入脚本。

## 2. 目标 / 非目标 / 反目标

**目标**
1. `Script/lan_mac.sh`：在 Mac 上幂等开启局域网接入——配置 PostgreSQL
   接受局域网连接、启动 DuckDB 数据网关（带 token 与 UDP 发现），打印
   Windows 侧所需的配对信息。
2. `Script/lan_win.sh`（Git Bash，附带 `Script/lan_win.bat` 入口）：在
   Windows 上发现/指定 Mac，校验 PG 与网关连通性，写入会话环境文件
   `Script/env.lan.sh`，并在该环境下启动 Windows 后端；子进程
   （含 `Data/*.py`、`WebAPI.incremental_engine` 等）继承环境变量后
   所有 PG/DuckDB 读写透明落到 Mac。
3. 非局域网模式零影响：不设置远程环境变量时，项目代码行为与现在完全一致；
   `Script/env.local.sh`、原有启动脚本继续有效。

**非目标**
- 不做跨机文件同步、离线合并或冲突解决（采用远程直连，不复制库文件）。
- 不做公网/跨网段访问、TLS 证书、用户体系改造。
- 不修改 ChanAnalyse 缠论计算内核。
- 不要求 Mac 侧同时启动 Mac 后端（可选 `--with-backend`）。
- 不改造一次性本地维护脚本（`Script/migrate_minute_autype.py`、
  `Script/check_sector_code_map.py`、`Script/init_db.py` 的裸
  `duckdb.connect` 路径）为远程模式；这些脚本仅作为 Mac 本地维护工具。

**反目标**
- 不允许通过 SMB/网络挂载让 DuckDB 直接打开 Mac 上的 `.duckdb` 文件。
- 不允许 Windows 侧静默创建/覆盖本地 `Data/kl_store.duckdb` 来“假装”远程库。
- 不允许把 token、PG 口令等写进受版本控制的文件。

## 3. 约束与事实

- **PG**：连接串由环境变量 `PG_DSN` 提供，`WebAPI/config.py` 在导入时读取，
  众多 store 用 `from .config import PG_DSN`。因此环境变量必须在进程启动前
  设置（启动脚本负责）。本地默认 DSN：
  `host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres`。
- **DuckDB**：单文件 `Data/kl_store.duckdb`（约 1.4GB，单写者、文件锁读写互斥）。
  DuckDB 官方不支持在网络文件系统上打开库文件。应用内所有连接都收敛在
  `ChanAnalyse/DataAPI/KLineStore.py` 的 `KLineStore._connect(db_path, read_only)`
  与 `DuckStore._open()`（后者复用前者）；使用到的连接能力为：
  `execute(sql, params)`（结果用 `fetchall()` / `fetchone()` / `fetchdf()`）、
  `register(name, df)` / `unregister(name)`、`close()`、上下文管理器。
- 代码中约 25 处用 `os.path.exists(DUCKDB_PATH)` / `os.path.exists(db_path)`
  判断库是否存在（WebAPI 多个 store/引擎/路由、Data 的 4 个快照脚本），
  远程模式下本地可能没有该文件，需要统一改为“本地存在或已启用远程”。
- `WebAPI/signals/kl_reader.py` 约定 WebAPI 内不得出现裸 `duckdb.connect`；
  网关代码也遵守该约束，通过 `KLineStore` 的连接入口访问本地 DuckDB。
- Mac 默认 bash 3.2（`lan_mac.sh` 不使用 bash 4+ 特性）；Windows 开发者使用
  Git Bash（`lan_win.sh` 使用 bash；`.bat` 仅负责定位 Git Bash 并转调 `.sh`）。
- 仓库已 ignore `Script/env.local.sh`；本设计新增的本地环境文件也需 ignore。
- 已知本机环境：Windows 通过 Git Bash 操作；测试运行可用主工作树 `.venv`
  解释器指向 worktree 代码；当前主工作树存在未提交的 bsp 改动，本任务使用
  独立分支/worktree，不触碰这些改动。

## 4. 方案比较（已在对话中拍板：选 A）

- **A（选定）：Mac 起 DuckDB HTTP 网关 + Windows 远程连接代理，PG 走局域网 DSN。**
  复用现有锁冲突自旋与短连接语义；Windows 侧代码在 `KLineStore._connect`
  一层透明转发，不修改业务 store；实时双向一致；离网时退化为本地。
- B：SMB 共享 DuckDB 文件 + PG 局域网。脚本薄，但违反 DuckDB 网络文件系统
  限制，锁不可靠可能损坏库，性能差。放弃。
- C：定期 rsync DuckDB 文件。非实时、双向写会互相覆盖、1.4GB 传输慢。放弃。

## 5. 详细设计

### 5.1 远程 DuckDB 连接代理（`ChanAnalyse/DataAPI/RemoteDuckDB.py`）

环境变量：
- `CHAN_DUCKDB_REMOTE_URL`：形如 `http://192.168.1.50:8012`。非空且
  `db_path != ":memory:"` 时，`KLineStore._connect` 返回远程连接代理，
  不打开本地文件。
- `CHAN_LAN_TOKEN`：可选；非空时通过请求头 `X-Chan-Lan-Token` 发送。
- 单次请求超时：读默认 30s、写默认 180s（环境变量
  `CHAN_DUCKDB_REMOTE_TIMEOUT_READ` / `_WRITE` 可覆盖，或放在环境常量中），
  以覆盖首次建索引等长操作。

`RemoteDuckDBConnection(url, read_only, token)`：
- `register(name, df)`：把 DataFrame 暂存在本连接对象；`unregister(name)` 删除。
- `execute(sql, params=None)`：把 `{sql, params, read_only, registers}` 用
  pickle（protocol 4）序列化，POST 到 `{url}/rpc`；收到 `{ok, columns, rows}`
  后返回 `RemoteDuckDBResult`。若服务端返回 `ok=false` 或 HTTP 错误，抛
  `RemoteDuckDBError(RuntimeError)`，消息包含服务端错误文本。
- `RemoteDuckDBResult`：`fetchall()` 返回行元组列表；`fetchone()` 返回首行或
  `None`；`fetchdf()` 返回 `pd.DataFrame(rows, columns=columns)`（无列时返回
  空 DataFrame）。
- `close()` / 上下文管理器：置关闭标记，无持久连接需释放。
- 模块级：`remote_url()`、`is_remote_enabled()`（实时读环境变量，便于测试与
  进程内切换）。

- **远程开启条件（builder check 裁定，安全隔离）**：`CHAN_DUCKDB_REMOTE_URL`
  非空 **且** `db_path` 规范化绝对路径等于项目目标库路径（`DUCKDB_PATH` 环境变量
  所指路径；未设置时为仓库根 `Data/kl_store.duckdb`）**且** `db_path != ":memory:"`
  时，`KLineStore._connect` 才返回远程连接代理。`tmp_path` 测试库、
  `--db-path` 自定义路径都不会被重定向到 Mac；测试即使在 LAN 环境变量已导出的
  终端运行也只写临时库。
- **离网行为（裁定）**：只做“静态模式”，不做运行期自动回退。Mac 不可达时
  远程请求抛 `RemoteDuckDBError`，各读路径沿用现有异常处理降级（失败开放返回
  空）；要回本地开发需新开终端使用原启动脚本。禁止静默切回本地库。
- **读写判定（裁定）**：网关按请求封包里的 `read_only` 布尔值决定服务端连接
  模式（与本地 `KLineStore` 语义一致），不解析 SQL 语句类型；`read_only=False`
  请求在网关内持全局写锁并串行执行，客户端用写超时（默认 180s）；只读请求
  用读超时（默认 30s）。写模式 store 发出的只读查询沿用本地同样的行为镜像。
- **路径存在性检查全量替换**：除 §5.1 列出的文件外，`WebAPI/chan_service.py`
  的 3 处门控（`_resolve_data_src`、`_query_kline_meta`、`kline_available`）
  也纳入 `path_available(...)`，实现时对 `os.path.exists` 做全量 grep 复核。

`KLineStore` 集成：
- 原 `_connect` 本地实现改名 `_connect_local`（保留锁冲突自旋 30×0.2s 逻辑）
  并新增静态/模块函数 `path_available(db_path) -> bool`：远程启用时返回
  True，否则 `os.path.exists(db_path)`。
- `KLineStore._connect(db_path, read_only)`：远程启用且非 `:memory:` 时返回
  `RemoteDuckDBConnection`；否则调用 `_connect_local`。保留测试对
  `KLineStore.duckdb.connect` 的 monkeypatch 兼容（未启用远程时路径不变）。
- `KLineStore.__init__` 的只读文件不存在回退逻辑改用 `path_available`，
  远程模式下不回退为读写连接。
- `DuckStore.__init__` 的 `_unavailable` 判断改用 `path_available`。
- 约 25 处 `os.path.exists(...db...)` 统一改为 `path_available(...)`
  （使用已有的 `KLineStore` 导入或新增局部导入），分布在：
  `WebAPI/bsp_store.py`、`monitor_store.py`、`stock_store.py`、
  `incremental_engine.py`、`routers/stocks.py`、`screening/factors.py`、
  `signals/kl_reader.py`、`strategy_engines/bsp_reader.py`、
  `strategy_engines/scheduler.py`、`strategy_engines/vol_breakout.py`、
  `strategy_engines/vp_entry/engine.py`、`tasks/eod.py`；
  `Data/compute_sector_structure.py`、`Data/snapshot_factor.py`、
  `Data/snapshot_money_flow.py`。

### 5.2 Mac 端 DuckDB 网关（`WebAPI/lan_gateway.py`）

FastAPI 应用，由 `lan_mac.sh` 用现有 `.venv` 的 uvicorn 启动，绑定
`0.0.0.0:8012`（端口可配）。

环境变量：
- `DUCKDB_PATH`（默认 `Data/kl_store.duckdb`）：网关操作的本地库文件。
- `CHAN_LAN_TOKEN`：非空时 `/rpc` 必须携带匹配的 `X-Chan-Lan-Token`，否则 401。
- `CHAN_LAN_DUCKDB_PORT`（默认 8012）、`CHAN_LAN_PG_PORT`（默认 5432）：
  写入发现响应。
- `CHAN_LAN_DISCOVERY_PORT`（默认 8013，`0` 或 `CHAN_LAN_DISCOVERY=0` 关闭 UDP 发现）。

接口：
- `GET /health` → `{ok: true, service: "chan-lan-duckdb", version: 1,
  token_required: bool, pid: int}`（不含密钥）。
- `POST /rpc`：body 为 pickle 封包；校验 token 后，从
  `KLineStore._connect_local(db_path, read_only=read_only)` 取连接
  （借用现有锁冲突自旋），`register` 传入的 DataFrame，执行 SQL，读取
  `description` 列名与 `fetchall()` 行，返回 pickle 封包
  `{ok, columns, rows}`；异常返回 `{ok: false, error_type, error}`（HTTP 200，
  由客户端抛错）。写请求在网关进程内用一把全局写锁串行化，避免本网关并发
  写抢锁；读请求走短连接重试。
- UDP 发现：应用 lifespan 启动守护线程绑定 `0.0.0.0:8013`，收到
  `b"CHAN_LAN_DISCOVER"` 即回复 JSON
  `{service: "chan-lan", version: 1, duckdb_port, pg_port}`，关闭时退出线程。
  发现响应不含 token 与数据库内容。

### 5.3 Mac 宿主脚本（`Script/lan_mac.sh`）

流程（幂等、可重复执行）：
1. cd 到仓库根；加载 `Script/env.local.sh`（PG_DSN 等）；解析参数：
   `--port`、`--discovery-port`、`--no-discovery`、`--skip-pg-config`、
   `--with-backend`、`--revert-pg`、`--help`。
2. 预检：venv 解释器存在；DuckDB 文件存在（`DUCKDB_PATH` 未设置时导出
   `$ROOT/Data/kl_store.duckdb`）；确定本机局域网 IP
   （`ipconfig getifaddr en0/en1` → 默认路由接口）并展示。
3. 生成/加载 `Script/env.lan.mac.sh`（gitignore，chmod 600）：保存
   `CHAN_LAN_TOKEN`（缺省随机 32 位 hex）与网关端口。
4. PG 局域网接入（除非 `--skip-pg-config`）：
   - 解析本地 DSN 的 user/db/port 与口令（DSN 未含口令时用环境
     `LAN_PG_PASSWORD` 或默认 `postgres`）；用本地 DSN 验证 `psql` 可用。
   - 用 `SHOW data_directory` / `SHOW hba_file` / `SHOW listen_addresses` 定位配置。
   - `listen_addresses` 不是 `*` 时执行 `ALTER SYSTEM SET listen_addresses='*'`
     并在需要时重启 PG（优先 `pg_ctl -D <data_dir> -m fast restart`，退化到
     `brew services restart postgresql*`），失败则报错并提示手工方式。
   - 确保该角色口令可口令登录（`ALTER ROLE <user> PASSWORD '<pwd>'`，
     以本地 DSN 执行，幂等）。
   - 在 `hba_file` 末尾幂等追加带标记的规则
     `host all all <LAN CIDR> scram-sha-256`（按本机 IP 推导网段：
     192.168→/16、10→/8、172.16-31→/12、其它 /24；修改前备份
     `<hba_file>.chan-lan.bak`），执行 `SELECT pg_reload_conf()`。
   - 用 `<局域网IP>:<port>` + 口令自测 PG 连通；失败给出防火墙/
     `pg_hba.conf` 提示并返回非零。
   - `--revert-pg`：删除标记规则块、`ALTER SYSTEM RESET listen_addresses`、
     重载/重启并退出。
5. 端口占用检查；若网关已在监听则提示并退出。
6. 导出 `CHAN_LAN_*`/`DUCKDB_PATH`，打印配对信息：
   Mac IP、PG_DSN（host 替换为局域网 IP）、网关 URL、token、
   Windows 侧命令模板
   `MAC_HOST=<ip> LAN_TOKEN=<token> bash Script/lan_win.sh`。
7. 启动网关：默认前台 `exec uvicorn WebAPI.lan_gateway:app --host 0.0.0.0
   --port <port>`（Ctrl+C 停止）；`--with-backend` 时后台起网关（trap 清理），
   等 `/health` 就绪后 `exec bash Script/start_backend.sh`。

### 5.4 Windows 接入脚本（`Script/lan_win.sh` + `Script/lan_win.bat`）

`Script/lan_win.sh`（Git Bash）：
- 加载 `Script/env.local.sh` 取本地默认 PG_DSN；参数：
  `--host <mac-ip>`、`--port <gateway-port>`、`--token <token>`、
  `--pg-dsn <dsn>`、`--no-start`（只探测并写环境文件）、`--help`；
  额外 uvicorn 参数放在 `--` 之后透传给后端。
- 主机解析顺序：`--host` > `MAC_HOST` > 已有 `Script/env.lan.sh` 中保存的
  host（探测可达时沿用）> UDP 广播发现（`WebAPI.lan_client`，端口 8013，
  超时约 2s）。发现不到时给出“确认同一局域网 + 检查 Mac 防火墙”的提示并退出。
- 端口/token 解析：`--port`/发现结果/默认 8012；`--token` > `LAN_TOKEN` >
  已有 `env.lan.sh`；若网关 `/health` 报 `token_required=true` 且仍无 token，
  交互终端提示输入，非交互则报错退出。
- 连通性校验：
  - 网关：调用 `/rpc` 执行 `SELECT 1`（带 token），失败报错。
  - PG：默认把本地 DSN 的 host 替换为 Mac IP（可用 `--pg-dsn` 覆盖），
    用 `psycopg2.connect(connect_timeout=3)` 验证；失败提示使用 Mac 脚本打印的
    PG_DSN 或检查 `pg_hba.conf`/防火墙。
- 写出 `Script/env.lan.sh`（chmod 600，gitignore）：
  `CHAN_LAN_MODE=1`、`CHAN_LAN_HOST`、`CHAN_DUCKDB_REMOTE_URL`、
  `CHAN_LAN_TOKEN`、`PG_DSN`。
- 非 `--no-start`：导出 `CHAN_LAN_MODE=1` 并调用
  `bash Script/start_backend.sh "$@"`（`--` 后参数透传）。
- 打印使用提示：在 LAN 态终端里直接跑数据脚本前先
  `source Script/env.lan.sh`；离网后使用原 `start_backend.sh/.bat` 即回到本地。

`Script/lan_win.bat`：定位 Git Bash（`ProgramFiles\Git\bin\bash.exe` 等）
并转调 `Script/lan_win.sh %*`；找不到时提示安装 Git for Windows。

### 5.5 现有脚本接线

- `Script/start_backend.sh`：加载 `env.local.sh` 之后，若
  `CHAN_LAN_MODE=1` 且 `Script/env.lan.sh` 存在则 source 它（覆盖 PG_DSN 与
  远程 DuckDB 变量）；否则行为不变。
- `Script/sync_kl.sh`、`Script/sync_stock_meta.sh`：同样在加载
  `env.local.sh` 之后按 `CHAN_LAN_MODE=1` 加载 `Script/env.lan.sh`，保证
  LAN 态下灌数/元信息同步写向 Mac。
- `Script/lan_win.sh` 同时作为交互入口：`--no-start` 可用于只刷新
  `env.lan.sh`。
- `.gitignore` 追加 `Script/env.lan*.sh`、`Script/env.lan*.bat`。

### 5.6 行为语义边界

- 远程模式不改变各 store 的 SQL 与错误降级逻辑；只把“打开连接”这一层
  替换为 HTTP 往返。网关侧使用与本地相同的锁冲突自旋和短连接，因此与
  Mac 本地后端/灌数进程可以共存（仍受 DuckDB 单写者文件锁约束）。
- Windows 侧 `DUCKDB_PATH` 仍可保持本地路径语义（默认
  `Data/kl_store.duckdb`）；远程启用时 `path_available()` 恒真，不要求本地
  文件存在，也不会创建本地库。
- 同一局域网内多个 Windows 同时接入同一 Mac 时，各自独立收发 RPC，由网关
  串行化写、短连接读；不在本设计内做租户隔离。
- 退出 LAN 态：不启动 lan 脚本即回到本地模式；`env.lan.sh` 只在
  `CHAN_LAN_MODE=1` 或显式 `source` 时生效。

## 6. 测试与验收

- **单元/集成测试**（新增 `tests/DataAPI/test_remote_duckdb.py` 或
  `tests/WebAPI/test_lan_gateway.py`）：用临时 DuckDB 文件 + 临时端口启动
  `WebAPI.lan_gateway`（uvicorn 线程或 ASGI 测试），覆盖：
  - 1. 无 token/错 token 的 `/rpc` 被拒绝；正确 token 成功；`/health` 可用且不泄露 token。
  - 2. 远程模式下 `KLineStore` 写入与查询、`DuckStore.upsert/query`、
    `path_available` 在本地文件不存在时返回 True。
  - 3. `register` DataFrame 的 upsert 路径（`INSERT OR REPLACE ... SELECT ... FROM _upsert_df`）。
  - 4. 错误 SQL 在客户端抛出 `RemoteDuckDBError`。
  - 5. 未设置 `CHAN_DUCKDB_REMOTE_URL` 时仍走本地连接（回归）。
- **脚本静态检查**：`bash -n` 校验 `lan_mac.sh`、`lan_win.sh`、
  `start_backend.sh`、`sync_kl.sh`、`sync_stock_meta.sh`；`init_mac.sh` 风格
  保持 bash 3.2 兼容。
- **回归**：运行 `tests/DataAPI`、`tests/WebAPI` 相关子集与 `bash Script/ci_gate.sh`
  （视耗时取舍）；测试样本按约定取 8–10 只，不跑全库灌数。
- **本机可做的冒烟**：在 Windows 本机用临时 DuckDB 启动网关 + 运行
  `lan_win.sh --host 127.0.0.1 --no-start`（或等价探测），验证配对、写
  `env.lan.sh` 与远程读写流程；不触碰主工作树 `Data/kl_store.duckdb`。
- **真机跨机验收（需 Mac，标注待做）**：Mac 跑 `lan_mac.sh`，Windows 跑
  `lan_win.sh`，在 Windows 后半端与服务读写应落在 Mac 的 PG/DuckDB；
  Windows 上跑一个快照脚本后可在 Mac 库中查到新增行。

## 7. 留给实现者的决定（已定）

- 模块位置：`ChanAnalyse/DataAPI/RemoteDuckDB.py`、
  `WebAPI/lan_gateway.py`、`WebAPI/lan_client.py`、`Script/lan_mac.sh`、
  `Script/lan_win.sh`、`Script/lan_win.bat`。
- 传输格式：pickle protocol 4 的封包（受 token 保护的局域网内互信端）；
  结果返回列名 + 行元组，客户端按需构造 DataFrame。
- 网关端口默认 8012，UDP 发现端口默认 8013，PG 端口默认 5432。
- 发现响应只含端口/版本，不含 token 或口令；token 通过 Mac 脚本打印配对信息传递。
- 环境变量名：`CHAN_DUCKDB_REMOTE_URL`、`CHAN_LAN_TOKEN`、
  `CHAN_LAN_MODE`、`CHAN_LAN_HOST`、`CHAN_LAN_DUCKDB_PORT`、
  `CHAN_LAN_PG_PORT`、`CHAN_LAN_DISCOVERY_PORT`。
- 本地配置文件名：Mac 侧 `Script/env.lan.mac.sh`，Windows 侧
  `Script/env.lan.sh`，均 gitignore、权限 600（Git Bash 下）。
