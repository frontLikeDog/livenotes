# -*- coding: utf-8 -*-
"""「AI 分析」任务：一次点击 = 一条 run，后台线程按阶段跑，进度落库。

为什么要有这一层：
以前"总结"和"分类"是两个按钮、两条前端循环，用户点完一个还得再点一个，
关掉页面就断，刷新后不知道跑到哪。这里把它们编排成一条服务端任务——
UI 只负责发起和轮询，跑多久、跑到哪、断了怎么办，都由 run 自己记录。

阶段顺序：**理解 → 标注 → 汇总**，对应 P1 / P2 / P3。

  P1 understanding  1 次调用：标题 / 备选名 / 概述 / 要点 / **主题词表** / 主要发言人。
                    这一步必须在标注之前：它定下的词表就是后面标注的闭集。
  P2 labeling       1~3 次调用：按 P1 的词表逐句归类，增量（只标没标过的）。
  P3 rollup         0 次调用：用最新标签重算统计与证据，"按分类"视图直接由标签生成，
                    并给总结换一个新指纹——否则标完再点「生成总结」会判定过期，重烧一遍。

失败语义（比"一次全做完"宽松）：
  某一段抛错 → 记在该段上，后一段照常跑（P1 挂了 P2 会自己兜底提主题，
  P2 挂了 P3 仍能把已有标签汇总出来）→ 整体状态 partial 而不是 failed；
  只有全挂才是 failed。已经写进库的结果不回滚，随时可用。

判活与取消（状态机）：
  run 的 active 状态必须由「调度任务 + 租约」两个证据一起判，不能只看时间戳。
  调度任务还在队列里/正在跑，就说明线程活着——哪怕模型一次调用很久没写进度；
  进程被杀的场景里内存里的任务表全空了，只剩 llm_jobs 台账能回答"它归谁"。
  取消则相反：用户点了取消，库里的状态必须立刻落到 canceled 终态，绝不能再让
  前端看到"排队中"——所以 cancel() 不依赖进程内的 Event 是否存在。
"""
from __future__ import annotations

import threading
import time
import traceback
from datetime import datetime

from . import analysis, classify, scheduler, settings, store

# 顺序即执行顺序：理解 -> 标注 -> 汇总
STAGES: dict[str, list[tuple[str, str]]] = {
    "full":    [("summary", "理解与主题"), ("label", "逐句标注"), ("rollup", "汇总")],
    "label":   [("label", "逐句标注")],
    "summary": [("summary", "理解与主题"), ("rollup", "汇总")],
}

_EVENTS: dict[str, threading.Event] = {}
_RUN_JOBS: dict[str, str] = {}          # run_id -> scheduler job id（判活的第二条线索）
_LOCK = threading.RLock()               # start() 里持锁调用 _reap_dead()，必须是可重入锁

LEASE_SECONDS = 600          # 租约：worker 每写一次进度就续一次，多久没动静算"可能失联"
ALIVE_JOB_STATES = ("queued", "running")
PCT_LO, PCT_HI = 3, 97       # 两头留一点给"排队"和"收尾"


def _stage_defs(kind: str) -> list[dict]:
    return [{"key": k, "label": lb, "status": "pending", "detail": "", "ms": 0}
            for k, lb in STAGES.get(kind, STAGES["full"])]


def _set_stage(conn, run_id: str, stages: list[dict], key: str, status: str,
               detail: str = "", ms: int = 0) -> None:
    for s in stages:
        if s["key"] == key:
            s["status"] = status
            if detail:
                s["detail"] = detail
            if ms:
                s["ms"] = ms
    store.update_run(conn, run_id, stages_json=stages)


def _span(i: int, n: int) -> tuple[float, float]:
    step = (PCT_HI - PCT_LO) / max(1, n)
    return PCT_LO + step * i, PCT_LO + step * (i + 1)


def _global_filters() -> dict:
    """整场口径。和前端「按内容」那一路保持一致，这样任务跑完再点总结能直接命中缓存。"""
    return {"categories": [], "speakers": [], "q": "", "min_conf": None,
            "exclude_low_value": True, "exclude_overlap": True}


def start(conn, sid: str, kind: str = "full") -> dict:
    """发起一条 run。同一场已有在跑的任务时直接返回它（幂等，不排队第二条）。"""
    kind = kind if kind in STAGES else "full"
    if not store.get_session(conn, sid):
        raise RuntimeError("场次不存在")
    if not settings.resolve()["configured"]:
        raise RuntimeError("大模型还没配好：到「⚙ 设置」里填一份能用的")

    # 查"有没有在跑"和"建一条新的"必须在同一把锁里：HTTP 是 ThreadingHTTPServer，
    # 两次点击各自一个线程，只查不锁的话两边都看到"没有在跑"，就会同一场跑两条、
    # 烧两份 token，还互相覆盖进度。
    with _LOCK:
        # 先给上一轮死掉的 run 收尾：否则它会一直占着"这一场已有在跑的任务"这个位置，
        # 用户再点也只会拿回那条僵尸 run，怎么看都是"排队中"。
        _reap_dead(conn, sid)
        active = store.get_active_run(conn, sid)
        if active:
            return {"run": active, "already": True}

        run = store.create_run(conn, sid, kind, _stage_defs(kind))
        ev = threading.Event()
        _EVENTS[run["id"]] = ev
        try:
            # 不再每条 run 起一个线程直接跑：交给全局调度器排队，worker 池有限。
            # run 的阶段进度仍然写 analysis_runs，前端照旧轮询 /api/analysis/status。
            job = scheduler.submit(
                "analysis_run", sid, {"run_id": run["id"], "kind": kind},
                priority=scheduler.PRIORITY_ANALYSIS, cache_ttl=0)
        except Exception as e:
            _EVENTS.pop(run["id"], None)
            _RUN_JOBS.pop(run["id"], None)
            store.update_run(conn, run["id"], status="failed", error=str(e)[:300],
                             message="排队失败：%s" % e, finished_at=store.now())
            raise
        _RUN_JOBS[run["id"]] = job.id
    return {"run": store.get_run(conn, run["id"]), "already": False,
            "job": job.public()}


def _add_usage(total: dict, usage: dict | None) -> None:
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        v = (usage or {}).get(k)
        if isinstance(v, int):
            total[k] = total.get(k, 0) + v


def _do_label(conn, run_id: str, sid: str, stages: list[dict], ev: threading.Event,
              usage: dict, lo: float, hi: float) -> tuple[bool, str | None]:
    """逐句标注：分片 + 增量。返回 (是否跑完, 错误信息)。"""
    _set_stage(conn, run_id, stages, "label", "running")
    offset, topics, rounds = 0, None, 0
    while not ev.is_set():
        try:
            r = classify.ai_classify(conn, sid, offset=offset, limit=200, topics=topics)
        except Exception as e:
            traceback.print_exc()
            _set_stage(conn, run_id, stages, "label", "failed", str(e)[:200])
            return False, "标注失败：%s" % e
        _add_usage(usage, r.get("usage"))
        topics = r.get("topics") or topics
        offset = r.get("next_offset") or offset
        total = r.get("total") or max(1, offset)
        rounds += 1
        pct = lo + (hi - lo) * min(1.0, offset / max(1, total))
        msg = "逐句标注 %d/%d" % (offset, total)
        if topics:
            msg += " · %d 个主题" % len(topics)
        store.update_run(conn, run_id, progress=int(min(99, pct)), message=msg)
        _set_stage(conn, run_id, stages, "label", "running", "已标 %d/%d" % (offset, total))
        if r.get("done"):
            if not topics and not r.get("changed"):
                # 没有可标的内容（全是极短场次 / 模型判定无信息），不算失败
                _set_stage(conn, run_id, stages, "label", "done", "无可标注内容")
            else:
                _set_stage(conn, run_id, stages, "label", "done",
                           "%d 句 · %d 个主题" % (offset, len(topics or [])))
            return True, None
        if rounds > 200:                     # 防御：别真跑成死循环
            _set_stage(conn, run_id, stages, "label", "failed", "超过 200 批")
            return False, "标注未收敛（超过 200 批）"
    return False, None                        # 被取消


def _do_summary(conn, run_id: str, sid: str, stages: list[dict],
                usage: dict, lo: float, hi: float) -> tuple[bool, str | None]:
    _set_stage(conn, run_id, stages, "summary", "running")
    store.update_run(conn, run_id, progress=int(lo), message="正在理解整场：标题 / 概述 / 主题…")
    t0 = time.time()
    try:
        p = analysis.make_summary(conn, sid, _global_filters(), "content", "auto")
    except Exception as e:
        traceback.print_exc()
        _set_stage(conn, run_id, stages, "summary", "failed", str(e)[:200],
                   int((time.time() - t0) * 1000))
        return False, "总结失败：%s" % e
    _add_usage(usage, p.get("usage"))
    if p.get("cached"):
        detail = "缓存命中 · 0 token"
    else:
        tok = (p.get("usage") or {}).get("total_tokens")
        detail = ("%s" % (p.get("engine") or "")) + ((" · %d tokens" % tok) if tok else "")
    _set_stage(conn, run_id, stages, "summary", "done", detail,
               int((time.time() - t0) * 1000))
    store.update_run(conn, run_id, progress=int(hi))
    return True, None


def _do_rollup(conn, run_id: str, sid: str, stages: list[dict],
               lo: float, hi: float) -> tuple[bool, str | None]:
    """P3：0 次模型调用。标签变了，统计、覆盖率、证据里的类别快照、总结指纹都要重算。"""
    _set_stage(conn, run_id, stages, "rollup", "running")
    store.update_run(conn, run_id, progress=int(lo), message="汇总：重算统计与证据…")
    t0 = time.time()
    try:
        analysis.finalize(conn, sid, _global_filters())
    except Exception as e:
        traceback.print_exc()
        _set_stage(conn, run_id, stages, "rollup", "failed", str(e)[:200],
                   int((time.time() - t0) * 1000))
        return False, "汇总失败：%s" % e
    _set_stage(conn, run_id, stages, "rollup", "done", "统计与证据已按新标签重算 · 0 token",
               int((time.time() - t0) * 1000))
    store.update_run(conn, run_id, progress=int(hi))
    return True, None


def _worker(run_id: str, sid: str, kind: str, ev: threading.Event) -> None:
    conn = None
    stages = _stage_defs(kind)
    usage: dict = {}
    errors: list[str] = []
    done_any = False
    try:
        # 连接放在 try 里：连不上库也要走到 finally，否则 _EVENTS 里那条永远不会被
        # 清掉，run 会一直挂在 queued，只能等判活逻辑把它收尾。
        conn = store.connect()
        current = store.get_run(conn, run_id)
        if not current or not current.get("active"):
            # 排队时用户就取消了 / 重启时已经被收尾 / 已经跑完了：不要再写回 running。
            # 否则被取消的 run 会被"复活"，重启收尾过的 run 又会卡在 running。
            return
        store.update_run(conn, run_id, status="running", started_at=store.now(),
                         message="开始分析…", progress=2)
        n = len(stages)
        for i, st in enumerate(stages):
            if ev.is_set():
                break
            lo, hi = _span(i, n)
            ok = True
            if st["key"] == "label":
                ok, err = _do_label(conn, run_id, sid, stages, ev, usage, lo, hi)
            elif st["key"] == "rollup":
                ok, err = _do_rollup(conn, run_id, sid, stages, lo, hi)
            else:
                ok, err = _do_summary(conn, run_id, sid, stages, usage, lo, hi)
            done_any = done_any or ok
            if err:
                errors.append(err)

        canceled = ev.is_set()
        if canceled:
            for s in stages:
                if s["status"] == "running":
                    s["status"] = "canceled"
            status, msg = "canceled", "已取消（已经跑完的部分保留）"
        elif errors and not done_any:
            status, msg = "failed", "分析失败：" + errors[0]
        elif errors:
            status, msg = "partial", "部分完成：" + "；".join(errors)
        else:
            status, msg = "done", "分析完成"
        cur_status = (store.get_run(conn, run_id) or {}).get("status")
        if cur_status == "interrupted":
            # 判活逻辑已经把这条 run 收尾了（另一条路径），别用"完成"把它覆盖回去。
            return
        if status != "canceled" and cur_status == "canceled":
            # 取消发生在收尾判断之后：用户点击的终态优先，别被"完成"覆盖回去。
            status, msg = "canceled", "已取消（已经跑完的部分保留）"
        store.update_run(conn, run_id, status=status,
                         progress=0 if status == "canceled" else 100,
                         message=msg, usage_json=usage, error="；".join(errors),
                         stages_json=stages, finished_at=store.now())
    except Exception as e:                    # 兜底：别把 run 永远挂在 running
        traceback.print_exc()
        try:
            # 已经有终态（用户取消 / 判活收尾）就别改回 failed。
            cur = (store.get_run(conn, run_id) or {}).get("status") if conn is not None else None
            if cur in ("queued", "running"):
                store.update_run(conn, run_id, status="failed", error=str(e)[:300],
                                 message="分析异常：%s" % e, finished_at=store.now(),
                                 stages_json=stages)
        except Exception:
            pass
    finally:
        with _LOCK:
            _EVENTS.pop(run_id, None)
            _RUN_JOBS.pop(run_id, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def _run_job(sid: str, payload: dict) -> None:
    """调度器 worker 的入口：把一条 run 交给原来的阶段执行器。"""
    run_id = str(payload.get("run_id") or "")
    kind = str(payload.get("kind") or "full")
    if not run_id:
        raise RuntimeError("分析任务缺少 run_id")
    with _LOCK:
        ev = _EVENTS.get(run_id)
        if ev is None:
            # 进程重启后从任务台账重试时，内存里的 Event 已经没了；补一个。
            ev = threading.Event()
            _EVENTS[run_id] = ev
    _worker(run_id, sid, kind, ev)


scheduler.register("analysis_run", _run_job)


def _lease_expired(run: dict) -> bool:
    """租约 = 最后一次进度写入（update_run 会自动刷新 updated_at）。

    它只回答"多久没动静了"，不单独判死：进程被杀时没人续约，但调度任务也可能
    还在队列里等（比如重启后从台账重试）。两个证据都指向"没人管它"才收尾。
    """
    ts = run.get("updated_at") or run.get("started_at") or run.get("created_at") or ""
    try:
        return (datetime.now() - datetime.fromisoformat(ts)).total_seconds() > LEASE_SECONDS
    except (ValueError, TypeError):
        return False


def _job_state(run_id: str) -> str | None:
    """这条 run 对应的调度任务现在是什么状态；查不到返回 None。

    三条线索依次用：内存里的 run→job 映射 → 调度器内存任务表 → llm_jobs 台账
    （进程重启后内存里什么都没有，只剩台账记得 payload.run_id）。
    """
    with _LOCK:
        job_id = _RUN_JOBS.get(run_id)
    if job_id:
        job = scheduler.SCHEDULER.get(job_id)
        if job is not None:
            return str(getattr(job, "status", "") or "") or None
        row = store.get_llm_job(job_id)
        return str((row or {}).get("status") or "") or None
    row = store.find_analysis_job_for_run(run_id)
    return str((row or {}).get("status") or "") or None


def _judge(conn, run: dict) -> dict:
    """给一条 active run 定生死：调度任务还活着就绝不算死。

    只有「调度器/台账里都没有这条任务，或它已经 failed/cancelled/succeeded」**并且**
    「租约也过期了」时，才把 run 收尾成 interrupted——这就是双确认。
    """
    if not _lease_expired(run):
        # 租约还在：先不查台账（status 每 900ms 轮询一次，能省一次开库）。
        return run
    state = _job_state(run["id"])
    if state in ALIVE_JOB_STATES:
        return run
    if state is None:
        detail = "调度器里已经没有这条任务，租约也过期了"
    elif run.get("status") == "queued":
        detail = "排队中没能执行（调度任务已 %s）" % state
    else:
        detail = "运行中断（调度任务已 %s，且长时间没有进度）" % state
    msg = "任务已中断：%s" % detail
    store.update_run(conn, run["id"], status="interrupted", progress=0,
                     message=msg, error=msg, finished_at=store.now())
    with _LOCK:
        ev = _EVENTS.pop(run["id"], None)
        _RUN_JOBS.pop(run["id"], None)
    if ev is not None:
        # 万一 worker 其实还在（只是长时间没写进度），也让它在下个批次边界停下，
        # 别一边判了中断、一边又跑完把状态改回去。
        ev.set()
    return store.get_run(conn, run["id"]) or run


def _reap_dead(conn, sid: str) -> None:
    """把这一场已经没人管的 active run 收尾。调用方需持有 _LOCK。"""
    run = store.get_active_run(conn, sid)
    if run:
        _judge(conn, run)


def status(conn, sid: str, run_id: str | None = None) -> dict:
    run = store.get_run(conn, run_id) if run_id else store.get_latest_run(conn, sid)
    if run and run["active"]:
        run = _judge(conn, run)
    return {"run": run, "active": bool(run and run["active"])}


def cancel(conn, sid: str) -> dict:
    """取消 = 库里立刻落终态，不依赖进程内那个 Event 还在不在。

    以前这里"有 Event 就 set、没 Event 就写 interrupted"：进程重启后 Event 必然
    没了，而 worker 又可能已经把 run 重新写成 running，于是一条已经取消的 run
    会一直显示"排队中"。现在两条路都要走到同一个终态。
    """
    run = store.get_active_run(conn, sid)
    if not run:
        return {"ok": False, "reason": "没有正在跑的任务"}
    with _LOCK:
        ev = _EVENTS.get(run["id"])
        latest = store.get_run(conn, run["id"]) or run
        stages = latest.get("stages") or []
        for s in stages:
            if s.get("status") in ("running", "pending"):
                s["status"] = "canceled"
        # 先写终态：不管 worker 在哪一步、还在不在，前端下一次轮询就是"已取消"。
        # 已经跑完的阶段和已写进库的分析结果都保留，下一轮 start 会自己重算。
        store.update_run(conn, run["id"], status="canceled", progress=0,
                         message="已取消（已经跑完的部分保留）",
                         stages_json=stages, finished_at=store.now())
        if ev is not None:
            ev.set()                  # 正在跑的 worker 会在下一个批次边界停下
        _RUN_JOBS.pop(run["id"], None)
    return {"ok": True, "run_id": run["id"]}
