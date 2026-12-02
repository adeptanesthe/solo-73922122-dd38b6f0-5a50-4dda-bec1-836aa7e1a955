"""SQLite 连接与建表。

金额/净值的存储单位（全部为整数，杜绝浮点误差）：
- 净值、调价额单位：0.01 分（即 0.0001 元），字段名 *_nav / adjustment，下称 micro
- 确认金额单位：分（0.01 元），字段名 amount_cents
- 原始总款留痕：raw_micros = 份额 × 单位净值（micro），用于核对四舍五入
"""
import os
import sqlite3

DEFAULT_DB_PATH = os.environ.get("SWING_DB_PATH", "/data/swing.db")

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS days (
    day_id           INTEGER PRIMARY KEY AUTOINCREMENT,
    day_date         TEXT NOT NULL UNIQUE,
    status           TEXT NOT NULL CHECK (status IN ('open', 'closed', 'confirmed')),
    base_nav         INTEGER,           -- 基础净值，单位 0.01 分
    adjustment       INTEGER,           -- 每份调价额，单位 0.01 分
    threshold        INTEGER,           -- 净份额门槛，正整数
    final_nav        INTEGER,           -- 出单统一净值，单位 0.01 分
    swing_direction  TEXT,              -- 'up' / 'down' / NULL(未达门槛)
    net_sub_shares   INTEGER,           -- 净申购份额（可为负），出单时落账
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS orders (
    order_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no    TEXT NOT NULL UNIQUE,   -- 数字单号，全局唯一
    day_id      INTEGER NOT NULL REFERENCES days(day_id),
    kind        TEXT NOT NULL CHECK (kind IN ('sub', 'red')),
    shares      INTEGER NOT NULL CHECK (shares > 0),
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS confirmations (
    order_id       INTEGER PRIMARY KEY REFERENCES orders(order_id),
    day_id         INTEGER NOT NULL REFERENCES days(day_id),
    final_nav      INTEGER NOT NULL,
    amount_cents   INTEGER NOT NULL,
    raw_micros     INTEGER NOT NULL,    -- 份额×净值（0.01 分），留痕
    confirmed_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_day ON orders(day_id);
CREATE INDEX IF NOT EXISTS idx_conf_day ON confirmations(day_id);
"""


def connect(db_path: str = DEFAULT_DB_PATH) -> sqlite3.Connection:
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    # 出单分单的临时排序/落盘工作区一律使用本地临时盘（temp_store=FILE），
    # 大批量尾数排名通过 TEMP 表 + ORDER BY ... LIMIT 在 SQLite 内完成，
    # Python 进程只持有分批游标，额外工作内存不随当日笔数增长。
    conn.execute("PRAGMA temp_store = 1")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()
