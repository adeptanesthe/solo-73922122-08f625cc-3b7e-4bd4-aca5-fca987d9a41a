# -*- coding: utf-8 -*-
"""最小总保留分的配料求解器。

问题：配方有 k 个槽（k <= 6），每槽需要一枚指定系列的旧件；同一枚旧件
最多用一次（编号各异），同一系列可能符合多个槽。目标是让被销毁旧件的
保留分总和最小。

做法：按槽位顺序做位掩码 DP。
  dp[mask] = 处理完前 popcount(mask) 个槽、已用候选集合为 mask 时的最小总分
  parent[mask] 记录最优转移中“当前槽选中的候选下标”，用于回溯清单。
候选至多 20 枚，掩码最多 2^20 ≈ 105 万，k <= 6 时实际只触及约 C(20,k)
量级的状态，配合按层推进（frontier）计算量很小。
同分时按候选编号字典序取胜，保证结果确定。
"""

from .recipe import MAX_SLOTS


class NoSolution(Exception):
    """材料槽无法全部凑齐。"""


def solve(slots, candidates, limit_candidates=True):
    """求解最低保留分配料方案。

    :param slots: 长度 <= 6 的系列元组，slots[i] 是第 i 槽要求的系列
    :param candidates: 候选旧件列表，元素为 (token_id, series, retain_score)
    :param limit_candidates: 是否强制“至多 20 枚”取样规则
    :return: (总分, 按槽位顺序的 token_id 列表, 按槽位顺序的候选明细列表)
    :raises NoSolution: 无法为每个槽配一枚编号各异的旧件
    """
    if len(slots) > MAX_SLOTS:
        raise NoSolution("配方槽位超过 %d 个" % MAX_SLOTS)

    if limit_candidates and len(candidates) > 20:
        # 取样规则：只取编号最小的 20 枚（编号唯一，排序确定）
        candidates = sorted(candidates, key=lambda item: item[0])[:20]

    k = len(slots)
    n = len(candidates)
    if k == 0:
        return 0, [], []
    if n < k:
        raise NoSolution("候选旧件数量不足以填满 %d 个材料槽" % k)

    # dp[mask]：最小总分；parent[mask]：最后一步选中的候选下标
    dp = {0: 0}
    parent = {}

    for slot_index, wanted_series in enumerate(slots):
        next_dp = {}
        # 只看符合当前槽系列的候选，且按编号升序，保证同分平手时取小编号
        fits = [
            idx for idx, item in enumerate(candidates)
            if item[1] == wanted_series
        ]
        if not fits:
            raise NoSolution("槽 %d 需要系列 %s，但候选中没有该系列旧件"
                             % (slot_index + 1, wanted_series))

        for mask, total in dp.items():
            for idx in fits:
                bit = 1 << idx
                if mask & bit:
                    continue  # 同一枚旧件不能进两个槽
                new_mask = mask | bit
                new_total = total + candidates[idx][2]
                old_total = next_dp.get(new_mask)
                if old_total is None or new_total < old_total:
                    next_dp[new_mask] = new_total
                    parent[new_mask] = idx
        dp = next_dp
        if not dp:
            raise NoSolution("处理到槽 %d 时已无法继续配料" % (slot_index + 1))

    # 全部 k 个槽处理完，取总分最小的掩码（平手按掩码升序 = 偏好小编号）
    best_mask = min(dp, key=lambda mask: (dp[mask], mask))
    best_score = dp[best_mask]

    # 沿 parent 回溯：每次得到“当时那一层槽”选中的候选，逆序还原
    chosen_indices = [0] * k
    mask = best_mask
    for slot_index in range(k - 1, -1, -1):
        idx = parent[mask]
        chosen_indices[slot_index] = idx
        mask &= ~(1 << idx)

    chosen_ids = [candidates[idx][0] for idx in chosen_indices]
    chosen_items = [
        {
            "slot": slot_index + 1,
            "token_id": candidates[idx][0],
            "series": candidates[idx][1],
            "retain_score": candidates[idx][2],
        }
        for slot_index, idx in enumerate(chosen_indices)
    ]
    return best_score, chosen_ids, chosen_items
