# -*- coding: utf-8 -*-
"""SQLite 账本：旧件/升级版、流转事件、试算订单。

所有写操作都在单个事务内完成；确认兑换时“销毁清单旧件 + 铸造升级版 +
订单入账”同事务提交，任何一步抛错都会回滚，账面保持原样。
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
