# 单只基金摆动定价演练页（Flask + SQLite）

柜台留单、封单跨日、财务定价、摆动出单与四舍五入分单的完整演练系统，全部状态由
SQLite 留痕，可中断重办、可重启恢复。

## 一、业务规则实现

| 需求点 | 实现方式 |
|---|---|
| 数字单号、正整数份额 | 单号只接受纯数字（字符串存储，保留前导零）；份额 `isdigit` 且 > 0 |
| 封单后新申请归次日 | 封单自动建次日开放日；录单永远落当前唯一 `open` 日 |
| 同号同内容重送只算原日一笔 | 单号全局唯一；重复且 `kind/shares` 相同 → 返回原记录、不新增 |
| 同号改内容退回 | `kind` 或 `shares` 不一致 → 409 `Rejected`，库内原记录不动 |
| 封单后财务录基础净值/调价额/门槛 | 仅 `closed` 状态可录；开放日拒录、已出单锁定 |
| 摆动定价 | 净申购 ≥ 门槛 → 净值上调；净赎回 ≥ 门槛 → 下调；均未达 → 用基础净值 |
| 净值/调价额精确到 0.01 分、定价为正 | 内部以 **0.01 分（1e-4 元）整数** 存储；输入最多 4 位小数；保存时校验 `基础净值 > 调价额`，出单前再校验统一净值 > 0 |
| 四舍五入到分 | 申购、赎回**各自**按本类全日总款半进位 `(raw+50)//100` |
| 逐单舍尾 + 余分三级排序 | 先各单 `raw//100` 舍尾；余分按 `(尾数降序, 单号数值升序, 受理先后 order_id 升序)` 取前 L 笔各补 1 分；分配总额断言等于四舍五入总额。前导零单号（如 `"0007"` 与 `"7"`）数值相同按受理先后 |
| 出单内存与笔数无关 | 在线出单走 `service.issue_day`：`fetchmany(2000)` 流式扫描，逐笔算款批量写入 SQLite TEMP 表（`PRAGMA temp_store=FILE`，落本地临时盘），排名与确认单写入用 `ORDER BY 三级键 LIMIT L` + `INSERT...SELECT` 集合完成；Python 侧不保留全量单据/分配列表，结果页只查聚合。30 万笔实测 Python 分配峰值稳定在 ~1.4 MB |
| 出单结果页 | 表单出单后 PRG 到 `/days/<id>/result`：先展示出单结果与统一净值、申购/赎回分类总额与补发数，再点“核对逐笔款”跳原日详情 `#confirmations` |
| 出单期间受理次日单、查询当日单 | 录单/查询不依赖当日状态；SQLite WAL，写确认事务中并发读不阻塞 |
| 同日确认单一起可查 | 确认单与日状态在**同一事务**写入并提交，提交前外部不可见 |
| 中断未生效可重办、已生效照旧 | 单事务原子性：异常整体回滚（日仍 `closed`、无确认单）；重放时若已 `confirmed` 直接只读返回照旧、不重复写；进程被硬终止后 SQLite 恢复未提交事务，新进程可重办 |
| 重启可重办 | 全部状态在 SQLite（命名卷 `/data`）；新进程打开同一库即可续办 |
| 内置合成单据 | 空库自动写入 2026-12-01 的 4 笔申购（100/120/80/55 份）+ 2 笔赎回（60/40 份） |

### 金额单位约定（杜绝浮点）

- 净值、调价额：`micro`，1 micro = 0.01 分 = 0.0001 元（如 1.2345 元 = 12345）
- 确认金额：`cents`，1 cent = 0.01 元
- 留痕字段 `raw_micros = 份额 × 统一净值`，页面展示 4 位小数原始总款便于核对

## 二、目录结构

```
swing-pricing/
├── app/
│   ├── __init__.py
│   ├── db.py            # SQLite 连接、WAL、temp_store=FILE、建表
│   ├── service.py       # 领域逻辑（留单/封单/定价/流式分单/确认/种子数据）
│   ├── web.py           # Flask：HTML 表单 + JSON API
│   └── templates/       # base/index/day/confirm_result 四个页面
├── tests/
│   ├── test_service.py  # 13 个服务层用例（含三级并列、流式引擎↔纯算预言机、中断重办）
│   └── test_web.py      # 3 个 HTTP 端到端用例（含出单结果页 PRG）
├── scripts/
│   ├── run_tests.sh          # 跑全部 unittest
│   ├── run_verification.sh   # 一键：测试 + 尾数并列 + 中断重办 + 内存对比
│   ├── verify_scenarios.py   # 尾数三级并列 + 钩子中断/重启重办专项实测
│   ├── interrupt_redo_demo.py# 子进程提交前硬终止 + 新进程重办实测
│   ├── memory_bench.py       # 不同单量 N 的 RSS/tracemalloc 内存对比 + 库内排名校验
│   └── live_demo.py          # 对运行中的站点打真实 HTTP 的演练脚本
├── REPORT.md            # 本次改动的实现内容、实测结果与余项
├── wsgi.py
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
└── .dockerignore
```

## 三、启动

### Docker Compose（交付方式）

```bash
cd swing-pricing
docker compose up --build
# 浏览器打开 http://localhost:8000
```

数据库在命名卷 `swing_data` 的 `/data/swing.db`，`docker compose down` 不删卷即保留全部单据。

### 本地直接运行（无需 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
SWING_DB_PATH=./swing.db python wsgi.py        # 开发服务器
# 或 gunicorn -b 0.0.0.0:8000 --workers 1 --threads 8 wsgi:app
```

## 四、JSON API（自动化演练用）

| 方法/路径 | 作用 |
|---|---|
| `POST /api/orders` | `{order_no, kind: sub|red, shares}` 录单；重复幂等 200，改内容 409 |
| `GET  /api/days` | 全部工作日及汇总 |
| `GET  /api/days/<id>` | 当日留单、定价、确认单 |
| `POST /api/days/<id>/close` | 封单并自动建次日 |
| `POST /api/days/<id>/pricing` | `{base_nav, adjustment, threshold}` |
| `POST /api/days/<id>/confirm` | 出单；紧凑响应 `{ok, day_id, replayed, final_nav, direction, net_sub, kinds{...}}`；已出单再调返回 `replayed:true`。逐笔款用 `GET /api/days/<id>` 的 `confirmations`（字段格式不变）；服务层兼容入口 `service.confirm_day()` 仍返回旧版 `allocations` 全量明细 |

实机演练：`python3 scripts/live_demo.py http://localhost:8000`

## 五、测试与完工核对

```bash
bash scripts/run_tests.sh          # 13 个服务用例 + 3 个 HTTP 用例
bash scripts/run_verification.sh   # 再加专项实测与内存对比（见 REPORT.md）
```

- `test_03` 跨日重送：封单归次日、同号幂等、改内容退回
- `test_07/08` 尾数并列：净值 1.2345 下份额 3 与 23 尾数同为 35，余分归单号小者；申购/赎回各自分单
- `test_09` 出单中断：提交前注入异常 → 回滚无确认单 → 重开连接（模拟重启）重办成功 → 再办不重复
- `test_11` 三级并列：`"0009"/"0007"/"7"` 同尾 35、单号数值 `9/7/7`，数值相同的 `"0007"` 与 `"7"` 按受理先后，余分归先受理的 `"0007"`
- `test_12` 流式引擎（560 笔、大量同尾）与纯 Python `_allocate` 预言机逐笔一致；`test_13` 紧凑 `issue_day` 重放不重写
- `scripts/verify_scenarios.py`：上述三级并列与钩子中断的带输出实测（15 项断言全过）
- `scripts/interrupt_redo_demo.py`：子进程在提交前硬终止（SIGKILL，沙箱下等价 `os._exit(137)`）→ SQLite 恢复 → 新进程重办 → 再办校验和不变
- `scripts/memory_bench.py`：N=1k/10k/100k/300k 全新子进程测 RSS/tracemalloc，并用窗口函数独立复核排名零不一致
