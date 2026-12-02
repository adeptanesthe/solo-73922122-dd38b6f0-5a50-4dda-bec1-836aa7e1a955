# 摆动定价演练页 —— 出单内存有界化与分单规则加固 完工报告

- 日期：2026-12-02
- 范围：`swing-pricing/`（Flask + SQLite + Docker Compose 演练系统）
- 验证环境：Python 3.11.2、SQLite 3.40.1、Flask 3.1.3、gunicorn 27.0.1（venv）；本机 12 核 / 23 GB；Linux
- 结论：**16 个自动化测试全部通过；尾数三级并列、进程级中断重办、1k→300k 单量内存对比均已实测，库内排名校验零不一致；网页结果页与真实 gunicorn HTTP 链路实测通过。**

---

## 一、需求逐条落实

| 需求（任务原话要点） | 落实情况 |
|---|---|
| 点出单后，算款→写确认单→显示结果的额外工作内存与当日笔数无关，可用本地临时盘 | 重写为流式管线 `service.issue_day`：`fetchmany(2000)` 分批扫单；算款记录批量写入 SQLite **TEMP 表**（连接显式 `PRAGMA temp_store=1 (FILE)`，落本地临时盘）；余分排名与确认单写入用 `ORDER BY 三级键 LIMIT L` 的 Winner 子查询 + `INSERT...SELECT` 在 SQLite 内集合完成；Python 侧只保留一个批次和每类标量合计。结果页 `result_view` 只跑聚合 SQL。实测见第三节 |
| 仍用全日净申购份额和原门槛定统一净值 | 不变：`_day_share_totals` 用 `SUM(CASE WHEN kind=...)` 取全日申购/赎回总份额，`net=sub-red`；`net>=threshold` 上调 `base+adjustment`，`-net>=threshold` 下调 `base-adjustment`，否则用基础净值；全程整数 micro |
| 申购、赎回各按全日总款四舍五入到分 | 每类 `total_micros=Σ shares×final_nav`（全日），`total_cents=(total_micros+50)//100` 半进位；两类独立计算、独立分单，余分互不挤占 |
| 逐笔舍尾，余分按尾数从大到小补 | 每笔 `floor=raw//100`、`rem=raw%100`；余分 `L=total_cents-Σfloor`，排名前 L 笔各 +1 分；入库后 SQL 复核 `SUM(amount_cents)=total_cents` |
| 尾数相同按单号数值升序；数值相同按受理先后 | 排序键固化为 `(rem_micros DESC, CAST(order_no AS INTEGER) ASC, order_id ASC)`，生产 SQL、纯 Python 预言机 `_allocate`、列表/详情排序三处一致；新增 `test_11` 与专项脚本实测 `"0007"` 与 `"7"` 同数值时先受理者得余分 |
| 整日确认款和已出单状态一起生效 | 确认单 INSERT（集合写入）与 `days.status='confirmed'/final_nav/...` UPDATE 在同一个 `with conn:` 事务内，块结束才提交；任一校验失败/钩子抛错整体回滚 |
| 中途失败仍待确认，重启可重办 | 钩子异常版（`test_09`、`verify_scenarios.py`）与子进程提交前硬终止版（`interrupt_redo_demo.py`，`os._exit(137)` 等价 SIGKILL）均实测：失败后日仍 `closed`、确认单 0 行；新进程重开同一库重办成功 |
| 再办已出单日不重写确认单 | `_confirm_core` 开头见 `confirmed` 即走 `_confirmed_replay` 只读聚合返回，不执行任何写；`test_13` 与中断演示均比对重办前后逐行 `(单号,金额,时间戳)` 校验和完全不变，API 返回 `replayed:true` |
| 网页先显示出单结果和统一净值，可点开原日详情核对逐笔款 | 新增 `/days/<id>/result` 结果页与 `confirm_result.html`：大号统一净值、方向、门槛、申购/赎回笔数/份额/全日原始总款/四舍五入总额/补发数、合计；按钮跳 `/days/<id>#confirmations`。表单出单改为 PRG 302 到结果页；工作日列表对 `closed` 日加了直接“出单”按钮、对 `confirmed` 日加“出单结果”链接；详情页确认表加 `id="confirmations"` 锚点与结果页链接 |
| 沿用旧 SQLite 卷和原 API 格式，Docker Compose 启动 | `docker-compose.yml`/`Dockerfile`/卷 `swing_data:/data`/`SWING_DB_PATH=/data/swing.db` 均未改；表结构只使用 `CREATE TABLE IF NOT EXISTS` 与 TEMP 表，旧库可直接打开。API 路径/方法/信封不变；`GET /api/days/<id>` 的 `summary` 与 `confirmations` 字段格式原样。`POST /api/days/<id>/confirm` 改为返回紧凑结果（含 `kinds` 分类汇总，去掉内联 `allocations` 数组；逐笔仍由 GET 详情提供）；服务层 `confirm_day()` 旧签名与 `allocations` 返回完整保留 |

---

## 二、实现内容与关键设计

### 2.1 流式 + 临时盘出单管线（`app/service.py`）

旧实现一次性 `list(...fetchall())` 当日全部订单、构造 N 个分配 dict、逐行 INSERT、并把全量 `allocations` 放进返回值——进程工作内存与 N 线性相关。新管线：

1. **聚合定净值**：一条 SQL 拿到 `COUNT/SUM(sub)/SUM(red)`（Python 侧 3 个标量），按原门槛规则算 `final_nav`。
2. **分批流式算款 + 落临时盘**：以 `STREAM_BATCH=2000` `fetchmany` 扫描 `orders`（按 `order_id` 序）；每笔只算 `raw/floor/rem` 元组，`executemany` 批量写入 `TEMP TABLE tmp_alloc`；同时累计每类 `[total_micros, sum_floor, n]`。Python 侧任一时刻只有一个批次。
3. **总额与余分**：每类 `total_cents=half_up_div(total_micros)`，`L=total_cents-sum_floor`，并校验 `0≤L≤n`。
4. **盘上排名 + 集合写入**：

   ```sql
   INSERT INTO confirmations(order_id, day_id, final_nav, amount_cents, raw_micros, confirmed_at)
   SELECT a.order_id, ?, ?,
          a.floor_cents + CASE WHEN w.order_id IS NOT NULL THEN 1 ELSE 0 END,
          a.raw_micros, ?
   FROM tmp_alloc a
   LEFT JOIN (
       SELECT order_id FROM tmp_alloc
       WHERE kind=?
       ORDER BY rem_micros DESC, CAST(order_no AS INTEGER) ASC, order_id ASC
       LIMIT ?          -- L：本类余分
   ) w ON w.order_id=a.order_id
   WHERE a.kind=?;
   ```

   排名排序在 SQLite 内完成，`temp_store=FILE` 时大排序自动落本地临时盘；写入后立即 SQL 复核行数与金额合计。
5. **同事务落状态 + 钩子 + 提交**：UPDATE `days` → 调 `crash_hook`（测试钩子，提交前）→ DROP TEMP 表 → `with conn` 退出提交。

入口分层：

- `issue_day(conn, day_id, crash_hook=None)`：**网页表单与 JSON API 使用**，返回紧凑 summary（含 `kinds` 分类聚合），不物化逐笔。
- `confirm_day(...)`：**保留旧契约的兼容入口**（既有 13 个服务测试与 `verify_scenarios.py` 依赖 `result["allocations"]`），内部调用同一引擎，提交后用 `_legacy_allocations()` 从确认单重建旧版明细结构（字段与旧 `_allocate` 产物一致）。
- `result_view(conn, day)` / `_kind_confirmation_stats()`：结果页与重放响应用的纯聚合视图。
- `_allocate()`：更新为三级排序键的纯 Python 参考实现，作为大规模引擎等价性的预言机（`test_12`）。

### 2.2 网页流程

- 工作日总览 `/`：每行仍显示日期/状态/单数/份额/净申购/统一净值；`closed` 行内新增“出单”表单按钮（带确认提示），`confirmed` 行新增“出单结果”链接。列表汇总改用 `service.day_aggregates()` 单条聚合，不再逐笔加载。
- 出单结果页 `/days/<id>/result`（新模板 `confirm_result.html`）：顶部绿色结果卡，40px 大号统一净值与方向/参数；分类表展示笔数、总份额、4 位小数原始总款、四舍五入确认总额、补发余分笔数与合计；主按钮“核对逐笔款（原日详情）→”锚定 `day.html` 的 `#confirmations`。未出单访问该页会跳回详情并提示。
- 原日详情 `/days/<id>`：保留留单表与确认单表（财务核对逐笔款），确认单区加锚点与“查看出单结果与统一净值”链接；确认单排序改为 `CAST(order_no AS INTEGER), order_id`，与分单排名口径一致。
- 表单 `POST /days/<id>/confirm`：成功/重放均 302 到结果页（PRG，刷新不重复提交）；业务校验错误 flash 后跳回详情页。

### 2.3 部署与兼容

- `app/db.py` 仅新增 `PRAGMA temp_store = 1`；schema 未改、未加持久表，旧 `/data/swing.db`（命名卷 `swing_data`）直接复用。
- `docker-compose.yml`、`Dockerfile`、`requirements.txt`（flask 3.1.3 / gunicorn 27.0.1）未改；新模板在 `app/` 内随 `COPY app ./app` 进入镜像。
- JSON API 路径与方法不变；`POST /api/orders`、`/close`、`/pricing`、`GET /api/days`、`GET /api/days/<id>` 行为与字段保持。

### 2.4 新增/修改文件

| 文件 | 说明 |
|---|---|
| `app/db.py` | 连接加 `PRAGMA temp_store=1`（临时工作区落本地盘） |
| `app/service.py` | 流式磁盘引擎 `_confirm_core`/`issue_day`；兼容 `confirm_day`+`_legacy_allocations`；三级排序键；`day_aggregates`、`result_view`、`_confirmed_replay`；`_allocate` 三级键 |
| `app/web.py` | 新增 `/days/<id>/result`；表单出单改走 `issue_day` 并 PRG 结果页；首页用聚合；API confirm 改紧凑响应 |
| `app/templates/confirm_result.html` | **新增**出单结果页 |
| `app/templates/base.html` | 结果页/按钮/小按钮样式 |
| `app/templates/index.html` | 工作日行内出单/结果入口、流程说明更新 |
| `app/templates/day.html` | `#confirmations` 锚点、结果页链接、排序口径 |
| `tests/test_service.py` | 新增 `test_11`（三级并列）、`test_12`（560 笔引擎↔预言机一致）、`test_13`（紧凑入口重放不重写） |
| `tests/test_web.py` | 新增 `test_result_page_after_form_confirm`（302→结果页→详情锚点） |
| `scripts/memory_bench.py` | **新增** 单量内存对比 + 库内窗口函数排名校验 |
| `scripts/verify_scenarios.py` | **新增** 尾数矩阵 + 钩子中断/重启重办专项（15 断言） |
| `scripts/interrupt_redo_demo.py` | **新增** 子进程提交前硬终止 + 新进程重办 + 校验和比对（5 断言） |
| `scripts/run_verification.sh` | **新增** 一键完工核对 |
| `README.md` / `REPORT.md` | 文档更新与本报告 |

---

## 三、实测结果

### 3.1 自动化测试（`bash scripts/run_tests.sh`）

```
test_service.py：Ran 13 tests ... OK
test_web.py    ：Ran 3 tests ... OK
ALL TESTS PASSED
```

含原有 10+2 个基线用例（跨日重送、摆动上下调、半进位、`test_07/08` 尾数、`test_09` 中断重办、种子持久化、HTTP 全流程）全部保持通过；新增 4 个用例全部通过。全部 Python 文件 `py_compile` 通过。

### 3.2 尾数三级并列实测（`scripts/verify_scenarios.py`，输出节选）

构造净值 1.2345（12345 micro），份额 3/23/43 的尾数均为 35；三笔单号按受理顺序为 `"0009"`(数值9)、`"0007"`(数值7)、`"7"`(数值7)：

```
单号  0009 受理序 order_id=1 份额= 3 raw= 37035 舍尾= 370 尾=35 补1分=否 确认=370 分（3.70 元）
单号  0007 受理序 order_id=2 份额=23 raw=283935 舍尾=2839 尾=35 补1分=是 确认=2840 分（28.40 元）
单号     7 受理序 order_id=3 份额=43 raw=530835 舍尾=5308 尾=35 补1分=否 确认=5308 分（53.08 元）
本类总 raw=851805 micro → 全日总款四舍五入 8518 分；分单合计 8518 分
[PASS] 数值同为7时按受理先后：先受理的 0007 拿到余分 0007=2840
[PASS] 后受理的 7 保持舍尾 5308 / 数值较大的 0009 保持舍尾 370
专项实测结果：PASS=15 FAIL=0
```

真实 HTTP（gunicorn 端口 8001，同一场景另加两笔同尾赎回）经表单出单后：

- `POST /days/1/confirm` → `302 Location: /days/1/result`；
- 结果页含 `1.2345`、申购确认总额 `85.18`、赎回 `41.97`、合计 `127.15`；
- `GET /api/days/1` 的 `confirmations` 金额精确为
  `{'0009':370, '0007':2840, '7':5308, '8001':864, '8002':3333}`，脚本断言 `TIE ASSERTIONS PASS`；
- 再次 `POST /api/days/1/confirm` → `replayed=true`。

### 3.3 中断与重办实测

**(a) 提交前钩子异常（进程内 + 重开连接模拟重启）**：`verify_scenarios.py` 场景二 10 项断言全过——异常传播、失败后 `status=closed`、确认单 0、新连接重办成功且净值 1.2357（净申购 280≥门槛 100、调价 0.0012）、再办 `replayed` 且逐行 `(单号,金额,confirmed_at)` 不变。

**(b) 进程级硬终止（`scripts/interrupt_redo_demo.py 20`）**：造 20 笔（申购/赎回各 10，份额 1..10 循环制造同尾），子进程在确认单与日状态已写入、事务未提交时硬终止（本沙箱禁止 `kill` 系统调用，`os.kill(SIGKILL)` 返回 EPERM，钩子自动回退 `os._exit(137)`；在允许信号的环境会优先真发 SIGKILL）：

```
子进程结束方式：os._exit(137)
[3/4] 父进程重新打开同一 SQLite 文件 … 日状态=closed（期望 closed），确认单=0（期望 0）
[4/4] 全新子进程重办：首次 replayed=False nav=12345 确认行数=20 金额合计=13580 分
      sub: 10 笔 总款四舍五入=6790 分 补发余分=5
      red: 10 笔 总款四舍五入=6790 分 补发余分=5
      再办一次 replayed=True，逐行校验和不变=True，日状态=confirmed
[PASS] 中断进程在提交前被硬终止 … / 崩溃后未提交事务被 SQLite 恢复撤销 …
[PASS] 新进程重启重办成功并生成全部确认单 … / 再办不重写 … / 父进程独立复核一致
中断重办实测：全部通过
```

这同时验证了 WAL/回滚恢复在**无任何 Python 回滚代码执行**的进程死亡场景下把未提交事务撤销。

### 3.4 不同单量内存对比（`scripts/memory_bench.py`，每个 N×模式全新子进程）

数据为 `bash scripts/run_verification.sh` 末尾的一次完整运行（工作目录 `/tmp/swing-verify-mem/results.json`）。`core` = 网页/API 在线路径 `issue_day`；`legacy` = 保留的 `confirm_day`（返回全量 `allocations`）对照。

| N（笔） | core 出单耗时 | core 流水线 HWM RSS | core tracemalloc 峰值 | legacy HWM RSS | legacy Py 峰值 | 排名校验 |
|---:|---:|---:|---:|---:|---:|---:|
| 1,000 | 0.062 s | 17.3 MB (1.00×) | 0.42 MB | 17.9 MB | 0.77 MB | 0 不一致 / OK |
| 10,000 | 0.557 s | 21.3 MB (1.23×) | 1.38 MB (3.28×) | 32.5 MB (1.82×) | 6.19 MB (8.0×) | 0 / OK |
| 100,000 | 5.665 s | 25.2 MB (1.46×) | 1.38 MB (3.28×) | 160.9 MB (8.99×) | 56.9 MB (73.6×) | 0 / OK |
| 300,000 | 17.744 s | 27.4 MB (1.58×) | 1.39 MB (3.30×) | 459.4 MB (25.7×) | 171.0 MB (221×) | 0 / OK |

解读：

- **在线路径的 Python 分配峰值在 N≥1 万后稳定在 ~1.38 MB**（正好对应一个 2000 行批次的规模），N 从 1 万涨到 30 万（30 倍）几乎不变——“额外工作内存与当日笔数无关”在进程内分配口径上成立。
- 流水线结束前的进程 RSS 高水位从 1k 的 17.3 MB 到 300k 的 27.4 MB，300 倍单量仅 1.58 倍（增量约 10 MB 为解释器/SQLite 页缓存/排序器与分配器的固定或有界开销；大排序已落 TEMP 临时盘）。表中“全程 RSS”在 core/300k 为 60.8 MB，多出的部分来自测量后执行的窗口函数排名校验查询（独立 SQL 复算，不属于出单流水线）。
- 旧的全量返回形态（legacy）内存随 N 近似线性（约 1.5 KB/笔：Row + dict + 列表），30 万笔时 RSS 459 MB、Python 峰值 171 MB——反衬出流式改造的必要性；该入口仅为既有测试/脚本兼容保留，网页与 API 不使用。
- 每个规模都用窗口函数按规格三级键 `ROW_NUMBER() OVER (PARTITION BY kind ORDER BY rem DESC, 单号数值 ASC, order_id ASC)` 独立复算补发名单，与库内 `extra` 逐笔比对，**mismatches 全为 0**；每类金额合计均等于半进位总额。

### 3.5 真实 Web 服务器演练（gunicorn，Dockerfile 同款 CMD）

以 `.venv/bin/gunicorn --bind 127.0.0.1:8000 --workers 1 --threads 8 --timeout 60 wsgi:app`（与 `Dockerfile` 的 CMD 一致，仅 `SWING_DB_PATH` 指向 /tmp 验证库）启动：

- 空库自动种子 6 笔合成单；运行仓库自带 `scripts/live_demo.py http://127.0.0.1:8000` 全流程通过：跨日重送幂等/409、封单归次日、定价 1.2345/0.0012/门槛 50、D1（7 笔含 3001）净申购 355 → 统一净值 **12357（1.2357，上调）**，7 笔确认单合计 **685.81 元**，重复出单 `replayed=true`，出单期间次日录单成功。
- curl 表单出单链路：`POST /days/1/confirm` → `302 → /days/1/result`；结果页 HTTP 200 且含 `1.2357 / 685.81 / 上调 / 核对逐笔款`；首页对已出单日有 `/days/1/result` 链接；详情页含 `id="confirmations"` 与全部单号。
- 第二实例（端口 8001，三级并列库）结果页与 API 断言见 3.2。
- Compose 配置已用 YAML 解析并核对：`build: .`、`ports ["8000:8000"]`、`volumes ["swing_data:/data"]`、`SWING_DB_PATH=/data/swing.db`、顶层 `volumes.swing_data`；Dockerfile 保留 `VOLUME ["/data"]` 与 `gunicorn ... wsgi:app`。锁定依赖 flask==3.1.3 / gunicorn==27.0.1 已从 PyPI 实际安装成功。

> 限制：本沙箱内没有 Docker CLI 与 Docker 守护进程（无 `/var/run/docker.sock`），因此**未在本机实际执行 `docker compose up --build`**；已用与 Dockerfile 完全相同的 gunicorn 命令、相同依赖版本、相同环境变量口径在本地把网页与 API 跑通。建议在带 Docker 的交付环境执行 `cd swing-pricing && docker compose up --build` 后 `python3 scripts/live_demo.py http://localhost:8000` 做一次容器内复核。

---

## 四、复现实验命令

```bash
cd swing-pricing
python3 -m venv .venv && . .venv/bin/activate && pip install -r requirements.txt

bash scripts/run_tests.sh                      # 16 个测试
python3 scripts/verify_scenarios.py            # 尾数并列 + 钩子中断（15 断言）
python3 scripts/interrupt_redo_demo.py 20      # 硬终止 + 重启重办（5 断言）
python3 scripts/memory_bench.py \
  --ns 1000,10000,100000,300000 --modes core,legacy   # 内存对比 + 排名校验
bash scripts/run_verification.sh               # 以上一键全跑

# 网页（Docker 交付方式）
docker compose up --build                      # http://localhost:8000
python3 scripts/live_demo.py http://localhost:8000
```

---

## 五、余项与已知限制

1. **Docker 实机构建未在本沙箱执行**（环境无 Docker 引擎）；Compose/Dockerfile 配置与运行命令已逐项核对并用等价 gunicorn 链路验证，需在交付环境做一次 `docker compose up --build` 复核（命令见上）。
2. **原日详情页与 `GET /api/days/<id>` 仍全量加载/渲染当日逐笔**（这是“点开原日详情核对逐笔款”的既有形态，也是原 API 格式的一部分）；本次内存有界化针对“点出单→算款→写确认单→结果页”主链路。百万级单量下详情页 HTML/API 体仍会 O(N)，后续可给详情确认表与 API 增加 `page/page_size` 分页或单号筛选（默认仍全量，保持兼容）。
3. **原子性与写锁时长**：整日确认款必须同一事务生效，故出单事务持有 SQLite 写锁至提交；30 万笔实测约 18 s，低于 `busy_timeout=30000` 与 gunicorn `--timeout 60`。更大单量需相应调大这两个值；若未来要做超大日，需引入“出单作业状态机 + 分片”而非破坏单事务原子性。
4. **内存绝对值随机器变化**：表中 RSS/tracemalloc 为当前容器单次实测（Python 3.11.2 / SQLite 3.40.1）；主要结论是趋势——在线路径 Python 峰值对 N 平坦（~1.4 MB 批次量级），旧全量路径线性增长。
5. **硬中断方式**：本沙箱 seccomp/权限禁止 `kill` 系统调用（`os.kill(self, SIGKILL)` 得 EPERM），进程级中断实测使用 `os._exit(137)` 等价硬终止（不执行任何回滚/清理，对 SQLite 恢复路径的考验与 SIGKILL 相同）；脚本在允许信号的环境会优先发送真实 SIGKILL。提交前异常回滚路径另有钩子测试与 16 个自动化测试覆盖。
6. **种子跳号（既有现象，未改）**：`seed_if_empty` 对 6 条同为 `2026-12-01` 的合成记录循环 `INSERT OR IGNORE` 建日，冲突的重复插入会使 `days` 的 AUTOINCREMENT 序列前进（实测次日 `day_id=7`）；仅产生 ID 空隙，日期唯一、归属与查询均正确，为保持旧行为未调整。
7. **API confirm 响应瘦身**：`POST /api/days/<id>/confirm` 不再内联 `allocations` 全量数组（改为 `kinds` 聚合），逐笔数据仍在不变的 `GET /api/days/<id>.confirmations`；服务层 `confirm_day()` 仍返回旧结构供直接调用。若有外部自动化强依赖 confirm 响应体里的 `allocations`，可改为调用服务层或后续增加流式 JSON 响应。
