# -*- coding: utf-8 -*-
"""AI 分析 run 必须走全局队列，而不是每条 run 起一个裸线程。

另外覆盖判活/取消状态机：run 的生死由「调度任务 + 租约」双确认，
取消必须立刻落终态，不能因为进程里没有 Event 就留下一条"排队中"。
"""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from app import analysis_job, scheduler, settings, store

SID = "LIVE_QUEUE"


def _cfg() -> dict:
    return {"base": "http://example.invalid/v1", "key": "k", "model": "test-model",
            "temperature": 0.2, "timeout": 5, "configured": True, "source": "test"}


class _FakeJob:
    def __init__(self, jid: str = "job_test") -> None:
        self.id = jid
        self.status = "queued"

    def public(self) -> dict:
        return {"id": self.id, "status": self.status}


class _FakeScheduler:
    """内存调度器的替身：submit 顺手写台账，模拟真实调度器的持久化行为。"""

    def __init__(self) -> None:
        self.submitted: list[tuple] = []
        self.job = _FakeJob()

    def submit(self, kind, session_id, payload, **kwargs):
        self.submitted.append((kind, session_id, payload, kwargs))
        store.create_llm_job({
            "id": self.job.id, "kind": kind, "session_id": session_id,
            "fingerprint": "fp_" + self.job.id,
            "payload_json": json.dumps(payload, ensure_ascii=False),
            "status": self.job.status, "priority": 1, "attempts": 0, "error": "",
            "created_at": store.now(), "updated_at": store.now(),
        })
        return self.job

    def get(self, job_id):
        return self.job if job_id == self.job.id else None


class AnalysisJobQueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = str(Path(self.tmp.name) / "test.db")
        for p in (
            mock.patch.object(store, "DB_PATH", self.db),
            mock.patch.object(settings, "resolve", return_value=_cfg()),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.conn = store.connect()
        self.addCleanup(self.conn.close)
        store.init_db(self.conn)
        store.insert_session(self.conn, {
            "id": SID, "title": "测试场次", "started_at": "2026-11-05T10:00:00",
            "duration_s": 600, "source_mode": "mixed",
        })
        self.fake = _FakeScheduler()
        p = mock.patch.object(scheduler, "SCHEDULER", self.fake)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: analysis_job._RUN_JOBS.clear())
        self.addCleanup(lambda: analysis_job._EVENTS.clear())

    # ------------------------------------------------------------ 工具

    def _start(self) -> str:
        return analysis_job.start(self.conn, SID, "full")["run"]["id"]

    def _age_lease(self, run_id: str, seconds: int = 3600) -> None:
        """把租约（updated_at）改成很久以前，模拟"长时间没有进度"。"""
        old = (datetime.now() - timedelta(seconds=seconds)).isoformat(timespec="seconds")
        self.conn.execute("UPDATE analysis_runs SET updated_at=?, started_at=? WHERE id=?",
                          (old, old, run_id))
        self.conn.commit()

    def _simulate_restart(self) -> None:
        """进程重启：内存里的 Event / run→job 映射全没了，只剩库和台账。"""
        analysis_job._EVENTS.clear()
        analysis_job._RUN_JOBS.clear()

    # ------------------------------------------------------------ 排队

    def test_start_queues_an_analysis_run_job(self):
        out = analysis_job.start(self.conn, SID, "full")
        self.assertFalse(out["already"])
        self.assertEqual(out["run"]["status"], "queued")
        self.assertEqual(out["job"]["id"], "job_test")
        self.assertEqual(len(self.fake.submitted), 1)
        kind, sid, payload, kwargs = self.fake.submitted[0]
        self.assertEqual(kind, "analysis_run")
        self.assertEqual(sid, SID)
        self.assertEqual(payload["run_id"], out["run"]["id"])
        self.assertEqual(payload["kind"], "full")
        self.assertEqual(kwargs["cache_ttl"], 0)
        self.assertEqual(analysis_job._RUN_JOBS[out["run"]["id"]], "job_test")

    def test_second_start_reuses_the_running_run(self):
        first = analysis_job.start(self.conn, SID, "full")["run"]["id"]
        out = analysis_job.start(self.conn, SID, "full")
        self.assertTrue(out["already"])
        self.assertEqual(out["run"]["id"], first)

    # ------------------------------------------------------------ 取消

    def test_cancel_marks_run_canceled(self):
        run_id = self._start()
        self.assertTrue(analysis_job.cancel(self.conn, SID)["ok"])
        run = store.get_run(self.conn, run_id)
        self.assertEqual(run["status"], "canceled")
        self.assertFalse(run["active"])
        self.assertIn("已取消", run["message"])
        self.assertNotIn(run_id, analysis_job._RUN_JOBS)

    def test_cancel_after_restart_still_reaches_a_terminal_state(self):
        """重启后 Event 必然不存在：仍要落 canceled，不能留一条"排队中"。"""
        run_id = self._start()
        self._simulate_restart()
        self.assertTrue(analysis_job.cancel(self.conn, SID)["ok"])
        got = analysis_job.status(self.conn, SID, run_id)
        self.assertEqual(got["run"]["status"], "canceled")
        self.assertFalse(got["active"])

    def test_cancel_without_active_run_is_rejected(self):
        self.assertFalse(analysis_job.cancel(self.conn, SID)["ok"])

    # ------------------------------------------------------------ 判活（双确认）

    def test_job_alive_keeps_run_alive_past_the_lease(self):
        run_id = self._start()
        self._age_lease(run_id)
        got = analysis_job.status(self.conn, SID, run_id)
        self.assertEqual(got["run"]["status"], "queued")
        self.assertTrue(got["active"])

    def test_job_alive_is_answered_from_ledger_after_restart(self):
        """内存映射没了、调度器内存表也空了，台账里的 queued 仍算活着。"""
        run_id = self._start()
        self._simulate_restart()
        self._age_lease(run_id)
        got = analysis_job.status(self.conn, SID, run_id)
        self.assertEqual(got["run"]["status"], "queued")

    def test_missing_job_with_fresh_lease_is_not_declared_dead(self):
        run_id = self._start()
        self._simulate_restart()
        self.fake.job.status = "failed"
        store.update_llm_job("job_test", status="failed", error="boom")
        got = analysis_job.status(self.conn, SID, run_id)
        self.assertEqual(got["run"]["status"], "queued")

    def test_failed_job_with_expired_lease_is_interrupted(self):
        run_id = self._start()
        self.fake.job.status = "failed"
        store.update_llm_job("job_test", status="failed", error="boom")
        self._age_lease(run_id)
        got = analysis_job.status(self.conn, SID, run_id)
        self.assertEqual(got["run"]["status"], "interrupted")
        self.assertFalse(got["active"])
        self.assertIn("中断", got["run"]["message"])

    def test_unknown_job_with_expired_lease_is_interrupted(self):
        """调度任务和台账里都查不到，且租约过期：这才是真的没人管。"""
        run_id = self._start()
        self._simulate_restart()
        store.update_llm_job("job_test", status="failed")
        self.conn.execute("DELETE FROM llm_jobs")
        self.conn.commit()
        self._age_lease(run_id)
        got = analysis_job.status(self.conn, SID, run_id)
        self.assertEqual(got["run"]["status"], "interrupted")
        self.assertIn("调度器里已经没有这条任务", got["run"]["message"])

    def test_running_run_restarted_with_dead_job_is_interrupted(self):
        run_id = self._start()
        store.update_run(self.conn, run_id, status="running", message="开始分析…")
        self._simulate_restart()
        store.update_llm_job("job_test", status="cancelled")
        self._age_lease(run_id)
        got = analysis_job.status(self.conn, SID, run_id)
        self.assertEqual(got["run"]["status"], "interrupted")

    def test_start_reaps_a_dead_run_instead_of_reusing_it(self):
        """僵尸 run 不能一直占着"这一场已有在跑的任务"，否则用户再点还是排队中。"""
        stale = self._start()
        self._simulate_restart()
        store.update_run(self.conn, stale, status="running", message="开始分析…")
        store.update_llm_job("job_test", status="failed")
        self.fake.job.status = "failed"
        self._age_lease(stale)

        out = analysis_job.start(self.conn, SID, "full")
        self.assertFalse(out["already"])
        self.assertNotEqual(out["run"]["id"], stale)
        self.assertEqual(store.get_run(self.conn, stale)["status"], "interrupted")

    # ------------------------------------------------------------ 已完成的 run

    def test_finished_run_is_left_alone(self):
        run_id = self._start()
        store.update_run(self.conn, run_id, status="done", progress=100,
                         message="分析完成", finished_at=store.now())
        self._simulate_restart()
        self._age_lease(run_id)
        got = analysis_job.status(self.conn, SID, run_id)
        self.assertEqual(got["run"]["status"], "done")
        self.assertFalse(got["active"])
        self.assertEqual(got["run"]["progress"], 100)

    # ------------------------------------------------------------ worker 不复活终态

    def test_worker_does_not_resurrect_a_canceled_run(self):
        """排队时取消 / 重启后被收尾的 run，worker 拿到手不能再写回 running。"""
        run_id = self._start()
        analysis_job.cancel(self.conn, SID)
        analysis_job._worker(run_id, SID, "full", threading.Event())
        run = store.get_run(self.conn, run_id)
        self.assertEqual(run["status"], "canceled")
        self.assertNotIn(run_id, analysis_job._EVENTS)
        self.assertNotIn(run_id, analysis_job._RUN_JOBS)

    def test_worker_does_nothing_for_an_unknown_run(self):
        analysis_job._worker("run_missing", SID, "full", threading.Event())
        self.assertIsNone(store.get_run(self.conn, "run_missing"))


if __name__ == "__main__":
    unittest.main()
