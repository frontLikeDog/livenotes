# -*- coding: utf-8 -*-
"""发言人画像：默认对象是「说话最多的那位」，且明确不是主播/主持人判断。"""
from __future__ import annotations

from app import coach
from helpers import add_rows, add_session, utt_row


def _session(db):
    sid = "S_COACH"
    add_session(db, sid, duration_s=600, title="语音厅夜聊")
    add_rows(db, sid, [
        utt_row(0, "欢迎来到直播间，今天一个一个上麦。", t=0,
                speaker="SPK_00", label="主播"),
        utt_row(1, "我觉得跳槽先看现金流和汇报线，别只盯薪资。", t=10,
                speaker="SPK_01", label="说话人2"),
        utt_row(2, "简历里写结果不写职责，最好带一个能核对的数字。", t=20,
                speaker="SPK_01", label="说话人2"),
        utt_row(3, "那试用期被劝退怎么处理？", t=30,
                speaker="SPK_01", label="说话人2"),
    ])
    return sid


def test_default_subject_is_most_speaking_not_host_label(db):
    sid = _session(db)
    out = coach.analyze(db, sid)
    sub = out["subject"]
    # 实情：话说得最多的是 SPK_01；老标签里带「主播」的 SPK_00 不是默认对象
    assert sub["speaker_id"] == "SPK_01"
    assert sub["who"] == "第 2 位发言人"
    assert sub["source"] == "session"
    assert sub["slot"] == 2
    # 理由写清楚：默认对象不等于主播
    assert "不代表" in sub["reason"] and "主播" in sub["reason"]
    assert "主持" in sub["reason"]
    # 老字段按同一语义兼容
    assert out["host"]["label"] == sub["who"]
    assert out["guest"]["utterances"] == 1

    # 维度名里不再有「主播」
    labels = [d["label"] for d in out["dimensions"]]
    assert not any("主播" in x for x in labels)
    assert not any("嘉宾" in x for x in labels)
    assert "开口占比" in labels and "接话" in labels


def test_cross_skips_positional_labels_unless_asked(db):
    sid = _session(db)
    out = coach.cross(db)
    names = {x["label"] for x in out["labels"]}
    # 这一场没有人名：位置标签不进名单
    assert "第 2 位发言人" not in names
    assert "说话人2" not in names
    assert not names
    # 点名要看某个位置标签时只按原标签匹配；本场原始标签是「说话人2」，
    # 所以按「第 2 位发言人」点名拿不到东西，也不会被拼成跨场聚合。
    assert coach.cross(db, label="说话人2")["labels"] == []
    assert coach.cross(db, label="第 2 位发言人")["labels"] == []


def test_cross_counts_named_person_across_sessions(db):
    for sid, day in (("S_A", "01"), ("S_B", "02")):
        add_session(db, sid, duration_s=300,
                    started_at="2026-11-%sT20:00:00" % day)
        add_rows(db, sid, [utt_row(0, "我觉得这个方案可行。", t=0,
                                   speaker="SPK_00", label="阿哲")])
    out = coach.cross(db)
    row = next(x for x in out["labels"] if x["label"] == "阿哲")
    assert row["sessions"] == 2
    assert "第 N 位发言人" in out["caveat"]
