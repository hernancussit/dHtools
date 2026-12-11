import os
import json
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from app import app
from core.state import JOBS, JOBS_LOCK, QUEUE_LIST, QUEUE_LOCK, ACTIVE_WORKER_JOBS
import core.state


class TestBatchConcurrency(unittest.TestCase):
    def setUp(self):
        self.app = app
        self.client = self.app.test_client()

    def _login_admin(self):
        with self.client.session_transaction() as sess:
            sess["username"] = "admin"
            sess["user_id"] = "admin"
            sess["role"] = "admin"

    def test_admin_config_default_and_validation(self):
        """Verifica valor por defecto 3 y validación 1..10 en /api/admin/config."""
        self._login_admin()
        tmp_dir = tempfile.mkdtemp()
        cfg_file = os.path.join(tmp_dir, "config.json")

        try:
            with patch("core.utils.CONFIG_FILE", cfg_file):
                # Default config
                res_get = self.client.get("/api/admin/config")
                self.assertEqual(res_get.status_code, 200)
                cfg = res_get.get_json()["config"]
                self.assertEqual(cfg.get("batch_concurrent_downloads"), 3)

                # Invalid values rejected
                for bad in (0, 11, "not_an_int"):
                    res_bad = self.client.post("/api/admin/config", json={"batch_concurrent_downloads": bad})
                    self.assertEqual(res_bad.status_code, 400)

                # Valid update persisted
                res_ok = self.client.post("/api/admin/config", json={"batch_concurrent_downloads": 5})
                self.assertEqual(res_ok.status_code, 200)
                self.assertEqual(res_ok.get_json()["config"]["batch_concurrent_downloads"], 5)

                with open(cfg_file, "r", encoding="utf-8") as f:
                    saved = json.load(f)
                self.assertEqual(saved["batch_concurrent_downloads"], 5)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    def test_admin_panel_contains_batch_concurrency_field(self):
        """Verifica que el panel de administración incluya el input cfgBatchConcurrency."""
        self._login_admin()
        res = self.client.get("/admin")
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn('id="cfgBatchConcurrency"', html)
        self.assertIn('batch_concurrent_downloads', html)

    @patch("core.downloader.save_queue_state")
    def test_dispatch_respects_batch_concurrent_limit_and_sequential_single_jobs(self, mock_save_q):
        """Verifica que lotes despachen hasta N trabajos simultáneos y trabajos simples sigan siendo secuenciales."""
        from core.downloader import dispatch_pending_queue_jobs

        batch_jids = [f"test_bjob_{i}" for i in range(5)]
        single_jids = ["test_sjob_1", "test_sjob_2"]

        try:
            with JOBS_LOCK:
                for jid in batch_jids:
                    JOBS[jid] = {"status": "queued", "batch_id": "b1", "url": f"https://example.com/{jid}", "owner": "admin"}
            with QUEUE_LOCK:
                QUEUE_LIST.extend(batch_jids)

            launched = []
            with patch("core.downloader.get_batch_concurrent_limit", return_value=3):
                cnt = dispatch_pending_queue_jobs(runner=lambda jid, jc: launched.append(jid))
                self.assertEqual(cnt, 3)
                self.assertEqual(launched, batch_jids[:3])
                self.assertEqual(ACTIVE_WORKER_JOBS, set(batch_jids[:3]))

                # Con 3 activos y límite 3, no debe lanzar los 2 restantes
                cnt2 = dispatch_pending_queue_jobs(runner=lambda jid, jc: launched.append(jid))
                self.assertEqual(cnt2, 0)

            # Simular finalización de 1 trabajo -> libera 1 cupo
            with QUEUE_LOCK:
                ACTIVE_WORKER_JOBS.discard(batch_jids[0])
                QUEUE_LIST.remove(batch_jids[0])
            with JOBS_LOCK:
                JOBS[batch_jids[0]]["status"] = "finished"

            with patch("core.downloader.get_batch_concurrent_limit", return_value=3):
                cnt3 = dispatch_pending_queue_jobs(runner=lambda jid, jc: launched.append(jid))
                self.assertEqual(cnt3, 1)
                self.assertEqual(launched[-1], batch_jids[3])

            # Limpiar activos y probar trabajos individuales no-lote (debe lanzar solo 1 a la vez)
            with QUEUE_LOCK:
                for jid in batch_jids:
                    if jid in QUEUE_LIST:
                        QUEUE_LIST.remove(jid)
                    ACTIVE_WORKER_JOBS.discard(jid)
                core.state.ACTIVE_WORKER_JOB = None
                for sj in single_jids:
                    JOBS[sj] = {"status": "queued", "url": f"https://example.com/{sj}", "owner": "admin"}
                    QUEUE_LIST.append(sj)

            launched_single = []
            with patch("core.downloader.get_batch_concurrent_limit", return_value=3):
                cnt_s = dispatch_pending_queue_jobs(runner=lambda jid, jc: launched_single.append(jid))
                self.assertEqual(cnt_s, 1)
                self.assertEqual(launched_single, [single_jids[0]])
        finally:
            with QUEUE_LOCK:
                for jid in batch_jids + single_jids:
                    if jid in QUEUE_LIST:
                        QUEUE_LIST.remove(jid)
                    ACTIVE_WORKER_JOBS.discard(jid)
                core.state.ACTIVE_WORKER_JOB = None
            with JOBS_LOCK:
                for jid in batch_jids + single_jids:
                    JOBS.pop(jid, None)

    @patch("routes.api.save_queue_state")
    def test_queue_endpoints_support_multiple_active_jobs(self, mock_save_q):
        """Verifica que /api/queue y /api/queue/cancel-all contemplen múltiples descargas simultáneas activas."""
        self._login_admin()
        jids = ["act_q_1", "act_q_2", "pend_q_3"]
        try:
            with JOBS_LOCK:
                JOBS[jids[0]] = {"status": "downloading", "percent": 20, "owner": "admin", "url": "u1", "batch_id": "b1"}
                JOBS[jids[1]] = {"status": "downloading", "percent": 50, "owner": "admin", "url": "u2", "batch_id": "b1"}
                JOBS[jids[2]] = {"status": "queued", "percent": 0, "owner": "admin", "url": "u3", "batch_id": "b1"}
            with QUEUE_LOCK:
                QUEUE_LIST.extend(jids)
                ACTIVE_WORKER_JOBS.update([jids[0], jids[1]])
                core.state.ACTIVE_WORKER_JOB = jids[0]

            res = self.client.get("/api/queue")
            self.assertEqual(res.status_code, 200)
            data = res.get_json()
            self.assertEqual(len(data["active_jobs"]), 2)
            self.assertEqual(len(data["queue"]), 1)
            self.assertEqual(data["total_queued"], 3)

            res_ui = self.client.get("/")
            self.assertEqual(res_ui.status_code, 200)
            html_ui = res_ui.get_data(as_text=True)
            self.assertIn('class="queue-active-row"', html_ui)
            self.assertIn('id="queueActiveExtraList"', html_ui)

            res_cancel = self.client.post("/api/queue/cancel-all")
            self.assertEqual(res_cancel.status_code, 200)
            with JOBS_LOCK:
                for jid in jids:
                    self.assertEqual(JOBS[jid]["status"], "cancelled")
        finally:
            with QUEUE_LOCK:
                for jid in jids:
                    if jid in QUEUE_LIST:
                        QUEUE_LIST.remove(jid)
                    ACTIVE_WORKER_JOBS.discard(jid)
                core.state.ACTIVE_WORKER_JOB = None
            with JOBS_LOCK:
                for jid in jids:
                    JOBS.pop(jid, None)

    def test_concurrent_record_download_meta_is_thread_safe(self):
        """Verifica que record_download_meta desde múltiples hilos concurrentes no pierda registros."""
        from core.utils import record_download_meta, load_downloads_meta

        tmp_dir = tempfile.mkdtemp()
        meta_file = os.path.join(tmp_dir, "downloads_meta.json")
        try:
            with patch("core.utils.DOWNLOADS_META_FILE", meta_file):
                threads = [
                    threading.Thread(target=record_download_meta, args=(f"jid_{i}", f"file_{i}.mp3", "admin", 1024 + i))
                    for i in range(12)
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join()

                meta = load_downloads_meta()
                self.assertEqual(len(meta), 12)
                for i in range(12):
                    self.assertIn(f"jid_{i}", meta)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
