# -*- coding: utf-8 -*-
"""P1/P2 接口回归：防重复采集、批量回收、体检候选、批量导出。"""
from __future__ import annotations

import io
import json
import threading
import urllib.error
import urllib.request
import zipfile

import pytest
from helpers import add_rows, add_session, utt_row

from app import live, server, store


@pytest.fixture(autouse=True)
def _isolate_rooms(tmp_path, monkeypatch):
    # /api/cleanup 会读 rooms.json 判断哪条重复该保留；测试不能碰仓库里的 data/。
    monkeypatch.setattr(server.rooms, "PATH", tmp_path / "rooms.json")


@pytest.fixture
def http_base(db):
    srv = server.make_server("127.0.0.1", 0)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        yield "http://127.0.0.1:%d" % port
    finally:
        srv.shutdown()
        srv.server_close()
        live.stop_watchdog()


def _post(base: str, path: str, body: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        base + path, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def _post_raw(base: str, path: str, body: dict):
    req = urllib.request.Request(
        base + path, data=json.dumps(body).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, dict(r.headers), r.read()


def _get(base: str, path: str) -> dict:
    with urllib.request.urlopen(base + path, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


def test_live_start_reuses_active_room_session(http_base, monkeypatch):
    monkeypatch.setattr(server.rooms, "get",
                        lambda rid: {"id": rid, "session_id": "S_ALIVE"})
    monkeypatch.setattr(server.live, "status",
                        lambda sid: {"running": True, "elapsed": 1.5})
    monkeypatch.setattr(server.live, "start", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("已有活跃会话时不应再建一个")))
    code, body = _post(http_base, "/api/live/start",
                       {"room_id": "rm1", "title": "直播"})
    assert code == 200
    assert body["session_id"] == "S_ALIVE"
    assert body["reused"] is True
    assert body["room_id"] == "rm1"


def test_live_start_binds_new_session_to_room(http_base, monkeypatch):
    monkeypatch.setattr(server.rooms, "get",
                        lambda rid: {"id": rid, "session_id": ""})
    monkeypatch.setattr(server.live, "status",
                        lambda sid: (_ for _ in ()).throw(live.LiveError("gone")))
    calls = []

    def fake_start(title="", source_mode="tab"):
        calls.append((title, source_mode))
        return {"session_id": "S_NEW", "title": title, "source_mode": source_mode}

    monkeypatch.setattr(server.live, "start", fake_start)
    updates = []
    monkeypatch.setattr(server.rooms, "update",
                        lambda rid, **kw: updates.append((rid, kw)) or {"id": rid, **kw})
    code, body = _post(http_base, "/api/live/start",
                       {"room_id": "rm2", "title": "直播", "source_mode": "direct"})
    assert code == 201
    assert body["session_id"] == "S_NEW"
    assert body["reused"] is False
    assert calls == [("直播", "direct")]
    assert updates == [("rm2", {"session_id": "S_NEW"})]


def test_cleanup_lists_candidates_and_batch_trash_restore(http_base, db):
    add_session(db, "S_EMPTY", title="空采集", duration_s=0,
                started_at="2026-11-11T10:00:00")
    add_session(db, "S_OK", title="正常场", duration_s=300,
                started_at="2026-11-11T12:00:00")
    add_rows(db, "S_OK", [utt_row(0, "正常内容")])

    cleanup = _get(http_base, "/api/cleanup")
    ids = {r["id"] for r in cleanup["sessions"]}
    assert "S_EMPTY" in ids
    assert "S_OK" not in ids
    assert cleanup["counts"]["total"] >= 1

    code, out = _post(http_base, "/api/library/batch",
                      {"action": "trash", "session_ids": ["S_EMPTY", "S_OK"]})
    assert code == 200
    assert set(out["done"]) == {"S_EMPTY", "S_OK"}
    trash = _get(http_base, "/api/library/trash")
    assert {r["id"] for r in trash["sessions"]} == {"S_EMPTY", "S_OK"}

    code, out = _post(http_base, "/api/library/batch",
                      {"action": "restore", "session_ids": ["S_EMPTY"]})
    assert code == 200 and out["done"] == ["S_EMPTY"]
    live_rows = _get(http_base, "/api/library")
    assert "S_EMPTY" in {r["id"] for r in live_rows["sessions"]}


def test_batch_export_returns_zip(http_base, db):
    add_session(db, "S_EXP", title="导出场", duration_s=60)
    add_rows(db, "S_EXP", [utt_row(0, "要导出的内容")])
    status, headers, data = _post_raw(
        http_base, "/api/export/batch", {"session_ids": ["S_EXP"], "format": "md"})
    assert status == 200
    assert headers.get("Content-Type") == "application/zip"
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = z.namelist()
        assert len(names) == 1
        assert names[0].endswith(".md")
        assert "要导出的内容" in z.read(names[0]).decode("utf-8")


def test_delivery_endpoints_roundtrip(http_base, db):
    add_session(db, "S_DLV", title="交付接口场", duration_s=60, speakers=[
        {"speaker_id": "SPK_00", "display_name": "主播", "verified": 1}])
    add_rows(db, "S_DLV", [utt_row(
        0, "这是一段足够长的交付接口测试发言。", importance=0.8)])

    code, created = _post(http_base, "/api/delivery/create", {
        "session_id": "S_DLV", "event_name": "接口复盘", "client_name": "客户",
        "package": "standard", "price_cents": 100000})
    assert code == 201
    pid = created["project"]["id"]
    assert created["report"]["engine"] == "draft"

    got = _get(http_base, "/api/delivery/project?id=" + pid)
    assert got["project"]["event_name"] == "接口复盘"

    code, saved = _post(http_base, "/api/delivery/save",
                        {"id": pid, "sections": got["report"]["sections"]})
    assert code == 200
    assert saved["report"]["version"] == 2

    code, built = _post(http_base, "/api/delivery/build", {"id": pid, "audio": False})
    assert code == 200
    assert "报告.md" in built["built"]["files"]

    with urllib.request.urlopen(
            http_base + "/api/delivery/download?id=" + pid, timeout=10) as r:
        assert r.headers.get("Content-Type") == "application/zip"
        data = r.read()
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        assert "报告.md" in z.namelist()

    code, delivered = _post(http_base, "/api/delivery/deliver", {"id": pid})
    assert code == 200
    assert delivered["project"]["state"] == "delivered"

    rows = _get(http_base, "/api/delivery/projects?state=delivered")
    assert pid in {x["id"] for x in rows["items"]}


def test_room_remove_keeps_session_and_marks_trashed(http_base, db):
    """移除房间只移出在听列表：场次还在，笔记接口仍然打得到。"""
    add_session(db, "S_RM", title="半成品场", duration_s=30)
    add_rows(db, "S_RM", [utt_row(0, "还没整理完的内容")])
    room, _ = server.rooms.add("https://live.douyin.com/9001")
    server.rooms.update(room["id"], session_id="S_RM", state="stopped")

    code, out = _post(http_base, "/api/rooms/remove", {"id": room["id"]})
    assert code == 200 and out["ok"] is True
    assert server.rooms.get(room["id"]) is None
    # 房间没了，场次还在：这是「移除」和「彻底删除」最关键的区别。
    assert store.get_session(db, "S_RM") is not None
    assert "S_RM" in {r["id"] for r in store.list_sessions(db)}


def test_rooms_expose_trashed_flag_for_referenced_session(http_base, db):
    add_session(db, "S_TR", title="被房间引用的场子", duration_s=60)
    room, _ = server.rooms.add("https://live.douyin.com/9002")
    server.rooms.update(room["id"], session_id="S_TR", state="stopped")
    row = [r for r in _get(http_base, "/api/rooms")["rooms"]
           if r["id"] == room["id"]][0]
    assert row["trashed"] is False

    code, _ = _post(http_base, "/api/library/trash", {"session_id": "S_TR"})
    assert code == 200
    row = [r for r in _get(http_base, "/api/rooms")["rooms"]
           if r["id"] == room["id"]][0]
    assert row["trashed"] is True
    # 房间本身的状态不变：回收站是场次层的事。
    assert row["state"] == "stopped"


def test_rooms_expose_purged_and_room_id(http_base, db):
    """/api/rooms 要带 purged 和 room_id，前端才能在同一条行上列出四个动作。"""
    add_session(db, "S_PG", title="要被彻底删的场子", duration_s=45)
    room, _ = server.rooms.add("https://live.douyin.com/9003")
    server.rooms.update(room["id"], session_id="S_PG", state="stopped")

    row = [r for r in _get(http_base, "/api/rooms")["rooms"]
           if r["id"] == room["id"]][0]
    assert row["purged"] is False
    assert row["trashed"] is False

    sess = [s for s in _get(http_base, "/api/sessions")["sessions"]
            if s["id"] == "S_PG"][0]
    assert sess["room_id"] == room["id"]
    # 工作台据此把这一场标成「在听列表 · 已停止」，而不是继续暗示还在听。
    assert sess["room_state"] == "stopped"

    assert _post(http_base, "/api/library/trash", {"session_id": "S_PG"})[0] == 200
    assert _post(http_base, "/api/library/purge", {"session_id": "S_PG"})[0] == 200
    row = [r for r in _get(http_base, "/api/rooms")["rooms"]
           if r["id"] == room["id"]][0]
    # 场次行没了：trashed 回到 False，purged 置真，卡片据此不再给删除入口。
    assert row["purged"] is True
    assert row["trashed"] is False
    # 这一场从没生成过笔记，卡片就不该给「打开笔记」这种点进去也是空的入口。
    assert row["has_note"] is False


def test_purged_room_reports_note_still_openable(http_base, db):
    """彻底删除后场次从工作台/笔记库都消失了，只剩房间卡能带用户回那份笔记。"""
    add_session(db, "S_HN", title="删了场次留笔记", duration_s=30)
    ids = add_rows(db, "S_HN", [utt_row(0, "这句要留在笔记里")])
    store.save_summary(db, "S_HN", "content", {}, "extractive", {
        "session_title": "删了场次留笔记", "overview": "一句话概述",
        "topics": ["留存"],
        "points": [{"title": "留存", "gist": "笔记要留下", "t_from": 0,
                    "t_to": 2, "stance": "笔记要留下",
                    "evidence": [{"id": ids[0], "t_start": 0,
                                  "text": "这句要留在笔记里"}]}],
    })
    assert server.notes.index_session(db, "S_HN") > 0
    room, _ = server.rooms.add("https://live.douyin.com/9007")
    server.rooms.update(room["id"], session_id="S_HN", state="stopped")

    def row_of():
        return [r for r in _get(http_base, "/api/rooms")["rooms"]
                if r["id"] == room["id"]][0]

    assert row_of()["has_note"] is True

    assert _post(http_base, "/api/library/trash", {"session_id": "S_HN"})[0] == 200
    # 回收站里的场次还在库里，笔记一样打得开。
    assert row_of()["trashed"] is True and row_of()["has_note"] is True

    assert _post(http_base, "/api/library/purge", {"session_id": "S_HN"})[0] == 200
    row = row_of()
    assert row["purged"] is True
    # 这是「彻底删除不删已生成笔记」在房间卡上的可见证据。
    assert row["has_note"] is True
    assert _get(http_base, "/api/note?session_id=S_HN")["purged"] is True


def test_restore_brings_session_back_to_workbench(http_base, db):
    """「可找回」要真的找得回来：还原后 /api/sessions 和 /api/rooms 同时恢复。"""
    add_session(db, "S_RS2", title="误删的一场", duration_s=15)
    room, _ = server.rooms.add("https://live.douyin.com/9008")
    server.rooms.update(room["id"], session_id="S_RS2", state="stopped")

    assert _post(http_base, "/api/library/trash", {"session_id": "S_RS2"})[0] == 200
    assert "S_RS2" not in {s["id"] for s in _get(http_base, "/api/sessions")["sessions"]}
    row = [r for r in _get(http_base, "/api/rooms")["rooms"]
           if r["id"] == room["id"]][0]
    # 卡片据此把「移入回收站」换成「还原」，不用再跳去文件中心。
    assert row["trashed"] is True

    assert _post(http_base, "/api/library/restore", {"session_id": "S_RS2"})[0] == 200
    assert "S_RS2" in {s["id"] for s in _get(http_base, "/api/sessions")["sessions"]}
    row = [r for r in _get(http_base, "/api/rooms")["rooms"]
           if r["id"] == room["id"]][0]
    assert row["trashed"] is False and row["purged"] is False


def test_sessions_report_listening_room_state(http_base, db):
    """同一场次挂多路时 room_state 取在听的那路；停止后要如实变成 stopped。"""
    add_session(db, "S_RS", title="在听的一场", duration_s=20)
    # 先加一条早就停掉的记录，再加在听的那条：不能因为先遇到停掉的就说「已停止」。
    idle, _ = server.rooms.add("https://live.douyin.com/9006")
    server.rooms.update(idle["id"], session_id="S_RS", state="stopped")
    room, _ = server.rooms.add("https://live.douyin.com/9005")
    server.rooms.update(room["id"], session_id="S_RS", state="live")

    def state_of():
        return [s for s in _get(http_base, "/api/sessions")["sessions"]
                if s["id"] == "S_RS"][0]["room_state"]

    assert state_of() == "live"
    assert _post(http_base, "/api/rooms/close", {"id": room["id"]})[0] == 200
    # 刷新（重新 GET /api/sessions）读到的就是 stopped，不会回弹成 live。
    assert state_of() == "stopped"


def test_trash_rejects_actively_recording_session(http_base, db, monkeypatch):
    add_session(db, "S_LIVE", title="正在录的场", duration_s=10)
    monkeypatch.setattr(server.live, "list_active", lambda: [{"id": "S_LIVE"}])
    code, out = _post(http_base, "/api/library/trash", {"session_id": "S_LIVE"})
    assert code == 409
    assert store.get_session(db, "S_LIVE")["deleted_at"] is None
    # 绕过卡片直接调 purge 也不行：否则还在跑的录制会变成没有归属的半成品。
    code, out = _post(http_base, "/api/library/purge", {"session_id": "S_LIVE"})
    assert code == 409
    assert "先停止采集" in out["error"]
    assert store.get_session(db, "S_LIVE") is not None


def test_trash_restore_purge_keeps_transcript_until_purge(http_base, db):
    """回收站链路：移入不进列表，还原能回来，彻底删除后行才消失。"""
    add_session(db, "S_CL", title="半成品场次", duration_s=0)
    add_rows(db, "S_CL", [utt_row(0, "半成品的一句话")])

    assert _post(http_base, "/api/library/trash", {"session_id": "S_CL"})[0] == 200
    assert "S_CL" not in {r["id"] for r in store.list_sessions(db)}
    assert "S_CL" in {r["id"] for r in store.list_trash(db)}
    # 逐字稿没有被删：还原后还能打开。
    assert store.get_session(db, "S_CL")["deleted_at"]

    assert _post(http_base, "/api/library/restore", {"session_id": "S_CL"})[0] == 200
    assert "S_CL" in {r["id"] for r in store.list_sessions(db)}
    assert store.get_session(db, "S_CL")["deleted_at"] is None

    assert _post(http_base, "/api/library/trash", {"session_id": "S_CL"})[0] == 200
    assert _post(http_base, "/api/library/purge", {"session_id": "S_CL"})[0] == 200
    assert store.get_session(db, "S_CL") is None
    assert "S_CL" not in {r["id"] for r in store.list_trash(db)}


def test_purged_session_keeps_generated_note_readable(http_base, db):
    """彻底删除清掉录音和逐字稿，但已经生成的笔记还得打得开。"""
    add_session(db, "S_NOTE", title="半成品场次", duration_s=0)
    ids = add_rows(db, "S_NOTE", [utt_row(0, "复购率才是核心指标")])
    store.save_summary(db, "S_NOTE", "content", {}, "extractive", {
        "session_title": "半成品场次", "overview": "一场关于复购的分享",
        "topics": ["复购"],
        "points": [{"title": "复购", "gist": "核心指标", "t_from": 0,
                    "t_to": 2, "speakers": ["第 1 位发言人"],
                    "claim_speaker": "第 1 位发言人",
                    "stance": "复购率才是核心指标",
                    "evidence": [{"id": ids[0], "t_start": 0,
                                  "text": "复购率才是核心指标",
                                  "speaker_label": "第 1 位发言人"}]}],
    })
    assert server.notes.index_session(db, "S_NOTE") > 0
    assert not _get(http_base, "/api/note?session_id=S_NOTE").get("purged")

    assert _post(http_base, "/api/library/trash", {"session_id": "S_NOTE"})[0] == 200
    assert _post(http_base, "/api/library/purge", {"session_id": "S_NOTE"})[0] == 200
    # 场次行连同逐字稿都没了，笔记是另一份产物，不该被一起删掉。
    assert store.get_session(db, "S_NOTE") is None
    assert store.get_note(db, "S_NOTE") is not None

    with urllib.request.urlopen(
            http_base + "/api/note?session_id=S_NOTE", timeout=10) as r:
        assert r.status == 200
        out = json.loads(r.read().decode("utf-8"))
    assert out["ok"] is True
    assert out["purged"] is True
    assert out["session"]["title"] == "半成品场次"
    assert out["summary"]["overview"] == "一场关于复购的分享"
    assert [p["title"] for p in out["points"]]
    # 只读：不再回填 notes 行，也不再假装有音频。
    assert out["session"]["audio_state"] == "none"

    # 笔记本身还能导出（md 走逐字稿，这次没有内容，所以仍然 404）。
    with urllib.request.urlopen(
            http_base + "/api/export?session_id=S_NOTE&format=note_md",
            timeout=10) as r:
        assert r.status == 200
        body = r.read().decode("utf-8")
    assert "半成品场次" in body and "复购" in body
    try:
        urllib.request.urlopen(
            http_base + "/api/export?session_id=S_NOTE&format=md", timeout=10)
        raise AssertionError("逐字稿已经删掉了，不该还能导出")
    except urllib.error.HTTPError as e:
        assert e.code == 404

    # 从没生成过笔记的场次，彻底删除后仍然打不开（保持原来的 404 语义）。
    add_session(db, "S_EMPTY", title="空场次", duration_s=0)
    assert _post(http_base, "/api/library/purge", {"session_id": "S_EMPTY"})[0] == 200
    try:
        urllib.request.urlopen(http_base + "/api/note?session_id=S_EMPTY", timeout=10)
        raise AssertionError("没有笔记的场次不该返回 200")
    except urllib.error.HTTPError as e:
        assert e.code == 404


def test_stopped_room_rejects_late_live_report(http_base, db):
    """停止后刷新不回弹：迟到的 live 上报被忽略，状态停在 stopped。"""
    room, _ = server.rooms.add("https://live.douyin.com/9013")
    server.rooms.update(room["id"], state="stopped")
    code, out = _post(http_base, "/api/rooms/state",
                      {"id": room["id"], "state": "live"})
    assert code == 200
    assert out.get("ignored") == "stopped"
    assert server.rooms.get(room["id"])["state"] == "stopped"


def test_stop_room_leaves_listening_and_keeps_session(http_base, db):
    """点「停止采集」后卡片移出「在听」，刷新（重新 GET）状态也不回弹。"""
    add_session(db, "S_STOP", title="刚停的一路", duration_s=90)
    room, _ = server.rooms.add("https://live.douyin.com/9014")
    server.rooms.update(room["id"], session_id="S_STOP", state="live")
    row = [r for r in _get(http_base, "/api/rooms")["rooms"]
           if r["id"] == room["id"]][0]
    assert row["state"] == "live"

    code, out = _post(http_base, "/api/rooms/close", {"id": room["id"]})
    assert code == 200 and out["ok"] is True
    # 「在听」= state 为 live 且会话还在跑；停止后两个条件都不成立。
    row = [r for r in _get(http_base, "/api/rooms")["rooms"]
           if r["id"] == room["id"]][0]
    assert row["state"] == "stopped"
    # session_id 故意保留：回放和逐字稿还要用它，笔记也没被删。
    assert row["session_id"] == "S_STOP"
    assert store.get_session(db, "S_STOP") is not None
    assert _get(http_base, "/api/note?session_id=S_STOP").get("ok") is not False

