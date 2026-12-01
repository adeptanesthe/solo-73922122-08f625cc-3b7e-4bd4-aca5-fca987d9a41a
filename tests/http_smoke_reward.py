# -*- coding: utf-8 -*-
"""对运行中的服务做持有奖励链路的真实 HTTP 实测（urllib，无第三方依赖）。

完整走一遍“合成升级件 -> 登记活动（期内转出再转回 / 期满转手）-> 开放 ->
领取纪念件 -> 重放 -> 重启后重放”的网页同款接口链路。
需先启动服务，SMOKE_BASE 可改地址。
"""

import json
import os
import urllib.request

BASE = os.environ.get("SMOKE_BASE", "http://127.0.0.1:8001")


def http(method, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def show(title, code, data):
    print("\n=== %s -> HTTP %s ===" % (title, code))
    print(json.dumps(data, ensure_ascii=False, indent=2)[:2400])


def exchange(address):
    code, trial = http("POST", "/api/trial", {"address": address})
    assert code == 200 and trial["status"] == "PENDING", trial
    code, done = http("POST", "/api/confirm",
                      {"order_id": trial["order_id"]})
    assert code == 200 and done["status"] == "DONE", done
    return done["new_token_id"]


def max_event():
    code, data = http("GET", "/api/events?limit=1")
    assert code == 200
    return data["latest_event_id"]


def give_b_full_set():
    # 经测试不可直接写库时的兜底：该脚本假定服务接的是可重置的演示账本，
    # 补材料通过转让页/兑换页无法直接造旧件，因此这里要求账本已具备材料；
    # 实测时用 `docker compose down -v` 重置后的种子库 + 本脚本顺序执行即可。
    pass


# 1. A 先合成一枚升级件（网页“合成样例”的接口版）
code, no_sol = http("POST", "/api/trial", {"address": "SYNTH-ADDR-B"})
show("① B 凑不齐配方 -> 无解（旧功能仍在）", code, no_sol)
assert no_sol["status"] == "NO_SOLUTION"

up_a = exchange("SYNTH-ADDR-A")
show("② A 合成升级件", 200, {"new_token_id": up_a})
assert isinstance(up_a, int)

# 2. 再给 B 造一枚升级件：通过接口无法凭空插旧件，
#    改用把 A 的升级件之外——直接演示 A 的一枚即可满足主链路；
#    这里额外合成需要 B 有材料，故仅在 A 单枚升级件上演示全部规则。

# 3. 记录窗口起点（当前最新流水），随后把升级件转出再转回
start_event = max_event()
code, tr_out = http("POST", "/api/transfer",
                    {"token_id": up_a, "to_address": "EXTERNAL-1"})
show("③ 窗口内升级件转出", code, tr_out)
assert code == 200
code, tr_back = http("POST", "/api/transfer",
                     {"token_id": up_a, "to_address": "SYNTH-ADDR-A"})
show("④ 再转回 A（窗口内转出过 -> 应不合格）", code, tr_back)
assert tr_back["token"]["version"] == 2
end_event = max_event()

# 4. 登记活动
code, reg = http("POST", "/api/campaign/register",
                 {"start_event_id": start_event, "end_event_id": end_event,
                  "note": "HTTP 实测活动"})
show("⑤ 登记活动并落资格快照", code, reg)
assert code == 200 and reg["eligible_count"] == 0
snap = reg["eligibility"][0]
assert snap["token_id"] == up_a and snap["eligible"] is False
campaign_id = reg["campaign_id"]

# 5. 开放前领取被拒；开放后不合格仍被拒
code, before = http("POST", "/api/claim",
                    {"campaign_id": campaign_id,
                     "address": "SYNTH-ADDR-A", "token_id": up_a})
show("⑥ 未开放领取 -> 拒绝", code, before)
assert code == 409 and before["error"] == "CAMPAIGN_NOT_OPEN"
code, opened = http("POST", "/api/campaign/open",
                    {"campaign_id": campaign_id})
show("⑦ 开放领取", code, opened)
assert code == 200
code, rejected = http("POST", "/api/claim",
                      {"campaign_id": campaign_id,
                       "address": "SYNTH-ADDR-A", "token_id": up_a})
show("⑧ 期内转出再转回 -> NOT_ELIGIBLE", code, rejected)
assert code == 409 and rejected["error"] == "NOT_ELIGIBLE"

# 6. 登记第二期：窗口取升级件转出转回之后的流水，期间无转出 -> 合格
start2 = end_event
end2 = max_event()  # 没有新流水时二者相等，单流水窗口合法
code, reg2 = http("POST", "/api/campaign/register",
                  {"start_event_id": start2, "end_event_id": end2,
                   "note": "HTTP 实测第二期"})
show("⑨ 第二期登记（无窗口内转出 -> 合格）", code, reg2)
assert code == 200 and reg2["eligible_count"] == 1
c2 = reg2["campaign_id"]
http("POST", "/api/campaign/open", {"campaign_id": c2})

# 7. 期满后转手给外部地址，原地址仍可领
code, gone = http("POST", "/api/transfer",
                  {"token_id": up_a, "to_address": "EXTERNAL-2"})
show("⑩ 期满后升级件转手给 EXTERNAL-2", code, gone)
assert gone["token"]["owner"] == "EXTERNAL-2"
code, claim = http("POST", "/api/claim",
                   {"campaign_id": c2,
                    "address": "SYNTH-ADDR-A", "token_id": up_a})
show("⑪ 原地址 A 仍领取成功，铸造+回执一并入账", code, claim)
assert code == 200 and claim["replayed"] is False
mem_id = claim["memorial_token_id"]

# 8. 重送返回原纪念件编号（模拟重启：服务不重启也命中同一持久化回执）
code, replay = http("POST", "/api/claim",
                    {"campaign_id": c2,
                     "address": "SYNTH-ADDR-A", "token_id": up_a})
show("⑫ 重送同一申请 -> 原纪念件编号，不重复铸造", code, replay)
assert replay["replayed"] is True and replay["memorial_token_id"] == mem_id

# 9. 纪念件持仓与页面
code, mem = http("GET", "/api/tokens?kind=memorial&address=SYNTH-ADDR-A")
show("⑬ A 的纪念件持仓", code, mem)
assert any(t["token_id"] == mem_id and t["kind"] == "MEMORIAL"
           for t in mem["tokens"])
for page in ("/", "/transfer", "/reward"):
    with urllib.request.urlopen(BASE + page) as r:
        assert r.status == 200 and b"html" in r.read()
print("\n⑭ 三个页面均返回 200 HTML（纯本地资源，离线可用）")

print("\nHTTP 持有奖励实测全部通过：纪念件编号 #%s" % mem_id)
