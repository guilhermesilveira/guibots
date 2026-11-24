import asyncio
import json
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

from guibots.codex import CodexTransportError
from guibots.store import Store
from guibots.worker import Worker


class HeartbeatTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.db = self.root / "state.sqlite3"
        self.store = Store(self.db)
        self.addCleanup(lambda: self.store.close())
        self.cwd = self.root / "project"
        self.cwd.mkdir()
        self.profile = {
            "id": "demo", "name": "Demo", "responsibility": "Revisar",
            "goal": "Checar o catálogo", "instructions": "Use os dados do projeto.",
            "heartbeat": 1, "paused": 0,
            "projects": {"catalog": {"cwd": str(self.cwd), "access": "read-only"}},
        }
        self.store.put_bot(self.profile)

    def reserve(self):
        return self.store.round("demo", time.time() + 5)

    def restart(self):
        self.store.close()
        self.store = Store(self.db)

    def test_empty_and_paused_rounds_do_not_reserve(self):
        self.assertIsNone(self.reserve())
        self.assertEqual(self.store.one("SELECT action FROM rounds")["action"], "empty")
        self.store.bot_action("demo", "pause")
        task = self.store.enqueue("demo", "catalog", "Leia o catálogo.")
        self.assertIsNone(self.reserve())
        self.assertEqual(self.store.task(task)["state"], "queued")

    def test_concurrent_reservations_allow_one_run(self):
        self.store.enqueue("demo", "catalog", "Uma tarefa.")
        self.store.enqueue("demo", "catalog", "Outra tarefa.")
        now = time.time() + 5

        def reserve(_index):
            store = Store(self.db)
            try:
                return store.round("demo", now)
            finally:
                store.close()

        with ThreadPoolExecutor(4) as threads:
            results = list(threads.map(reserve, range(4)))
        self.assertEqual(sum(run is not None for run in results), 1)
        self.assertEqual(len(self.store.all("SELECT id FROM runs")), 1)
        self.assertEqual(len(self.store.all("SELECT id FROM tasks WHERE state = 'queued'")), 1)
        self.assertEqual(len(self.store.all("SELECT id FROM rounds")), 1)

    def test_project_overlap_waits_for_other_bot(self):
        nested = self.cwd / "nested"
        nested.mkdir()
        self.store.put_bot({**self.profile, "id": "nested",
                            "projects": {"catalog": {"cwd": str(nested), "access": "read-only"}}})
        self.store.enqueue("demo", "catalog", "Uma tarefa.")
        self.store.enqueue("nested", "catalog", "Outra tarefa.")
        self.reserve()
        self.assertIsNone(self.store.round("nested", time.time() + 5))
        self.assertEqual(self.store.one("SELECT action FROM rounds WHERE bot_id = 'nested'")["action"],
                         "project_busy")

    def test_lost_send_ack_recovers_turn_after_restart_without_second_dispatch(self):
        class LostAcknowledgement:
            async def __call__(self, thread, run_id, prompt, schema):
                self.asserted = (thread, run_id, prompt)
                raise CodexTransportError("ack perdido")

        task_id = self.store.enqueue("demo", "catalog", "Leia o catálogo.", kind="triage")
        run = self.reserve()
        lost = LostAcknowledgement()
        app = Mock(new_thread=AsyncMock(return_value="triage-thread"),
                   start_turn=AsyncMock(side_effect=lost.__call__))
        asyncio.run(Worker(self.store, app).process(run))
        app.start_turn.assert_awaited_once()
        self.assertEqual(lost.asserted[0], "triage-thread")
        self.assertTrue(lost.asserted[2].startswith(f"[GuiBots run {run['id']}]\n"))
        self.assertEqual(self.store.task(task_id)["thread_id"], "triage-thread")
        self.restart()
        next_round = self.store.round("demo", time.time() + 10)
        self.assertEqual(next_round["id"], run["id"])
        self.assertEqual(next_round["state"], "sending")
        response = {"status": "delegate", "summary": "A categoria está vazia.",
                    "question": None, "task": "Reporte a linha incompleta."}
        restarted_app = Mock(
            find_turn=AsyncMock(return_value={
                "id": "triage-turn", "status": "completed",
                "items": [{"type": "agentMessage", "phase": "final_answer", "text": json.dumps(response)}],
            }),
            new_thread=AsyncMock(), start_turn=AsyncMock(),
        )
        asyncio.run(Worker(self.store, restarted_app).process(next_round))
        restarted_app.find_turn.assert_awaited_once_with("triage-thread", run["id"], None)
        restarted_app.new_thread.assert_not_awaited()
        restarted_app.start_turn.assert_not_awaited()
        self.assertEqual(self.store.task(task_id)["state"], "completed")
        self.assertEqual(self.store.one("SELECT turn_id FROM runs")["turn_id"], "triage-turn")
        children = self.store.all("SELECT parent_id, state FROM tasks WHERE parent_id IS NOT NULL")
        self.assertEqual(children, [{"parent_id": task_id, "state": "queued"}])

    def test_no_match_exposes_uncertainty_without_resending(self):
        task_id = self.store.enqueue("demo", "catalog", "Leia o catálogo.")
        run = self.reserve()
        self.store.record_thread(task_id, "unconfirmed-thread")
        self.store.sending(run["id"])
        self.store.observe_error(run["id"], "conexão perdida")
        self.restart()
        after_restart = self.store.round("demo", time.time() + 10)
        self.assertEqual(after_restart["id"], run["id"])
        app = Mock(find_turn=AsyncMock(return_value=None),
                   thread_status=AsyncMock(return_value="notLoaded"), start_turn=AsyncMock())
        with patch("guibots.worker.RECOVERY_SECONDS", 0):
            asyncio.run(Worker(self.store, app).process(after_restart))
        app.start_turn.assert_not_awaited()
        self.assertEqual(self.store.task(task_id)["state"], "uncertain")
        self.assertIsNotNone(self.store.one("SELECT question FROM runs")["question"])


if __name__ == "__main__":
    unittest.main()
