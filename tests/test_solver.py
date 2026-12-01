# -*- coding: utf-8 -*-
"""求解器单元测试：直接调用 solver，不依赖 Web。"""

import os
import sys
import tempfile

# 导入 app 包会构造 Flask 应用并初始化账本，单测里指向临时库
_tmp = tempfile.mkdtemp(prefix="nft-solver-")
os.environ["NFT_DB_PATH"] = os.path.join(_tmp, "test.db")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.solver import NoSolution, solve  # noqa: E402


def test_basic_minimum_and_slot_mapping():
    # 与 app/recipe.py 中地址 A 的种子数据一致
    candidates = [
        (1, "EARTH", 10), (2, "EARTH", 30), (3, "FIRE", 15), (4, "FIRE", 25),
        (5, "FIRE", 40), (6, "WATER", 20), (7, "WATER", 35), (8, "WIND", 5),
        (9, "WIND", 50), (10, "EARTH", 60),
    ]
    score, ids, details = solve(("EARTH", "FIRE", "FIRE", "WATER"), candidates)
    assert score == 70, score  # 10 + 15 + 25 + 20
    assert ids == [1, 3, 4, 6], ids
    assert [d["slot"] for d in details] == [1, 2, 3, 4]
    assert len(set(ids)) == 4  # 编号各异
    print("PASS test_basic_minimum_and_slot_mapping")


def test_no_solution_when_series_missing():
    candidates = [(11, "FIRE", 12), (12, "FIRE", 22), (13, "WATER", 18),
                  (14, "WATER", 28), (15, "WIND", 7)]
    try:
        solve(("EARTH", "FIRE", "FIRE", "WATER"), candidates)
    except NoSolution:
        print("PASS test_no_solution_when_series_missing")
        return
    raise AssertionError("应当无解")


def test_no_solution_when_not_enough_for_duplicate_slot():
    # 两个 FIRE 槽但只有一枚 FIRE
    candidates = [(1, "EARTH", 1), (2, "FIRE", 2), (3, "WATER", 3)]
    try:
        solve(("EARTH", "FIRE", "FIRE", "WATER"), candidates)
    except NoSolution:
        print("PASS test_no_solution_when_not_enough_for_duplicate_slot")
        return
    raise AssertionError("应当无解")


def test_tie_break_prefers_smaller_id():
    # 同分时优先编号更小的旧件，结果确定
    candidates = [
        (1, "EARTH", 10), (2, "EARTH", 10),
        (3, "FIRE", 10), (4, "FIRE", 10),
        (5, "FIRE", 10), (6, "WATER", 10), (7, "WATER", 10),
    ]
    score, ids, _ = solve(("EARTH", "FIRE", "FIRE", "WATER"), candidates)
    assert score == 40
    assert ids == [1, 3, 4, 6], ids
    print("PASS test_tie_break_prefers_smaller_id")


def test_candidate_cap_20():
    # 21 枚候选：编号 21 的旧件保留分极低，但超出“至多 20 枚”取样范围，
    # 必须被排除，解只能来自编号 1..20。
    candidates = []
    for i in range(1, 21):
        series = ("EARTH", "FIRE", "WATER", "WIND")[i % 4]
        candidates.append((i, series, 100))
    candidates.append((21, "EARTH", 1))  # 第 21 枚，取样时被截掉
    # 1..20 中 EARTH 有 i%4==1 的 1,5,9,13,17；FIRE 有 2,6,10,14,18；
    # WATER 有 3,7,11,15,19。凑得齐，但 21 号不能入选。
    score, ids, _ = solve(("EARTH", "FIRE", "FIRE", "WATER"), candidates)
    assert 21 not in ids, ids
    assert all(tid <= 20 for tid in ids)
    assert score == 400, score
    print("PASS test_candidate_cap_20")


def test_six_slots_limit():
    slots = ("FIRE", "FIRE", "FIRE", "WATER", "WATER", "EARTH")
    candidates = [(i, ("FIRE", "WATER", "EARTH")[i % 3], i) for i in range(1, 21)]
    score, ids, details = solve(slots, candidates)
    assert len(ids) == 6 and len(set(ids)) == 6
    assert [d["slot"] for d in details] == [1, 2, 3, 4, 5, 6]
    print("PASS test_six_slots_limit")


if __name__ == "__main__":
    test_basic_minimum_and_slot_mapping()
    test_no_solution_when_series_missing()
    test_no_solution_when_not_enough_for_duplicate_slot()
    test_tie_break_prefers_smaller_id()
    test_candidate_cap_20()
    test_six_slots_limit()
    print("ALL SOLVER TESTS PASSED")
