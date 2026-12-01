# 旧 NFT 离线兑换页（Flask + SQLite + Docker Compose）

旧 NFT 可兑换一枚升级版。持有人希望尽量留住自己看重的旧件，因此系统按
**总保留分最低**给出销毁清单。全部页面与接口均为本地资源，无任何外网依赖。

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

## 目录结构

```
app/
  __init__.py        Flask 路由与事务逻辑（试算/确认/转让/查询）
  recipe.py          内置地址、固定配方、初始种子账本
  solver.py          最低保留分 DP 求解器
  db.py              SQLite 连接、建表、播种、兼容迁移
  templates/         exchange.html（兑换页）、transfer.html（转让页）
  static/style.css   本地样式
tests/
  test_solver.py     求解器单测（最优解、无解、平手、20 上限、6 槽）
  test_e2e.py        Flask 测试客户端端到端（作废、原子回滚、幂等、边界）
  http_smoke.py      对真实运行服务的 HTTP 实测
Dockerfile / docker-compose.yml / requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build
# 打开 http://localhost:8000/        兑换页
#      http://localhost:8000/transfer 转让页
```

容器首次启动自动建表并写入 15 枚种子旧件（A 址 10 枚、B 址 5 枚；B 缺
EARTH，访问即可看到“无解”分支）。账本保存在命名卷 `nft-ledger` 中，
重启容器不丢数据；重置账本：`docker compose down -v` 后重新启动。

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
| `GET /api/tokens?address=...` | 某地址当前未销毁旧件（含版本号） |
| `POST /api/trial` `{address}` | 试算，返回销毁清单与 `order_id`；无解返回 `NO_SOLUTION` |
| `POST /api/confirm` `{order_id}` | 校验未变动后同事务销毁+铸造；变动返回 409 `STALE`；重放已办单返回 `replayed=true` |
| `POST /api/transfer` `{token_id,to_address}` | 转让，版本号自增；已销毁 409、转给本人 400 |

## 测试

```bash
python tests/test_solver.py     # 求解器单测
python tests/test_e2e.py        # 端到端（含触发器强制失败的原子性验证）
python tests/http_smoke.py      # 需先启动服务，SMOKE_BASE 可改地址
```
