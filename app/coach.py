# -*- coding: utf-8 -*-
"""发言人画像：对**某一位上麦者**做逐字稿统计，只算能量出来的事，不编造。

这里没有「主播」：系统识别不出谁是主持，按发言量最多认定一个「主播」是硬编，
会让人误读。默认对象就是本场说话最多的那个人——这是产品选择，不是身份判断，
返回里会明确写出「默认对象」和「为什么是 TA」。

输入是一场的 utterances（说话人标签已由实时聚类给出，可人工改名）。
输出是维度 + 证据时间点，而不是一个"看起来精确"的总分。所有指标都能点回原文。
"""
from __future__ import annotations

import re
from typing import Any

from . import identity, store

SCRIPT_GROUPS = {
    "welcome":    (r"欢迎|来了|新来的|家人们|宝子们|欢迎新", "欢迎承接"),
    "thanks":     (r"感谢|谢谢|礼物|火箭|嘉年华|小心心", "感谢打赏"),
    "follow":     (r"关注|粉丝团|灯牌|点亮|加团|关注一下", "引导关注"),
    "conversion": (r"下单|链接|小黄车|购物车|拍下|库存|优惠|福利|价格|秒杀|改价", "转化引导"),
    "retention":  (r"别走|马上|接下来|抽奖|福袋|整点|蹲一下|留在", "留人"),
    "guest":      (r"连麦|上麦|接麦|嘉宾|哥哥|姐姐", "连麦互动"),
}
RISK_RE = re.compile(r"微信|加\s*[Vv]|vx|私下|最低价|全网最低|全网第一|销量第一|包治|稳赚|返利")
FILLER_RE = re.compile(r"嗯+|啊+|呃+|那个|就是说|然后呢|反正")
Q_RE = re.compile(r"[?？]|(吗|呢|嘛|是不是|对不对|好不好|要不要|有没有)[。！!？?]*$")
CJK_RE = re.compile(r"[一-鿿A-Za-z0-9]")


def _chars(text: str) -> int:
    return len(CJK_RE.findall(text or ""))


def _fmt(seconds: float) -> str:
    s = max(0, int(seconds))
    return "%02d:%02d" % (s // 60, s % 60)


def analyze(conn, sid: str) -> dict:
    meta = store.get_meta(conn, sid)
    if not meta:
        return {"error": "场次不存在"}
    session = meta["session"]
    rows = store.query_utterances(conn, {"session_id": sid}, limit=5000)
    duration = float(session.get("duration_s") or 0) or (rows[-1]["t_end"] if rows else 0)

    # 分析对象：本场说话最多的那位。不是「主播」——系统不认识主播，
    # 只是这里需要一个默认对象，并把这个选择写在 subject.reason 里。
    seconds: dict[str, float] = {}
    labels: dict[str, str] = {}
    for r in rows:
        sid_ = r["speaker_id"]
        seconds[sid_] = seconds.get(sid_, 0.0) + max(0.0, r["t_end"] - r["t_start"])
        labels[sid_] = r["speaker_label"]
    subject = max(seconds, key=seconds.get) if seconds else None
    subject_rows = [r for r in rows if r["speaker_id"] == subject]
    other_rows = [r for r in rows if r["speaker_id"] != subject]
    subject_s = seconds.get(subject, 0.0) if subject else 0.0
    other_s = sum(v for k, v in seconds.items() if k != subject)

    subject_text = "".join(r["text"] for r in subject_rows)
    subject_chars = _chars(subject_text)
    subject_n = len(subject_rows)
    cpm = subject_chars / (subject_s / 60) if subject_s >= 8 else 0.0
    longest = max((r["t_end"] - r["t_start"] for r in subject_rows), default=0.0)

    hits: dict[str, list[dict]] = {}
    for key, (pat, _label) in SCRIPT_GROUPS.items():
        rx = re.compile(pat)
        found = [r for r in subject_rows if rx.search(r["text"])]
        hits[key] = [{"t": round(r["t_start"], 1), "text": r["text"]} for r in found[:4]]
    questions = [r for r in subject_rows if Q_RE.search(r["text"])]
    fillers = FILLER_RE.findall(subject_text)
    risks = [r for r in subject_rows if RISK_RE.search(r["text"])]

    # 冷场：相邻发言间隔 > 20s（去掉开场前与结尾后的静默）
    cold, cold_total = 0, 0.0
    ordered = sorted(rows, key=lambda r: r["t_start"])
    for a, b in zip(ordered, ordered[1:]):
        gap = b["t_start"] - a["t_end"]
        if gap > 20:
            cold += 1
            cold_total += gap

    # 连麦互动：换手次数，以及别人说完 5 秒内 TA 接话的比例
    switches = sum(1 for a, b in zip(ordered, ordered[1:]) if a["speaker_id"] != b["speaker_id"])
    replies, chances = 0, 0
    for a, b in zip(ordered, ordered[1:]):
        if a["speaker_id"] != subject:
            chances += 1
            if b["speaker_id"] == subject and 0 <= b["t_start"] - a["t_end"] <= 5:
                replies += 1

    dims = []

    def add(key, label, value, score, hint, ev=None):
        dims.append({"key": key, "label": label, "value": value,
                     "score": round(max(0.0, min(1.0, score)), 2), "hint": hint,
                     "evidence": ev or []})

    ratio = subject_s / duration if duration else 0
    add("talk", "开口占比", "%.0f%%" % (ratio * 100),
        min(1.0, ratio / 0.65), "TA 的发言占全场时长的比例；这只是量，不代表谁更该多说",
        [{"t": round(r["t_start"], 1), "text": r["text"]} for r in subject_rows[:2]])
    pace_score = 0.0
    if cpm:
        pace_score = 1.0 if 160 <= cpm <= 340 else max(0.0, 1 - abs(cpm - 250) / 400)
    add("pace", "语速", ("%d 字/分" % cpm) if cpm else "样本不足", pace_score,
        "中文口播常见 200~320 字/分；过快听感压迫，过慢容易掉人")
    add("interaction", "提问", "%d 次提问" % len(questions),
        min(1.0, len(questions) / max(1.0, subject_s / 120)), "平均每 2 分钟至少一次提问更容易带节奏",
        [{"t": round(r["t_start"], 1), "text": r["text"]} for r in questions[:3]])
    covered = sum(1 for k in SCRIPT_GROUPS if hits[k])
    add("script", "话术覆盖", "%d / %d 类" % (covered, len(SCRIPT_GROUPS)), covered / len(SCRIPT_GROUPS),
        "欢迎/感谢/关注/转化/留人/连麦六类话术的出现情况（语音厅里主持流程也常命中，仅作参考）")
    add("cold", "冷场", "%d 次 · 共 %.0f 秒" % (cold, cold_total),
        max(0.0, 1 - cold_total / max(1.0, duration) * 3), "相邻发言超过 20 秒记为冷场")
    add("replies", "接话", ("%d / %d" % (replies, chances)) if chances else "没有可接的话",
        (replies / chances) if chances else 1.0, "别人说完 5 秒内 TA 接话的比例",
        [{"t": round(r["t_start"], 1), "text": r["text"]} for r in other_rows[:2]])
    add("risk", "合规风险", "%d 处" % len(risks), 1 - min(1.0, len(risks) / 5),
        "命中导流/绝对化用语等简单词表，仅作提醒，不替代平台审核",
        [{"t": round(r["t_start"], 1), "text": r["text"]} for r in risks[:3]])

    weight = {"talk": .15, "pace": .1, "interaction": .2, "script": .25,
              "cold": .1, "replies": .1, "risk": .1}
    overall = sum(d["score"] * weight[d["key"]] for d in dims)
    grade = "A" if overall >= .8 else "B" if overall >= .6 else "C"

    stale = [d["key"] for d in dims if d["value"] == "样本不足"]
    caveats = [
        "这是从逐字稿统计出来的参考画像，不是对某个人的能力评价。",
        "背景音乐、错字、说话人聚类错误都会影响指标；请结合原文证据看。",
    ]
    if stale:
        caveats.append("TA 的有效发言不足，语速指标仅供参考。")
    if ratio < .25:
        caveats.append("TA 的开口占比偏低；如果这一场主持只暖场，默认对象未必是你要分析的人。")

    # 默认对象是谁：按首次上麦顺序给一个本场编号，和逐字稿里的称呼一致。
    # 手工改过名就用改后的名字；没有名字就沿用「第 N 位发言人」。
    sroster = identity.roster(conn, sid) if subject else {"by_id": {}}
    entry = (sroster.get("by_id") or {}).get(subject or "", {})
    subject_who = entry.get("who") or labels.get(subject, "未识别")
    return {
        "session_id": sid,
        "session": {"title": session.get("title"), "duration_s": round(duration, 1),
                    "source_mode": session.get("source_mode")},
        "subject": {"speaker_id": subject, "who": subject_who,
                    "slot": entry.get("slot") or 0,
                    "source": entry.get("source") or "session",
                    "reason": "默认分析本场说话最多的一位；系统不认识谁是主持，"
                              "这不代表 TA 是主播或主持人。",
                    "seconds": round(subject_s, 1), "utterances": subject_n,
                    "chars": subject_chars},
        # 老字段保留给现有前端：语义就是「默认对象 / 其余人」。
        "host": {"speaker_id": subject, "label": subject_who,
                 "seconds": round(subject_s, 1), "utterances": subject_n,
                 "chars": subject_chars},
        "guest": {"seconds": round(other_s, 1), "utterances": len(other_rows)},
        "overall": round(overall, 2), "grade": grade,
        "dimensions": dims,
        "script_hits": {k: v for k, v in hits.items() if v},
        "script_labels": {k: v[1] for k, v in SCRIPT_GROUPS.items()},
        "fillers": len(fillers),
        "cold": {"count": cold, "seconds": round(cold_total, 1)},
        "switches": switches,
        "caveats": caveats,
        "coverage": round(sum(max(0.0, r["t_end"] - r["t_start"]) for r in rows) / duration, 3)
                    if duration else 0,
    }

def cross(conn, label: str | None = None, days: int = 30) -> dict:
    """跨场次画像：把同一个「说话人标签」在多场的表现合起来看。

    诚实的边界：身份是按**标签名**对齐的（每场里都叫「阿哲」的那个），
    不是按声纹——同一场里改名成不同名字就对不上了。所以这里只做聚合统计，
    并明确告诉用户这个前提，不假装是"同一个人"。

    「第 N 位发言人」这种位置标签跨场对齐没有意义（第 1 位在 A 场和 B 场
    不是同一个人），所以不管调用方点名要看谁，位置标签都不并进名单。
    """
    rows = store.list_sessions(conn)
    names: dict[str, dict] = {}
    per_session: dict[str, list[dict]] = {}
    for s in rows:
        sid = s["id"]
        totals = store.speaker_totals(conn, sid)
        if not totals:
            continue
        utts = store.session_transcript(conn, sid)
        by_spk: dict[str, list[dict]] = {}
        for u in utts:
            by_spk.setdefault(u["speaker_id"], []).append(u)
        for t in totals:
            raw = (t["speaker_label"] or "").strip()
            # 「第 3 位发言人」里的编号是本场顺序，跨场对齐会把 A 场的第 3 位
            # 和 B 场的第 3 位拼成一个人；只保留昵称/人名部分，位置标签单独计数。
            name, kind = identity.clean_name(raw)
            if kind != "nickname":
                # 位置标签（「第 2 位发言人」「说话人2」「主播」）一律不跨场聚合：
                # 各场的第 2 位不是同一个人，拼在一起就是编。想看这些人请在本场看。
                continue
            if label and (name != label and raw != label):
                continue
            item = names.setdefault(name, {
                "label": name, "sessions": 0, "seconds": 0.0, "utterances": 0,
                "chars": 0, "questions": 0, "risk": 0, "fillers": 0, "session_ids": [],
            })
            us = by_spk.get(t["speaker_id"], [])
            chars = sum(_chars(u["text"]) for u in us)
            qs = sum(1 for u in us if Q_RE.search(u["text"] or ""))
            risk = sum(1 for u in us if RISK_RE.search(u["text"] or ""))
            fill = sum(1 for u in us if FILLER_RE.search(u["text"] or ""))
            secs = float(t["seconds"] or 0)
            item["sessions"] += 1
            item["seconds"] += secs
            item["utterances"] += int(t["n"] or 0)
            item["chars"] += chars
            item["questions"] += qs
            item["risk"] += risk
            item["fillers"] += fill
            item["session_ids"].append(sid)
            per_session.setdefault(name, []).append({
                "session_id": sid, "title": s["title"], "started_at": s["started_at"],
                "seconds": round(secs, 1), "chars": chars,
                "speed": round(chars / (secs / 60), 1) if secs > 0 else 0,
                "questions": qs,
            })

    out = []
    for name, it in names.items():
        secs = it["seconds"] or 1.0
        out.append({
            "label": name, "sessions": it["sessions"],
            "seconds": round(secs, 1),
            "utterances": it["utterances"], "chars": it["chars"],
            "speed": round(it["chars"] / (secs / 60), 1),
            "questions": it["questions"],
            "question_per_min": round(it["questions"] / (secs / 60), 2),
            "risk": it["risk"], "fillers": it["fillers"],
            "filler_rate": round(it["fillers"] / max(1, it["utterances"]) * 100, 1),
            "session_ids": it["session_ids"],
            "recent": sorted(per_session.get(name, []),
                             key=lambda x: x["started_at"] or "", reverse=True)[:10],
        })
    out.sort(key=lambda x: x["seconds"], reverse=True)
    return {
        "labels": out,
        "scanned_sessions": len(rows),
        "caveat": "按「说话人标签」对齐，不是声纹对齐：同一场里改过名的会被当成两个人，"
                  "不同场里同名也不保证是同一个人。没改过名的「第 N 位发言人」"
                  "不参与跨场聚合——各场的第 N 位不是同一个人。",
    }

