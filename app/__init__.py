# -*- coding: utf-8 -*-
"""离线 NFT 兑换页（Flask）。

页面：
  GET /          兑换页：试算配方、查看销毁清单、确认兑换
  GET /transfer  转让页：试算期间仍然可以把旧件/升级件转给其他地址
  GET /reward    持有奖励页：运营登记活动、开放领取、凭地址+升级件编号领纪念件

接口：
  GET  /api/config             内置合成地址与固定配方
  GET  /api/tokens?address=..  某地址当前持有的旧件（kind=upgraded/memorial/all 可切换）
  POST /api/trial              取样并求最低保留分销毁清单，生成待办订单
  POST /api/confirm            校验清单未变动，同事务销毁+铸造，失败回滚
  POST /api/transfer           转让旧件/升级件（不依赖任何订单状态）
  GET  /api/events             有界流水查询（?max_id=&limit=），供登记活动核对流水号
  POST /api/campaign/register  登记持有奖励活动（起止两个已入账流水号），落资格快照
  POST /api/campaign/open      开放活动领取
  GET  /api/campaign/<id>      活动详情与资格快照
  GET  /api/campaigns          活动列表
  POST /api/claim              凭地址+升级件编号领取纪念 NFT（幂等，失败可重试）
"""

import json
import sqlite3
import uuid

from flask import Flask, jsonify, render_template, request

from .db import (
    get_conn,
    init_db,
    list_all_tokens,
    list_events,
    list_holdings,
    list_tokens_by_kind,
)
from .recipe import (
    MAX_CANDIDATES,
    RECIPE_SLOTS,
    SYNTH_ADDRESSES,
    UPGRADED_KIND,
    recipe_view,
)
from .reward import RewardError, claim_memorial, open_campaign, register_campaign
from .solver import NoSolution, solve


def json_error(status, code, message, **extra):
    payload = {"error": code, "message": message}
    payload.update(extra)
    return jsonify(payload), status


def token_view(row):
    return {
        "token_id": row["token_id"],
        "kind": row["kind"],
        "series": row["series"],
        "retain_score": row["retain_score"],
        "owner": row["owner"],
        "burned": bool(row["burned"]),
        "version": row["version"],
    }


def create_app(db_path=None):
    app = Flask(__name__)
    init_db(db_path)

    # ---- 页面 ----
    @app.get("/")
    def page_exchange():
        return render_template("exchange.html")

    @app.get("/transfer")
    def page_transfer():
        return render_template("transfer.html")

    @app.get("/reward")
    def page_reward():
        return render_template("reward.html")

    # ---- 只读接口 ----
    @app.get("/api/config")
    def api_config():
        return jsonify(
            {
                "synth_addresses": list(SYNTH_ADDRESSES),
                "upgraded_kind": UPGRADED_KIND,
                "max_slots": len(RECIPE_SLOTS),
                "max_candidates": MAX_CANDIDATES,
                "recipe": recipe_view(),
            }
        )

    @app.get("/api/tokens")
    def api_tokens():
        address = (request.args.get("address") or "").strip()
        # 无地址时保持旧行为：默认返回全部令牌；有地址时默认只看旧件
        kind = (request.args.get("kind") or ("all" if not address else "old")).strip().lower()
        db = get_conn(db_path)
        try:
            if kind == "all":
                rows = list_all_tokens(db)
            elif kind in ("upgraded", "memorial", "old"):
                kind_map = {"upgraded": "UPGRADED", "memorial": "MEMORIAL", "old": "OLD"}
                rows = list_tokens_by_kind(db, kind_map[kind])
            else:
                return json_error(400, "BAD_KIND",
                                  "kind 只支持 old/upgraded/memorial/all")
            if address:
                rows = [t for t in rows if t["owner"] == address]
            if not address and kind == "all":
                return jsonify({"tokens": [token_view(r) for r in rows]})
            return jsonify(
                {
                    "address": address,
                    "kind": kind,
                    "tokens": [token_view(r) for r in rows],
                }
            )
        finally:
            db.close()

    # ---- 试算 ----
    @app.post("/api/trial")
    def api_trial():
        payload = request.get_json(silent=True) or {}
        address = (payload.get("address") or "").strip()
        if address not in SYNTH_ADDRESSES:
            return json_error(400, "BAD_ADDRESS", "只支持内置的两个合成地址")

        db = get_conn(db_path)
        try:
            holdings = list_holdings(db, address)
            # 取样规则：至多 20 枚（list_holdings 已按编号升序）
            sampled = holdings[:MAX_CANDIDATES]
            candidates = [
                (t["token_id"], t["series"], t["retain_score"]) for t in sampled
            ]
            try:
                total_score, chosen_ids, chosen_details = solve(
                    RECIPE_SLOTS, candidates
                )
            except NoSolution as exc:
                return jsonify(
                    {
                        "status": "NO_SOLUTION",
                        "address": address,
                        "message": str(exc),
                        "recipe": recipe_view(),
                        "holding_count": len(holdings),
                        "sampled_count": len(sampled),
                    }
                )

            order_id = uuid.uuid4().hex
            # 快照：取样候选及其当前版本号。确认时版本号若变化，
            # 说明该旧件在取样后发生过转让（哪怕又转回），订单必须作废。
            snapshot = {
                "sampled_token_ids": [t["token_id"] for t in sampled],
                "chosen": chosen_details,
                "versions": {str(t["token_id"]): t["version"] for t in sampled},
            }
            db.execute(
                "INSERT INTO orders(order_id, address, status, total_score,"
                " chosen_ids, snapshot) VALUES (?, ?, 'PENDING', ?, ?, ?)",
                (
                    order_id,
                    address,
                    total_score,
                    json.dumps(chosen_ids),
                    json.dumps(snapshot, ensure_ascii=False),
                ),
            )
            db.commit()
            return jsonify(
                {
                    "status": "PENDING",
                    "order_id": order_id,
                    "address": address,
                    "recipe": recipe_view(),
                    "holding_count": len(holdings),
                    "sampled_count": len(sampled),
                    "total_retain_score": total_score,
                    "burn_candidates": chosen_details,
                    "note": "确认前若清单内旧件被转出，订单将作废，需要重新试算；"
                    "清单外旧件转手不影响本单。",
                }
            )
        finally:
            db.close()

    # ---- 确认：销毁 + 铸造一并入账 ----
    @app.post("/api/confirm")
    def api_confirm():
        payload = request.get_json(silent=True) or {}
        order_id = (payload.get("order_id") or "").strip()
        if not order_id:
            return json_error(400, "MISSING_ORDER_ID", "缺少 order_id")

        db = get_conn(db_path)
        try:
            # 先做一次廉价的存在性检查；真正的状态判断在写锁事务内重读，
            # 避免并发下“检查时 PENDING、入账时已被别的请求办结”的竞态。
            exists = db.execute(
                "SELECT 1 FROM orders WHERE order_id = ?", (order_id,)
            ).fetchone()
            if exists is None:
                return json_error(404, "ORDER_NOT_FOUND", "订单不存在，请先试算")

            chosen_ids = None
            # IMMEDIATE 立即拿写锁，把“状态/变动检查”和“销毁铸造”放进同一事务，
            # 与转让页的写事务串行化，杜绝检查与入账之间的空档。
            db.execute("BEGIN IMMEDIATE")
            try:
                order = db.execute(
                    "SELECT * FROM orders WHERE order_id = ?", (order_id,)
                ).fetchone()

                # 已办单：锁内重读后直接返回原结果（并发重放也走这里，
                # 不会把刚被其他请求销毁的旧件误判成 STALE）
                if order["status"] == "DONE":
                    result = json.loads(order["result"])
                    db.rollback()  # 纯读取，无需提交
                    return jsonify({"status": "DONE", "replayed": True, **result})

                chosen_ids = json.loads(order["chosen_ids"])
                snapshot = json.loads(order["snapshot"])
                snapshot_versions = snapshot.get("versions", {})
                placeholders = ",".join("?" * len(chosen_ids))
                rows = db.execute(
                    f"SELECT token_id, series, retain_score, owner, burned, version"
                    f" FROM tokens WHERE token_id IN ({placeholders})",
                    chosen_ids,
                ).fetchall()
                by_id = {row["token_id"]: row for row in rows}

                # 清单里的旧件自试算取样后转出过（即使又转回）即作废：
                # 版本号在每次转让时自增，转回也不会回到快照版本；
                # 同时兜底校验当前归属与销毁状态。
                stale = []
                for tid in chosen_ids:
                    row = by_id.get(tid)
                    if (
                        row is None
                        or row["burned"] == 1
                        or row["owner"] != order["address"]
                        or row["version"] != snapshot_versions.get(str(tid), -1)
                    ):
                        stale.append(tid)
                if stale:
                    db.execute(
                        "UPDATE orders SET status = 'FAILED', error = ?,"
                        " done_at = datetime('now') WHERE order_id = ?",
                        (
                            "清单旧件已转出或销毁，需重新试算: %s" % stale,
                            order_id,
                        ),
                    )
                    db.commit()
                    return json_error(
                        409,
                        "STALE",
                        "清单中的旧件自试算后转出过（即使已转回也需重算），"
                        "原单不可办，请重新试算。",
                        stale_token_ids=stale,
                    )

                slot_by_id = {item["token_id"]: item["slot"] for item in snapshot["chosen"]}
                burned_details = []
                for tid in chosen_ids:
                    cur = db.execute(
                        "UPDATE tokens SET burned = 1"
                        " WHERE token_id = ? AND burned = 0 AND owner = ?",
                        (tid, order["address"]),
                    )
                    # 双重保险：并发下归属被改时 rowcount 为 0，整体回滚
                    if cur.rowcount != 1:
                        raise RuntimeError("旧件 %s 状态已变化，销毁中止" % tid)
                    row = by_id[tid]
                    burned_details.append(
                        {
                            "slot": slot_by_id[tid],
                            "token_id": tid,
                            "series": row["series"],
                            "retain_score": row["retain_score"],
                        }
                    )
                    db.execute(
                        "INSERT INTO events(event_type, token_id, detail)"
                        " VALUES ('BURN', ?, ?)",
                        (
                            tid,
                            json.dumps(
                                {"order_id": order_id}, ensure_ascii=False
                            ),
                        ),
                    )

                cur = db.execute(
                    "INSERT INTO tokens(kind, series, retain_score, owner)"
                    " VALUES (?, ?, NULL, ?)",
                    (UPGRADED_KIND, UPGRADED_KIND, order["address"]),
                )
                new_token_id = cur.lastrowid
                db.execute(
                    "INSERT INTO events(event_type, token_id, detail)"
                    " VALUES ('MINT_UPGRADED', ?, ?)",
                    (
                        new_token_id,
                        json.dumps(
                            {
                                "order_id": order_id,
                                "burned": chosen_ids,
                                "owner": order["address"],
                            },
                            ensure_ascii=False,
                        ),
                    ),
                )

                result = {
                    "order_id": order_id,
                    "address": order["address"],
                    "burned_token_ids": chosen_ids,
                    "burned_details": sorted(
                        burned_details, key=lambda item: item["slot"]
                    ),
                    "new_token_id": new_token_id,
                    "new_series": UPGRADED_KIND,
                    "total_retain_score": order["total_score"],
                }
                db.execute(
                    "UPDATE orders SET status = 'DONE', new_token_id = ?,"
                    " result = ?, done_at = datetime('now') WHERE order_id = ?",
                    (
                        new_token_id,
                        json.dumps(result, ensure_ascii=False),
                        order_id,
                    ),
                )
                db.commit()
            except Exception:
                # 任何一步失败：回滚，销毁与铸造都不入账，账面照旧
                db.rollback()
                raise
            return jsonify({"status": "DONE", "replayed": False, **result})
        finally:
            db.close()

    # ---- 转让：试算期间另一页照常可用 ----
    @app.post("/api/transfer")
    def api_transfer():
        payload = request.get_json(silent=True) or {}
        token_id = payload.get("token_id")
        to_address = (payload.get("to_address") or "").strip()
        if token_id is None or not isinstance(token_id, int):
            return json_error(400, "BAD_TOKEN", "token_id 必须是整数")
        if not to_address:
            return json_error(400, "BAD_ADDRESS", "缺少 to_address")

        db = get_conn(db_path)
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    "SELECT * FROM tokens WHERE token_id = ?", (token_id,)
                ).fetchone()
                if row is None:
                    db.rollback()
                    return json_error(404, "TOKEN_NOT_FOUND", "令牌不存在")
                if row["burned"] == 1:
                    db.rollback()
                    return json_error(409, "TOKEN_BURNED", "该令牌已销毁，无法转让")
                if row["owner"] == to_address:
                    db.rollback()
                    return json_error(400, "SAME_OWNER", "目标地址与当前持有人相同")
                from_address = row["owner"]
                # 每次转让版本号自增：试算快照后的版本差异就是“转出过”的凭据，
                # 即便旧件之后又转回原地址，版本也不会回落。
                db.execute(
                    "UPDATE tokens SET owner = ?, version = version + 1"
                    " WHERE token_id = ?",
                    (to_address, token_id),
                )
                db.execute(
                    "INSERT INTO events(event_type, token_id, detail)"
                    " VALUES ('TRANSFER', ?, ?)",
                    (
                        token_id,
                        json.dumps(
                            {"from": from_address, "to": to_address},
                            ensure_ascii=False,
                        ),
                    ),
                )
                db.commit()
            except Exception:
                db.rollback()
                raise
            row = db.execute(
                "SELECT * FROM tokens WHERE token_id = ?", (token_id,)
            ).fetchone()
            return jsonify({"status": "TRANSFERRED", "token": token_view(row)})
        finally:
            db.close()

    # ---- 持有奖励：活动登记 / 开放 / 领取 ----
    @app.get("/api/events")
    def api_events():
        try:
            max_id = request.args.get("max_id")
            max_id = int(max_id) if max_id not in (None, "") else None
            limit = min(int(request.args.get("limit", 200)), 500)
            offset = max(int(request.args.get("offset", 0)), 0)
        except (TypeError, ValueError):
            return json_error(400, "BAD_PAGINATION", "max_id/limit/offset 必须是整数")
        db = get_conn(db_path)
        try:
            if max_id is not None:
                latest = db.execute(
                    "SELECT MAX(id) m FROM events WHERE id <= ?", (max_id,)
                ).fetchone()["m"]
            else:
                latest = db.execute("SELECT MAX(id) m FROM events").fetchone()["m"]
            rows = list_events(db, max_id=max_id, limit=limit, offset=offset)
            for row in rows:
                row["detail"] = json.loads(row["detail"] or "{}")
            return jsonify(
                {"max_id": max_id, "latest_event_id": latest,
                 "limit": limit, "offset": offset, "events": rows}
            )
        finally:
            db.close()

    @app.post("/api/campaign/register")
    def api_campaign_register():
        payload = request.get_json(silent=True) or {}
        note = (payload.get("note") or "").strip()
        try:
            start_event_id = int(payload.get("start_event_id"))
            end_event_id = int(payload.get("end_event_id"))
        except (TypeError, ValueError):
            return json_error(400, "BAD_EVENT_ID",
                              "起止流水号必须是整数")
        db = get_conn(db_path)
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                campaign_id, eligibility, eligible_count = register_campaign(
                    db, start_event_id, end_event_id, note
                )
                db.commit()
            except RewardError as err:
                db.rollback()
                return json_error(err.status, err.code, err.message, **err.extra)
            except Exception:
                db.rollback()
                raise
            return jsonify(
                {
                    "status": "REGISTERED",
                    "campaign_id": campaign_id,
                    "start_event_id": start_event_id,
                    "end_event_id": end_event_id,
                    "total_upgraded": len(eligibility),
                    "eligible_count": eligible_count,
                    "eligibility": eligibility,
                }
            )
        finally:
            db.close()

    @app.post("/api/campaign/open")
    def api_campaign_open():
        payload = request.get_json(silent=True) or {}
        campaign_id = (payload.get("campaign_id") or "").strip()
        if not campaign_id:
            return json_error(400, "MISSING_CAMPAIGN_ID", "缺少 campaign_id")
        db = get_conn(db_path)
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                changed = open_campaign(db, campaign_id)
                db.commit()
            except RewardError as err:
                db.rollback()
                return json_error(err.status, err.code, err.message, **err.extra)
            except Exception:
                db.rollback()
                raise
            return jsonify(
                {"status": "OPEN", "campaign_id": campaign_id,
                 "changed": changed,
                 "note": "已开放领取" if changed else "活动此前已开放，状态不变"}
            )
        finally:
            db.close()

    @app.get("/api/campaigns")
    def api_campaigns():
        db = get_conn(db_path)
        try:
            rows = db.execute(
                "SELECT c.*, "
                " (SELECT COUNT(*) FROM campaign_eligibility e"
                "  WHERE e.campaign_id = c.campaign_id) AS total_upgraded,"
                " (SELECT COUNT(*) FROM campaign_eligibility e"
                "  WHERE e.campaign_id = c.campaign_id AND e.eligible = 1)"
                "  AS eligible_count,"
                " (SELECT COUNT(*) FROM claims cl"
                "  WHERE cl.campaign_id = c.campaign_id) AS claim_count"
                " FROM campaigns c ORDER BY c.created_at DESC, c.campaign_id"
            ).fetchall()
            return jsonify({"campaigns": [dict(r) for r in rows]})
        finally:
            db.close()

    @app.get("/api/campaign/<campaign_id>")
    def api_campaign_detail(campaign_id):
        db = get_conn(db_path)
        try:
            campaign = db.execute(
                "SELECT * FROM campaigns WHERE campaign_id = ?", (campaign_id,)
            ).fetchone()
            if campaign is None:
                return json_error(404, "CAMPAIGN_NOT_FOUND", "活动不存在")
            elig = db.execute(
                "SELECT token_id, eligible, holder_at_start, reason"
                " FROM campaign_eligibility WHERE campaign_id = ?"
                " ORDER BY token_id",
                (campaign_id,),
            ).fetchall()
            claims = db.execute(
                "SELECT claim_id, token_id, address, memorial_token_id,"
                " receipt_event_id, created_at FROM claims"
                " WHERE campaign_id = ? ORDER BY token_id",
                (campaign_id,),
            ).fetchall()
            return jsonify(
                {
                    "campaign": dict(campaign),
                    "eligibility": [dict(r) for r in elig],
                    "claims": [dict(r) for r in claims],
                }
            )
        finally:
            db.close()

    @app.post("/api/claim")
    def api_claim():
        payload = request.get_json(silent=True) or {}
        campaign_id = (payload.get("campaign_id") or "").strip()
        address = (payload.get("address") or "").strip()
        if not campaign_id:
            return json_error(400, "MISSING_CAMPAIGN_ID", "缺少 campaign_id")
        if not address:
            return json_error(400, "MISSING_ADDRESS", "缺少申领地址 address")
        token_id = payload.get("token_id")
        if not isinstance(token_id, int):
            return json_error(400, "BAD_TOKEN", "token_id 必须是整数")

        db = get_conn(db_path)
        try:
            # IMMEDIATE：把“回执查重 + 资格点查 + 铸造 + 回执入账”放进同一写事务，
            # 与转让/兑换的写事务串行；任一步失败整体回滚，请求可原样重试。
            db.execute("BEGIN IMMEDIATE")
            try:
                result, replayed = claim_memorial(
                    db, campaign_id, token_id, address
                )
                db.commit()
            except RewardError as err:
                db.rollback()
                return json_error(err.status, err.code, err.message, **err.extra)
            except Exception:
                db.rollback()
                raise
            return jsonify(
                {"status": "DONE", "replayed": replayed, **result}
            )
        finally:
            db.close()

    @app.errorhandler(RewardError)
    def handle_reward_error(err):
        return json_error(err.status, err.code, err.message, **err.extra)

    @app.errorhandler(sqlite3.Error)
    def handle_sqlite_error(err):
        return json_error(500, "LEDGER_ERROR", "账本操作失败，账面未改动: %s" % err)

    @app.errorhandler(500)
    def handle_500(err):
        return json_error(500, "INTERNAL", "服务器内部错误，事务已回滚")

    return app


# gunicorn / flask run 的入口
app = create_app()
