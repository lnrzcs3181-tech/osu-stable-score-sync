# -*- coding: utf-8 -*-
"""自测脚本：不碰真实 scores.db，全部在临时目录里跑。

运行：
    python selftest.py            # 跑全部用例
    python selftest.py --real D:\\Games\\osu!   # 额外对真实库做只读校验

覆盖：
    1. scores.db 解析 / 序列化 逐字节 round-trip
    2. 字符串两种空值编码（0x00 与 0x0B 0x00）混合时也能逐字节还原（v1 的 bug 点）
    3. Target Practice 的 extra double / online score id
    4. 报错文本质量（含组号/条号/偏移/十六进制上下文，可整段复制）
    5. 回放文件名规则
    6. 融合：新增 / 重复 / 冲突 / 过滤 / 幂等
    7. 导出 -> 读取 -> 融合 端到端（临时目录）
    8. 备份 / 还原
    9. 执行融合 core.execute_import：三种冲突策略都能真正写盘
    10. 取消谱面扫描：不删缓存、不返回半截索引
    11. 路径记忆、解析缓存、增量扫描、分页搜索和跨页选择
    12. 隐藏的 Tk 窗口、五万条合成成绩解析与单页刷新
"""

from __future__ import annotations

import os
import datetime as dt
import hashlib
import json
import random
import shutil
import struct
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from unittest import mock

# 从只读发布目录直接运行自测时，所有运行产物都留在系统临时目录。
sys.dont_write_bytecode = True

import osu_db as osudb
import safety as safety
from beatmaps import BeatmapInfo, BeatmapIndex
from merge import (
    CONFLICT_KEEP_TARGET,
    CONFLICT_SKIP,
    CONFLICT_USE_SOURCE,
    FilterOptions,
    apply_plan,
    build_plan,
)
from osu_db import Score, ScoresDb, build_scores_db, parse_scores_db

PASS = 0
FAIL = 0
FAILURES = []
SECTIONS = []


def section(number, title):
    SECTIONS.append(number)
    print("\n[%d] %s" % (number, title))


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
               player="Tester", counts=(100, 10, 2, 50, 20, 3), mods=0, mode=3,
               extra_form="0b00", tp_extra=b"", tail=None):
    """构造测试成绩。extra_form 控制那个字符串字段的编码：'0b00' / '00'。"""
    raw = {}
    if extra_form == "0b00":
        raw["extra_string"] = b"\x0b\x00"
    elif extra_form == "00":
        raw["extra_string"] = b"\x00"
    if tail is None:
        tail = b"\xff\xff\xff\xff" + struct.pack("<q", 0)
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
        ticks=ticks,
        tail=tail,
        tp_extra=tp_extra,
        raw_strings=raw,
    )


def make_db(scores, version=20260924):
    groups = {}
    order = []
    for score in scores:
        if score.beatmap_md5 not in groups:
            groups[score.beatmap_md5] = []
            order.append(score.beatmap_md5)
        groups[score.beatmap_md5].append(score)
    for key in order:
        groups[key].sort(key=lambda s: s.total_score, reverse=True)
    return ScoresDb(version=version, groups=[(k, groups[k]) for k in order])


def make_performance_db(count):
    """两个玩家、500 个谱面，分别在最近一天、十天前、四十天前游玩的成绩。"""
    now = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    start_ticks = osudb.datetime_to_ticks(now)
    day = 86400 * 10_000_000
    return make_db([
        make_score(beatmap="%032x" % (i % 500),
                   ticks=start_ticks - (0, 10, 40)[i % 3] * day - i * 10_000_000,
                   score=10000 + i, player=("TestAlpha", "TestBeta")[i % 2])
        for i in range(count)
    ])


# --------------------------------------------------------------------------- #
def test_roundtrip():
    section(1, "scores.db 序列化 round-trip")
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
    check("online id 读取", first.online_score_id == 0)
    check("中文玩家名保留", any(s.player.startswith("玩家") for s in parsed.all_scores()))

    # 空库
    empty = ScoresDb(version=1, groups=[])
    check("空库可往返", build_scores_db(parse_scores_db(build_scores_db(empty)))
          == build_scores_db(empty))

    # 损坏数据必须报错而不是静默通过
    broken = payload[:-5]
    try:
        parse_scores_db(broken)
        check("截断数据应报错", False, "居然没报错")
    except osudb.FormatError:
        check("截断数据应报错", True)
    except Exception as exc:  # noqa: BLE001
        check("截断数据应报错", False, "异常类型不对：%r" % exc)


def test_extra_string_forms():
    section(2, "extra_string 两种编码混合（v1 的 bug 场景）")
    # 模拟本机真实库：同一条成绩流里既有 0x0B 0x00 也有 0x00
    forms = ["0b00", "00"]
    scores = []
    ticks_base = 638_400_000_000_000_000
    for index in range(12):
        scores.append(
            make_score(
                beatmap="%032x" % (index % 3),
                ticks=ticks_base + index * 987_654_321,
                score=1000 + index * 111,
                extra_form=forms[index % 2],
            )
        )
    db = make_db(scores)
    payload = build_scores_db(db)
    parsed = parse_scores_db(payload)
    check("两种编码都能读", parsed.score_count() == len(scores))
    check("混合编码逐字节还原", build_scores_db(parsed) == payload)
    forms_seen = sorted({s.extra_string_form for s in parsed.all_scores()})
    check("编码形式被记住", forms_seen == ["00", "0b00"], forms_seen)
    check("分布统计正确", parsed.extra_string_forms() == {"0b00": 6, "00": 6},
          parsed.extra_string_forms())

    # 手工验证字节布局：extra 字段一个占 2 字节一个占 1 字节
    solo_0b = build_scores_db(make_db([make_score(extra_form="0b00")]))
    solo_00 = build_scores_db(make_db([make_score(extra_form="00")]))
    check("0b00 比 00 长 1 字节", len(solo_0b) == len(solo_00) + 1,
          "%d vs %d" % (len(solo_0b), len(solo_00)))
    check("00 形式确实存在 0x00 标记", b"\x00\x00" in solo_00[-14:])


def test_tp_and_online_id():
    section(3, "Target Practice double / online score id")
    tp = make_score(mods=osudb.MOD_TARGET_PRACTICE,
                    tp_extra=struct.pack("<d", 0.9876))
    payload = build_scores_db(make_db([tp]))
    parsed = list(parse_scores_db(payload).all_scores())[0]
    check("TP 成绩逐字节还原", build_scores_db(make_db([parsed])) == payload)
    check("TP extra 保留", struct.unpack("<d", parsed.tp_extra)[0] == 0.9876)

    no_tp = make_score(mods=64)
    payload2 = build_scores_db(make_db([no_tp]))
    parsed2 = list(parse_scores_db(payload2).all_scores())[0]
    check("非 TP 成绩不带 extra", parsed2.tp_extra == b"")
    check("非 TP 成绩逐字节还原", build_scores_db(make_db([parsed2])) == payload2)

    # 非法组合：有 TP 模组但没有 extra -> 写出时报错而不是写出坏文件
    bad = make_score(mods=osudb.MOD_TARGET_PRACTICE, tp_extra=b"")
    try:
        build_scores_db(make_db([bad]))
        check("TP 缺 extra 应报错", False, "居然没报错")
    except ValueError:
        check("TP 缺 extra 应报错", True)

    # online id 读写
    with_id = make_score(tail=b"\xff\xff\xff\xff" + struct.pack("<q", 658036274))
    payload3 = build_scores_db(make_db([with_id]))
    parsed3 = list(parse_scores_db(payload3).all_scores())[0]
    check("online id 往返", parsed3.online_score_id == 658036274, parsed3.online_score_id)


def test_error_quality():
    section(4, "报错文本质量（组号/条号/偏移/十六进制上下文）")
    # 构造一个会在第 3 条成绩中途坏掉的数据
    scores = [make_score(ticks=638_000_000_000_000_000 + i * 10_000_000,
                         beatmap="b" * 32, extra_form=("0b00" if i else "00"))
              for i in range(3)]
    payload = bytearray(build_scores_db(make_db(scores)))
    # 破坏最后一条成绩的 extra_string 标记字节（0x0B -> 0x01），
    # 复刻真实 bug 场景里「字符串标记异常 0x01」
    payload[-22] = 0x01
    try:
        parse_scores_db(bytes(payload))
        check("坏数据应报错", False, "居然没报错")
        return
    except osudb.FormatError as exc:
        text = str(exc)
        error_offset = exc.offset
    check("报错含位置信息", "条成绩" in text and "谱面组" in text, text[:200])
    check("报错含十六进制上下文", "<--" in text or "出错位置附近" in text, text[:200])
    check("报错多行可整体复制", "\n" in text)
    check("FormatError.offset 可定位", error_offset is not None)

    # 十六进制上下文函数本身
    ctx = osudb.hex_context(bytes(range(256)), 176)
    check("hex_context 标出偏移 176", "00B0" in ctx and "<--" in ctx)


def test_replay_name():
    section(5, "回放文件名规则")
    ticks = 638_990_289_713_673_718
    expected = "00128f17d32484eae1ac0ee96e850bfe-134079057713673718.osr"
    actual = osudb.replay_filename_for("00128f17d32484eae1ac0ee96e850bfe", ticks)
    check("与实测文件名一致", actual == expected, actual)

    score = make_score(beatmap="00128f17d32484eae1ac0ee96e850bfe", ticks=ticks)
    check("Score.replay_filename 一致", score.replay_filename == expected)


def test_accuracy_and_mods():
    section(6, "准确率 / mods 文本")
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
    check("mods bit23 -> TP", make_score(mods=osudb.MOD_TARGET_PRACTICE).mods_text == "TP")


def test_merge_basic():
    section(7, "融合：新增 / 重复 / 冲突 / 过滤")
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
    section(8, "融合边界")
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

    # 新构造的成绩（无 raw_strings）写出后还能被读回
    fresh = Score(
        mode=0, score_version=20260101, beatmap_md5="9" * 32, player="New",
        replay_md5="0" * 32, count_300=10, count_100=2, count_50=0,
        count_geki=0, count_katu=0, count_miss=1, total_score=12345,
        max_combo=99, perfect=1, mods=0, ticks=638_111_111_111_111_111,
    )
    payload = build_scores_db(make_db([fresh]))
    parsed = list(parse_scores_db(payload).all_scores())[0]
    check("无 raw_strings 的新成绩可往返",
          build_scores_db(make_db([parsed])) == payload)


def test_v1_compat_export():
    section(9, "v1 兼容导出（旧版工具也能读的编码）")
    scores = [
        make_score(beatmap="1" * 32, ticks=100, score=1000, extra_form="0b00"),
        make_score(beatmap="1" * 32, ticks=200, score=2000, extra_form="00"),
        make_score(beatmap="2" * 32, ticks=300, score=3000, extra_form="0b00"),
    ]
    db = make_db(scores)

    # v1 风格读取器：extra_string 被当成固定 1 字节（v1 的 bug 也就出在这）
    def v1_style_read(raw):
        pos = 4  # 跳过 version；接下来的 i32() 读 group_count

        def u8():
            nonlocal pos
            value = raw[pos]
            pos += 1
            return value

        def u16():
            nonlocal pos
            value = struct.unpack_from("<H", raw, pos)[0]
            pos += 2
            return value

        def i32():
            nonlocal pos
            value = struct.unpack_from("<i", raw, pos)[0]
            pos += 4
            return value

        def i64():
            nonlocal pos
            value = struct.unpack_from("<q", raw, pos)[0]
            pos += 8
            return value

        def string():
            nonlocal pos
            marker = u8()
            if marker == 0x00:
                return ""
            assert marker == 0x0B, "标记 0x%02X @ %d" % (marker, pos - 1)
            length = 0
            shift = 0
            while True:
                byte = u8()
                length |= (byte & 0x7F) << shift
                if not byte & 0x80:
                    break
                shift += 7
            text = raw[pos:pos + length].decode("utf-8")
            pos += length
            return text

        total = 0
        for _group in range(i32()):
            string()
            for _score in range(i32()):
                u8()          # mode
                i32()         # score_version
                string()      # beatmap
                string()      # player
                string()      # replay
                for _c in range(6):
                    u16()
                i32()         # score
                u16()         # combo
                u8()          # perfect
                i32()         # mods
                u8()          # extra（v1 把字符串当 1 字节读！）
                i64()         # ticks
                pos += 12     # tail
                total += 1
        assert pos == len(raw), "读完剩 %d 字节" % (len(raw) - pos)
        return total

    compat = build_scores_db(db, empty_extra_as_null=True)
    check("v1 兼容字节流可被 v1 风格读取器解析", v1_style_read(compat) == 3)
    check("v1 兼容导出 v2 也能读回", parse_scores_db(compat).score_count() == 3)
    check("v1 兼容导出没有 0b00 空串", b"\x0b\x00\x00\x00" not in compat[8:])

    native = build_scores_db(db)
    check("原生导出保留各自编码（长度更长）", len(native) > len(compat),
          "%d vs %d" % (len(native), len(compat)))
    check("原生导出 v1 风格读取器会错位（预期行为，触发断言）",
          _raises(lambda: v1_style_read(native)))
    check("原生导出 v2 逐字节还原", build_scores_db(parse_scores_db(native)) == native)


def _raises(func) -> bool:
    try:
        func()
        return False
    except (AssertionError, Exception):  # noqa: BLE001  任何异常都算“会报错”
        return True


def test_export_import_flow():
    section(10, "导出 -> 读取 -> 融合 端到端")
    import pack as pack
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

        root = pack.extract_pack(result.path, os.path.join(work, "extracted"))
        loaded = pack.load_pack(root)
        check("读回 3 条", loaded.db.score_count() == 3, loaded.db.score_count())
        check("读回 2 个谱面", loaded.db.beatmap_count() == 2, loaded.db.beatmap_count())
        check("manifest 玩家名", loaded.manifest.player_name == "Tester",
              loaded.manifest.player_name)
        # 未传谱面索引导出 -> 包里没有 beatmaps.json -> 应有「旧包」提示而不是报错
        check("无谱面索引时给出旧包提示",
              any("不含谱面" in w for w in loaded.warnings), loaded.warnings)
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


def test_beatmap_info():
    section(11, "谱面信息：导出附带 / 读取 / 缺失解析 / 链接生成")
    import core as core
    import pack as pack
    work = temp_dir("osu_selftest_beatmapinfo_")
    try:
        scores = [
            make_score(beatmap="a" * 32, ticks=100, score=1000),
            make_score(beatmap="a" * 32, ticks=200, score=2000),
            make_score(beatmap="b" * 32, ticks=300, score=3000),  # 无信息
        ]
        db = make_db(scores)

        index = BeatmapIndex()
        index.add(BeatmapInfo(md5="a" * 32, artist="艺术家", title="曲目",
                              version="Master", creator="作者", relative_path="a.osu",
                              beatmap_id=111, beatmapset_id=222, mode=3))
        # "b"*32 故意不加 -> 导出包里 b 没有信息

        result = pack.export_pack(
            db=db, scores=scores, output_dir=work, pack_name="beatmapinfo",
            player_name="Tester", beatmap_index=index,
        )
        check("导出成功", os.path.isfile(result.path))

        root = pack.extract_pack(result.path, os.path.join(work, "extracted"))
        loaded = pack.load_pack(root)
        check("schema 2", loaded.manifest.schema == 2, loaded.manifest.schema)
        check("has_beatmap_info", loaded.manifest.has_beatmap_info)
        check("包内谱面信息 1 条", len(loaded.beatmap_info) == 1, len(loaded.beatmap_info))
        check("带 set id 的谱面 1 个", loaded.manifest.beatmaps_with_set_id == 1)
        check("读回无警告", not loaded.warnings, loaded.warnings)
        info = loaded.beatmap_info.get("a" * 32)
        check("曲名正确", info and info.get("title") == "曲目", info)
        check("set id 正确", info and info.get("beatmapset_id") == 222, info)

        # ---- 缺失解析：模拟一台只装了 c 谱面的机器 ----
        target = make_db([])
        local = BeatmapIndex()
        local.add(BeatmapInfo(md5="c" * 32, artist="本机", title="本地曲",
                              version="Easy", creator="", relative_path="c.osu",
                              beatmapset_id=999))
        plan = build_plan(loaded.db, target, known_beatmaps=local.md5_set())
        check("缺失谱面 2 个", len(plan.missing_beatmaps) == 2, plan.missing_beatmaps)
        check("缺谱面影响统计：a=2",
              plan.missing_beatmap_scores.get("a" * 32) == 2,
              plan.missing_beatmap_scores)

        items = core.resolve_missing_beatmaps(plan, pack=loaded, beatmaps=local)
        check("解析出 2 个缺失", len(items) == 2, len(items))
        # a 有包内信息；b 无任何信息
        item_a = next(i for i in items if i.md5 == "a" * 32)
        item_b = next(i for i in items if i.md5 == "b" * 32)
        check("a 来源=成绩包", item_a.source == "pack", item_a.source)
        check("a 显示曲名", "曲目" in item_a.display_name, item_a.display_name)
        check("a 链接正确", item_a.best_url == "https://osu.ppy.sh/beatmapsets/222",
              item_a.best_url)
        check("a 模式=mania", item_a.mode_text == "mania", item_a.mode_text)
        check("b 来源=未知", item_b.source == "none", item_b.source)
        check("b 无链接", item_b.best_url == "", item_b.best_url)
        check("排序按影响条数", items[0].md5 == "a" * 32, [i.md5 for i in items])

        # ---- 文本 / CSV ----
        text = core.missing_beatmaps_text(items)
        check("文本含曲名", "曲目" in text)
        check("文本含 md5 兜底", ("b" * 32) in text)
        csv_text = core.missing_beatmaps_csv(items)
        header = csv_text.splitlines()[0]
        check("CSV 表头", "谱面集ID" in header and "md5" in header, header)

        # ---- 联网结果缓存 -> resolve ----
        from beatmap_lookup import BeatmapLookupResult

        cache = _MemoryLookupCache()
        cache.put(BeatmapLookupResult(md5="b" * 32, ok=True, artist="网", title="络曲",
                                      version="Hard", mode=0, beatmap_id=333,
                                      beatmapset_id=444))
        items2 = core.resolve_missing_beatmaps(plan, pack=loaded, beatmaps=local,
                                               net_cache=cache)
        item_b2 = next(i for i in items2 if i.md5 == "b" * 32)
        check("b 联网缓存补全", item_b2.source == "net" and item_b2.title == "络曲",
              (item_b2.source, item_b2.title))
        check("b 联网后链接", item_b2.best_url.endswith("/444"), item_b2.best_url)
    finally:
        shutil.rmtree(work, ignore_errors=True)


class _MemoryLookupCache:
    """selftest 用：内存版查询缓存（不落盘）。"""

    def __init__(self):
        self.entries = {}

    def get(self, md5):
        return self.entries.get(md5.lower())

    def put(self, result):
        self.entries[result.md5.lower()] = result.to_dict()

    def save(self):
        pass


def test_beatmapset_helpers():
    section(12, "谱面集链接 / 模式名 / md5_set")
    from beatmaps import (
        beatmap_url,
        beatmapset_search_url,
        beatmapset_url,
        mode_name,
    )

    check("set url", beatmapset_url(657498) == "https://osu.ppy.sh/beatmapsets/657498")
    check("set url 无效", beatmapset_url(0) == "" and beatmapset_url(-1) == "")
    check("map url", beatmap_url(1403298).endswith("/beatmaps/1403298"))
    check("搜索 url", "q=" in beatmapset_search_url("xi Halcyon"))
    check("搜索 url 空", beatmapset_search_url("") == "")
    check("模式名", mode_name(3) == "mania" and mode_name(0) == "osu!")

    index = BeatmapIndex()
    index.add(BeatmapInfo(md5="a" * 32, artist="", title="", version="",
                          creator="", relative_path=""))
    check("md5_set", index.md5_set() == {"a" * 32})
    check("missing_md5s", index.missing_md5s(["a" * 32, "b" * 32]) == ["b" * 32])


def test_backup_restore():
    section(13, "备份 / 还原")
    import safety as safety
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
        with mock.patch.object(safety, "check_osu_running", return_value="stopped"):
            safety.restore_backup(work, backup)
        check("还原后内容与备份一致", safety.file_md5(db_path) == safety.file_md5(backup))

        backups = safety.list_backups(work)
        check("备份列表非空", len(backups) >= 2, len(backups))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_execute_import_conflict():
    """core.execute_import 的真实写盘路径（三种冲突策略）。

    回归用例：曾在「用成绩包覆盖」策略下算错期望条数（覆盖是原地替换、不增加
    条数），导致写前自检必定失败、功能完全不可用。
    """
    section(14, "执行融合：三种冲突策略都真正落到磁盘")
    import core as core
    import pack as pack
    work = temp_dir("osu_selftest_exec_")
    try:
        source = make_db([make_score(beatmap="3" * 32, ticks=500, score=7777)])
        exported = pack.export_pack(
            db=source, scores=list(source.all_scores()), output_dir=work,
            pack_name="exec_pack", player_name="Tester", osu_path="X:\\fake",
            osu_build="b1", replay_dir=None, include_replays=False,
        )
        pack_root = pack.extract_pack(exported.path, os.path.join(work, "extracted"))
        loaded = pack.load_pack(pack_root)

        cases = (
            (CONFLICT_KEEP_TARGET, "保留目标", 1000),
            (CONFLICT_USE_SOURCE, "用包覆盖", 7777),
            (CONFLICT_SKIP, "只报告", 1000),
        )
        for policy, label, winner in cases:
            folder = os.path.join(work, "osu_" + policy)
            os.makedirs(folder)
            target_db = make_db([make_score(beatmap="3" * 32, ticks=500, score=1000)])
            with open(os.path.join(folder, "scores.db"), "wb") as handle:
                handle.write(build_scores_db(target_db))

            plan = build_plan(loaded.db, target_db, conflict_policy=policy)
            with mock.patch.object(safety, "check_osu_running", return_value="stopped"):
                outcome = core.execute_import(loaded, folder, plan)
            after = core.reload_db(folder)
            totals = [s.total_score for _md5, items in after.groups for s in items]

            check("%s 导入成功" % label, outcome.success, outcome.message)
            check("%s 最终仍是 1 条" % label, after.score_count() == 1,
                  after.score_count())
            check("%s 保留分数 %d" % (label, winner), totals == [winner], totals)

        pack.cleanup_extracted(pack_root)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_scan_cancel_keeps_cache():
    """取消谱面扫描：不能删缓存，也不能把半截索引当完整结果（P1-3 回归）。"""
    section(15, "取消谱面扫描：缓存不丢、不返回半截索引")
    import beatmaps as bm

    work = temp_dir("osu_selftest_scan_")
    try:
        songs = os.path.join(work, "Songs")
        os.makedirs(songs)
        for index in range(3):
            path = os.path.join(songs, "chart_%d.osu" % index)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("[Metadata]\nTitle: t%d\nVersion: v\n" % index)

        cache_path = os.path.join(work, "beatmap_md5.json")
        bm.scan_beatmaps(songs, cache=bm.Md5Cache(cache_path))
        cache = bm.Md5Cache(cache_path)
        check("完整扫描后缓存 3 条", len(cache.entries) == 3, len(cache.entries))

        raised = False
        try:
            bm.scan_beatmaps(songs, cache=bm.Md5Cache(cache_path),
                             should_cancel=lambda: True)
        except InterruptedError:
            raised = True
        check("取消扫描抛 InterruptedError", raised)

        cache_after = bm.Md5Cache(cache_path)
        check("取消后缓存仍是 3 条", len(cache_after.entries) == 3,
              len(cache_after.entries))
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_settings_and_parse_cache():
    section(16, "路径记忆与解析结果缓存")
    import cache as caches
    import core as core

    with tempfile.TemporaryDirectory(prefix="osu_v5_cache_") as directory:
        work = Path(directory)
        settings = work / "cache" / "settings.json"
        cache = settings.with_name("scores_db.pkl")
        folder = work / "osu 中文"
        folder.mkdir()
        check("无设置时静默返回空路径", core.load_osu_path(str(settings)) == "")
        core.save_osu_path(str(settings), str(folder))
        check("上次路径可往返", core.load_osu_path(str(settings)) == str(folder))
        saved = json.loads(settings.read_text(encoding="utf-8"))
        check("设置单独存储，带版本号和绝对路径",
              saved.get("version") == 1 and saved.get("osu_path") == str(folder))
        for label, raw in (("损坏 JSON", b"{"), ("损坏编码", b"\xff"),
                           ("版本不符", b'{"version":99,"osu_path":"x"}')):
            settings.write_bytes(raw)
            check(label + " 的设置静默降级", core.load_osu_path(str(settings)) == "")

        blocker = work / "file-instead-of-directory"
        blocker.touch()
        core.save_osu_path(str(blocker / "settings.json"), str(folder))
        check("设置目录不可写仍可使用", core.load_osu_path(str(blocker / "settings.json")) == "")
        original = build_scores_db(make_db([make_score(ticks=100, score=1234)]))
        changed = build_scores_db(make_db([make_score(ticks=100, score=4321)]))
        db_file = folder / "scores.db"
        db_file.write_bytes(original)
        with mock.patch.object(safety, "check_osu_running",
                               side_effect=AssertionError("读取目录不能触发进程检测")) as probe:
            first = core.inspect_osu_folder(str(folder), cache_path=str(cache))
            check("读取目录不等待进程检测", first.ok and not probe.called)
        check("首次解析成功并生成独立缓存", first.db is not None and cache.is_file())
        with mock.patch.object(caches, "read_scores_db", wraps=caches.read_scores_db) as reader:
            result = core.inspect_osu_folder(str(folder), cache_path=str(cache))
            check("命中直接加载且字节保真",
                  result.ok and not reader.called and build_scores_db(result.db) == original)
        deferred = work / "cache" / "deferred.pkl"
        snapshot = core.inspect_osu_folder(str(folder), cache_path=str(deferred),
                                           defer_cache_write=True)
        check("首屏可用时可延迟保存解析缓存", snapshot.ok and snapshot.pending_cache_key
              and not deferred.exists())
        core.save_parsed_cache(str(deferred), snapshot.pending_cache_key, snapshot.db)
        with mock.patch.object(caches, "read_scores_db", wraps=caches.read_scores_db) as reader:
            warm = core.inspect_osu_folder(str(folder), cache_path=str(deferred),
                                           defer_cache_write=True)
            check("延后发布的缓存可命中且无需重写", warm.ok and not reader.called
                  and warm.pending_cache_key is None and build_scores_db(warm.db) == original)
        before = db_file.stat().st_mtime_ns
        os.utime(db_file, ns=(before, before + 2_000_000_000))
        stale = work / "cache" / "stale.pkl"
        core.save_parsed_cache(str(stale), snapshot.pending_cache_key, snapshot.db)
        check("延后发布之前源键已变化会放弃旧缓存", not stale.exists())
        os.utime(db_file, ns=(before, before))

        previous = bytearray(cache.read_bytes())
        previous[len(caches._MAGIC) - 1] ^= 1
        cache.write_bytes(previous)
        with mock.patch.object(caches, "read_scores_db", wraps=caches.read_scores_db) as reader:
            result = core.inspect_osu_folder(str(folder), cache_path=str(cache))
            check("旧版本解析缓存回源并更新", result.ok and reader.call_count == 1
                  and cache.read_bytes().startswith(caches._MAGIC))
        damaged = bytearray(cache.read_bytes())
        damaged[-1] ^= 1
        cache.write_bytes(damaged)
        with mock.patch.object(caches, "read_scores_db", wraps=caches.read_scores_db) as reader:
            result = core.inspect_osu_folder(str(folder), cache_path=str(cache))
            check("内容校验不符时忽略缓存", result.ok and reader.call_count == 1
                  and build_scores_db(result.db) == original)

        cache.write_bytes(b"truncated test cache")
        with mock.patch.object(caches, "read_scores_db", wraps=caches.read_scores_db) as reader:
            result = core.inspect_osu_folder(str(folder), cache_path=str(cache))
            check("损坏的缓存自动重读源库", result.ok and reader.call_count == 1)
            result = core.inspect_osu_folder(str(folder), cache_path=str(cache))
            check("损坏的缓存已被可用缓存覆盖", result.ok and reader.call_count == 1)

        original_stat = db_file.stat()
        db_file.write_bytes(changed)
        os.utime(db_file, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns + 10**9))
        result = core.inspect_osu_folder(str(folder), cache_path=str(cache))
        check("文件长度相同但时间变化时重新解析",
              result.ok and build_scores_db(result.db) == changed)
        other = work / "other"
        other.mkdir()
        other_db = other / "scores.db"
        other_db.write_bytes(original)
        current = db_file.stat()
        os.utime(other_db, ns=(current.st_atime_ns, current.st_mtime_ns))
        result = core.inspect_osu_folder(str(other), cache_path=str(cache))
        check("相同长度和时间的不同绝对路径不共用结果",
              result.ok and build_scores_db(result.db) == original)
        larger = build_scores_db(make_db([make_score(ticks=100), make_score(ticks=200)]))
        other_db.write_bytes(larger)
        os.utime(other_db, ns=(current.st_atime_ns, current.st_mtime_ns))
        result = core.inspect_osu_folder(str(other), cache_path=str(cache))
        check("文件时间相同但长度变化时重新解析", result.ok and result.db.score_count() == 2)
        result = core.inspect_osu_folder(str(folder), cache_path=str(blocker / "scores_db.pkl"))
        check("缓存无法保存时仍可加载数据库", result.ok and build_scores_db(result.db) == changed)


def test_scan_metadata():
    section(17, "冷扫描、热缓存、旧字段补全与中途取消")
    import beatmaps as bm
    import concurrent.futures

    with tempfile.TemporaryDirectory(prefix="osu_v5_songs_") as directory:
        work = Path(directory)
        songs = work / "Songs"
        songs.mkdir()
        expected = {}
        for i in range(64):
            raw = ("[General]\nMode:3\n[Metadata]\nArtist:Test\nTitle:Song %d\n"
                   "Version:Hard\nBeatmapID:%d\nBeatmapSetID:42\n" % (i, 100 + i)).encode()
            name = "chart_%d.osu" % i
            (songs / name).write_bytes(raw)
            expected[name] = hashlib.md5(raw).hexdigest()
        cache_file = str(work / "cache" / "beatmap_md5.json")
        with mock.patch("concurrent.futures.ThreadPoolExecutor",
                        wraps=concurrent.futures.ThreadPoolExecutor) as pool:
            first = bm.scan_beatmaps(str(songs), cache=bm.Md5Cache(cache_file))
            check("首次扫描使用 8 个工作线程", pool.call_args == mock.call(max_workers=8))
        check("冷扫描计算全部原始文件的 md5", first.md5_set() == set(expected.values()))
        check("冷扫描保留元数据与相对路径",
              all(first.get(md5).relative_path == name and first.get(md5).mode == 3
                  for name, md5 in expected.items()))
        with mock.patch("concurrent.futures.ThreadPoolExecutor",
                        wraps=concurrent.futures.ThreadPoolExecutor) as pool:
            warm = bm.scan_beatmaps(str(songs), cache=bm.Md5Cache(cache_file))
            check("热扫描全部命中且不创建线程池",
                  warm.cache_hits == 64 and warm.cache_misses == 0 and not pool.called)
        old = bm.Md5Cache(cache_file)
        name = "chart_0.osu"
        entry = old.entries[name]
        old.update_meta(name, {"Title": "stale title"})
        old.save()
        upgraded = bm.scan_beatmaps(str(songs), cache=bm.Md5Cache(cache_file))
        info = upgraded.get(entry["md5"])
        check("旧缓存保留 md5，仅增量更新缺失元数据",
              upgraded.meta_refreshed == 1 and upgraded.cache_misses == 0
              and info.title == "Song 0" and info.beatmap_id == 100 and info.mode == 3)
        (songs / name).unlink()
        cancelled = []
        try:
            bm.scan_beatmaps(str(songs), cache=bm.Md5Cache(cache_file),
                             progress=lambda *args: cancelled.append(True),
                             should_cancel=lambda: bool(cancelled))
        except InterruptedError:
            check("收到进度后取消，中止且不裁剪旧缓存",
                  bool(cancelled) and name in bm.Md5Cache(cache_file).entries)
        else:
            check("收到进度后取消，中止且不裁剪旧缓存", False)
        bm.scan_beatmaps(str(songs), cache=bm.Md5Cache(cache_file))
        check("完整扫描才删除失效的缓存条目", name not in bm.Md5Cache(cache_file).entries)


def test_write_and_cancel_guards():
    section(18, "进程检查、导出取消和不可写缓存的回归")
    import beatmap_lookup as lookup
    import core as core
    import pack as pack

    with tempfile.TemporaryDirectory(prefix="osu_v5_guards_") as directory:
        work = Path(directory)
        source = make_db([make_score(ticks=900)])
        db_file = work / "scores.db"
        original = build_scores_db(make_db([make_score(ticks=300)]))
        db_file.write_bytes(original)
        backup = work / "valid.bak"
        backup.write_bytes(build_scores_db(source))
        with mock.patch.object(safety, "check_osu_running", return_value="running"):
            try:
                safety.restore_backup(str(work), str(backup))
                check("游戏运行时拒绝还原", False)
            except RuntimeError:
                check("游戏运行时拒绝还原", db_file.read_bytes() == original)
            outcome = core.execute_import(None, str(work), None)
            check("实际融合写入仍检查进程", not outcome.success and db_file.read_bytes() == original)

        try:
            pack.export_pack(db=source, scores=list(source.all_scores()), output_dir=str(work),
                             pack_name="cancelled", player_name="Tester", should_cancel=lambda: True)
            check("导出取消不生成成绩包", False)
        except InterruptedError:
            check("导出取消不生成成绩包", not list(work.glob("*.zip")))
        lookup_cache = lookup.LookupCache(str(db_file / "lookup.json"))
        key = "a" * 32
        lookup_cache.put(lookup.BeatmapLookupResult(md5=key, ok=True, title="Test"))
        lookup_cache.save()
        check("反查缓存目录不可写时保留内存结果", lookup_cache.get(key)["title"] == "Test")


def test_export_model_and_docs():
    section(19, "分页边界、筛选、行身份与历史说明")
    from export_view import ExportView

    scores = list(make_performance_db(605).all_scores())
    ordered = sorted(scores, key=lambda score: score.ticks, reverse=True)
    view = ExportView(reversed(scores))
    check("首页按时间倒序，最多 300 行", view.page_count == 3 and view.page_scores() == ordered[:300])
    view.page = 1
    check("中间页无遗漏、无重复", view.page_scores() == ordered[300:600])
    view.page = 2
    check("不足一页的尾页切片正确", view.page_scores() == ordered[600:])
    view.select_filtered(True)
    check("全选跨越当前页并使用成绩身份", view.selected == {score.key for score in scores})
    view.apply_filter(view.matches("days7", "ALpha"))
    expected = [score for score in ordered if score.player == "TestAlpha"
                and score.ticks >= ordered[0].ticks - 7 * 86400 * 10_000_000]
    check("时间范围与大小写无关的玩家搜索叠加", view.page == 0 and view.filtered == expected)
    view.select_filtered(False)
    chosen, removed = view.chosen_scores()
    check("全不选只取消当前筛选，导出仍包含其他页和范围",
          removed == 0 and {score.key for score in chosen} ==
          ({s.key for s in scores} - {s.key for s in expected}))
    index = BeatmapIndex()
    md5 = ordered[0].beatmap_md5
    index.add(BeatmapInfo(md5=md5, artist="Fuzzy", title="Tést Song",
                          version="Hard", creator="", relative_path=""))
    view.apply_filter(view.matches("all", "tÉST", index))
    check("谱面标题支持不区分大小写的子串搜索",
          view.filtered == [score for score in ordered if score.beatmap_md5 == md5])
    view.selected.add(("absent", 123))
    _, removed = view.chosen_scores()
    check("导出前清理已失效身份", removed == 1 and ("absent", 123) not in view.selected)
    view.apply_filter(view.matches("all", "no such player or title"))
    check("空筛选保持有效页码", view.page == 0 and view.page_count == 1 and view.page_scores() == [])
    check("刚好整页不会多一个尾页", ExportView(ordered[:600]).page_count == 2)
    copies = ExportView([make_score(ticks=7, score=1), make_score(ticks=7, score=2)])
    copies.select_filtered(True)
    check("同一身份的重复记录一起勾选并如实计数", copies.selected_count == 2
          and len(copies.selected) == 1 and len(copies.chosen_scores()[0]) == 2)

    here = Path(__file__).resolve().parent
    history = (here / "docs" / "release-notes-v4.zh.md").read_text(encoding="utf-8")
    check("v4 历史记录保留原验证数字", "117 通过 / 0 失败" in history)
    readme_path = here / "README_v5.md"
    if not readme_path.is_file():
        readme_path = here / "README.md"
    readme = readme_path.read_text(encoding="utf-8")
    check("说明保留 v1 兼容编码及写入后校验的边界", "v1 兼容" in readme
          and "原子替换" in readme and "任何一步失败都不动原文件" not in readme)


def wait_for_ui(root, predicate, description, timeout=12):
    """轮询真实 Tk 事件队列，带超时，避免用固定等待掩盖回调错误。"""
    end = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= end:
            raise AssertionError("等待超时：" + description)
        root.update()
        time.sleep(0.002)


def widgets_inside(parent):
    for child in parent.winfo_children():
        yield child
        yield from widgets_inside(child)


def test_gui_performance():
    section(20, "隐藏 Tk 窗口与 50000 条成绩")
    import tkinter as tk
    from tkinter import ttk
    import core as core
    import osu_score_sync as gui

    with tempfile.TemporaryDirectory(prefix="osu_v5_gui_") as directory:
        work = Path(directory)
        folder = work / "osu"
        folder.mkdir()
        cache_dir = work / "cache"
        settings = str(cache_dir / "settings.json")
        log_dir = str(work / "logs")
        # 先验证失效的记忆路径不会弹窗或自动加载另一个安装。
        core.save_osu_path(settings, str(work / "removed installation"))
        with mock.patch.object(gui, "LOG_DIR", log_dir), mock.patch.object(gui, "show_error") as error, \
                mock.patch.object(safety, "check_osu_running", return_value="stopped"):
            root = tk.Tk()
            root.withdraw()
            app = gui.SyncApp(root, cache_dir=str(cache_dir))
            try:
                wait_for_ui(root, lambda: "失效" in app.status.cget("text"), "过期路径提示")
                check("失效路径启动时留空且无错误弹窗",
                      not app.folder.get() and app.db is None and not error.called)
                (folder / "scores.db").write_bytes(build_scores_db(make_db([make_score()])))
                app.folder.set(str(folder))
                app._load_folder()
                wait_for_ui(root, lambda: app.db is not None, "首次手动成功读取")
                check("手动读取成功立即记住目录", core.load_osu_path(settings) == str(folder))
                broken = work / "broken"
                broken.mkdir()
                (broken / "scores.db").write_bytes(b"bad data")
                app.current_plan = object()
                app.folder.set(str(broken))
                app._load_folder()
                wait_for_ui(root, lambda: app.folder_info is not None and not app.folder_info.ok,
                            "损坏的测试库读取失败")
                check("换目录使旧计划失效，解析失败不会覆盖上次成功的路径",
                      app.current_plan is None and core.load_osu_path(settings) == str(folder))
            finally:
                app.shutdown()
                root.destroy()

        db_file = folder / "scores.db"
        raw = build_scores_db(make_performance_db(50000))
        db_file.write_bytes(raw)
        start = time.perf_counter()
        parsed = parse_scores_db(raw)
        elapsed = time.perf_counter() - start
        print("       50000 条 scores.db 直接解析 %.3f s" % elapsed)
        check("50000 条直接解析小于 3 s", parsed.score_count() == 50000 and elapsed < 3, elapsed)
        del parsed
        with mock.patch.object(gui, "LOG_DIR", log_dir), \
                mock.patch.object(safety, "check_osu_running", return_value="stopped"):
            root = tk.Tk()
            root.withdraw()
            app = gui.SyncApp(root, cache_dir=str(cache_dir))
            try:
                tree = app.export_tree
                wait_for_ui(root, lambda: len(tree.get_children()) == 300, "记忆路径自动读取首屏")
                wait_for_ui(root, lambda: app.beatmaps is not None, "空 Songs 的后台扫描完成")
                check("启动自动读取指定目录并显示 300 行",
                      app.folder.get() == str(folder) and len(app.view.filtered) == 50000)
                check("4 个工作页、搜索框与翻页控件存在",
                      len(app.notebook.tabs()) == 4 and isinstance(app.search_entry, ttk.Entry)
                      and app.prev_button.winfo_exists() and app.next_button.winfo_exists())
                buttons = {str(w.cget("text")): w for w in widgets_inside(root)
                           if isinstance(w, ttk.Button)}
                check("目录入口保留浏览和读取，移除自动探测",
                      "浏览…" in buttons and "读取" in buttons and "自动探测" not in buttons)
                app._select_all_export(True)
                wait_for_ui(root, lambda: len(app.view.selected) == 50000, "全选")
                # 单页基准独立测绘制。先完成冷启动的后台缓存写入和全选引起的绘制。
                # 有后台工作的端到端翻页在已映射窗口中另测，并记录峰值。
                wait_for_ui(root, lambda: app.folder_info.pending_cache_key is None
                            and not any(thread.name == "osu-score-cache"
                                        for thread in threading.enumerate()), "首屏解析缓存写完")
                root.update_idletasks()
                start = time.perf_counter()
                app.next_button.invoke()
                root.update_idletasks()
                elapsed = time.perf_counter() - start
                rows = tree.get_children()
                print("       50000 条库在隐藏 Tk 窗口翻页、渲染 300 行 %.3f s" % elapsed)
                check("50000 条库的单页渲染小于 100 ms", len(rows) == 300 and elapsed < 0.100, elapsed)
                check("全选后翻页，当前页每行仍勾选", app.view.page == 1 and
                      all(tree.item(iid, "values")[0] == "☑" for iid in rows))
                app._toggle_row(rows[0])
                app.prev_button.invoke()
                app.next_button.invoke()
                check("取消一行后前后翻页，仍只有该行未勾选", len(app.view.selected) == 49999
                      and tree.item(tree.get_children()[0], "values")[0] == "☐")
                selected = app.view.selected.copy()
                rows = tree.get_children()
                index = BeatmapIndex()
                md5 = app.view.page_scores()[0].beatmap_md5
                index.add(BeatmapInfo(md5=md5, artist="", title="Indexed Title",
                                      version="Hard", creator="", relative_path="test.osu"))
                with mock.patch.object(tree, "insert", wraps=tree.insert) as insert, \
                        mock.patch.object(tree, "delete", wraps=tree.delete) as delete:
                    app._on_beatmaps_loaded(index)
                    root.update_idletasks()
                    check("后台索引只补可见行且不重建整页",
                          not insert.called and not delete.called and tree.get_children() == rows
                          and "Indexed Title" in tree.item(rows[0], "values")[1])
                check("补名保持页码、勾选且更新缺失标记", app.view.page == 1
                      and app.view.selected == selected and "missing" not in tree.item(rows[0], "tags")
                      and any("missing" in tree.item(iid, "tags") for iid in rows))
                app.search_var.set("TeStBeTa")
                app.deselect_filtered_button.invoke()
                check("防抖期间全选与全不选禁用，旧筛选勾选不被误改",
                      app.select_filtered_button.instate(["disabled"])
                      and app.deselect_filtered_button.instate(["disabled"])
                      and app.view.selected == selected)
                wait_for_ui(root, lambda: len(app.view.filtered) == 25000, "防抖玩家搜索")
                app.deselect_filtered_button.invoke()
                wait_for_ui(root, lambda: app.view.selected.isdisjoint(app.view.filtered_keys),
                            "只取消筛选中的成绩")
                count = len(app.view.selected)
                check("搜索后全不选仍保留其他玩家", count in (24999, 25000))
                check("统计显示全局选择、筛选和总数", str(app.export_count_label.cget("text")) ==
                      "已选 %d 条（当前筛选 25000 条 / 共 50000 条）" % count)

                # 真实源库移走一条已选成绩；仍停在另一位玩家的筛选页，直接点导出。
                removed = next(iter(app.view.selected))
                remaining = [s for s in app.db.all_scores() if s.key != removed]
                db_file.write_bytes(build_scores_db(make_db(remaining)))
                with mock.patch.object(gui.messagebox, "askyesno", return_value=False) as confirm:
                    app._do_export()
                    wait_for_ui(root, lambda: confirm.called, "核对有效选择并弹出确认框")
                    check("跨筛选导出确认显示实际有效条数",
                          "将导出 %d 条" % (count - 1) in str(confirm.call_args))
                check("导出前剔除真实源库中已消失的一条并在状态栏提示",
                      removed not in app.view.selected and "1" in str(app.status.cget("text")))
                app._clear_export_selection()
                check("清空全部选择不受当前筛选影响", not app.view.selected)

                app.notebook.select(app.tab_import)
                wait_for_ui(root, lambda: hasattr(app, "import_button"), "打开导入页")
                app.current_plan = object()
                app.import_button.configure(state="normal")
                app._on_conflict_change()
                check("改冲突策略后旧计划失效且禁止执行",
                      app.current_plan is None and app.import_button.instate(["disabled"]))
                app.current_plan = object()
                filter_button = next(w for w in widgets_inside(app.tab_import)
                                     if isinstance(w, ttk.Checkbutton)
                                     and "相同玩家" in str(w.cget("text")))
                filter_button.invoke()
                check("改玩家过滤后也需要重新预演", app.current_plan is None)
                # 后台预演尚未完成时改条件，晚到的计算结果也不能复活旧计划。
                release_preview = threading.Event()
                def delayed_preview(**kwargs):
                    if not release_preview.wait(3):
                        raise AssertionError("预演未释放")
                    return mock.Mock(missing_beatmaps=[])

                app.loaded_pack = object()
                with mock.patch.object(core, "prepare_import", side_effect=delayed_preview):
                    app._do_preview()
                    filter_button.invoke()
                    release_preview.set()
                    wait_for_ui(root, lambda: not app.runner.busy, "关闭失效后台预演")
                check("晚到的旧预演结果不能重新启用导入",
                      app.current_plan is None and app.import_button.instate(["disabled"]))

                app.current_plan = object()
                app.pack_path.set(str(work / "missing-pack.zip"))
                with mock.patch.object(gui, "show_error"):
                    app._load_pack()
                    wait_for_ui(root, lambda: not app.runner.busy, "换包作废计划")
                check("换包失败也不能沿用旧包或计划", app.current_plan is None
                      and app.loaded_pack is None and app.import_button.instate(["disabled"]))
                app.notebook.select(app.tab_backup)
                wait_for_ui(root, lambda: hasattr(app, "backup_tree"), "打开备份页")
                delete_button = next(w for w in widgets_inside(app.tab_backup)
                                     if isinstance(w, ttk.Button) and w.cget("text") == "删除选中备份")
                backup = Path(safety.backup_scores_db(str(folder)))
                app._refresh_backups()
                wait_for_ui(root, lambda: bool(app.backup_tree.get_children()), "备份列表")
                app.backup_tree.selection_set(app.backup_tree.get_children()[0])
                digest = safety.file_md5(str(db_file))
                with mock.patch.object(gui.messagebox, "askyesno", return_value=False):
                    delete_button.invoke()
                check("取消删除备份时文件仍在", backup.exists())
                with mock.patch.object(gui.messagebox, "askyesno", return_value=True):
                    delete_button.invoke()
                    wait_for_ui(root, lambda: not backup.exists() and not app.runner.busy, "删除选中备份")
                check("确认删除备份只删除备份文件", safety.file_md5(str(db_file)) == digest)

                def wait_for_cancel(runner):
                    if runner.cancelled.wait(5):
                        raise InterruptedError()
                    raise AssertionError("未收到取消信号")

                app._set_busy(True, "测试取消")
                app.runner.start(wait_for_cancel, on_cancel=app._on_export_cancelled)
                app.cancel_button.invoke()
                wait_for_ui(root, lambda: "已取消导出" in app.status.cget("text"), "取消回调")
                check("后台取消回调会复位界面", not app.runner.busy and app.cancel_button.instate(["disabled"]))
                with mock.patch.object(gui, "write_error_log") as errors:
                    def failing_callback(result):
                        raise ValueError("测试回调异常")

                    app.runner.start(lambda r: 1, on_done=failing_callback)
                    wait_for_ui(root, lambda: errors.called, "记录回调异常")
                    received = []
                    app.runner.start(lambda r: 2, on_done=received.append)
                    wait_for_ui(root, lambda: bool(received), "异常之后的队列回调")
                    check("单次回调出错后消息轮询仍在运行", received == [2])
            finally:
                app.shutdown()
                root.destroy()


def test_real_db(folder):
    section(21, "真实库只读校验：%s" % folder)
    import safety as safety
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
    print("       成绩 %d 条 / 谱面 %d 个 / 玩家 %s / db 版本 %s / extra 编码 %s"
          % (db.score_count(), db.beatmap_count(), db.main_player(),
             db.version, db.extra_string_forms()))


def main():
    print("=" * 60)
    print("osu!stable 成绩同步工具 v5 自测")
    print("=" * 60)
    random.seed(20261201)

    test_roundtrip()
    test_extra_string_forms()
    test_tp_and_online_id()
    test_error_quality()
    test_replay_name()
    test_accuracy_and_mods()
    test_merge_basic()
    test_merge_edge()
    test_v1_compat_export()
    test_export_import_flow()
    test_beatmap_info()
    test_beatmapset_helpers()
    test_backup_restore()
    test_execute_import_conflict()
    test_scan_cancel_keeps_cache()
    test_settings_and_parse_cache()
    test_scan_metadata()
    test_write_and_cancel_guards()
    test_export_model_and_docs()
    test_gui_performance()

    if "--real" in sys.argv:
        index = sys.argv.index("--real")
        if index + 1 < len(sys.argv):
            test_real_db(sys.argv[index + 1])
    check("本次自测段号从 1 连续递增且没有重复", SECTIONS == list(range(1, len(SECTIONS) + 1)))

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
