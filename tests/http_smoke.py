# -*- coding: utf-8 -*-
"""对运行中的服务做真实 HTTP 实测（urllib，无第三方依赖）。

顺序经过安排：先在“未销毁任何旧件”的完整账本上演示
试算 → 清单内转手（再转回）→ 作废 → 重算 → 清单外转手 → 确认 → 重放。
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
    print(json.dumps(data, ensure_ascii=False, indent=2))


# 1. 地址 B 无解
code, no_sol = http("POST", "/api/trial", {"address": "SYNTH-ADDR-B"})
show("① 地址 B 凑不齐 -> 无解提示", code, no_sol)
assert no_sol["status"] == "NO_SOLUTION" and "order_id" not in no_sol

# 2. 地址 A 试算
code, trial = http("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
show("② 地址 A 试算最低保留分清单", code, trial)
oid = trial["order_id"]
listed = [c["token_id"] for c in trial["burn_candidates"]]
assert code == 200 and trial["total_retain_score"] == 70 and listed == [1, 3, 4, 6]

# 3. 清单内旧件转出，再转回
victim = listed[0]  # 1 号
code, tr_out = http("POST", "/api/transfer", {"token_id": victim, "to_address": "EXTERNAL-1"})
show("③ 转让页：清单内旧件 %s 转出" % victim, code, tr_out)
assert tr_out["token"]["version"] == 1
code, tr_back = http("POST", "/api/transfer", {"token_id": victim, "to_address": "SYNTH-ADDR-A"})
show("④ 该旧件再转回 A（版本号已不回落）", code, tr_back)
assert tr_back["token"]["version"] == 2 and tr_back["token"]["owner"] == "SYNTH-ADDR-A"

# 4. 原单确认 -> STALE
code, stale = http("POST", "/api/confirm", {"order_id": oid})
show("⑤ 确认原单 -> STALE，提示需重算", code, stale)
assert code == 409 and stale["error"] == "STALE" and stale["stale_token_ids"] == [victim]

# 5. 重新试算
code, trial2 = http("POST", "/api/trial", {"address": "SYNTH-ADDR-A"})
show("⑥ 作废后重新试算得到新订单（清单仍为 [1,3,4,6]）", code, trial2)
oid2 = trial2["order_id"]
assert trial2["status"] == "PENDING" and oid2 != oid
assert [c["token_id"] for c in trial2["burn_candidates"]] == [1, 3, 4, 6]

# 6. 清单外旧件转手，原单不受影响
code, tr_other = http("POST", "/api/transfer", {"token_id": 8, "to_address": "EXTERNAL-1"})
show("⑦ 转让页：清单外旧件 8 转出", code, tr_other)
code, holdings = http("GET", "/api/tokens?address=SYNTH-ADDR-A")
assert all(t["token_id"] != 8 for t in holdings["tokens"])

# 7. 确认：销毁 + 铸造一并入账
code, done = http("POST", "/api/confirm", {"order_id": oid2})
show("⑧ 确认新订单：销毁 4 枚并铸造升级版，显示新编号", code, done)
assert done["status"] == "DONE" and done["burned_token_ids"] == [1, 3, 4, 6]
new_id = done["new_token_id"]
assert isinstance(new_id, int) and new_id > 10

# 8. 重放已办单
code, replay = http("POST", "/api/confirm", {"order_id": oid2})
show("⑨ 重送已办单 -> 原结果直接返回，不重复销毁/铸造", code, replay)
assert replay["replayed"] is True and replay["new_token_id"] == new_id

# 9. 页面可访问
for page in ("/", "/transfer"):
    with urllib.request.urlopen(BASE + page) as r:
        assert r.status == 200 and b"html" in r.read()
print("\n⑩ 页面 / 与 /transfer 均返回 200 HTML（纯本地资源，离线可用）")

print("\nHTTP 实测全部通过：新升级版编号 #%s" % new_id)
