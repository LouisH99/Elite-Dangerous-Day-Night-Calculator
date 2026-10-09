"""Regression coverage for durable fit requests and process-safe claiming."""
import concurrent.futures
from contextlib import closing
from datetime import timedelta
import multiprocessing
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import elite_daynight_api as api


def process_queue(db_path):
    api.DB_PATH = db_path
    return api.enqueue_fit_job(1, include_unreviewed=True)


def process_claim(db_path):
    api.DB_PATH = db_path
    job = api.claim_background_fit_job()
    return None if job is None else job["id"]


class BackgroundFitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.previous_db = api.DB_PATH
        self.addCleanup(setattr, api, "DB_PATH", self.previous_db)
        api.DB_PATH = str(Path(self.temp.name) / "test.db")
        api.initialize_database_runtime()
        with closing(sqlite3.connect(api.DB_PATH)) as con, con:
            now = api.dbmod.utc_now()
            con.execute("INSERT INTO systems(id, name, created_at_utc, updated_at_utc) VALUES (1, 'Test', ?, ?)", (now, now))
            con.execute("INSERT INTO bodies(id, system_id, name, created_at_utc, updated_at_utc) VALUES (1, 1, 'Test 1', ?, ?)", (now, now))
            con.execute("INSERT INTO fits(id, system_id, body_id, model_version, fit_status, created_at_utc) VALUES (1, 1, 1, 'v16', 'ok', ?)", (now,))

    def row(self, job_id):
        return api.load_background_job(job_id)

    def test_repeated_polls_do_not_request_another_fit(self):
        first = api.enqueue_fit_job(1, include_unreviewed=True)
        second = api.enqueue_fit_job(1, include_unreviewed=True)
        self.assertEqual(first["job_id"], second["job_id"])
        job = api.claim_background_fit_job()
        third = api.enqueue_fit_job(1, include_unreviewed=True)
        self.assertEqual(job["id"], third["job_id"])
        self.assertFalse(third["rerun_requested"])

    def test_changed_observations_queue_one_followup(self):
        self.prepare_model()
        api.enqueue_fit_job(1, include_unreviewed=True)
        running = api.claim_background_fit_job()
        changed_at = api.model.format_utc(api.model.parse_utc(api.dbmod.utc_now()) + timedelta(seconds=1))
        with closing(sqlite3.connect(api.DB_PATH)) as con, con:
            con.execute("UPDATE observations SET elevation = 42, updated_at_utc = ? WHERE id = 3", (changed_at,))
        following = api.enqueue_fit_job(1, include_unreviewed=True)
        self.assertTrue(following["queued"])
        self.assertNotEqual(following["job_id"], running["id"])
        repeat = api.enqueue_fit_job(1, include_unreviewed=True)
        self.assertEqual(repeat["job_id"], following["job_id"])

    def test_latest_requested_settings_are_preserved(self):
        api.enqueue_fit_job(1, include_unreviewed=False)
        running = api.claim_background_fit_job()
        first = api.enqueue_fit_job(1, include_unreviewed=False, force_refit=True)
        second = api.enqueue_fit_job(1, include_unreviewed=False, force_refit=True,
                                     use_heading=True, time_weighting=True)
        self.assertEqual(first["job_id"], second["job_id"])
        self.assertIsNone(api.claim_background_fit_job())
        api.update_background_job(running["id"], "done", fit_id=1, worker_token=running["worker_token"])
        following = api.claim_background_fit_job()
        self.assertEqual(following["id"], second["job_id"])
        self.assertEqual(following["use_heading"], 1)
        self.assertEqual(following["time_weighting"], 1)

    def test_status_poll_keeps_manual_provisional_settings(self):
        first = api.enqueue_fit_job(1, include_unreviewed=True, force_refit=True,
                                    use_heading=True, time_weighting=True, reason="admin_refit", actor="Reviewer")
        api.enqueue_fit_job(1, include_unreviewed=True, reason="auto_prepare_on_status_check")
        queued = self.row(first["job_id"])
        self.assertEqual(queued["use_heading"], 1)
        self.assertEqual(queued["time_weighting"], 1)
        self.assertEqual(queued["requested_by"], "Reviewer")
        with closing(api.connect()) as con:
            settings = api.current_provisional_settings(con, 1)
        self.assertTrue(settings["use_heading"])
        running = api.claim_background_fit_job()
        polled = api.enqueue_fit_job(1, include_unreviewed=True, reason="auto_prepare_on_status_check", **settings)
        self.assertEqual(polled["job_id"], running["id"])
        self.assertFalse(polled["rerun_requested"])

    def test_multiple_processes_share_queue_and_claim(self):
        with concurrent.futures.ProcessPoolExecutor(max_workers=2, mp_context=multiprocessing.get_context("spawn")) as pool:
            requests = list(pool.map(process_queue, [api.DB_PATH] * 2))
            self.assertEqual(requests[0]["job_id"], requests[1]["job_id"])
            claims = list(pool.map(process_claim, [api.DB_PATH] * 2))
            self.assertEqual(sum(job_id is not None for job_id in claims), 1)

    def test_legacy_stuck_job_is_superseded_by_newer_completed_job(self):
        old = api.enqueue_fit_job(1, include_unreviewed=False)
        with closing(sqlite3.connect(api.DB_PATH)) as con, con:
            con.execute("INSERT INTO background_fit_jobs(body_id, fit_mode, status, requested_at_utc, include_unreviewed) VALUES (1, 'approved', 'done', ?, 0)", (api.dbmod.utc_now(),))
        self.assertIsNone(api.claim_background_fit_job())
        self.assertEqual(self.row(old["job_id"])["status"], "superseded")
        self.assertIsNotNone(self.row(old["job_id"])["finished_at_utc"])

    def test_abandoned_running_job_can_be_reclaimed(self):
        request = api.enqueue_fit_job(1, include_unreviewed=True)
        abandoned = api.claim_background_fit_job()
        old = api.model.format_utc(api.model.parse_utc(api.dbmod.utc_now()) - timedelta(seconds=api.FIT_JOB_LEASE_SECONDS + 10))
        with closing(sqlite3.connect(api.DB_PATH)) as con, con:
            con.execute("UPDATE background_fit_jobs SET heartbeat_at_utc = ? WHERE id = ?", (old, request["job_id"]))
        recovered = api.claim_background_fit_job()
        self.assertEqual(recovered["id"], abandoned["id"])
        self.assertNotEqual(recovered["worker_token"], abandoned["worker_token"])
        api.update_background_job(abandoned["id"], "failed", error="Old worker", worker_token=abandoned["worker_token"])
        self.assertEqual(self.row(recovered["id"])["status"], "running")
        self.assertFalse(api.heartbeat_background_fit_job(abandoned["id"], abandoned["worker_token"]))
        self.assertTrue(api.heartbeat_background_fit_job(recovered["id"], recovered["worker_token"]))

    def test_fit_failure_does_not_block_following_job(self):
        api.enqueue_fit_job(1, include_unreviewed=True)
        failed = api.claim_background_fit_job()
        api.enqueue_fit_job(1, include_unreviewed=False)
        with patch.object(api.dbmod, "fit_body", side_effect=ValueError("Invalid data")):
            api.run_background_fit_job(failed)
        self.assertEqual(self.row(failed["id"])["status"], "failed")
        next_job = api.claim_background_fit_job()
        with patch.object(api.dbmod, "fit_body", return_value=1) as fit:
            api.run_background_fit_job(next_job)
        self.assertEqual(self.row(next_job["id"])["status"], "done")
        self.assertEqual(fit.call_args.kwargs["background_worker_token"], next_job["worker_token"])

    def prepare_model(self):
        now = api.dbmod.utc_now()
        with closing(sqlite3.connect(api.DB_PATH)) as con, con:
            con.row_factory = sqlite3.Row
            con.execute("UPDATE bodies SET rotation_period_s = 86400, orbital_period_s = 864000, semi_major_axis_m = 1e9, scan_timestamp_utc = ? WHERE id = 1", (now,))
            system, body = api.dbmod.raw_system_and_body(con, 1, 1)
            fitted = api.model.make_model(body, (0.1, 0.2, 0.3, 0.4), 1, 1, 1, [], system=system)
            fitted.fit_elapsed_seconds = 0.0
            for i in range(3):
                timestamp = api.model.parse_utc(now) + timedelta(hours=i * 6)
                altitude, heading = fitted.predict(timestamp, 20, 30)
                con.execute("""
                    INSERT INTO observations(obs_hash, system_id, body_id, timestamp_utc, lat, lon,
                        observation, elevation, heading, review_status, created_at_utc, updated_at_utc)
                    VALUES (?, 1, 1, ?, 20, 30, 'elevation', ?, ?, 'approved', ?, ?)
                """, (str(i), api.model.format_utc(timestamp), altitude, heading, now, now))
            fitted.observations = [obs for _, obs in api.dbmod.observations_for_body(con, 1)]
            return fitted

    def test_real_fit_storage_completes_owned_job(self):
        fitted = self.prepare_model()
        api.enqueue_fit_job(1, include_unreviewed=False, use_heading=True)
        job = api.claim_background_fit_job()
        with patch.object(api.model, "fit_model", return_value=fitted):
            api.run_background_fit_job(job)
        stored = self.row(job["id"])
        self.assertEqual(stored["status"], "done")
        with closing(sqlite3.connect(api.DB_PATH)) as con:
            fit = con.execute("SELECT observation_count, is_active FROM fits WHERE id = ?", (stored["fit_id"],)).fetchone()
            self.assertEqual(fit, (3, 1))

    def test_expired_worker_cannot_publish_a_fit(self):
        fitted = self.prepare_model()
        api.enqueue_fit_job(1, include_unreviewed=False)
        job = api.claim_background_fit_job()
        with closing(sqlite3.connect(api.DB_PATH)) as con, con:
            con.execute("UPDATE background_fit_jobs SET worker_token = 'new-owner' WHERE id = ?", (job["id"],))
        with patch.object(api.model, "fit_model", return_value=fitted):
            with self.assertRaisesRegex(ValueError, "lease expired"):
                api.dbmod.fit_body(api.DB_PATH, "Test", "Test 1", background_job_id=job["id"], background_worker_token=job["worker_token"])
        with closing(sqlite3.connect(api.DB_PATH)) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM fits").fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
