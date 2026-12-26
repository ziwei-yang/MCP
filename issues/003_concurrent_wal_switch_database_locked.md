# 多个进程同时打开一份还不是 WAL 模式的库时，偶尔报 `database is locked`

编号：003（旧文件名 `2026-12-13-concurrent-wal-switch-database-locked`，2026-12-27 改成三位数编号）

状态：已实现并合入 `master`（2026-12-14，使用者批准）。

使用者原话：「我不喜欢用锁，我觉得没有特别的场景，真的不需要用锁。我们应该从根本上消除这一句。」

## 现象

- `tests/test_token_status_migration.py::test_concurrent_init_on_legacy_db_never_duplicates_columns`（4 个线程同时对一份旧格式的库 `BrokerDB(p)`）时过时不过，报 `sqlite3.OperationalError: database is locked`。
- 单独连跑 25 次：`master`（`6a82d57`）失败 1 次，`feat/principle-gates` 失败 2 次。它在 `master` 上就存在，是做工具拦截计划时跑全套测试碰到的。

## 根因（只读取证任务 `t-4e7f31564f`，在临时库上实验确认）

- `BrokerDB._connect()`（`master` 上是 `src/agent_broker/db.py:326-336`，`feat/principle-gates` 上是 `580-590`；下文的行号都指 `master`）每次建连接都执行 `PRAGMA journal_mode=WAL;`。
- 库**还不是 WAL 模式**时（新建的空库、或没切过 WAL 的旧库），几个连接同时执行这一句，SQLite 为了避免死锁会立刻返回 `SQLITE_BUSY`，不等 `busy_timeout` 的 5 秒（实测 0.1–5 毫秒就报错）。把设 `busy_timeout` 的语句提前也没用。
- 库**已经是 WAL 模式**时，这一句不需要写锁，不会出错：4 线程 200 次、4 进程 25 次都是 0 次失败。
- 最小复现脚本：4 个线程对一份非 WAL 的库同时执行 `PRAGMA journal_mode=WAL;`，50 轮里 21 轮有线程报错；一个连接先 `BEGIN IMMEDIATE`、另一个再执行这一句，20 次里 20 次立刻报错。

## 影响范围

- **正在使用的库不受影响**：`~/.local/state/agent-broker/state.db` 已经是 WAL 模式。日常多个会话同时打开、升级 `agent-broker` 后第一次打开（加表、加列）都不走这条出错的路。
- **会碰到的情形**：全新的状态目录第一次被几个进程同时打开（新机器、测试用的临时库）；测试里手工建的非 WAL 旧库。
- **出错时的后果**：命令行直接报错退出；MCP 服务启动时碰上会启动失败。hook 不经过 `BrokerDB`，不会执行到这一句。出错发生在建表之前，不会留下半截的表或列。
- **改完之后少了一个附带的性质**：旧代码每次建连接都把库重新切回 WAL；改完后只在初始化时切。运行中的进程遇到库被手工改回非 WAL（或被一份非 WAL 的备份覆盖）不会自己切回，要等下一个进程启动。按「不为防恶意篡改加复杂度」不为此加代码，这里写明。
- **真实使用中有没有发生过**：`agent-broker` 的日志、报告和库里只找到这个测试本身的报错记录，没有找到真实使用中的记录。客户端自己的进程日志没有查，不能完全排除。
- **工具拦截计划的改动没有让它更糟**：200 次对照，两边失败率同一量级，全部出在这一句上，在建表之前。

## 同一类问题（取证时一并看的）

1. `_connect()` 是每次读写都调用的，不只是初始化，所以这一句每次建连接都重复执行。同一个原因。
2. 初始化每次都无条件开一个写事务写 `sequences` 表（`db.py:342-369`），即使库已经是最新的。平时不出错，但遇到别的进程长时间占着写事务时会等到超时。实验里没有复现出错（0/200）。
3. 建表用的 `executescript` 不是一个事务，中途失败会留下一部分表（`db.py:341,371`）。实验里在已是 WAL 的库上没有复现出错（0/100）。
4. 别的入口没有这个问题：统计、用量报告、状态栏、hook 的只读连接都用只读方式打开、不设 `journal_mode`；`principle_hook.py` 里还有两处读写直连（写拒绝记录、写检查记录，`feat/principle-gates` 上的 `principle_hook.py:502`、`:549`），也不设 `journal_mode`，出错时静默跳过，而且只在库已经被初始化成 WAL 之后才会运行。

## 第 1 部分：目的、方向与逻辑步骤（草稿）

### 目的

几个进程同时打开一份还不是 WAL 模式的库时，不再报 `database is locked`；那个时过时不过的测试变成稳定通过。

### 方向

- **从根上消除，不是出错后重试为主**：库已经是 WAL 模式时，根本不执行切换的那一句；切换只在初始化时、发现不是 WAL 才做一次。这样正在使用的库上这条路彻底不存在。
- **真的需要切换时**（新建的库、没切过的旧库）：切换本身没法放进事务，几个进程同时切仍可能立刻被拒，所以对这一句做有限次数、带随机间隔的重试；别的进程切成功之后，重试时发现已经是 WAL 就直接往下走。切换必须在建表之前完成，并且要核对切换语句返回的确实是 `wal`；重试用完还没切成，照原样报错退出，绝不在非 WAL 模式下继续建表或开写事务。
- **为什么还留着重试**：两路审核各自比较过别的不加锁的做法（建库时直接是 WAL、只让第一个建库的进程切、放到只有一个进程执行的时刻、临时文件建好再原子发布），结论一致：SQLite 的模式切换不能放进事务、被拒时也不等待，在一份已经存在的非 WAL 库上，除了重试和加锁没有第三条路。使用者要消除的「每次建连接都执行这一句」被彻底消除，正在使用的库上这一句不再执行；重试只留给「第一次打开一份非 WAL 的库」这一个时刻。
- **判断是不是 WAL 用 `PRAGMA journal_mode` 查询**，不自己读文件头。这一句是读操作，会按连接已设的等待时间等，不会立刻被拒（审核方实测；第 2 部分再单独测一次）。
- **不新增锁**（不用 `mutex`、文件锁）。取证结论是不加锁可以根治。
- **相邻两个版本同时正常工作**：旧版进程每次建连接仍会执行切换语句，对已是 WAL 的库这是无害的；新版不改库的格式、不加表不加列，新旧版本共用一份库不受影响。
- **范围只到上面「同一类问题」的第 1 条**。第 2、3 条是两个相邻的弱点，实验里没有复现出错，这个 issue 里不改；要不要另做由使用者定。

### 逻辑步骤

| 步骤 | 做什么 | 怎么算做完 |
|---|---|---|
| S1 | 先写会失败的测试，分两类：(1) 每次都必定失败的：另一个连接在一份非 WAL 的库上占着写事务约 50 毫秒再放开，同时去初始化这份库（审核方实测现在的代码 10 次里 10 次失败）；(2) 多轮并发：几个线程、几个进程同时初始化非 WAL 的旧库和全新的空库，轮数定死（例如 30 轮），要求每一轮全部成功 | 第 (1) 类在现在的代码上每次都失败；第 (2) 类在现在的代码上整体失败（单轮只有一两成概率失败，所以只靠它不算数） |
| S2 | 建连接时不再执行切换；初始化时先看库是不是 WAL，不是才切，切的时候有限次数重试 | S1 的测试稳定通过；原来那个时过时不过的测试连跑 200 次全过；用 SQL 跟踪确认：在已是 WAL 的库上，初始化、读、写都一次也不执行切换语句 |
| S3 | 新旧两版同库验证：(a) 已是 WAL 的库上，旧版进程持续读写（它每次建连接仍执行切换语句）的同时，新版进程初始化并读写；(b) 非 WAL 的库上新旧两版同时起跑 | (a) 两边都 0 报错，这是这台机器上的真实情形；(b) 新版不报错；旧版仍可能报错——两个旧版同时起跑本来就会错，新版没有消除也没有让它更糟，触发条件是「库还不是 WAL 而且同一瞬间起跑」，正在使用的库已是 WAL 所以不会发生，把这句写进验收结果 |
| S4 | 跑全套测试，对照计划自查三问；点名检查两个会手工把库切成 `DELETE` 模式的现有测试（`tests/test_plan_gate_compat.py`、`tests/test_plan_gate_hook.py` 里测占库的用例）不受影响 | 全套通过；没有多改；没有新增锁 |

### 原则快照

- 不经使用者明确批准不新增锁。
- 相邻两个版本要能同时正常工作，旧版本照原来的方式用、不报错。
- 先写会失败的测试再修。
- 不为防恶意篡改加复杂度；不加兜底式的宽泛重试，重试只针对切换这一句、有次数上限、超过上限照原样报错。

### 已定的两点

1. 范围：只做「同一类问题」的第 1 条。第 2、3 条实验里没有复现出错，这个 issue 里不改。（主会话的建议，使用者没有提出异议。）
2. 代码改动等工具拦截计划并入 `master` 之后再做（两者都改 `db.py`）。计划的审核现在就做。

## 第 2 部分：技术细节

### 1. 已核实的事实表

环境：`/Users/hft/Proj/mcp/.venv/bin/python`，Python `3.12.16`，SQLite `3.53.1`（数据库实验均在 `tempfile.TemporaryDirectory` 临时库完成；代码行号以工作副本 `feat/principle-gates` 为准）。

| 编号 | 事实 | 来源 / 实测结果 |
|---|---|---|
| F1 | `BrokerDB._connect()` 每次建连执行 `PRAGMA journal_mode=WAL;`、`PRAGMA busy_timeout=5000;`、`PRAGMA foreign_keys=ON;`，连接参数 `timeout=5.0, isolation_level=None` | `src/agent_broker/db.py:580-590`（旧版 `master` 在 `/Users/hft/Proj/mcp/src/agent_broker/db.py:326-336`） |
| F2 | `_init_schema()` 先 `_connect()`，紧接 `conn.executescript(SCHEMA_SQL)`、`_immediate_on(conn)`（加列与初始化 `sequences`）、`conn.executescript(EXTRA_SCHEMA_SQL)` | `src/agent_broker/db.py:592-649` |
| F3 | `immediate()` 与 `readonly()` 均调用 `_connect()`；`_immediate_on()` 仅对 `BEGIN IMMEDIATE` 的 `locked` 重试最多 8 次（`0.02 * attempt`） | `src/agent_broker/db.py:651-690` |
| F4 | 现有 `fcntl.flock` 仅用于 `publish_config_from_file`；`_connect`/`_init_schema` 无锁；`read_plan_gate_settings_readonly` 以 `mode=ro` 打开且不设 `journal_mode` | `src/agent_broker/db.py:7,347-377,778,814` |
| F5 | `AGENT_BROKER_WORKER=1` 时禁止调用 CLI/MCP 入口；双版本测试用 `[sys.executable, "-B", "-c", ...]` + `PYTHONPATH` 直调 Python API，不删环境变量 | `src/agent_broker/cli.py:415`、`src/agent_broker/mcp_server.py:22`、`tests/test_plan_gate_rollback.py:25-94` |
| F6 | 现有时过时不过用例在 `test_concurrent_init_on_legacy_db_never_duplicates_columns`；SQL 跟踪示例见 `test_db_create_task_origin_written_in_single_insert`（`set_trace_callback`） | `tests/test_token_status_migration.py:35-58,106-139` |
| F7 | 项目要求 `requires-python = ">=3.12"`、`pythonpath = ["src"]`；Python 3.11+ 内置 `sqlite_errorcode`/`SQLITE_BUSY`(5)/`SQLITE_LOCKED`(6)/`SQLITE_READONLY`(8)。本机 `.venv` 为 editable 安装、固定指向 `/Users/hft/Proj/mcp/src`，独立工作副本下直接跑 `.venv/bin/python` 不设 `PYTHONPATH` 会导入主仓旧版 `db.py` | `pyproject.toml:9,27-28`；本机实测 |
| E(a) | 非 WAL 库（含表或 0 字节空库）被另一连接 `BEGIN IMMEDIATE` 占住、`busy_timeout=5000`：`PRAGMA journal_mode;` 立即返回 `'delete'`（0.04–0.08 ms，不被拒）；`PRAGMA journal_mode=WAL;` 忽略 5 秒超时，0.02 ms 立刻报 `OperationalError: database is locked`（`sqlite_errorcode=5`） | 临时库实测 |
| E(b) | 非 WAL 库被 `BEGIN EXCLUSIVE` 占住：`PRAGMA journal_mode;` 按 `busy_timeout` 等待（永不释放+500 ms 超时 -> 571.1 ms 报错；占 80 ms+5000 ms 超时 -> 98.7 ms 返回 `'delete'`）。同条件下 `PRAGMA journal_mode=WAL;` 也会等释放后成功（101.8–102.5 ms）；裸 `BEGIN` 不拿锁，直接成功（0.6–1.1 ms） | 临时库实测 |
| E(c) | 已是 WAL 的库上，另一连接持 `BEGIN IMMEDIATE` 或 `BEGIN EXCLUSIVE`：`PRAGMA journal_mode;`（0.10–0.11 ms）与 `PRAGMA journal_mode=WAL;`（0.00–0.01 ms）均直接返回 `'wal'`，0 报错 | 临时库实测 |
| E(d) | 刚 `sqlite3.connect(..., timeout=0)`、未执行任何语句时执行 `PRAGMA journal_mode;`：在已有非 WAL 库和 0 字节空库上，`BEGIN IMMEDIATE` 下返回 `'delete'`、`BEGIN EXCLUSIVE` 下立刻报 `database is locked`（需拿 SHARED 读锁，遵守 `busy_timeout`）；全新不存在路径上返回 `'delete'` 并留 0 字节文件 | 临时库实测 |
| E(e) | `PRAGMA journal_mode=WAL;` 首次切成功与被抢先切成功后均返回 `'wal'`；`:memory:` 返回 `'memory'` 且不抛错；`0o444` 只读文件上查询返回 `'delete'`、切换报 `sqlite_errorcode=8`（`SQLITE_READONLY`）；切换被拒后同连接 `in_transaction=False` 可直接重试；手动构造的 `OperationalError` 无 `sqlite_errorcode` 属性；`sqlite3.Connection.execute` 为只读属性不可直接赋值 | 临时库实测 |

### 2. 具体改法（仅改 `src/agent_broker/db.py`）

1. **`_connect()`（`src/agent_broker/db.py:580-590`）**：删除第 587 行 `conn.execute("PRAGMA journal_mode=WAL;")`。保留 `timeout=5.0, isolation_level=None`、`conn.row_factory = sqlite3.Row`，并按原先后保留 `PRAGMA busy_timeout=5000;`（第 588 行）与 `PRAGMA foreign_keys=ON;`（第 589 行）——`busy_timeout` 必须先于后续读页查询生效，`foreign_keys` 为连接级设置必须每次建连执行。
2. **新增 `BrokerDB._ensure_wal_mode(self, conn: sqlite3.Connection, *, max_retries: int = 12) -> None`**（文件顶部补充 `import random`），并在 **`_init_schema()`（`src/agent_broker/db.py:592-595`）** 内 `conn = self._connect()` 之后、`try:` 块最开头、**`conn.executescript(SCHEMA_SQL)` 之前**调用 `self._ensure_wal_mode(conn)`：
   - 循环 `for attempt in range(max_retries + 1):`
   - 先执行 `row = conn.execute("PRAGMA journal_mode;").fetchone()`；若 `row is not None and str(row[0]).lower() == "wal"`，直接 `return`（已是 WAL 时永不执行切换；并发竞争中落败方在他人切成功后重试查到 `wal` 也直接返回）。
   - 仅把切换一句放进 `try:`：`res = conn.execute("PRAGMA journal_mode=WAL;").fetchone()`。
   - `except sqlite3.OperationalError as exc:`：按错误码优先判断：
     - `code = getattr(exc, "sqlite_errorcode", None)`
     - 若 `code is not None`：`retryable = (code & 0xFF) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)`（覆盖主码 `5`/`6` 及全部扩展忙/锁码；`SQLITE_READONLY`、`SQLITE_IOERR` 等直接判定不可重试，不回退看文字）。
     - 仅当 `code is None`（无法取到错误码，如测试手动构造异常）时回退：`msg = str(exc).lower(); retryable = "locked" in msg or "busy" in msg`。
     - **仅当** `retryable and attempt < max_retries` 时休眠 `min(0.01 * (attempt + 1), 0.08) * random.uniform(0.5, 1.5)` 秒后 `continue`；否则执行裸 `raise`，原样抛出 `sqlite3.OperationalError`。
   - 核对返回值：`mode = str(res[0]).lower() if res is not None else ""`；若 `mode == "wal"` 则 `return`，否则立即 `raise sqlite3.OperationalError(f"failed to enable WAL journal_mode: got {mode!r}")`，绝不在非 WAL 模式下继续建表。
3. **参数与边界理由**：12 次重试的 12 次基础休眠为 `10, 20, 30, 40, 50, 60, 70, 80×5` ms（总和 680 ms），乘 `[0.5, 1.5]` 均匀随机抖动后：理论最短总等待 **340 ms**（覆盖 S1(1) 的 50 ms 占用达 6.8 倍），期望 **680 ms**，理论最长 **1020 ms**（永久被占时约 0.7 s 内快速失败，远低于 5 s `busy_timeout`），且与现有 `_immediate_on` 总退避（720 ms）同量级。不新增任何锁（禁止 `threading.Lock`、`multiprocessing.Lock`、`fcntl.flock` 等），不对整个 `_init_schema()` 做宽泛重试。

### 3. 技术步骤拆分（T1–T4，对应 S1–S4）

前置条件：T1–T4 必须在基于**并入工具拦截计划后的 `master`** 开出的**独立 git worktree** 中执行（不得直接在 `/Users/hft/Proj/mcp` 修改，否则 `OLD_SRC` 与 `NEW_SRC` 相同导致 T3 自动跳过）。所有派生子进程均须显式设 `env["PYTHONPATH"] = str(target_src)`（带 `-B`，保留 `os.environ` 含 `AGENT_BROKER_WORKER=1`），并在子进程内断言 `Path(db_mod.__file__).resolve().is_relative_to(target_src.resolve())`。

| 步骤 | 对应 | 改动文件 | 测试名与核心断言 | 验收命令（独立 worktree 根目录执行） |
|---|---|---|---|---|
| **T1** | S1（先红） | 新增 `tests/test_wal_init_concurrency.py` | ① `test_init_on_non_wal_db_succeeds_during_50ms_immediate_tx`：连跑 10 轮，每轮对非 WAL 旧库起后台线程执行 `BEGIN IMMEDIATE` -> `ready.set()` -> 睡 `0.05s` -> `ROLLBACK`；主线程 `ready.wait(5.0)` 后调 `BrokerDB(p)`，断言最终 `PRAGMA journal_mode;` 为 `'wal'` 且表完整。**不能用裸 `BEGIN`**（不拿锁，旧代码直接过）或 **`BEGIN EXCLUSIVE`**（卡在拿 SHARED 锁阶段会等 5 秒 `busy_timeout`，旧代码反而过，见 E(b)）。<br>② `test_concurrent_threads_init_non_wal_and_empty_db`：非 WAL 旧库与全新空库各 30 轮 × 4 线程（`threading.Barrier(4)`），断言每轮 0 异常且模式为 `'wal'`。<br>③ `test_concurrent_processes_init_non_wal_and_empty_db`：4 个长驻子进程（`PYTHONPATH=str(NEW_SRC)`，`-B`，保留 `AGENT_BROKER_WORKER=1`，启动时断言 `db_mod.__file__` 位于 `NEW_SRC` 下），每轮收到新库路径后打印 `READY`、等父进程统一写 `GO` 再调 `BrokerDB(p)`，非 WAL 旧库与全新空库各 30 轮，断言全 0 报错且模式为 `'wal'`。 | `PYTHONPATH=src /Users/hft/Proj/mcp/.venv/bin/pytest -q tests/test_wal_init_concurrency.py`（未修代码上：① 10/10 必败；②③ 整体失败） |
| **T2** | S2（转绿） | 修改 `src/agent_broker/db.py`；补充 `tests/test_wal_init_concurrency.py` | 补 3 个测试：<br>① `test_wal_db_never_executes_journal_mode_write_on_init_read_write`：先建好 WAL 库，再用 `monkeypatch.setattr(db_mod.sqlite3, "connect", ...)` 挂载 `set_trace_callback`（必须包住 `sqlite3.connect` 而非仅包 `BrokerDB._connect` 返回后，才能覆盖 `_connect()` 内部），依次执行 `BrokerDB(p)`、`db.immediate()` 写、`db.readonly()` 读，断言 0 条语句匹配 `(?i)journal_mode\s*=`，且 `PRAGMA journal_mode;` 仅在初始化出现 1 次、读写均为 0 次。<br>② `test_wal_switch_retry_exhaustion_raises_operational_error_with_no_tables`：0 字节非 WAL 库上另一连接持续占 `BEGIN IMMEDIATE`，调 `BrokerDB(p)` 断言抛 `sqlite3.OperationalError`（`(exc.sqlite_errorcode & 0xFF) == sqlite3.SQLITE_BUSY`）；释放锁后查 `sqlite_master` 断言表集合为空、`PRAGMA journal_mode;` 仍为 `'delete'`。<br>③ `test_wal_switch_non_lock_error_and_non_wal_return_do_not_proceed`：因 `Connection.execute` 只读不可直接 monkeypatch，采用两种实测可行办法：(a) 对已建非 WAL 库 `os.chmod(p, 0o444)`（`finally` 恢复 `0o644`），断言 `BrokerDB(p)` 报 `SQLITE_READONLY`(8) 且 `time.sleep` 调用 0 次、无新增表；(b) `monkeypatch.setattr(BrokerDB, "_connect", ...)` 返回 `_ProxyConn` 包装真实连接，仅拦截 `PRAGMA journal_mode=WAL;` 返回 `("delete",)`，断言抛 `OperationalError`、`time.sleep` 调用 0 次且 `sqlite_master` 为空。 | 1. `PYTHONPATH=src /Users/hft/Proj/mcp/.venv/bin/pytest -q tests/test_wal_init_concurrency.py` 全过。<br>2. 原抖动用例连跑 200 次全过（直接可执行，自动清理临时目录并校验导入当前 worktree）：<br>`PYTHONPATH=src:. /Users/hft/Proj/mcp/.venv/bin/python -B -c 'import tempfile; from pathlib import Path; import agent_broker.db as d; from tests.test_token_status_migration import test_concurrent_init_on_legacy_db_never_duplicates_columns as f; assert Path(d.__file__).resolve().is_relative_to(Path("src").resolve()), d.__file__; exec("for _ in range(200):\n with tempfile.TemporaryDirectory() as td:\n  f(Path(td))")'` |
| **T3** | S3（双版本） | 补充 `tests/test_wal_init_concurrency.py` | 参照 `tests/test_plan_gate_rollback.py:25-94` 用 `PYTHONPATH` 加载 `NEW_SRC`（当前 worktree `src`）与 `OLD_SRC=/Users/hft/Proj/mcp/src`（`-B`、保留 `AGENT_BROKER_WORKER=1`，子进程与父进程均断言 `db_mod.__file__` 位于各自目标 `src` 下）；探测 `OLD_SRC` 的 `BrokerDB._connect` 源码确含 `PRAGMA journal_mode=WAL`（不存在或已含本修法时才 `pytest.skip`）。<br>① `test_dual_version_wal_db_old_continuous_rw_with_new_init_and_rw`：已是 WAL 的库上，旧版子进程建好 `BrokerDB(p)` 后打印 `READY` 并等 `START` 才开始计 `overlap_iters`，随后循环执行 `immediate()`（更新 `sequences`）+ `readonly()`（回读），在 `overlap_iters` 第一次达到 20 时打印一次 `OVERLAP_OK`（只打印这一次） 并继续循环直到收到 `STOP`（内置 10 s 总超时）。父进程收到 `READY` 后发 `START` 并记 `t0`，用新版持续循环 `BrokerDB(p)` + `immediate()` + `readonly()`，直到同时满足 `new_rounds >= 20`、`time.monotonic() - t0 >= 0.3` 且收到旧版 `OVERLAP_OK`（10 s 总超时）再发 `STOP`；断言旧版 `overlap_iters >= 20`、新版 `new_rounds >= 20`、重叠时长 `>= 0.3s`、两边 0 报错。<br>② `test_dual_version_non_wal_db_simultaneous_start`：10 轮非 WAL 旧库上管道 `READY`/`GO` 同步同时起跑 1 旧版 + 1 新版子进程调 `BrokerDB(p)`，断言新版 10/10 0 报错；记录旧版报错次数并写入验收报告（旧版同瞬起跑本就会报错，真实库已是 WAL 不会发生）。 | `PYTHONPATH=src /Users/hft/Proj/mcp/.venv/bin/pytest -q -s tests/test_wal_init_concurrency.py -k dual_version`（独立 worktree 内并入 `master` 前须确认 `2 passed, 0 skipped`） |
| **T4** | S4（回归） | 无代码改动 | 跑全套测试；点名跑两个切 `DELETE` 的现有测试；检查无新增锁与自查三问。 | 1. `PYTHONPATH=src /Users/hft/Proj/mcp/.venv/bin/pytest -q`<br>2. `PYTHONPATH=src /Users/hft/Proj/mcp/.venv/bin/pytest -q tests/test_plan_gate_compat.py -k "delete_mode or immediate_lock_wal" tests/test_plan_gate_hook.py -k "read_phase_lock or write_lock"`<br>3. `git diff -- src/` 确认无新增 `Lock`/`RLock`/`Semaphore`/`flock`/`lockf`/`fcntl`。 |

### 4. 测试稳定性与时间余量

- **S1(1)**：用 `threading.Event` 确认 `BEGIN IMMEDIATE` 已持锁再起跑，无 `sleep` 竞态；持锁 50 ms 对比最小重试总窗口 340 ms（**6.8× 余量**，期望 680 ms 为 **13.6×**），即便调度抖动到 150 ms 仍稳定通过。
- **S1(2) 进程并发**：4 个长驻子进程用管道 `READY`/`GO` 同步，每轮对齐误差 < 1 ms 且总耗时 < 1 s；子进程收尾设 15 s 超时（实际 < 0.5 s，**>30× 余量**）。
- **S2 重试耗尽**：实测约 0.7 s 报错（理论上限 1.02 s），不断言过紧的时间下限，仅可选断言 `< 5.0 s`（**~5× 余量**）。
- **S3(a) 重叠读写**：旧版收到 `START` 后才计数，排除冷启动提前跑完；父进程满足 `new_rounds >= 20`、`重叠时长 >= 0.3s` 且旧版报告 `OVERLAP_OK`（`overlap_iters >= 20`）才发 `STOP`，双端均设 10 s 总超时兜底（正常约 0.35 s 完成，**~28× 余量**），高低负载下都不抖动。

### 5. 对现有测试的影响（逐个排查）

全仓检索 `journal_mode`、`_connect`、`-wal`，没有任何现有测试在手工切 `DELETE` 后复用同一 `BrokerDB` 实例，所有现有测试均无需修改：
- `tests/test_plan_gate_hook.py:1051-1080`（`test_read_phase_lock_fail_opens_within_budget`）：建库后直连切 `DELETE` 并占 `BEGIN EXCLUSIVE`，仅调 `handle_hook`（不经 `BrokerDB`），之后不再复用 `svc.db` -> **不受影响**。
- `tests/test_plan_gate_compat.py:2252-2309`（`test_db_contention_read_phase_exclusive_lock_delete_mode_fails_open_within_budget`）：同上，切 `DELETE` 后仅调 `handle_hook` -> **不受影响**。
- `tests/test_plan_gate_compat.py:2311-2400`：校验初始化后为 `wal` -> **不受影响**（初始化仍切 WAL）。
- `tests/test_token_status_migration.py:106-114`：原抖动用例 -> **变为稳定通过**。
- `tests/test_token_status_migration.py:121-149`、`tests/test_mainchat_scan.py:737-770`：包裹 `_connect` 仅断言 DML 语句，未断言 `PRAGMA journal_mode=WAL;` -> **不受影响**。
- `tests/test_step_handoff.py:79,90`、`tests/test_rule_dict_preamble.py:158`：在已是 WAL 的库上调用 `svc.db._connect()` 做 `UPDATE turns` -> **不受影响**。
- `tests/test_plan_apply.py:1208-1240`、`tests/test_analytics_q1.py:373-397`、`tests/test_ro_sandbox.py:640-648`：均直接用 `sqlite3.connect` 或只读分析，不经 `BrokerDB` -> **不受影响**。

### 6. 回退办法、需使用者批准事项与不由子代理做的事

- **执行环境要求**：T1–T4 必须在基于合并后 `master` 创建的**独立 git worktree** 中执行，保持主仓 `/Users/hft/Proj/mcp` 处于未改动的 `master` 基线，以保证 T3 双版本对比真实运行且不跳过。
- **回退办法**：本次仅改 `src/agent_broker/db.py` 逻辑，不改表结构与文件格式；出现任何异常可直接 `git revert <commit>`（或提交前还原 `db.py`），已有库无副作用。
- **需使用者批准事项**：`git commit`、合并进 `master`、任何 `git push`，以及如需新增锁或将范围扩展到同类问题第 2、3 条。
- **不由子代理做的事**：将 `feat/principle-gates` 并入 `master`（执行 T1–T4 的前置步骤）；执行本改动的提交、合并或推送；操作正在使用的 `~/.local/state/agent-broker/state.db` 或向运行中进程发信号；修改本计划第 1 部分。

## 评审记录

第 1 部分审核第 1 轮（双路：MiniMax-M4 0 个 P0 / 0 个 P1 / 9 个 P2；Neon 0 个 P0 / 1 个 P1 / 3 个 P2）。两路都确认根因属实、方向成立、不违反原则快照；Neon 在临时库上独立复现了关键的几条，并模拟修法实测全新空库、非 WAL 旧库、已是 WAL 的库各 100 轮 0 次失败。

| 问题 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| S1 用 barrier 让几个线程同时起跑并不能稳定失败：实测现在的代码单轮只有 8%–23% 的概率失败，照这样写的测试多半在没修的代码上直接通过 | P1 | 接受 | S1 拆成两类：一类每次必定失败（另一连接占着写事务），一类轮数定死的多轮并发 |
| S2 没验证「已是 WAL 的库上不再执行切换」，没写要核对切换的返回值 | P2 | 接受 | S2 加 SQL 跟踪的判据；方向里写明核对返回值 |
| 缺两条约束：切换要在建表之前完成；切不成就报错退出，不在非 WAL 模式下继续 | P2 | 接受 | 写进方向 |
| S3 没覆盖最真实的情形：旧版持续读写的同时新版初始化 | P2 | 接受 | S3 拆成 (a)(b) |
| S3「写明即可」和「旧版本不出错」的关系要讲清 | P2 | 接受 | 写进 S3 的验收 |
| 「hook 静默放行」与代码不符；漏了 hook 的两处读写直连；行号没注明是哪个分支 | P2 | 接受 | 已更正 |
| 「先查」那一句在并发下安不安全没有依据 | P2 | 接受 | 方向里写明用 `PRAGMA journal_mode` 查询；第 2 部分单独测 |
| S4 应点名两个会把库切成 `DELETE` 的现有测试 | P2 | 接受 | 写进 S4 |
| 改完后运行中的进程不会自己把库切回 WAL | P2 | 接受 | 写进影响范围，不为此加代码 |

第 1 部分审核第 2 轮（单路 Neon；原任务续不上，新开的审核任务，另一路没有返回报告；这一轮审核方的环境不能建临时库，结论是对着代码和 SQLite 的行为判断的，没有实测）：0 个 P0 / 0 个 P1 / 2 个 P2，收敛。上一轮的 P1 确认已解决。

| 问题 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| S1 第 (1) 类测试占住库的办法要写明用 `BEGIN IMMEDIATE`，并用同步信号确认已经占住再起跑；写成裸 `BEGIN` 或 `BEGIN EXCLUSIVE` 的话旧代码上反而可能通过 | P2 | 接受 | 留给第 2 部分写明 |
| S2 的判据只写了成功的路；要补「重试用完报错、而且没有建表」这条失败的路的验收，并把 S1 第 (1) 类的重复次数定死 | P2 | 接受 | 留给第 2 部分写明 |

第 2 部分审核第 1 轮（单路 Neon，在临时库上独立实测了事实表里的几条 SQLite 行为）：0 个 P0 / 1 个 P1 / 3 个 P2。

| 问题 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| 测试里另起的子进程和 T2 的验收命令没有显式设 `PYTHONPATH`；这台机器的 `.venv` 固定指向主仓的 `src`，在别的工作副本里它们加载的是主仓旧代码，测的不是改过的代码 | P1 | 接受 | 所有子进程显式设 `PYTHONPATH` 并断言加载到的文件在被测的 `src` 下；验收命令改成可直接执行的写法 |
| 判断要不要重试只看错误文字 | P2 | 接受 | 优先用 `sqlite_errorcode`，取不到才看文字 |
| 新旧两版同时读写的测试「旧版至少 20 次」余量太紧 | P2 | 接受 | 改成明确的重叠判据和总超时 |
| 没写明要在独立工作副本里做；`Connection.execute` 是只读属性，不能直接替换来模拟报错 | P2 | 接受 | 已写明；模拟办法换成可行的 |

第 2 部分审核第 2 轮（单路 Neon，实测了只读文件的测法）：0 个 P0 / 0 个 P1 / 2 个 P2，收敛。上一轮的 P1 确认已解决，六条验收命令和所有起子进程的地方都带了 `PYTHONPATH`。

| 问题 | 分级 | 接受或拒绝 | 应对或理由 |
|---|---|---|---|
| T2 的 200 次验收命令里 `\n` 被展开成了真的换行，表格断行，原样复制执行会报语法错误 | P2 | 接受 | 已改回一行（是主会话把草稿放进文件时带进来的，不是起草方写错） |
| `_ProxyConn` 没注明用 `__getattr__` 把别的方法原样转给真连接；`OVERLAP_OK` 没写只打印一次 | P2 | 接受 | 后一条已改；前一条实现时照做：包装对象只拦切换那一句，其余属性用 `__getattr__` 转给真连接 |

## 实现记录（实现任务 `t-6621383ad4`，T1–T4）

- 改动：`src/agent_broker/db.py`（加 25 行、删 1 行：`_connect()` 去掉切换语句，新增只在初始化时、建表之前调用的 `_ensure_wal_mode`）；新增 `tests/test_wal_init_concurrency.py`（8 个测试）。没有新增锁。
- T1：三个测试在改之前的代码上失败（另一连接占着写事务时初始化 10 轮里 10 轮失败，整个测试连跑 3 遍都失败；线程并发 60 轮里 5 轮失败；进程并发 60 轮里 35 轮失败）。
- T2：改之前跟踪到已是 WAL 的库上执行了 3 次切换语句，改之后 0 次；原来那个时过时不过的测试连跑 200 次全过。
- T3：已是 WAL 的库上旧版持续读写、新版同时初始化并读写，连跑 5 遍两边 0 报错；非 WAL 的库上新旧同时起跑，新版 50 轮 0 报错，旧版 50 轮里报错 2 次（旧版自身的问题）。
- T4：主会话环境对着隔离工作区的代码连跑 2 遍全套，都是 820 通过、16 跳过、0 失败；新测试文件连跑 3 遍都是 8 个全过。
- 和计划不一样的地方：重试用完的那个测试多加了一条断言（确实休眠了 12 次）。
- 合入之后 T3 的两组测试会自动跳过（主仓不再是旧版）。工具拦截计划的 15 个新旧对比测试也是同样的情况。要让这类测试一直有用，需要一份固定的上一版代码来对比，不在这份计划里。
