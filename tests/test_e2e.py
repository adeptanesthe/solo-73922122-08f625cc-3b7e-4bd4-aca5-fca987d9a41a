# -*- coding: utf-8 -*-
"""端到端业务测试：用 Flask 测试客户端 + 临时 SQLite 账本跑完整流程。

覆盖：
 1. 配方/持仓只读接口
 2. 地址 A 试算得到最低保留分清单；地址 B 缺 EARTH，提示无解
 3. 清单内旧件转出（再转回）后确认 -> STALE，订单作废，需重新试算
 4. 清单外旧件转手不影响原单
 5. 销毁与铸造的原子性：用 SQLite 触发器人为让铸造失败，账面完全不变，
    失败订单保持 PENDING，修复后重试同一订单可成功入账
 6. 已办单重放：直接返回原结果，不重复销毁/铸造
 7. 边界：非内置地址、未知订单、已销毁不可转让、不能转给本人
"""

import os
import sys
import tempfile
import threading

_tmp = tempfile.mkdtemp(prefix="nft-e2e-")
DB_PATH = os.path.join(_tmp, "e2e.db")
os.environ["NFT_DB_PATH"] = DB_PATH
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402
from app.db import get_conn  # noqa: E402

app = create_app(DB_PATH)
client = app.test_client()


def call(method, path, body=None):
    resp = client.open(path, method=method, json=body)
    return resp.status_code, resp.get_json()


def assert_true(cond, msg):
    if not cond:
        raise AssertionError(msg)
    print("  OK:", msg)


# ---------- 1. 只读接口 ----------
print("[1] 只读接口")
code, data = call("GET", "/api/config")
assert code == 200 and len(data["synth_addresses"]) == 2
assert_true(data["max_slots"] == 4, "固定配方 4 个槽（<=6）")
assert_true([s["series"] for s in data["recipe"]] == ["EARTH", "FIRE", "FIRE", "WATER"],
            "同一系列 FIRE 符合两个槽")

code, data = call("GET", "/api/tokens?address=SYNTH-ADDR-A")
assert code == 200 and len(data["tokens"]) == 10
assert_true(len(data["tokens"]) == 10, "地址 A 初始持有 10 枚旧件")

code, data = call("GET", "/api/tokens?address=SYNTH-ADDR-B")
assert_true(code == 200 and len(data["tokens"]) == 5, "地址 B 初始持有 5 枚旧件")


# ---------- 2. 试算与无解 ----------
print("[2] 试算：A 有解、B 无解")
code, trial_a = call("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
assert code == 200 and trial_a["status"] == "PENDING"
assert_true(trial_a["total_retain_score"] == 70, "总保留分 70 = 10+15+25+20（最低）")
assert_true([c["token_id"] for c in trial_a["burn_candidates"]] == [1, 3, 4, 6],
            "销毁清单编号 [1,3,4,6]，每槽一枚且编号各异")

code, trial_b = call("POST", "/api/trial", {"address": "SYNTH-ADDR-B"})
assert_true(code == 200 and trial_b["status"] == "NO_SOLUTION", "B 返回 NO_SOLUTION 而非报错")
assert_true("order_id" not in trial_b, "无解不生成订单")


# ---------- 3. 清单内转出再转回 -> STALE ----------
print("[3] 清单内旧件转出（再转回）后确认作废")
order_stale = trial_a["order_id"]
victim = trial_a["burn_candidates"][0]["token_id"]  # 1 号
code, _ = call("POST", "/api/transfer", {"token_id": victim, "to_address": "EXTERNAL-1"})
assert code == 200
code, _ = call("POST", "/api/transfer", {"token_id": victim, "to_address": "SYNTH-ADDR-A"})
assert code == 200
code, stale = call("POST", "/api/confirm", {"order_id": order_stale})
assert_true(code == 409 and stale["error"] == "STALE", "确认被拒：STALE")
assert_true(stale["stale_token_ids"] == [victim], "明确指出作废的清单编号 %s" % victim)

db = get_conn(DB_PATH)
row = db.execute("SELECT status FROM orders WHERE order_id=?", (order_stale,)).fetchone()
assert_true(row["status"] == "FAILED", "订单落账为 FAILED")
still_alive = db.execute(
    "SELECT burned, owner FROM tokens WHERE token_id=?", (victim,)).fetchone()
assert_true(still_alive["burned"] == 0 and still_alive["owner"] == "SYNTH-ADDR-A",
            "作废不销毁任何旧件，账面保持")
db.close()

# 重新试算得到新订单
code, trial_fresh = call("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
assert_true(code == 200 and trial_fresh["status"] == "PENDING"
            and trial_fresh["order_id"] != order_stale, "作废后重新试算生成新订单")
order_ok = trial_fresh["order_id"]
assert_true([c["token_id"] for c in trial_fresh["burn_candidates"]] == [1, 3, 4, 6],
            "状态恢复后新订单清单与原最优解一致")


# ---------- 4. 清单外转手不影响原单 ----------
print("[4] 清单外旧件(8号)转手，新订单仍有效")
code, data = call("POST", "/api/transfer",
                  {"token_id": 8, "to_address": "EXTERNAL-1"})
assert_true(code == 200 and data["token"]["owner"] == "EXTERNAL-1",
            "试算期间转让页可转手清单外旧件 8")


# ---------- 5. 原子性：铸造失败整体回滚，修复后重试成功 ----------
print("[5] 原子性：人为让铸造失败，销毁一并回滚；修复后重试入账")
db = get_conn(DB_PATH)
db.execute("CREATE TRIGGER IF NOT EXISTS fail_mint BEFORE INSERT ON tokens "
           "WHEN NEW.kind = 'UPGRADED' BEGIN SELECT RAISE(ABORT, 'forced mint failure'); END")
db.commit()
db.close()

code, failed = call("POST", "/api/confirm", {"order_id": order_ok})
assert_true(code == 500, "铸造失败接口返回 500")
db = get_conn(DB_PATH)
db.execute("DROP TRIGGER IF EXISTS fail_mint")
db.commit()
for tid in (1, 3, 4, 6):
    row = db.execute("SELECT burned, owner FROM tokens WHERE token_id=?", (tid,)).fetchone()
    assert_true(row["burned"] == 0 and row["owner"] == "SYNTH-ADDR-A",
                "回滚后旧件 %s 仍在 A 名下且未销毁" % tid)
assert_true(db.execute("SELECT COUNT(*) c FROM events WHERE event_type='BURN'").fetchone()["c"] == 0,
            "回滚后没有留下任何 BURN 流水")
assert_true(db.execute("SELECT COUNT(*) c FROM tokens WHERE kind='UPGRADED'").fetchone()["c"] == 0,
            "回滚后没有任何升级版")
row = db.execute("SELECT status FROM orders WHERE order_id=?", (order_ok,)).fetchone()
assert_true(row["status"] == "PENDING", "失败订单保持 PENDING，账面照旧，可重试")
db.close()

# 修复后重试同一订单 -> 成功
code, confirm_ok = call("POST", "/api/confirm", {"order_id": order_ok})
assert_true(code == 200 and confirm_ok["status"] == "DONE", "重试确认成功")
assert_true(confirm_ok["burned_token_ids"] == [1, 3, 4, 6], "仅销毁清单内 4 枚旧件")
new_id = confirm_ok["new_token_id"]
assert_true(isinstance(new_id, int) and new_id > 10,
            "铸造 1 枚升级版，新编号 %s 与旧编号不冲突" % new_id)
assert_true(confirm_ok["new_series"] == "UPGRADED", "升级版系列为 UPGRADED")

db = get_conn(DB_PATH)
burned = db.execute("SELECT token_id FROM tokens WHERE burned=1 ORDER BY token_id").fetchall()
assert_true([r["token_id"] for r in burned] == [1, 3, 4, 6], "账本：仅 1/3/4/6 标记销毁")
upg = db.execute("SELECT * FROM tokens WHERE kind='UPGRADED'").fetchall()
assert_true(len(upg) == 1 and upg[0]["token_id"] == new_id and upg[0]["owner"] == "SYNTH-ADDR-A",
            "账本：恰好一枚升级版归 A 所有")
events = [r["event_type"] for r in db.execute("SELECT event_type FROM events").fetchall()]
assert_true(events.count("BURN") == 4 and events.count("MINT_UPGRADED") == 1,
            "事件流水：4 条 BURN + 1 条 MINT_UPGRADED（失败尝试未留痕）")
holding_a = db.execute(
    "SELECT COUNT(*) c FROM tokens WHERE owner='SYNTH-ADDR-A' AND burned=0 AND kind='OLD'").fetchone()["c"]
assert_true(holding_a == 5, "A 剩余未销毁旧件 5 枚（10 - 4 销毁 - 1 转出）")
db.close()


# ---------- 6. 已办单重放 ----------
print("[6] 重送已办单")
code, replay = call("POST", "/api/confirm", {"order_id": order_ok})
assert_true(code == 200 and replay["replayed"] is True, "直接返回原结果")
assert_true(replay["new_token_id"] == new_id and replay["burned_token_ids"] == [1, 3, 4, 6],
            "原结果内容一致（同一升级版编号、同一销毁清单）")
db = get_conn(DB_PATH)
assert_true(db.execute("SELECT COUNT(*) c FROM tokens WHERE kind='UPGRADED'").fetchone()["c"] == 1,
            "没有重复铸造，仍只有一枚升级版")
assert_true(db.execute("SELECT COUNT(*) c FROM events WHERE event_type='MINT_UPGRADED'").fetchone()["c"] == 1,
            "没有新增铸造流水")
db.close()


# ---------- 7. 边界校验与并发幂等 ----------
print("[7] 边界校验与并发幂等")
code, data = call("POST", "/api/trial", {"address": "0x-not-built-in"})
assert_true(code == 400 and data["error"] == "BAD_ADDRESS", "非内置地址拒绝试算")
code, data = call("POST", "/api/confirm", {"order_id": "nope"})
assert_true(code == 404 and data["error"] == "ORDER_NOT_FOUND", "未知订单 404")
code, data = call("POST", "/api/transfer", {"token_id": 1, "to_address": "EXTERNAL-1"})
assert_true(code == 409 and data["error"] == "TOKEN_BURNED", "已销毁旧件不可转让")
code, data = call("POST", "/api/transfer", {"token_id": 2, "to_address": "SYNTH-ADDR-A"})
assert_true(code == 400 and data["error"] == "SAME_OWNER", "不能转给本人")

# 并发确认同一订单：恰好一次真实入账，其余全部幂等重放，账本无重复
code, trial_c = call("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
# A 的 FIRE 已烧掉两枚，此时应无解；换用仍有完整材料的场景：先给 B 补一枚 EARTH
if trial_c["status"] == "NO_SOLUTION":
    db = get_conn(DB_PATH)
    db.execute("INSERT INTO tokens(kind, series, retain_score, owner)"
               " VALUES ('OLD', 'EARTH', 9, 'SYNTH-ADDR-B')")
    db.commit()
    db.close()
    code, trial_c = call("POST", "/api/trial", {"address": "SYNTH-ADDR-B"})
assert_true(trial_c["status"] == "PENDING", "并发测试准备出一个可办订单")
oid_c = trial_c["order_id"]
concurrent = []
def worker():
    resp = client.post("/api/confirm", json={"order_id": oid_c})
    j = resp.get_json()
    concurrent.append((resp.status_code, j.get("status"), j.get("replayed")))
threads = [threading.Thread(target=worker) for _ in range(6)]
for t in threads:
    t.start()
for t in threads:
    t.join()
assert_true(len(concurrent) == 6 and all(x[0] == 200 and x[1] == "DONE" for x in concurrent),
            "6 个并发确认全部 200 DONE（无 STALE 误判）")
assert_true(sum(1 for x in concurrent if x[2] is False) == 1, "恰好 1 次真实入账")
assert_true(sum(1 for x in concurrent if x[2] is True) == 5, "其余 5 次幂等重放")
db = get_conn(DB_PATH)
assert_true(db.execute("SELECT COUNT(*) c FROM tokens WHERE kind='UPGRADED'").fetchone()["c"] == 2,
            "两笔订单共铸造 2 枚升级版，无重复铸造")
db.close()

print("\nALL E2E TESTS PASSED")
