"""Acceptance tests for per-course completion readback and rework ranking.

Covers the narrative in the task:
* one search batch brings ten courses; the batch view claims all complete while
  raw per-course receipts cover only one in ten;
* readback returns exposures / completions / completion_rate and ties to the
  original receipt rows;
* chunked readback of the same exposure batch merges to identical rates;
* courses with very few exposures cannot reach the top of the rework queue;
* 5,000 replayed records + 32 concurrent readbacks meet p95 <= 250 ms and
  peak RSS <= 256 MiB (via app.bench);
* concurrent publish switching never exposes a mixed-generation count;
* failed publishes keep the old generation's counts;
* retrying the same receipt batch never double-counts (sequential and
  concurrent, at both the batch-key and idempotency-key layers);
* HTTP and CLI surfaces enforce roles and expose the same contract.
"""

import http.client
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from app.access import Actor
from app.domain.contracts import POLICY
from app.completion import (
    build_scenario,
    merge_course_counts,
    aggregate_course_counts,
    rank_courses,
    wilson_lower,
)
from app.bench import P95_LIMIT_SECONDS, MEMORY_LIMIT_MIB, run_benchmark
from app.errors import Conflict, Forbidden
from app.http_api import create_server
from tests.support import CatalogCase, EDITOR, PUBLISHER, VIEWER, nonempty_example

ROOT = Path(__file__).resolve().parents[1]

TEN_COURSES = [f"RW-{index:02d}" for index in range(1, 11)]

# Extra solo exposures / completed receipts on top of the shared story batch
# (which exposes all ten and carries exactly one completion, RW-01).
STORY_PLAN = {
    "RW-01": (99, 99),   # final (100, 100)
    "RW-02": (29, 9),    # final (30, 9)
    "RW-03": (39, 7),    # final (40, 7)  -> 17.5%, well sampled, worst eligible
    "RW-04": (39, 12),   # final (40, 12)
    "RW-05": (29, 9),    # final (30, 9)
    "RW-06": (19, 6),    # final (20, 6)
    "RW-07": (19, 6),    # final (20, 6)
    "RW-08": (9, 3),     # final (10, 3)
    "RW-09": (1, 0),     # final (2, 0)   -> tiny sample trap
    "RW-10": (0, 0),     # final (1, 0)   -> tiny sample trap
}

STORY_EXPECTED = {
    "RW-01": (100, 100), "RW-02": (30, 9), "RW-03": (40, 7),
    "RW-04": (40, 12), "RW-05": (30, 9), "RW-06": (20, 6),
    "RW-07": (20, 6), "RW-08": (10, 3), "RW-09": (2, 0), "RW-10": (1, 0),
}


def story_records():
    records = [
        {"type": "batch_report", "batch_id": "BATCH-STORY",
         "courses": list(TEN_COURSES), "reported_completed": 10,
         "note": "整批视图上报十门全部完成"},
        {"type": "exposure", "exposure_id": "BATCH-STORY", "actor": "coach-morning",
         "courses": list(TEN_COURSES)},
        {"type": "receipt", "exposure_id": "BATCH-STORY", "course_id": "RW-01",
         "event": "completed", "receipt_id": "RCP-STORY-1"},
    ]
    for course_id, (extra_exposures, extra_completions) in STORY_PLAN.items():
        for index in range(extra_exposures):
            exposure_id = f"EXP-{course_id}-{index:04d}"
            records.append({"type": "exposure", "exposure_id": exposure_id,
                            "courses": [course_id]})
            if index < extra_completions:
                records.append({"type": "receipt", "exposure_id": exposure_id,
                                "course_id": course_id, "event": "completed",
                                "receipt_id": f"RCP-{course_id}-{index:04d}"})
    return records


def course_map(report):
    return {course["course_id"]: (course["exposures"], course["completions"],
                                 course["completion_rate"])
            for course in report["courses"]}


class CompletionReadbackTests(CatalogCase):
    def replay_story(self, *, batch_key="story-batch", idem_key="idem-story",
                     actor=PUBLISHER, records=None):
        payload = {"batch_key": batch_key, "records": records or story_records()}
        return self.catalog.replay(actor, payload, idem_key)

    def test_readback_gives_counts_rate_and_ties_to_raw_receipts(self):
        generation = self.seed()
        self.replay_story()
        report = self.catalog.readback(VIEWER, {})
        self.assertEqual(report["generation"], generation)
        by_id = {course["course_id"]: course for course in report["courses"]}
        self.assertEqual(set(by_id), set(TEN_COURSES))
        for course_id, (exposures, completions) in STORY_EXPECTED.items():
            row = by_id[course_id]
            self.assertEqual(row["exposures"], exposures, course_id)
            self.assertEqual(row["completions"], completions, course_id)
            self.assertEqual(row["failures"], exposures - completions)
            self.assertEqual(row["completion_rate"],
                             round(completions / exposures, 6) if exposures else None)
        self.assertTrue(report["reconciliation"]["ok"])

        with self.catalog.store.transaction() as db:
            raw_pairs = db.execute(
                "SELECT COALESCE(SUM(json_array_length(ids)),0) FROM impressions "
                "WHERE generation=?", (generation,)).fetchone()[0]
            raw_completed = db.execute(
                "SELECT COUNT(*) FROM responses r JOIN impressions i ON i.id=r.impression "
                "WHERE i.generation=? AND r.event='completed'", (generation,)).fetchone()[0]
            raw_receipts = db.execute(
                "SELECT COUNT(*) FROM responses r JOIN impressions i ON i.id=r.impression "
                "WHERE i.generation=?", (generation,)).fetchone()[0]
            projected = {row[0]: (row[1], row[2]) for row in db.execute(
                "SELECT course_id, exposures, completions FROM course_counts WHERE generation=?",
                (generation,))}
        self.assertEqual(report["totals"]["exposures"], raw_pairs)
        self.assertEqual(report["totals"]["completions"], raw_completed)
        self.assertEqual(report["totals"]["receipts"], raw_receipts)
        for course_id, (exposures, completions) in STORY_EXPECTED.items():
            self.assertEqual(projected[course_id], (exposures, completions))

    def test_batch_claim_of_all_complete_does_not_inflate_per_course_counts(self):
        self.seed()
        self.replay_story()
        report = self.catalog.readback(VIEWER, {})
        claim = next(item for item in report["batch_reports"]
                     if item["batch_id"] == "BATCH-STORY")
        self.assertEqual(claim["reported_completed"], 10)
        self.assertEqual(claim["batch_course_count"], 10)
        self.assertEqual(claim["actual_completed"], 1)
        self.assertTrue(claim["all_reported_complete"])
        self.assertFalse(claim["all_receipts_complete"])
        # Exactly one raw completed receipt is attached to the opening batch.
        with self.catalog.store.transaction() as db:
            done_in_batch = db.execute(
                "SELECT COUNT(*) FROM responses WHERE impression='BATCH-STORY' "
                "AND event='completed'").fetchone()[0]
        self.assertEqual(done_in_batch, 1)
        # RW-01 also has its planned solo completions; the batch claim itself
        # contributed no per-course completion beyond the one raw receipt.
        self.assertEqual(
            next(c for c in report["courses"] if c["course_id"] == "RW-01")["completions"], 100)

    def test_chunked_readback_of_same_batch_is_identical(self):
        self.seed()
        self.replay_story()
        full = self.catalog.readback(VIEWER, {})
        full_map = course_map(full)
        for chunk_size in (2, 5, 13, 64):
            with self.subTest(chunk_size=chunk_size):
                chunked = self.catalog.readback(VIEWER, {"chunk_size": chunk_size})
                self.assertEqual(course_map(chunked), full_map)
                self.assertEqual(chunked["counts_checksum"],
                                 full["reconciliation"]["counts_checksum"])
                self.assertGreater(len(chunked["chunks"]), 1)

    def test_pure_chunk_merge_is_additive_and_rate_is_global(self):
        impressions = [("e1", ["A", "B"]), ("e2", ["A"]), ("e3", ["B", "C"])]
        responses = [("e1", "A", "completed"), ("e2", "A", "selected"),
                     ("e3", "B", "completed")]
        whole, _ = aggregate_course_counts(impressions, responses)
        first, _ = aggregate_course_counts(impressions[:2], responses[:2])
        second, _ = aggregate_course_counts(impressions[2:], responses[2:])
        self.assertEqual(merge_course_counts([first, second]), whole)
        self.assertEqual(whole["A"], {"exposures": 2, "completions": 1})
        self.assertEqual(whole["B"], {"exposures": 2, "completions": 1})
        self.assertEqual(whole["C"], {"exposures": 1, "completions": 0})

    def test_small_sample_course_cannot_top_rework_queue(self):
        self.seed()
        self.replay_story()
        report = self.catalog.rework(VIEWER, {})
        queue_ids = [course["course_id"] for course in report["queue"]]
        ranking_ids = [course["course_id"] for course in report["ranking"]]
        self.assertEqual(report["queue"][0]["course_id"], "RW-03")
        self.assertEqual(report["ranking"][0]["course_id"], "RW-03")
        self.assertEqual(queue_ids[0], "RW-03")
        self.assertNotIn("RW-09", queue_ids)
        self.assertNotIn("RW-10", queue_ids)
        watch_ids = [course["course_id"] for course in report["watch"]]
        self.assertIn("RW-09", watch_ids)
        self.assertIn("RW-10", watch_ids)
        self.assertEqual({course["evidence"] for course in report["watch"]},
                         {"insufficient"})

        # Even when the sample gate is disabled, shrinkage keeps the 0/1 and
        # 0/2 courses behind the well-sampled 17.5% course.
        unguarded = self.catalog.rework(VIEWER, {"min_exposures": 0})
        self.assertEqual(unguarded["ranking"][0]["course_id"], "RW-03")
        top_ids = {course["course_id"] for course in unguarded["ranking"][:3]}
        self.assertNotIn("RW-09", top_ids)
        self.assertNotIn("RW-10", top_ids)
        tiny = next(c for c in unguarded["ranking"] if c["course_id"] == "RW-09")
        self.assertGreater(tiny["shrunk_rate"], 0.0)
        self.assertLess(tiny["shrunk_rate"],
                        next(c for c in unguarded["ranking"]
                             if c["course_id"] == "RW-03")["shrunk_rate"] + 0.2)

    def test_ranking_prefers_evidenced_failure_over_one_miss(self):
        courses = [
            {"course_id": "TINY", "exposures": 1, "completions": 0,
             "completion_rate": 0.0},
            {"course_id": "BIG-BAD", "exposures": 40, "completions": 8,
             "completion_rate": 0.2},
            {"course_id": "GOOD", "exposures": 40, "completions": 36,
             "completion_rate": 0.9},
        ]
        ranked = rank_courses(courses, min_exposures=0, prior_strength=10)
        self.assertEqual(ranked["ranking"][0]["course_id"], "BIG-BAD")
        self.assertEqual(ranked["ranking"][-1]["course_id"], "GOOD")

    def test_wilson_bounds_are_conservative(self):
        self.assertEqual(wilson_lower(0, 1), 0.0)
        self.assertIsNone(wilson_lower(0, 0))
        self.assertLess(wilson_lower(1, 2), 0.5)
        self.assertGreater(wilson_lower(40, 40), 0.9)


class ReplayIdempotencyTests(CatalogCase):
    def payload(self, batch_key="receipt-batch", records=None):
        return {"batch_key": batch_key, "records": records or story_records()}

    def test_same_batch_key_retried_with_new_request_key_counts_once(self):
        self.seed()
        payload = self.payload("batch-retry-1")
        first = self.catalog.replay(PUBLISHER, payload, "idem-first")
        self.assertTrue(first["replayed"])
        before = course_map(self.catalog.readback(VIEWER, {}))
        second = self.catalog.replay(PUBLISHER, payload, "idem-second")
        self.assertFalse(second["replayed"])
        self.assertTrue(second["duplicate_batch"])
        after = course_map(self.catalog.readback(VIEWER, {}))
        self.assertEqual(before, after)
        with self.catalog.store.transaction() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM replay_batches WHERE batch_key=?",
                ("batch-retry-1",)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM responses").fetchone()[0],
                             self._expected_receipt_rows())

    def _expected_receipt_rows(self):
        # One completion on the opening BATCH-STORY receipt plus the planned
        # per-course solo completion receipts.
        return 1 + sum(extra_completions for _, (_, extra_completions) in STORY_PLAN.items())

    def test_same_idempotency_key_concurrent_retries_share_one_audit_event(self):
        self.seed()
        workers = 4
        gate = Barrier(workers)
        payload = self.payload("shared-http-key-batch",
                              records=story_records()[:8])

        def replay(_):
            gate.wait(timeout=5)
            return self.catalog.replay(PUBLISHER, payload, "shared-replay-key")

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(replay, range(workers)))
        self.assertEqual(results, [results[0]] * workers)
        events = self.catalog.events(PUBLISHER)
        self.assertEqual([e["action"] for e in events].count("replay"), 1)

    def test_concurrent_same_batch_key_distinct_keys_never_double_count(self):
        self.seed()
        workers = 8
        gate = Barrier(workers)
        payload = self.payload("concurrent-batch-key")
        errors = []

        def replay(index):
            gate.wait(timeout=5)
            try:
                return self.catalog.replay(PUBLISHER, payload, f"concurrent-idem-{index}")
            except BaseException as error:  # noqa: BLE001
                errors.append(error)
                return None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(replay, range(workers)))
        self.assertEqual(errors, [])
        self.assertTrue(any(result and result.get("replayed") for result in results))
        self.assertTrue(all(result for result in results))
        report = self.catalog.readback(VIEWER, {})
        for course_id, expected in STORY_EXPECTED.items():
            row = next(c for c in report["courses"] if c["course_id"] == course_id)
            self.assertEqual((row["exposures"], row["completions"]), expected)
        with self.catalog.store.transaction() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM replay_batches WHERE batch_key=?",
                ("concurrent-batch-key",)).fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM responses").fetchone()[0],
                             self._expected_receipt_rows())

    def test_batch_key_reuse_with_different_content_conflicts(self):
        self.seed()
        self.catalog.replay(PUBLISHER, self.payload("reused-key", story_records()[:5]), "k1")
        with self.assertRaises(Conflict):
            self.catalog.replay(PUBLISHER, self.payload("reused-key", story_records()[:6]), "k2")

    def test_invalid_receipt_rolls_the_whole_batch_back(self):
        self.seed()
        bad = [
            {"type": "exposure", "exposure_id": "EXP-ROLLBACK", "courses": ["RW-01"]},
            {"type": "receipt", "exposure_id": "EXP-ROLLBACK", "course_id": "RW-99",
             "event": "completed"},
        ]
        with self.assertRaisesRegex(Exception, "absent"):
            self.catalog.replay(PUBLISHER, {"batch_key": "bad-batch", "records": bad}, "bad-key")
        report = self.catalog.readback(VIEWER, {})
        self.assertEqual(report["totals"]["courses"], 0)
        with self.catalog.store.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM impressions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM replay_batches").fetchone()[0], 0)

    def test_viewer_cannot_replay_batches(self):
        self.seed()
        with self.assertRaises(Forbidden):
            self.catalog.replay(VIEWER, self.payload("viewer-batch", story_records()[:3]),
                                "viewer-key")


class GenerationConsistencyTests(CatalogCase):
    def publish_marker(self, marker, expected):
        staged = self.edit("stage", {"policy": {**POLICY, "marker": marker}},
                           f"stage-{marker}")
        return self.edit("publish",
                         {"revision": staged["revision"], "expected_generation": expected},
                         f"publish-{marker}")["generation"]

    def test_concurrent_publish_and_readback_see_one_complete_generation(self):
        generation = self.seed()
        self.catalog.replay(PUBLISHER,
                            {"batch_key": "gen1-batch", "records": story_records()},
                            "gen1-replay")
        gen1_snapshot = course_map(self.catalog.readback(VIEWER, {"generation": generation}))

        gen2 = self.publish_marker(1, generation)
        self.catalog.replay(PUBLISHER, {
            "batch_key": "gen2-batch", "generation": gen2,
            "records": [
                {"type": "exposure", "exposure_id": "EXP-G2", "courses": ["RW-G2"]},
                {"type": "receipt", "exposure_id": "EXP-G2", "course_id": "RW-G2",
                 "event": "completed"},
            ]}, "gen2-replay")
        gen2_snapshot = course_map(self.catalog.readback(VIEWER, {"generation": gen2}))
        self.assertEqual(gen2_snapshot["RW-G2"], (1, 1, 1.0))

        start = threading.Event()

        def publisher_loop():
            marker = 100
            start.wait(timeout=5)
            for _ in range(10):
                try:
                    current = self.catalog.status()["generation"]
                    self.publish_marker(marker, current)
                except Conflict:
                    pass
                marker += 1
                time.sleep(0.002)

        def failing_publisher():
            start.wait(timeout=5)
            for index in range(4):
                try:
                    self.edit("publish", {"revision": 1, "expected_generation": 999_999},
                              f"stale-fail-{index}")
                except Conflict:
                    pass
                time.sleep(0.002)

        writer = threading.Thread(target=publisher_loop, daemon=True)
        failure = threading.Thread(target=failing_publisher, daemon=True)
        writer.start()
        failure.start()

        gate = Barrier(32)
        outcomes = []

        def read(index):
            gate.wait(timeout=10)
            if index % 3 == 0:
                params = {"generation": generation}
            elif index % 3 == 1:
                params = {"generation": gen2}
            else:
                params = {}
            try:
                return self.catalog.readback(VIEWER, params), None
            except BaseException as error:  # noqa: BLE001
                return None, error

        start.set()
        with ThreadPoolExecutor(max_workers=32) as pool:
            outcomes = list(pool.map(read, range(32)))
        writer.join(10)
        failure.join(10)

        for report, error in outcomes:
            self.assertIsNone(error, repr(error))
            self.assertTrue(report["reconciliation"]["ok"])
            mapped = course_map(report)
            if report["generation"] == generation:
                self.assertEqual(mapped, gen1_snapshot)
            elif report["generation"] == gen2:
                self.assertEqual(mapped, gen2_snapshot)
            else:
                # A freshly switched policy generation carries no observations;
                # its readback must still be a complete, self-consistent zero count.
                fresh = self.catalog.readback(VIEWER, {"generation": report["generation"]})
                self.assertEqual(course_map(fresh), mapped)
                self.assertEqual(report["totals"]["exposures"], 0)

        # The failed CAS publishes never moved the pointer backwards or changed
        # the immutable generation-1 counts.
        self.assertEqual(course_map(self.catalog.readback(VIEWER, {"generation": generation})),
                         gen1_snapshot)

    def test_failed_publish_keeps_old_generation_counts(self):
        generation = self.seed()
        payload = {"batch_key": "failure-check-batch", "records": story_records()}
        self.catalog.replay(PUBLISHER, payload, "failure-replay")
        before = course_map(self.catalog.readback(VIEWER, {}))

        with self.assertRaises(Conflict):
            self.edit("publish", {"revision": 1, "expected_generation": generation + 99},
                      "bad-cas")
        self.assertEqual(self.catalog.status()["generation"], generation)

        query, expected = nonempty_example()
        with self.assertRaisesRegex(Conflict, "failed requested release checks"):
            self.edit("publish", {"revision": 1, "expected_generation": generation,
                                  "require_match": True,
                                  "examples": [[query, "DEFINITELY-WRONG-COURSE"]]},
                      "bad-release-check")
        self.assertEqual(self.catalog.status()["generation"], generation)

        from app.errors import Missing
        with self.assertRaises(Missing):
            self.edit("publish", {"revision": 9999, "expected_generation": generation},
                      "missing-revision")
        self.assertEqual(self.catalog.status()["generation"], generation)

        after = self.catalog.readback(VIEWER, {})
        self.assertEqual(course_map(after), before)
        self.assertTrue(after["reconciliation"]["ok"])


class PerformanceAndBenchmarkTests(CatalogCase):
    def test_acceptance_benchmark_5000_records_32_readbacks(self):
        report = run_benchmark(records=5000, workers=32, db_path=str(self.database))
        self.assertEqual(report["status"], "passed", json.dumps(report["checks"], ensure_ascii=False))
        checks = report["checks"]
        for name, passed in checks.items():
            self.assertTrue(passed, name)
        timing = report["concurrency"]
        self.assertEqual(timing["workers"], 32)
        self.assertEqual(timing["error_count"], 0)
        self.assertLessEqual(timing["p95_seconds"], P95_LIMIT_SECONDS)
        self.assertLessEqual(report["memory"]["peak_rss_mib"], MEMORY_LIMIT_MIB)
        self.assertEqual(report["rework_top"][0]["course_id"], "RW-03")
        self.assertEqual([course["course_id"] for course in report["watch"]],
                         ["RW-09", "RW-10"])

    def test_scenario_generator_matches_spec_shape(self):
        scenario = build_scenario(5000)
        self.assertEqual(len(scenario["records"]), 5000)
        self.assertEqual(scenario["expected"]["story_batch"]["courses"], 10)
        self.assertEqual(scenario["expected"]["story_batch"]["completed_in_batch"], 1)
        self.assertEqual(scenario["expected"]["completed_receipts"], 1206)
        self.assertEqual(scenario["expected"]["exposure_pairs"], 3083)


VIEW_TOKEN = "completion-viewer-token-local-0001"
EDIT_TOKEN = "completion-editor-token-local-0002"
PUBLISH_TOKEN = "completion-publisher-token-local-0003"


class HttpCompletionTests(CatalogCase):
    def setUp(self):
        super().setUp()
        tokens = {VIEW_TOKEN: VIEWER,
                  EDIT_TOKEN: EDITOR,
                  PUBLISH_TOKEN: Actor("http-publisher", "publisher")}
        self.server = create_server(("127.0.0.1", 0), self.catalog, tokens)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.generation = self.seed()
        self.catalog.replay(PUBLISHER, {"batch_key": "http-story", "records": story_records()},
                            "http-replay-key")

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2)

    def request(self, verb, path, token=None, body=None, key=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if key is not None:
            headers["Idempotency-Key"] = key
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        try:
            connection.request(verb, path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def test_readback_rework_and_replay_endpoints_and_roles(self):
        status, body = self.request("GET", "/v1/readback")
        self.assertEqual(status, 401)
        status, body = self.request("GET", "/v1/readback", VIEW_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["generation"], self.generation)
        self.assertEqual(len(body["courses"]), 10)
        self.assertTrue(body["reconciliation"]["ok"])
        self.assertEqual(next(c for c in body["courses"] if c["course_id"] == "RW-03")
                         ["completion_rate"], 0.175)

        status, body = self.request("GET", "/v1/rework?min_exposures=5", VIEW_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertEqual(body["queue"][0]["course_id"], "RW-03")

        status, body = self.request("GET", "/v1/readback?chunk_size=8", VIEW_TOKEN)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["chunked"])

        status, _ = self.request("POST", "/v1/replay", VIEW_TOKEN,
                                 {"batch_key": "http-viewer-try", "records": []}, "k-view")
        self.assertEqual(status, 403)

        tiny = [{"type": "exposure", "exposure_id": "EXP-HTTP", "courses": ["RW-HTTP"]},
                {"type": "receipt", "exposure_id": "EXP-HTTP", "course_id": "RW-HTTP"}]
        status, body = self.request("POST", "/v1/replay", PUBLISH_TOKEN,
                                    {"batch_key": "http-replay-batch", "records": tiny},
                                    "http-replay-idem")
        self.assertEqual(status, 200, body)
        self.assertTrue(body["replayed"])
        status, body = self.request("GET", "/v1/readback?generation=%d" % self.generation,
                                    PUBLISH_TOKEN)
        self.assertEqual(status, 200)

    def test_32_concurrent_http_readbacks_all_succeed(self):
        gate = Barrier(32)

        def one(_):
            gate.wait(timeout=10)
            started = time.perf_counter()
            status, body = self.request("GET", "/v1/rework", VIEW_TOKEN)
            return status, time.perf_counter() - started, body

        with ThreadPoolExecutor(max_workers=32) as pool:
            outcomes = list(pool.map(one, range(32)))
        self.assertTrue(all(status == 200 for status, _, _ in outcomes),
                        [status for status, _, _ in outcomes])
        self.assertTrue(all(body["queue"][0]["course_id"] == "RW-03"
                            for _, _, body in outcomes))
        p95 = sorted(elapsed for _, elapsed, _ in outcomes)[30]
        self.assertLessEqual(p95, 1.0)


class CliCompletionTests(CatalogCase):
    def run_cli(self, *args, input_json=None, cwd=None):
        env = dict(os.environ)
        env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
        return subprocess.run([sys.executable, "-m", "app", "--db", str(self.database), *args],
                              input=json.dumps(input_json) if input_json is not None else None,
                              capture_output=True, text=True, timeout=60,
                              cwd=str(cwd or ROOT), env=env)

    def test_cli_replay_readback_and_rework(self):
        self.seed()
        replay_file = Path(self.database).parent / "replay.json"
        replay_file.write_text(json.dumps(
            {"batch_key": "cli-batch", "records": story_records()}), encoding="utf-8")
        result = self.run_cli("--role", "publisher", "--actor", "cli-publisher",
                              "replay", str(replay_file), "--key", "cli-replay-key")
        self.assertEqual(result.returncode, 0, result.stderr)
        replay_report = json.loads(result.stdout)
        self.assertTrue(replay_report["replayed"])
        self.assertEqual(replay_report["courses"], 10)

        result = self.run_cli("--role", "viewer", "--actor", "cli-counselor", "readback")
        self.assertEqual(result.returncode, 0, result.stderr)
        readback = json.loads(result.stdout)
        rw03 = next(c for c in readback["courses"] if c["course_id"] == "RW-03")
        self.assertEqual((rw03["exposures"], rw03["completions"]), (40, 7))
        self.assertTrue(readback["reconciliation"]["ok"])

        params_file = Path(self.database).parent / "rework-params.json"
        params_file.write_text(json.dumps({"min_exposures": 5}), encoding="utf-8")
        result = self.run_cli("--role", "viewer", "--actor", "cli-counselor",
                              "rework", str(params_file))
        self.assertEqual(result.returncode, 0, result.stderr)
        rework = json.loads(result.stdout)
        self.assertEqual(rework["queue"][0]["course_id"], "RW-03")
        self.assertIn("RW-10", [c["course_id"] for c in rework["watch"]])

    def test_cli_bench_command_meets_acceptance_gates(self):
        result = self.run_cli("bench", "--records", "5000", "--workers", "32")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["status"], "passed", report.get("checks"))
        self.assertLessEqual(report["concurrency"]["p95_seconds"], P95_LIMIT_SECONDS)
        self.assertLessEqual(report["memory"]["peak_rss_mib"], MEMORY_LIMIT_MIB)
