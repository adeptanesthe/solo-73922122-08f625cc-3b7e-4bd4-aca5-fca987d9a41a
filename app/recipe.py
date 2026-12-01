# -*- coding: utf-8 -*-
"""固定配方与两个内置合成地址。

配方是“离线兑换页”的内置常量：最多 6 个材料槽，每个槽只接收指定系列的
旧件；同一系列可以符合多个槽（本配方里 FIRE 就出现了两次）。
"""

# 两个内置合成地址（离线演示用的固定标识）
SYNTH_ADDRESSES = (
    "SYNTH-ADDR-A",
    "SYNTH-ADDR-B",
)

# 升级版 NFT 的系列名
UPGRADED_KIND = "UPGRADED"

# 持有奖励纪念 NFT 的系列名
MEMORIAL_KIND = "MEMORIAL"

# 配方最多 6 个材料槽
MAX_SLOTS = 6

# 每次试算最多从本地址持有的旧件中取 20 枚参与
MAX_CANDIDATES = 20

# 固定配方：槽位 -> 该槽接受的旧件系列。
# 槽位有顺序意义；同一系列（FIRE）同时符合槽 2 和槽 3。
RECIPE_SLOTS = (
    "EARTH",
    "FIRE",
    "FIRE",
    "WATER",
)

# 初始账本：每个地址持有的旧件（编号唯一，保留分为整数，越低越愿意销毁）
# 地址 A 恰好能凑齐配方；地址 B 缺 EARTH，用于演示“无解”。
SEED_HOLDINGS = {
    "SYNTH-ADDR-A": [
        (1,  "EARTH", 10),
        (2,  "EARTH", 30),
        (3,  "FIRE",  15),
        (4,  "FIRE",  25),
        (5,  "FIRE",  40),
        (6,  "WATER", 20),
        (7,  "WATER", 35),
        # 与配方无关的其他旧件，保证“清单外旧件转手不影响原单”可演示
        (8,  "WIND",  5),
        (9,  "WIND",  50),
        (10, "EARTH", 60),
    ],
    "SYNTH-ADDR-B": [
        (11, "FIRE",  12),
        (12, "FIRE",  22),
        (13, "WATER", 18),
        (14, "WATER", 28),
        # 只有一枚 EARTH 且留作他用？——这里干脆不放 EARTH，凑不齐槽 1
        (15, "WIND",  7),
    ],
}


def recipe_view():
    """对外暴露的配方视图（槽位从 1 开始编号，便于页面展示）。"""
    return [
        {"slot": index + 1, "series": series}
        for index, series in enumerate(RECIPE_SLOTS)
    ]
