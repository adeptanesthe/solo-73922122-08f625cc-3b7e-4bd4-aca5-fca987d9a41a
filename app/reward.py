# -*- coding: utf-8 -*-
"""持有奖励活动：登记、资格重放、纪念 NFT 领取。

资格规则（需求原文落地）：
  1. 运营员登记活动时填起止两个**已入账**的流水号（events.id），且起止同序。
  2. 起始流水入账后，升级件须已归申领地址；随后直到截止流水入账都未转出。
     —— 窗口区间内（start_event_id, end_event_id] 只要出现该升级件的
        TRANSFER 流水即失去资格，因此“期内转出再转回”同样不合格。
     —— 截止流水入账之后的转手不在窗口内，不影响登记时落下的资格快照，
        所以“期满后转手”的原持有人仍可凭原地址与升级件编号领取。
  3. 登记时只做一次**有界**流水重放（仅取 id <= 截止号 的相关流水），
     结果写入 campaign_eligibility 快照表；领取请求只对快照做点查，
     单次领取不扫全账。
"""

import json
import sqlite3
import uuid

from .recipe import MEMORIAL_KIND, UPGRADED_KIND


class RewardError(Exception):
    """持有奖励业务错误，携带稳定错误码与 HTTP 状态码。"""

    def __init__(self, status, code, message, **extra):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra


def _mint_owner(conn, event):
    """取一条 MINT_UPGRADED 流水铸造时的归属地址。

    新账本在 detail 里直接带 owner；旧账本回退到对应兑换订单的 address。
    """
    detail = json.loads(event["detail"] or "{}")
    owner = detail.get("owner")
    if owner:
        return owner
    order_id = detail.get("order_id")
    if order_id:
        row = conn.execute(
            "SELECT address FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        if row:
            return row["address"]
    return None


def build_eligibility(conn, start_event_id, end_event_id):
    """有界重放截止号以内的流水，给出每枚升级件的资格快照。

    返回列表：[{token_id, eligible, holder_at_start, reason, transfer_count}]
    只访问 id <= end_event_id 的行（走索引），不触碰截止号之后的任何流水。
    """
    start = conn.execute(
        "SELECT id, event_type FROM events WHERE id = ?", (start_event_id,)
    ).fetchone()
    if start is None:
        raise RewardError(404, "START_EVENT_NOT_FOUND",
                          "起始流水号 %s 尚未入账" % start_event_id)
    end = conn.execute(
        "SELECT id, event_type FROM events WHERE id = ?", (end_event_id,)
    ).fetchone()
    if end is None:
        raise RewardError(404, "END_EVENT_NOT_FOUND",
                          "截止流水号 %s 尚未入账" % end_event_id)
    if end_event_id < start_event_id:
        raise RewardError(400, "BAD_RANGE",
                          "截止流水号不得小于起始流水号")

    # 仅取窗口边界以内、与升级件有关的流水（idx_events_id_type / idx_events_token）
    mint_rows = conn.execute(
        "SELECT id, event_type, token_id, detail FROM events"
        " WHERE id <= ? AND event_type = 'MINT_UPGRADED'"
        " ORDER BY id",
        (end_event_id,),
    ).fetchall()
    transfer_rows = conn.execute(
        "SELECT id, event_type, token_id, detail FROM events"
        " WHERE id <= ? AND event_type = 'TRANSFER' ORDER BY id",
        (end_event_id,),
    ).fetchall()

    # owner_now：重放过程中的当前归属；holder_at_start：起始流水入账后的归属
    owner_now = {}
    holder_at_start = {}
    window_transfers = {}
    start_snapshot_taken = False

    def apply_event(ev):
        tid = ev["token_id"]
        if ev["event_type"] == "MINT_UPGRADED":
            owner_now[tid] = _mint_owner(conn, ev)
        elif ev["event_type"] == "TRANSFER":
            detail = json.loads(ev["detail"] or "{}")
            owner_now[tid] = detail.get("to")
            if ev["id"] > start_event_id:
                window_transfers[tid] = window_transfers.get(tid, 0) + 1

    # 合并两路有序流水后按 id 顺序重放（量小，直接归并）
    i = j = 0
    while i < len(mint_rows) or j < len(transfer_rows):
        if j >= len(transfer_rows) or (
            i < len(mint_rows) and mint_rows[i]["id"] <= transfer_rows[j]["id"]
        ):
            ev = mint_rows[i]
            i += 1
        else:
            ev = transfer_rows[j]
            j += 1
        apply_event(ev)
        # 起始流水一旦入账（事件 id 到达起始号），固化当时全部升级件的归属
        if not start_snapshot_taken and ev["id"] >= start_event_id:
            holder_at_start = dict(owner_now)
            start_snapshot_taken = True

    # 起始号本身可能既不是 MINT_UPGRADED 也不是 TRANSFER（如 BURN/MINT_SEED），
    # 此时上面的固化点不会触发，需要在重放结束后显式补一次。
    if not start_snapshot_taken:
        holder_at_start = dict(owner_now)

    results = []
    for ev in mint_rows:
        tid = ev["token_id"]
        transfers = window_transfers.get(tid, 0)
        holder = holder_at_start.get(tid)
        if holder is None:
            eligible = False
            reason = "起始流水入账时该升级件尚未铸造"
        elif transfers == 0:
            eligible = True
            reason = "窗口内无转出流水，起始归属 %s 持续持有至截止流水入账" % holder
        else:
            eligible = False
            reason = "窗口内存在 %d 笔转出流水（转出再转回同样失去资格）" % transfers
        results.append(
            {
                "token_id": tid,
                "eligible": eligible,
                "holder_at_start": holder or "",
                "reason": reason,
                "transfer_count": transfers,
            }
        )
    results.sort(key=lambda item: item["token_id"])
    return results


def register_campaign(conn, start_event_id, end_event_id, note=""):
    """登记活动并落资格快照。整个登记在一个 IMMEDIATE 事务内完成。

    登记期间转让/兑换照常入账：本事务只对 events 做有界只读扫描，
    写锁仅覆盖 campaigns/eligibility 两张新表的短暂写入。
    """
    eligibility = build_eligibility(conn, start_event_id, end_event_id)
    campaign_id = uuid.uuid4().hex
    # 唯一约束 (start_event_id, end_event_id) 兜底重复登记，错误转成 409
    try:
        conn.execute(
            "INSERT INTO campaigns(campaign_id, start_event_id, end_event_id,"
            " status, note) VALUES (?, ?, ?, 'REGISTERED', ?)",
            (campaign_id, start_event_id, end_event_id, note),
        )
    except sqlite3.IntegrityError:
        raise RewardError(409, "CAMPAIGN_EXISTS",
                          "该起止流水区间已登记过活动")
    for item in eligibility:
        conn.execute(
            "INSERT INTO campaign_eligibility(campaign_id, token_id, eligible,"
            " holder_at_start, reason) VALUES (?, ?, ?, ?, ?)",
            (
                campaign_id,
                item["token_id"],
                1 if item["eligible"] else 0,
                item["holder_at_start"],
                item["reason"],
            ),
        )
    eligible_count = sum(1 for item in eligibility if item["eligible"])
    return campaign_id, eligibility, eligible_count


def open_campaign(conn, campaign_id):
    row = conn.execute(
        "SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)
    ).fetchone()
    if row is None:
        raise RewardError(404, "CAMPAIGN_NOT_FOUND", "活动不存在")
    if row["status"] == "OPEN":
        return False
    conn.execute(
        "UPDATE campaigns SET status = 'OPEN', opened_at = datetime('now')"
        " WHERE campaign_id = ?",
        (campaign_id,),
    )
    return True


def claim_memorial(conn, campaign_id, token_id, address):
    """凭地址 + 升级件编号领取纪念 NFT。

    只对快照/回执做点查（idx_elig_lookup、主键/唯一索引），不扫全账。
    铸造纪念件与回执在同一事务提交；任何失败整体回滚，可原样重试。
    返回 (result_dict, replayed)。
    """
    campaign = conn.execute(
        "SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)
    ).fetchone()
    if campaign is None:
        raise RewardError(404, "CAMPAIGN_NOT_FOUND", "活动不存在")
    if campaign["status"] != "OPEN":
        raise RewardError(409, "CAMPAIGN_NOT_OPEN",
                          "活动尚未开放领取（当前状态 %s）" % campaign["status"])

    # 幂等：同一升级件在本活动的领取回执已存在时，重送/重启都返回原纪念件
    existing = conn.execute(
        "SELECT * FROM claims WHERE campaign_id = ? AND token_id = ?",
        (campaign_id, token_id),
    ).fetchone()
    if existing is not None:
        if existing["address"] != address:
            raise RewardError(
                409, "CLAIM_ADDRESS_MISMATCH",
                "该升级件的领取地址已登记为 %s，与本次申领地址不一致"
                % existing["address"],
                memorial_token_id=existing["memorial_token_id"],
            )
        return (
            {
                "campaign_id": campaign_id,
                "token_id": token_id,
                "address": address,
                "memorial_token_id": existing["memorial_token_id"],
                "claim_id": existing["claim_id"],
                "receipt_event_id": existing["receipt_event_id"],
            },
            True,
        )

    snap = conn.execute(
        "SELECT * FROM campaign_eligibility"
        " WHERE campaign_id = ? AND token_id = ?",
        (campaign_id, token_id),
    ).fetchone()
    if snap is None:
        raise RewardError(404, "TOKEN_NOT_IN_CAMPAIGN",
                          "升级件 %s 不在该活动的登记范围内" % token_id)
    if snap["eligible"] != 1:
        raise RewardError(409, "NOT_ELIGIBLE",
                          "升级件 %s 不具备领取资格：%s"
                          % (token_id, snap["reason"]))
    if snap["holder_at_start"] != address:
        raise RewardError(
            409, "ADDRESS_MISMATCH",
            "申领地址与起始流水入账后的持有人 %s 不一致"
            % snap["holder_at_start"],
        )

    upgraded = conn.execute(
        "SELECT token_id, kind, burned FROM tokens WHERE token_id = ?",
        (token_id,),
    ).fetchone()
    if upgraded is None or upgraded["kind"] != UPGRADED_KIND:
        raise RewardError(404, "UPGRADED_NOT_FOUND",
                          "编号 %s 不是升级件" % token_id)
    if upgraded["burned"] == 1:
        raise RewardError(409, "UPGRADED_BURNED", "该升级件已销毁，不可领取")

    claim_id = uuid.uuid4().hex
    cur = conn.execute(
        "INSERT INTO tokens(kind, series, retain_score, owner)"
        " VALUES (?, ?, NULL, ?)",
        (MEMORIAL_KIND, MEMORIAL_KIND, address),
    )
    memorial_token_id = cur.lastrowid
    mint_event = conn.execute(
        "INSERT INTO events(event_type, token_id, detail)"
        " VALUES ('MINT_MEMORIAL', ?, ?)",
        (
            memorial_token_id,
            json.dumps(
                {
                    "campaign_id": campaign_id,
                    "upgraded_token_id": token_id,
                    "owner": address,
                    "claim_id": claim_id,
                },
                ensure_ascii=False,
            ),
        ),
    )
    # 铸造与回执一并入账（两条流水同事务）
    receipt_event = conn.execute(
        "INSERT INTO events(event_type, token_id, detail)"
        " VALUES ('CLAIM_RECEIPT', ?, ?)",
        (
            token_id,
            json.dumps(
                {
                    "campaign_id": campaign_id,
                    "claim_id": claim_id,
                    "memorial_token_id": memorial_token_id,
                    "mint_event_id": mint_event.lastrowid,
                    "address": address,
                },
                ensure_ascii=False,
            ),
        ),
    )
    # 唯一约束 (campaign_id, token_id) 兜底并发：两个并发请求同时越过
    # 上面的“回执查重”时，第二个在此撞约束，事务回滚后客户端重试即命中幂等分支。
    try:
        conn.execute(
            "INSERT INTO claims(claim_id, campaign_id, token_id, address,"
            " memorial_token_id, receipt_event_id) VALUES (?, ?, ?, ?, ?, ?)",
            (
                claim_id,
                campaign_id,
                token_id,
                address,
                memorial_token_id,
                receipt_event.lastrowid,
            ),
        )
    except sqlite3.IntegrityError:
        raise RewardError(409, "CLAIM_ALREADY_EXISTS",
                          "该升级件的纪念件已被领取，请重送请求取回原编号")
    return (
        {
            "campaign_id": campaign_id,
            "token_id": token_id,
            "address": address,
            "memorial_token_id": memorial_token_id,
            "claim_id": claim_id,
            "receipt_event_id": receipt_event.lastrowid,
        },
        False,
    )
