# -*- coding: utf-8 -*-
"""自测脚本（v1）：不碰真实 scores.db，全部在临时目录里跑。

运行：
    python selftest_v1.py            # 跑全部用例
    python selftest_v1.py --real D:\\Games\\osu!   # 额外对真实库做只读校验

覆盖：
    1. scores.db 解析 / 序列化 逐字节 round-trip
    2. 回放文件名规则
    3. 融合：新增 / 重复 / 冲突 / 过滤 / 幂等
    4. 导出 -> 读取 -> 融合 端到端（临时目录）
    5. 备份 / 还原
"""

from __future__ import annotations

import os
import random
import shutil
import sys
import traceback

import osu_db_v1 as osudb
import safety_v1 as safety
from beatmaps_v1 import BeatmapInfo, BeatmapIndex
from merge_v1 import (
    CONFLICT_KEEP_TARGET,
    CONFLICT_USE_SOURCE,
    FilterOptions,
    apply_plan,
    build_plan,
)
from osu_db_v1 import Score, ScoresDb, build_scores_db, parse_scores_db

PASS = 0
FAIL = 0
FAILURES = []


def temp_dir(prefix):
    """自建临时目录（不用 tempfile.mkdtemp，见 safety.unique_temp_dir 注释）。"""
    import tempfile

    return safety.unique_temp_dir(tempfile.gettempdir(), prefix)


def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print("  [OK]   %s" % name)
    else:
        FAIL += 1
        FAILURES.append("%s %s" % (name, detail))
        print("  [FAIL] %s  %s" % (name, detail))


def make_score(beatmap="a" * 32, ticks=638_000_000_000_000_000, score=100000,
               player="Tester", counts=(100, 10, 2, 50, 20, 3), mods=0, mode=3):
    return Score(
        mode=mode,
        score_version=20251128,
        beatmap_md5=beatmap,
        player=player,
        replay_md5="%032x" % (ticks % (1 << 128)),
        count_300=counts[0],
        count_100=counts[1],
        count_50=counts[2],
        count_geki=counts[3],
        count_katu=counts[4],
        count_miss=counts[5],
        total_score=score,
        max_combo=500,
        perfect=0,
        mods=mods,
        extra_byte=0,
        ticks=ticks,
        tail=b"\xff\xff\xff\xff" + b"\x00" * 8,
    )


def make_db(scores):
    groups = {}
    order = []
    for score in scores:
        if score.beatmap_md5 not in groups:
            groups[score.beatmap_md5] = []
            order.append(score.beatmap_md5)
        groups[score.beatmap_md5].append(score)
    for key in order:
        groups[key].sort(key=lambda s: s.total_score, reverse=True)
    return ScoresDb(version=20251128, groups=[(k, groups[k]) for k in order])


# --------------------------------------------------------------------------- #
def test_roundtrip():
    print("\n[1] scores.db 序列化 round-trip")
    scores = []
    for index in range(40):
        scores.append(
            make_score(
                beatmap="%032x" % (index % 7),
                ticks=638_000_000_000_000_000 + index * 10_000_000,
                score=random.randint(1000, 999999),
                player="玩家%d" % (index % 3),
                mods=random.choice([0, 64, 8, 24, 256]),
            )
        )
    db = make_db(scores)
    payload = build_scores_db(db)
    parsed = parse_scores_db(payload)
    check("条数一致", parsed.score_count() == db.score_count(),
          "%d vs %d" % (parsed.score_count(), db.score_count()))
    check("组数一致", parsed.beatmap_count() == db.beatmap_count())
    check("version 保留", parsed.version == db.version)
    check("再序列化完全一致", build_scores_db(parsed) == payload)
    first = list(parsed.all_scores())[0]
    check("tail 原样保留", first.tail == b"\xff\xff\xff\xff" + b"\x00" * 8)
    check("extra_byte 保留", first.extra_byte == 0)
    check("中文玩家名保留", any(s.player.startswith("玩家") for s in parsed.all_scores()))

    # 空库
    empty = ScoresDb(version=1, groups=[])
    check("空库可往返", build_scores_db(parse_scores_db(build_scores_db(empty)))
          == build_scores_db(empty))

    # 空字符串：osu! 用 0x0B+len0 写，读取端两种都要能读
    empty_a = make_score(player="")
    payload_a = build_scores_db(make_db([empty_a]))
    check("空玩家名往返", list(parse_scores_db(payload_a).all_scores())[0].player == "")
    check("空串写成 0x0B len=0", b"\x0b\x00" in payload_a,
          payload_a[:80].hex(" "))
    # 手工构造一个 0x00 标记的空串，确认读取端兼容
    legacy = build_scores_db(make_db([make_score(player="X")]))
    legacy = legacy.replace(b"\x0b\x01X", b"\x00")
    check("兼容 0x00 空串标记",
          list(parse_scores_db(legacy).all_scores())[0].player == "")

    # 损坏数据必须报错而不是静默通过
    broken = payload[:-5]
    try:
        parse_scores_db(broken)
        check("截断数据应报错", False, "居然没报错")
    except osudb.FormatError:
        check("截断数据应报错", True)
    except Exception as exc:  # noqa: BLE001
        check("截断数据应报错", False, "异常类型不对：%r" % exc)


def test_replay_name():
    print("\n[2] 回放文件名规则")
    ticks = 638_990_289_713_673_718
    expected = "00128f17d32484eae1ac0ee96e850bfe-134079057713673718.osr"
    actual = osudb.replay_filename_for("00128f17d32484eae1ac0ee96e850bfe", ticks)
    check("与实测文件名一致", actual == expected, actual)

    score = make_score(beatmap="00128f17d32484eae1ac0ee96e850bfe", ticks=ticks)
    check("Score.replay_filename 一致", score.replay_filename == expected)


def test_accuracy_and_mods():
    print("\n[3] 准确率 / mods 文本")
    mania = make_score(counts=(200, 15, 1, 98, 64, 2))
    value = mania.accuracy
    check("mania 准确率在 0~100", 0.0 <= value <= 100.0, "%.2f" % value)
    check("mods 0 -> 空", make_score(mods=0).mods_text == "")
    check("mods 64 -> DT", make_score(mods=64).mods_text == "DT")
    # 72 = 8(HD) + 64(DT)
    check("mods 72 -> HD DT", make_score(mods=72).mods_text == "HD DT",
          make_score(mods=72).mods_text)
    # 72+512 = HD + DT + NC，按社区习惯去掉重复的 DT 只留 NC
    check("mods 584 -> HD NC（不重复显示 DT）", make_score(mods=584).mods_text == "HD NC",
          make_score(mods=584).mods_text)


def test_merge_basic():
    print("\n[4] 融合：新增 / 重复 / 冲突 / 过滤")
    base = make_score(beatmap="b" * 32, ticks=1000, score=500)
    target = make_db([base])

    same = make_score(beatmap="b" * 32, ticks=1000, score=500)
    brand_new = make_score(beatmap="c" * 32, ticks=2000, score=900)
    conflict = make_score(beatmap="b" * 32, ticks=1000, score=999)
    other_player = make_score(beatmap="d" * 32, ticks=3000, player="别人")

    source = make_db([same, brand_new, conflict, other_player])

    plan = build_plan(source, target, filters=FilterOptions())
    check("新增 2 条", plan.new_count == 2, plan.new_count)
    check("重复 1 条", plan.duplicate_count == 1, plan.duplicate_count)
    check("冲突 1 条", plan.conflict_count == 1, plan.conflict_count)
    check("保留目标时最终 3 条", plan.final_total == 3, plan.final_total)

    result = apply_plan(target, plan)
    check("写入后 3 条", result.db.score_count() == 3, result.db.score_count())
    check("原有成绩未被覆盖",
          any(s.total_score == 500 for s in result.db.all_scores()))
    check("组内按分数降序",
          all(
              [s.total_score for s in scores] == sorted(
                  [s.total_score for s in scores], reverse=True)
              for _b, scores in result.db.groups
          ))

    # use_source 策略
    plan2 = build_plan(source, target, conflict_policy=CONFLICT_USE_SOURCE)
    result2 = apply_plan(target, plan2)
    check("覆盖策略下被替换", result2.replaced == 1, result2.replaced)
    check("覆盖策略最终 3 条", result2.db.score_count() == 3, result2.db.score_count())
    check("覆盖后分数变成 999",
          any(s.total_score == 999 for s in result2.db.all_scores()))

    # 过滤
    plan3 = build_plan(source, target, filters=FilterOptions(players=("Tester",)))
    check("过滤掉他人成绩", plan3.filtered_count == 1, plan3.filtered_count)
    check("过滤后新增 1 条", plan3.new_count == 1, plan3.new_count)

    # 幂等：把结果再导一次，应该零新增
    plan4 = build_plan(result.db, result.db)
    check("自身导入应零新增", plan4.new_count == 0, plan4.new_count)
    check("自身导入应无操作", plan4.is_noop, plan4.is_noop)


def test_merge_edge():
    print("\n[5] 融合边界")
    # 源自身有重复键
    dup_a = make_score(beatmap="e" * 32, ticks=5000, score=100)
    dup_b = make_score(beatmap="e" * 32, ticks=5000, score=100)
    source = make_db([dup_a, dup_b])
    target = make_db([])
    plan = build_plan(source, target)
    check("源内重复只计一次", plan.new_count == 1 and plan.duplicate_count == 1,
          (plan.new_count, plan.duplicate_count))

    # 新谱面组追加到末尾，且原有组顺序不变
    target = make_db([make_score(beatmap="f" * 32, ticks=1)])
    source = make_db([make_score(beatmap="a" * 32, ticks=2)])
    result = apply_plan(target, build_plan(source, target))
    check("原有组仍在第一位", result.db.groups[0][0] == "f" * 32)
    check("新组追加在末尾", result.db.groups[-1][0] == "a" * 32)

    # 非法策略
    try:
        build_plan(source, target, conflict_policy="whatever")
        check("非法策略应报错", False)
    except ValueError:
        check("非法策略应报错", True)


def test_export_import_flow():
    print("\n[6] 导出 -> 读取 -> 融合 端到端")
    import pack_v1 as pack

    work = temp_dir("osu_selftest_")
    try:
        scores = [
            make_score(beatmap="1" * 32, ticks=100, score=1000),
            make_score(beatmap="1" * 32, ticks=200, score=2000),
            make_score(beatmap="2" * 32, ticks=300, score=3000),
        ]
        db = make_db(scores)

        result = pack.export_pack(
            db=db, scores=scores, output_dir=work, pack_name="pack_test",
            player_name="Tester", osu_path="X:\\fake", osu_build="b1",
            replay_dir=None, include_replays=False,
        )
        check("导出文件存在", os.path.isfile(result.path), result.path)
        check("导出 3 条", result.score_count == 3, result.score_count)

        root = pack.extract_pack(result.path)
        loaded = pack.load_pack(root)
        check("读回 3 条", loaded.db.score_count() == 3, loaded.db.score_count())
        check("读回 2 个谱面", loaded.db.beatmap_count() == 2, loaded.db.beatmap_count())
        check("manifest 玩家名", loaded.manifest.player_name == "Tester",
              loaded.manifest.player_name)
        check("无警告", not loaded.warnings, loaded.warnings)
        check("轻量包无回放目录", loaded.replay_dir is None)

        # 导入到空目标
        target = make_db([])
        plan = build_plan(loaded.db, target, replay_source_dir=loaded.replay_dir)
        check("导入计划 3 条新增", plan.new_count == 3, plan.new_count)
        merged = apply_plan(target, plan)
        check("导入后 3 条", merged.db.score_count() == 3)

        # 再导入一次 -> 幂等
        plan2 = build_plan(loaded.db, merged.db, replay_source_dir=loaded.replay_dir)
        check("重复导入零新增", plan2.new_count == 0, plan2.new_count)
        check("重复导入 is_noop", plan2.is_noop, plan2.is_noop)

        pack.cleanup_extracted(root)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_backup_restore():
    print("\n[7] 备份 / 还原")
    import safety_v1 as safety

    work = temp_dir("osu_selftest_bak_")
    try:
        db_path = os.path.join(work, "scores.db")
        original = build_scores_db(make_db([make_score(ticks=1)]))
        with open(db_path, "wb") as handle:
            handle.write(original)

        backup = safety.backup_scores_db(work)
        check("备份文件已生成", os.path.isfile(backup), backup)
        check("备份内容一致", safety.file_md5(backup) == safety.file_md5(db_path))

        # 改动原文件，再还原
        with open(db_path, "wb") as handle:
            handle.write(build_scores_db(make_db([make_score(ticks=2)])))
        safety.restore_backup(work, backup)
        check("还原后内容与备份一致", safety.file_md5(db_path) == safety.file_md5(backup))

        backups = safety.list_backups(work)
        check("备份列表非空", len(backups) >= 2, len(backups))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_real_db(folder):
    print("\n[8] 真实库只读校验：%s" % folder)
    import safety_v1 as safety

    db_path = safety.scores_db_path(folder)
    if not os.path.isfile(db_path):
        check("找到 scores.db", False, db_path)
        return
    with open(db_path, "rb") as handle:
        raw = handle.read()
    db = parse_scores_db(raw)
    check("能解析", db.score_count() > 0, db.score_count())
    check("逐字节 round-trip 一致", build_scores_db(db) == raw,
          "%d vs %d" % (len(build_scores_db(db)), len(raw)))
    keys = [s.key for s in db.all_scores()]
    check("(谱面,ticks) 全局唯一", len(set(keys)) == len(keys),
          "%d/%d" % (len(set(keys)), len(keys)))
    groups_ok = all(
        [s.total_score for s in scores] == sorted([s.total_score for s in scores],
                                                  reverse=True)
        for _b, scores in db.groups
    )
    check("组内按分数降序", groups_ok)
    print("       成绩 %d 条 / 谱面 %d 个 / 玩家 %s"
          % (db.score_count(), db.beatmap_count(), db.main_player()))


def main():
    print("=" * 60)
    print("osu!stable 成绩同步工具 v1 自测")
    print("=" * 60)
    random.seed(20261201)

    test_roundtrip()
    test_replay_name()
    test_accuracy_and_mods()
    test_merge_basic()
    test_merge_edge()
    test_export_import_flow()
    test_backup_restore()

    if "--real" in sys.argv:
        index = sys.argv.index("--real")
        if index + 1 < len(sys.argv):
            test_real_db(sys.argv[index + 1])

    print("\n" + "=" * 60)
    print("通过 %d 项，失败 %d 项" % (PASS, FAIL))
    if FAILURES:
        print("\n失败明细：")
        for item in FAILURES:
            print("  - %s" % item)
    print("=" * 60)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        sys.exit(2)
