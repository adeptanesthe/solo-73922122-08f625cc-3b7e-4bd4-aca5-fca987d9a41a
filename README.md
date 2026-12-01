# 旧 NFT 离线兑换页（Flask + SQLite + Docker Compose）

旧 NFT 可兑换一枚升级版。持有人希望尽量留住自己看重的旧件，因此系统按
**总保留分最低**给出销毁清单。全部页面与接口均为本地资源，无任何外网依赖。

升级版上线后另有**持有奖励活动**：运营员在离线页登记一次活动（起止两个已
入账流水号），系统按流水重放资格并落快照；开放后持有人凭“地址 + 升级件
编号”领取一枚纪念 NFT。领取只点查快照、不扫全账，重送/重启都返回同一
纪念件编号。

## 业务规则与实现对照

| 需求 | 实现 |
| --- | --- |
| 两个内置合成地址、一份固定配方 | `app/recipe.py` 常量：`SYNTH-ADDR-A/B`；配方 4 槽（≤6），其中 FIRE 同时符合槽 2、槽 3 |
| 每枚旧件有唯一编号、系列、整数保留分 | `tokens` 表：`token_id` 自增主键（旧件/升级版共用编号空间，天然不撞号） |
| 每槽一枚、编号各异，同一系列可符合多槽 | `app/solver.py` 位掩码 DP，按槽推进，掩码保证一枚旧件不进两个槽 |
| 至多取本地址 20 枚旧件 | 试算只对编号最小的 20 枚持仓取样（`MAX_CANDIDATES`），单测 `test_candidate_cap_20` 覆盖 |
| 总保留分最低，凑不齐提示无解 | DP 求最小总分，同分按小编号决胜；无解返回 `status=NO_SOLUTION`，不生成订单 |
| 试算期间另一页仍能转让 | `/transfer` 页面 + `POST /api/transfer`，不读取也不锁定订单 |
| 清单内旧件取样后转出过即作废，转回也算 | `tokens.version` 每次转让自增；试算快照版本，确认时版本/归属/销毁状态任一不符即 `STALE`，订单置 `FAILED` |
| 清单外转手不影响原单 | 确认只校验清单内编号；实测中 8 号（WIND）转出后原单照常确认 |
| 确认只销毁清单旧件，同时铸一枚升级版并显示新编号 | 单事务内逐条 `burned=1` + 插入一枚 `UPGRADED`，响应返回 `new_token_id` |
| 失败时账面照旧 | `BEGIN IMMEDIATE` 事务包裹全部写操作，异常即 `rollback`；触发器强制铸造失败的实测验证零痕迹 |
| 重送已办单返回原结果 | DONE 订单直接返回存档 `result`（`replayed=true`），不再次销毁/铸造 |
| 账本存 SQLite、Docker Compose 启动 | `docker-compose.yml` + 命名卷 `nft-ledger` 持久化 `/data/nft_ledger.db` |
| 期满转出升级件，原持有人仍可凭持有记录领纪念件 | 资格只看登记时的流水快照，与领取时的当前持有人无关；`campaign_eligibility` 固化“窗口起点持有人” |
| 运营登记一次活动，填起止两个已入账流水号 | `POST /api/campaign/register` 校验两个 `events.id` 均已入账、同序，同区间不可重复登记（409） |
| 起始流水入账后升级件归申领地址，直到截止流水入账都未转出 | 有界重放 `id ≤ 截止号` 的 MINT_UPGRADED/TRANSFER 流水，固化起点归属并统计窗口内转出次数 |
| 期内转出再转回也失去资格 | 窗口 `(start, end]` 内出现任何一笔 TRANSFER 即判 `eligible=0`，原因落 `reason` 字段 |
| 登记期间转让、兑换照常入账 | 登记事务只对 events 有界只读，写锁仅覆盖 campaigns/eligibility 两张新表的短暂写入 |
| 开放后凭地址和升级件编号领取，单次领取不扫全账 | `POST /api/claim` 仅对 claims/campaign_eligibility/tokens 做索引点查；`EXPLAIN QUERY PLAN` 无 SCAN |
| 每枚合格升级件只铸一枚纪念 NFT | 唯一约束 `(campaign_id, token_id)` 兜底；纪念件 `kind=MEMORIAL`，与旧件/升级件共用编号空间 |
| 铸造和回执一并入账，失败可重试 | `MINT_MEMORIAL` + `CLAIM_RECEIPT` 同事务，异常整体回滚零痕迹，重试同一申请即可成功 |
| 原地址重送同一申请，重启后也返回原纪念件编号 | 回执落 `claims` 表；重放返回存档编号（`replayed=true`），状态全在 SQLite，应用无内存状态 |

## 目录结构

```
app/
  __init__.py        Flask 路由与事务逻辑（试算/确认/转让/活动/领取/查询）
  recipe.py          内置地址、固定配方、初始种子账本、令牌种类常量
  solver.py          最低保留分 DP 求解器
  reward.py          持有奖励：有界流水资格重放、活动登记/开放、纪念件领取
  db.py              SQLite 连接、建表、播种、兼容迁移、有界查询
  templates/         exchange.html（兑换页）、transfer.html（转让页）、reward.html（持有奖励页）
  static/style.css   本地样式
tests/
  test_solver.py       求解器单测（最优解、无解、平手、20 上限、6 槽）
  test_e2e.py          兑换链路端到端（作废、原子回滚、幂等、边界）
  test_reward.py       持有奖励端到端（期内转出再转回、期满转手、重启幂等、失败重试、并发、不扫全账）
  http_smoke.py        兑换链路对真实运行服务的 HTTP 实测
  http_smoke_reward.py 持有奖励链路对真实运行服务的 HTTP 实测
Dockerfile / docker-compose.yml / requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/        兑换页
#      http://localhost:8000/transfer 转让页
#      http://localhost:8000/reward   持有奖励页
```

容器首次启动自动建表并写入 15 枚种子旧件（A 址 10 枚、B 址 5 枚；B 缺
EARTH，访问即可看到“无解”分支）。账本保存在命名卷 `nft-ledger` 中，
重启容器不丢数据；重置账本：`docker compose down -v` 后重新启动。

## 持有奖励网页操作样例（全部可在 /reward 页点完）

1. 在**兑换页**合成至少一枚升级件（销毁 4 枚旧件，铸 1 枚 `UPGRADED`）。
2. 进 **/reward**：“流水核对”里找到升级件铸造流水号作为**起始号**；
   想演示失格可先到转让页把升级件转出再转回，取转回流水号为**截止号**。
3. “运营登记”填起止号 → 页面直接列出每枚升级件的合格/不合格与原因
   （期内转出再转回显示“窗口内存在 2 笔转出流水”）。
4. 活动列表点“开放领取”；再演示“期满后转手”：转让页把一枚**合格**升级件
   转给外部地址，资格快照不会变化。
5. “领取纪念件”填活动 ID、原地址、升级件编号 → 得到一枚 `MEMORIAL`
   纪念 NFT，铸造与回执两条流水一并入账；重送同一申请始终返回同一编号。

## 不用容器的本地运行方式

```bash
pip install -r requirements.txt
NFT_DB_PATH=data/local.db python -m gunicorn \
  --bind 127.0.0.1:8000 --workers 1 --threads 8 app:app
```

## HTTP 接口摘要

| 方法/路径 | 说明 |
| --- | --- |
| `GET /api/config` | 内置地址、固定配方、槽位/取样上限 |
| `GET /api/tokens?address=...&kind=old\|upgraded\|memorial\|all` | 按地址/种类查令牌；无地址默认返回全部（旧行为兼容） |
| `POST /api/trial` `{address}` | 试算，返回销毁清单与 `order_id`；无解返回 `NO_SOLUTION` |
| `POST /api/confirm` `{order_id}` | 校验未变动后同事务销毁+铸造；变动返回 409 `STALE`；重放已办单返回 `replayed=true` |
| `POST /api/transfer` `{token_id,to_address}` | 转让旧件或升级件，版本号自增；已销毁 409、转给本人 400 |
| `GET /api/events?max_id=&limit=` | 有界流水查询，只取 `id ≤ max_id`，供登记前核对流水号 |
| `POST /api/campaign/register` `{start_event_id,end_event_id,note}` | 登记活动并落资格快照；流水未入账 404、区间倒置 400、重复登记 409 |
| `POST /api/campaign/open` `{campaign_id}` | 开放领取（重复开放幂等） |
| `GET /api/campaigns` / `GET /api/campaign/<id>` | 活动列表（含合格数/领取数）/ 活动详情（资格快照 + 回执） |
| `POST /api/claim` `{campaign_id,address,token_id}` | 领取纪念 NFT；未开放/不合格/地址不符均 409；重放返回 `replayed=true` 与原纪念件编号 |

## 测试

```bash
python tests/test_solver.py        # 求解器单测
python tests/test_e2e.py           # 兑换链路端到端（含触发器强制失败的原子性验证）
python tests/test_reward.py        # 持有奖励端到端（含重启幂等、并发唯一铸造、执行计划核对）
# 以下两个脚本需先启动服务，SMOKE_BASE 可改地址：
python tests/http_smoke.py
python tests/http_smoke_reward.py
```
