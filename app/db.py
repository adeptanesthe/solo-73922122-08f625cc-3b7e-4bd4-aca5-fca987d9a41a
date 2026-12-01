# -*- coding: utf-8 -*-
"""SQLite 账本：旧件/升级版/纪念件、流转事件、试算订单、持有奖励活动。

所有写操作都在单个事务内完成；确认兑换时“销毁清单旧件 + 铸造升级版 +
订单入账”同事务提交，任何一步抛错都会回滚，账面保持原样。

持有奖励部分：
  - campaigns 登记一次活动的起止流水号（events.id，均须已入账）
  - campaign_eligibility 是登记时按有界流水重放出的资格快照，领取只点查它，
    不扫全账；期内转出再转回等情况在登记时即判定并落库
  - claims 是领取回执（含纪念件编号），配合唯一约束实现幂等
"""

import json
import os
import sqlite3

from .recipe import SEED_HOLDINGS, UPGRADED_KIND

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    token_id   INTEGER PRIMARY KEY AUTOINCREMENT,  -- 唯一编号（旧件与升级版共用编号空间）
    kind       TEXT NOT NULL,                      -- 'OLD' 旧件 / 'UPGRADED' 升级版
    series     TEXT NOT NULL,                      -- 系列（升级版为 UPGRADED）
    retain_score INTEGER,                          -- 保留分，仅旧件有意义
    owner      TEXT NOT NULL,                      -- 当前持有人地址
    burned     INTEGER NOT NULL DEFAULT 0,         -- 1 = 已销毁
    version    INTEGER NOT NULL DEFAULT 0,         -- 每次转让自增；试算快照后不一致即视为转出过
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type TEXT NOT NULL,                      -- MINT_SEED/TRANSFER/BURN/MINT_UPGRADED
    token_id   INTEGER,
    detail     TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS orders (
    order_id     TEXT PRIMARY KEY,                 -- 试算时生成的订单号
    address      TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'PENDING',  -- PENDING / DONE / FAILED
    total_score  INTEGER NOT NULL,                 -- 试算得到的总保留分
    chosen_ids   TEXT NOT NULL,                    -- JSON: 销毁清单编号
    snapshot     TEXT NOT NULL,                    -- JSON: 试算取样时的清单明细与版本
    new_token_id INTEGER,                          -- 确认后铸造的升级版编号
    result       TEXT,                             -- JSON: 确认入账后的完整结果（幂等重放用）
    error        TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    done_at      TEXT
);

-- 持有奖励活动：运营员离线登记，起止均为“已入账”的流水号（events.id）
CREATE TABLE IF NOT EXISTS campaigns (
    campaign_id    TEXT PRIMARY KEY,
    start_event_id INTEGER NOT NULL,               -- 起始流水号：该流水入账后的归属即窗口起点归属
    end_event_id   INTEGER NOT NULL,               -- 截止流水号：持有义务持续到该流水入账
    status         TEXT NOT NULL DEFAULT 'REGISTERED', -- REGISTERED / OPEN
    note           TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    opened_at      TEXT,
    UNIQUE(start_event_id, end_event_id)           -- 同一窗口区间不重复登记
);

-- 登记时按有界流水（id <= end_event_id）重放出的资格快照。
-- 领取只点查本表（带索引），绝不扫描整张流水/令牌账。
CREATE TABLE IF NOT EXISTS campaign_eligibility (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id   TEXT NOT NULL,
    token_id      INTEGER NOT NULL,                -- 升级件编号
    eligible      INTEGER NOT NULL,                -- 1 = 合格 / 0 = 不合格
    holder_at_start TEXT NOT NULL,                 -- 起始流水入账后的持有人
    reason        TEXT NOT NULL,                   -- 判定说明（含窗口内转出次数等）
    created_at    TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(campaign_id, token_id)
);

-- 领取回执：每枚合格升级件在一个活动内最多一行；重送/重启都命中此行
CREATE TABLE IF NOT EXISTS claims (
    claim_id         TEXT PRIMARY KEY,
    campaign_id      TEXT NOT NULL,
    token_id         INTEGER NOT NULL,             -- 升级件编号
    address          TEXT NOT NULL,                -- 申领地址（= 窗口起点归属）
    memorial_token_id INTEGER NOT NULL,            -- 铸造出的纪念 NFT 编号
    receipt_event_id INTEGER NOT NULL,             -- 回执流水号
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(campaign_id, token_id)
);

CREATE INDEX IF NOT EXISTS idx_events_id_type ON events(id, event_type);
CREATE INDEX IF NOT EXISTS idx_events_token ON events(token_id, id);
CREATE INDEX IF NOT EXISTS idx_tokens_kind ON tokens(kind);
CREATE INDEX IF NOT EXISTS idx_elig_lookup ON campaign_eligibility(campaign_id, token_id, eligible);
CREATE INDEX IF NOT EXISTS idx_claims_campaign_token ON claims(campaign_id, token_id);
"""


def get_db_path():
    # 默认相对路径，便于本地直接运行；容器内通过 NFT_DB_PATH=/data/... 覆盖
    return os.environ.get("NFT_DB_PATH", "data/nft_ledger.db")


def get_conn(db_path=None):
    """打开一个连接。WAL 模式下读写并发不会互相阻塞太久；写事务串行提交。"""
    path = db_path or get_db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(db_path=None):
    """建表并写入固定的初始旧件（仅在账本为空时播种，保证可重复启动）。"""
    conn = get_conn(db_path)
    try:
        conn.executescript(SCHEMA)
        # 兼容旧账本：补齐 version 列
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(tokens)").fetchall()}
        if "version" not in cols:
            conn.execute("ALTER TABLE tokens ADD COLUMN version INTEGER NOT NULL DEFAULT 0")
        count = conn.execute("SELECT COUNT(*) FROM tokens").fetchone()[0]
        if count == 0:
            with conn:
                for address, holdings in SEED_HOLDINGS.items():
                    for token_id, series, score in holdings:
                        conn.execute(
                            "INSERT INTO tokens(token_id, kind, series, retain_score, owner)"
                            " VALUES (?, 'OLD', ?, ?, ?)",
                            (token_id, series, score, address),
                        )
                        conn.execute(
                            "INSERT INTO events(event_type, token_id, detail)"
                            " VALUES ('MINT_SEED', ?, ?)",
                            (token_id, json.dumps({"owner": address}, ensure_ascii=False)),
                        )
    finally:
        conn.close()


def list_holdings(conn, address):
    """某地址当前持有的未销毁旧件，按编号升序。"""
    rows = conn.execute(
        "SELECT token_id, kind, series, retain_score, owner, burned, version"
        " FROM tokens WHERE owner = ? AND burned = 0 AND kind = 'OLD'"
        " ORDER BY token_id",
        (address,),
    ).fetchall()
    return [dict(row) for row in rows]


def list_all_tokens(conn):
    rows = conn.execute(
        "SELECT token_id, kind, series, retain_score, owner, burned, version"
        " FROM tokens ORDER BY token_id"
    ).fetchall()
    return [dict(row) for row in rows]


def list_tokens_by_kind(conn, kind):
    """按种类列令牌（OLD / UPGRADED / MEMORIAL），未销毁按编号升序。"""
    rows = conn.execute(
        "SELECT token_id, kind, series, retain_score, owner, burned, version"
        " FROM tokens WHERE kind = ? AND burned = 0 ORDER BY token_id",
        (kind,),
    ).fetchall()
    return [dict(row) for row in rows]


def get_event(conn, event_id):
    """按主键点查单条流水；不存在返回 None。"""
    return conn.execute(
        "SELECT id, event_type, token_id, detail, created_at"
        " FROM events WHERE id = ?",
        (event_id,),
    ).fetchone()


def list_events(conn, max_id=None, limit=200, offset=0):
    """有界流水查询：可限定只取 id <= max_id 的流水，绝不无条件扫全账。"""
    sql = ("SELECT id, event_type, token_id, detail, created_at FROM events")
    params = []
    if max_id is not None:
        sql += " WHERE id <= ?"
        params.append(max_id)
    sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
    params.extend([limit, offset])
    return [dict(row) for row in conn.execute(sql, params).fetchall()]
