# -*- coding: utf-8 -*-
"""持有奖励（纪念 NFT）端到端测试：Flask 测试客户端 + 临时 SQLite 账本。

覆盖需求点：
 1. 登记活动：起止流水号必须已入账、同序、同区间不可重复登记
 2. 资格快照：起始流水入账后归申领地址；窗口内转出（含转出再转回）即不合格；
    截止流水之后的转手不影响快照，原持有人仍可领
 3. 开放前不可领取；不合格件/地址不符/不在范围均拒绝
 4. 每枚合格升级件只铸一枚纪念 NFT：MINT_MEMORIAL + CLAIM_RECEIPT 同事务入账
 5. 重送同一申请返回原纪念件编号；服务重启后依旧返回原编号
 6. 铸造失败整体回滚、零痕迹，修复后重试成功
 7. 并发领取：恰好一次真实铸造，其余幂等重放
 8. 领取路径只走索引点查（EXPLAIN QUERY PLAN 无全表 SCAN），不扫全账
 9. 活动登记期间转让/兑换照常入账
"""

import os
import sys
import tempfile
import threading

_tmp = tempfile.mkdtemp(prefix="nft-reward-")
DB_PATH = os.path.join(_tmp, "reward.db")
os.environ["NFT_DB_PATH"] = DB_PATH
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.db import get_conn  # noqa: E402
from app.recipe import MEMORIAL_KIND  # noqa: E402

app = create_app(DB_PATH)
client = app.test_client()


def call(method, path, body=None):
    resp = client.open(path, method=method, json=body)
    return resp.status_code, resp.get_json()


def ok(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  OK:", msg)


def max_event_id():
    db = get_conn(DB_PATH)
    try:
        return db.execute("SELECT MAX(id) m FROM events").fetchone()["m"]
    finally:
        db.close()


def give_b_full_set():
    """给 B 补一整套配方材料（EARTH/FIRE/FIRE/WATER 各一枚）。

    B 种子里的 FIRE/WATER 在首次兑换时即被销毁，之后每次兑换都重新补齐。
    """
    db = get_conn(DB_PATH)
    for series, score in (("EARTH", 8), ("FIRE", 5), ("FIRE", 6), ("WATER", 7)):
        db.execute(
            "INSERT INTO tokens(kind, series, retain_score, owner)"
            " VALUES ('OLD', ?, ?, 'SYNTH-ADDR-B')",
            (series, score),
        )
    db.commit()
    db.close()


def exchange(address):
    code, trial = call("POST", "/api/trial", {"address": address})
    assert code == 200 and trial["status"] == "PENDING", trial
    code, done = call("POST", "/api/confirm", {"order_id": trial["order_id"]})
    assert code == 200 and done["status"] == "DONE", done
    return done["new_token_id"]


# ---------- 0. 准备三枚升级件（编号由账本自增分配，动态记录） ----------
print("[0] 经兑换流程铸造三枚升级件")
t16 = exchange("SYNTH-ADDR-A")
ok(isinstance(t16, int) and t16 > 15, "A 兑换得到升级件 #%s（铸造流水即其入账凭据）" % t16)
give_b_full_set()
t17 = exchange("SYNTH-ADDR-B")
ok(t17 == t16 + 5, "B 补齐全套材料后兑换得到 #%s（4 材料 + 1 升级件连号）" % t17)
# B 再兑一次：材料已销毁，重新补齐
give_b_full_set()
t18 = exchange("SYNTH-ADDR-B")
ok(t18 == t17 + 5, "B 第二次兑换得到 #%s" % t18)
mint_18_event = max_event_id()
# 15 条种子 MINT_SEED + 三笔兑换各 5 条（4 BURN + 1 MINT_UPGRADED）= 30
ok(mint_18_event == 30, "当前最新流水号为 30（#%s 的 MINT_UPGRADED）" % t18)


# ---------- 1. 登记校验：流水号必须已入账、同序、不重复 ----------
print("[1] 活动登记入参校验")
code, data = call("POST", "/api/campaign/register",
                  {"start_event_id": 9999, "end_event_id": 9999})
ok(code == 404 and data["error"] == "START_EVENT_NOT_FOUND",
   "起始流水未入账 -> 404 START_EVENT_NOT_FOUND")
code, data = call("POST", "/api/campaign/register",
                  {"start_event_id": 30, "end_event_id": 10})
ok(code == 400 and data["error"] == "BAD_RANGE", "截止号小于起始号 -> 400 BAD_RANGE")
code, data = call("GET", "/api/events?max_id=%s" % mint_18_event)
ok(code == 200 and all(e["id"] <= mint_18_event for e in data["events"])
   and data["latest_event_id"] == mint_18_event,
   "有界流水查询只返回 id<=%s，不扫后续账" % mint_18_event)


# ---------- 2. 窗口内转出再转回：#16 失去资格 ----------
print("[2] 构造窗口：#16 在窗口内转出再转回")
code, tr1 = call("POST", "/api/transfer",
                 {"token_id": t16, "to_address": "EXTERNAL-1"})
ok(code == 200, "升级件 #%s 由 A 转出（活动登记期间转让照常入账）" % t16)
code, tr2 = call("POST", "/api/transfer",
                 {"token_id": t16, "to_address": "SYNTH-ADDR-A"})
ok(code == 200 and tr2["token"]["version"] == 2,
   "#%s 再转回 A，版本号不回落" % t16)
window_end = max_event_id()
ok(window_end == mint_18_event + 2,
   "窗口截止流水号 = %s（转回这笔 TRANSFER）" % window_end)

# 起始号取 #18 铸造流水：该流水入账后三枚升级件均已存在且各归原主
code, reg = call("POST", "/api/campaign/register",
                 {"start_event_id": mint_18_event, "end_event_id": window_end,
                  "note": "第一期持有奖励"})
ok(code == 200 and reg["status"] == "REGISTERED", "活动 C1 登记成功")
c1 = reg["campaign_id"]
by_token = {e["token_id"]: e for e in reg["eligibility"]}
ok(by_token[t16]["eligible"] is False
   and by_token[t16]["holder_at_start"] == "SYNTH-ADDR-A"
   and by_token[t16]["transfer_count"] == 2,
   "#%s 窗口内转出再转回 -> 不合格，起点持有人仍记录为 A" % t16)
ok(by_token[t17]["eligible"] is True and by_token[t17]["holder_at_start"] == "SYNTH-ADDR-B",
   "#%s 窗口内零转出 -> 合格，起点持有人 B" % t17)
ok(by_token[t18]["eligible"] is True, "#%s 窗口内零转出 -> 合格" % t18)
ok(reg["eligible_count"] == 2, "3 枚升级件中 2 枚合格")

code, dup = call("POST", "/api/campaign/register",
                 {"start_event_id": mint_18_event, "end_event_id": window_end})
ok(code == 409 and dup["error"] == "CAMPAIGN_EXISTS", "同区间重复登记 -> 409")


# ---------- 3. 登记后转让照常 + 快照不可变 ----------
print("[3] 登记完成后转手不影响资格快照")
# #18 在截止流水（32）之后转给外部地址
code, data = call("POST", "/api/transfer",
                  {"token_id": t18, "to_address": "EXTERNAL-2"})
ok(code == 200 and data["token"]["owner"] == "EXTERNAL-2",
   "登记/开放期间转让接口照常入账：#18 现归 EXTERNAL-2")
code, detail = call("GET", "/api/campaign/" + c1)
snap18 = next(e for e in detail["eligibility"] if e["token_id"] == t18)
ok(snap18["eligible"] == 1 and snap18["holder_at_start"] == "SYNTH-ADDR-B",
   "快照不变：#18 仍判合格、起点持有人仍为 B（期满后转手不夺资格）")


# ---------- 4. 开放前拒绝领取；开放后各类拒绝/通过 ----------
print("[4] 领取门禁与资格校验")
code, data = call("POST", "/api/claim",
                  {"campaign_id": c1, "address": "SYNTH-ADDR-B", "token_id": t17})
ok(code == 409 and data["error"] == "CAMPAIGN_NOT_OPEN", "未开放 -> 409 CAMPAIGN_NOT_OPEN")
code, data = call("POST", "/api/campaign/open", {"campaign_id": c1})
ok(code == 200 and data["changed"] is True, "活动开放领取")
code, data = call("POST", "/api/campaign/open", {"campaign_id": c1})
ok(code == 200 and data["changed"] is False, "重复开放幂等，状态不变")

code, data = call("POST", "/api/claim",
                  {"campaign_id": c1, "address": "SYNTH-ADDR-A", "token_id": t16})
ok(code == 409 and data["error"] == "NOT_ELIGIBLE",
   "期内转出再转回的 #16 领取被拒：NOT_ELIGIBLE")
code, data = call("POST", "/api/claim",
                  {"campaign_id": c1, "address": "SYNTH-ADDR-A", "token_id": t17})
ok(code == 409 and data["error"] == "ADDRESS_MISMATCH",
   "申领地址与起点持有人不符 -> ADDRESS_MISMATCH")
code, data = call("POST", "/api/claim",
                  {"campaign_id": c1, "address": "SYNTH-ADDR-B", "token_id": 999})
ok(code == 409 and data["error"] == "NOT_ELIGIBLE" or data["error"] == "TOKEN_NOT_IN_CAMPAIGN",
   "不存在/不在范围的编号被拒绝")
code, data = call("POST", "/api/claim",
                  {"campaign_id": c1, "address": "SYNTH-ADDR-B", "token_id": "x"})
ok(code == 400 and data["error"] == "BAD_TOKEN", "token_id 非整数 -> 400")

# 期满后转手的 #18：现持有人是 EXTERNAL-2，原地址 B 仍可领
code, claim18 = call("POST", "/api/claim",
                     {"campaign_id": c1, "address": "SYNTH-ADDR-B", "token_id": t18})
ok(code == 200 and claim18["replayed"] is False, "#18 由原地址 B 领取成功（期满转手不影响）")
mem18 = claim18["memorial_token_id"]
ok(isinstance(mem18, int) and mem18 > t18, "纪念件新编号 %s 与既有编号不冲突" % mem18)

# #17 也在截止流水后转手，再由原地址 B 领取
call("POST", "/api/transfer", {"token_id": t17, "to_address": "EXTERNAL-1"})
code, claim17 = call("POST", "/api/claim",
                     {"campaign_id": c1, "address": "SYNTH-ADDR-B", "token_id": t17})
ok(code == 200 and claim17["replayed"] is False, "#17 期满转手后原地址 B 仍领取成功")
mem17 = claim17["memorial_token_id"]

# 现持有人冒领：地址既不是起点持有人，也与回执不符
code, data = call("POST", "/api/claim",
                  {"campaign_id": c1, "address": "EXTERNAL-1", "token_id": t17})
ok(code == 409 and data["error"] == "CLAIM_ADDRESS_MISMATCH"
   and data["memorial_token_id"] == mem17,
   "现持有人用其他地址申领 -> CLAIM_ADDRESS_MISMATCH，并回带原纪念件编号")


# ---------- 5. 一枚合格件只铸一枚纪念件；铸造+回执一并入账 ----------
print("[5] 铸造与回执入账核对")
db = get_conn(DB_PATH)
mem_rows = db.execute(
    "SELECT token_id, owner FROM tokens WHERE kind = ? ORDER BY token_id",
    (MEMORIAL_KIND,)).fetchall()
ok([(r["token_id"], r["owner"]) for r in mem_rows] ==
   sorted([(mem17, "SYNTH-ADDR-B"), (mem18, "SYNTH-ADDR-B")]),
   "恰好铸出两枚纪念件，均归申领地址 B")
pair = db.execute(
    "SELECT COUNT(*) c FROM events WHERE event_type = 'MINT_MEMORIAL'").fetchone()["c"]
ok(pair == 2, "两条 MINT_MEMORIAL 流水")
pair = db.execute(
    "SELECT COUNT(*) c FROM events WHERE event_type = 'CLAIM_RECEIPT'").fetchone()["c"]
ok(pair == 2, "两条 CLAIM_RECEIPT 流水，铸造与回执一一对应")
claim_cnt = db.execute(
    "SELECT COUNT(*) c FROM claims WHERE campaign_id = ?", (c1,)).fetchone()["c"]
ok(claim_cnt == 2, "回执表恰好两行（每枚升级件一行）")
db.close()


# ---------- 6. 重送幂等：同进程 + 重启后都返回原纪念件编号 ----------
print("[6] 重送同一领取申请（含重启）")
code, replay = call("POST", "/api/claim",
                    {"campaign_id": c1, "address": "SYNTH-ADDR-B", "token_id": t17})
ok(code == 200 and replay["replayed"] is True
   and replay["memorial_token_id"] == mem17
   and replay["claim_id"] == claim17["claim_id"],
   "重送返回原纪念件编号与原领取单号，未重复铸造")

# 模拟服务重启：新建一个应用实例（同一 SQLite 文件），内存状态全部丢失
app2 = create_app(DB_PATH)
client2 = app2.test_client()
resp = client2.post("/api/claim", json={
    "campaign_id": c1, "address": "SYNTH-ADDR-B", "token_id": t18})
replay_after_restart = resp.get_json()
ok(resp.status_code == 200 and replay_after_restart["replayed"] is True
   and replay_after_restart["memorial_token_id"] == mem18,
   "重启后重送仍返回原纪念件编号 #%s（状态全在 SQLite）" % mem18)
db = get_conn(DB_PATH)
ok(db.execute("SELECT COUNT(*) c FROM tokens WHERE kind = ?",
              (MEMORIAL_KIND,)).fetchone()["c"] == 2,
   "重启重放没有新增任何纪念件")
db.close()


# ---------- 7. 铸造失败整体回滚，修复后重试成功 ----------
print("[7] 失败可重试：触发器强制纪念件铸造失败 -> 零痕迹 -> 重试成功")
# 再造一枚升级件 #19，并为它登记新活动 C2（#19 的铸造流水之后）
give_b_full_set()
t19 = exchange("SYNTH-ADDR-B")
ok(t19 > t18, "第三次兑换得到新升级件 #%s" % t19)
mint19 = max_event_id()
code, reg2 = call("POST", "/api/campaign/register",
                  {"start_event_id": mint19, "end_event_id": mint19})
ok(code == 200, "活动 C2 登记成功（单流水窗口，无转出）")
c2 = reg2["campaign_id"]
call("POST", "/api/campaign/open", {"campaign_id": c2})

db = get_conn(DB_PATH)
db.execute("CREATE TRIGGER IF NOT EXISTS fail_memorial BEFORE INSERT ON tokens "
           "WHEN NEW.kind = 'MEMORIAL' BEGIN "
           "SELECT RAISE(ABORT, 'forced memorial failure'); END")
db.commit()
db.close()
code, failed = call("POST", "/api/claim",
                    {"campaign_id": c2, "address": "SYNTH-ADDR-B", "token_id": t19})
ok(code == 500, "铸造失败接口返回 500")
db = get_conn(DB_PATH)
db.execute("DROP TRIGGER IF EXISTS fail_memorial")
db.commit()
ok(db.execute("SELECT COUNT(*) c FROM tokens WHERE kind = ?",
              (MEMORIAL_KIND,)).fetchone()["c"] == 2, "回滚后纪念件仍是原来两枚")
ok(db.execute("SELECT COUNT(*) c FROM claims WHERE campaign_id = ?",
              (c2,)).fetchone()["c"] == 0, "C2 无回执残留")
ok(db.execute("SELECT COUNT(*) c FROM events WHERE event_type IN "
              "('MINT_MEMORIAL','CLAIM_RECEIPT')").fetchone()["c"] == 4,
   "失败尝试未留下任何铸造/回执流水（仍只有 C1 的 4 条）")
db.close()

code, retry = call("POST", "/api/claim",
                   {"campaign_id": c2, "address": "SYNTH-ADDR-B", "token_id": t19})
ok(code == 200 and retry["replayed"] is False, "修复后同一申请重试成功")
mem19 = retry["memorial_token_id"]


# ---------- 8. 并发领取：恰好一次真实铸造 ----------
print("[8] 并发领取同一枚升级件")
# t18 在 C1 之后已转给 EXTERNAL-2，C2 快照里它的起点持有人是 EXTERNAL-2；
# 并发幂等改用始终在 B 名下、但尚未领取的 t19（重试成功后它已被领，故先取
# 一枚全新升级件 t20 来做并发）。
give_b_full_set()
t20 = exchange("SYNTH-ADDR-B")
mint20 = max_event_id()
code, reg3 = call("POST", "/api/campaign/register",
                  {"start_event_id": mint20, "end_event_id": mint20})
ok(code == 200, "活动 C3 登记成功（用于并发领取）")
c3 = reg3["campaign_id"]
call("POST", "/api/campaign/open", {"campaign_id": c3})

results = []
def worker():
    # 撞唯一约束的请求会收到 CLAIM_ALREADY_EXISTS（事务已回滚），
    # 按业务约定“失败可重试”再送一次即命中幂等分支
    for _ in range(10):
        resp = client.post("/api/claim", json={
            "campaign_id": c3, "address": "SYNTH-ADDR-B", "token_id": t20})
        j = resp.get_json()
        if resp.status_code == 200:
            results.append((resp.status_code, j.get("memorial_token_id"),
                            j.get("replayed")))
            return
        if j.get("error") != "CLAIM_ALREADY_EXISTS":
            results.append((resp.status_code, None, None))
            return
    results.append((500, None, None))
threads = [threading.Thread(target=worker) for _ in range(6)]
for t in threads:
    t.start()
for t in threads:
    t.join()
ok(len(results) == 6 and all(r[0] == 200 for r in results), "6 个并发领取全部 200")
ok(len({r[1] for r in results}) == 1, "全部返回同一个纪念件编号")
ok(sum(1 for r in results if r[2] is False) == 1
   and sum(1 for r in results if r[2] is True) == 5,
   "恰好 1 次真实铸造、5 次幂等重放")
db = get_conn(DB_PATH)
ok(db.execute("SELECT COUNT(*) c FROM claims WHERE campaign_id = ? AND token_id = ?",
              (c3, t20)).fetchone()["c"] == 1, "(活动,升级件) 唯一回执")
# 纪念件总数：C1 两枚 + C2 的 t19 一枚 + C3 的 t20 一枚 = 4
ok(db.execute("SELECT COUNT(*) c FROM tokens WHERE kind = ?",
              (MEMORIAL_KIND,)).fetchone()["c"] == 4,
   "全局纪念件总数 = 4（每枚合格升级件各一枚，无重复铸造）")
db.close()


# ---------- 9. 领取路径不扫全账：EXPLAIN QUERY PLAN 全部走索引 ----------
print("[9] 领取单点查询的执行计划核对")
db = get_conn(DB_PATH)
plans = {
    "claims 点查": db.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM claims WHERE campaign_id = ? AND token_id = ?",
        (c3, t20)).fetchall(),
    "资格点查": db.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM campaign_eligibility"
        " WHERE campaign_id = ? AND token_id = ?", (c3, t20)).fetchall(),
    "令牌主键查": db.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM tokens WHERE token_id = ?",
        (t20,)).fetchall(),
}
for name, rows in plans.items():
    text = " | ".join(r["detail"] for r in rows)
    ok("SCAN" not in text, "%s 走索引/主键、无全表扫描：%s" % (name, text))
# 登记用的有界流水查询同样带 id <= ? 边界
bounded = db.execute(
    "EXPLAIN QUERY PLAN SELECT id FROM events WHERE id <= ? AND event_type = 'TRANSFER'",
    (window_end,)).fetchall()
text = " | ".join(r["detail"] for r in bounded)
ok("SCAN events" not in text, "登记重放只扫索引边界内流水：%s" % text)
db.close()


# ---------- 10. 页面可访问 ----------
print("[10] 网页与接口冒烟")
for page in ("/", "/transfer", "/reward"):
    resp = client.get(page)
    ok(resp.status_code == 200 and b"html" in resp.data, "页面 %s 返回 200 HTML" % page)
code, data = call("GET", "/api/campaigns")
ok(code == 200 and {c["campaign_id"] for c in data["campaigns"]} == {c1, c2, c3},
   "活动列表包含 C1/C2/C3 且带合格数/领取数统计")

print("\nALL REWARD E2E TESTS PASSED")
