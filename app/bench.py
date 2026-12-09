"""可复现的验收基准：回放 5,000 条曝光与回执，32 个回读并发执行。

运行 ``python3 -m app bench`` 会在一个临时 SQLite 库上完成：

1. 播种发布代次并回放确定性的 5,000 条记录（含“十门课整批上报完成、
   逐课仅一成”的开场批次）；
2. 逐课计数与生成器预期、原始回执对账；
3. 分块回读与全量回读逐课比对；
4. 用不同幂等键重试同一批回执，确认计数不重复；
5. 32 个回读在屏障后并发，统计 p50/p95/p99；
6. 读取进程峰值 RSS，核对 256 MiB 上限；
7. 核对返工队首是高样本低完成率课程，小样本课程进入观察区。

任何硬指标不达标都会抛出 :class:`BenchmarkFailed`（CLI 以结构化错误退出 2）。
"""

import math
import resource
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from app.access import Actor
from app.completion import build_scenario
from app.errors import BusinessError
from app.service import CatalogService

BENCH_VIEWER = Actor("bench-counselor", "viewer")
BENCH_PUBLISHER = Actor("bench-pipeline", "publisher")

P95_LIMIT_SECONDS = 0.250
MEMORY_LIMIT_MIB = 256
DEFAULT_RECORDS = 5_000
DEFAULT_WORKERS = 32


class BenchmarkFailed(BusinessError):
    status = 500
    code = "benchmark_failed"

    def __init__(self, message, report):
        super().__init__(message, details=report)
        self.report = report


def percentile(sorted_values, ratio):
    if not sorted_values:
        return None
    rank = max(1, math.ceil(ratio * len(sorted_values)))
    return sorted_values[rank - 1]


def measure_concurrent_readbacks(service, workers=DEFAULT_WORKERS):
    gate = Barrier(workers)
    outcomes = []

    def one(_index):
        gate.wait(timeout=15)
        started = time.perf_counter()
        try:
            result = service.readback(BENCH_VIEWER, {})
            return time.perf_counter() - started, result, None
        except BaseException as error:  # noqa: BLE001 - reported in the benchmark
            return time.perf_counter() - started, None, error

    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="readback") as pool:
        outcomes = list(pool.map(one, range(workers)))

    latencies = [elapsed for elapsed, _, _ in outcomes]
    errors = [repr(error) for _, _, error in outcomes if error is not None]
    results = [result for _, result, error in outcomes if error is None]
    ordered = sorted(latencies)
    return {
        "workers": workers,
        "latencies_seconds": [round(value, 6) for value in latencies],
        "p50_seconds": round(percentile(ordered, 0.50), 6),
        "p95_seconds": round(percentile(ordered, 0.95), 6),
        "p99_seconds": round(percentile(ordered, 0.99), 6),
        "max_seconds": round(ordered[-1], 6),
        "min_seconds": round(ordered[0], 6),
        "error_count": len(errors),
        "errors": errors[:5],
        "sample_generation": results[0]["generation"] if results else None,
    }


def _course_map(report):
    return {course["course_id"]: (course["exposures"], course["completions"],
                                 course["completion_rate"])
            for course in report["courses"]}


def run_benchmark(records=DEFAULT_RECORDS, workers=DEFAULT_WORKERS, db_path=None):
    owns_database = db_path is None
    directory = None
    if owns_database:
        directory = tempfile.mkdtemp(prefix="caption-bench-")
        db_path = str(Path(directory) / "bench.sqlite3")

    service = CatalogService(db_path)
    report = {}
    try:
        seed = service.seed()
        scenario = build_scenario(records)
        payload = {"batch_key": f"bench-scenario-{records}", "records": scenario["records"]}

        replay = service.replay(BENCH_PUBLISHER, payload, f"bench-replay-{records}")
        readback = service.readback(BENCH_VIEWER, {})

        expected_courses = scenario["expected"]["courses"]
        actual = {course["course_id"]: course for course in readback["courses"]}
        count_mismatches = []
        for course_id, expected in expected_courses.items():
            row = actual.get(course_id)
            if row is None or (row["exposures"], row["completions"]) != (
                    expected["exposures"], expected["completions"]):
                count_mismatches.append({
                    "course_id": course_id,
                    "expected": expected,
                    "actual": None if row is None else
                    {"exposures": row["exposures"], "completions": row["completions"]},
                })

        chunked = service.readback(BENCH_VIEWER, {"chunk_size": 128})
        chunk_equivalent = _course_map(readback) == _course_map(chunked)

        retry = service.replay(BENCH_PUBLISHER, payload, f"bench-retry-{records}")
        readback_after_retry = service.readback(BENCH_VIEWER, {})
        retry_counts_unchanged = _course_map(readback) == _course_map(readback_after_retry)
        retry_deduped = retry.get("duplicate_batch") is True

        rework = service.rework(BENCH_VIEWER, {})
        queue_top = rework["queue"][0]["course_id"] if rework["queue"] else None
        ranking_top = rework["ranking"][0]["course_id"] if rework["ranking"] else None
        watch_ids = [course["course_id"] for course in rework["watch"]]
        target = scenario["expected"]["top_rework_course"]
        low_sample = scenario["expected"]["low_sample_courses"]
        small_sample_guarded = all(course_id in watch_ids for course_id in low_sample)
        top_is_well_sampled_target = queue_top == target and ranking_top == target
        tiny_not_at_top = ranking_top not in low_sample and queue_top not in low_sample

        timing = measure_concurrent_readbacks(service, workers)
        peak_rss_mib = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)

        checks = {
            "record_count_is_5000": len(scenario["records"]) == records == DEFAULT_RECORDS,
            "course_counts_match_raw_receipts": not count_mismatches
            and readback["reconciliation"]["ok"],
            "chunked_readback_matches_full": chunk_equivalent,
            "retry_same_batch_does_not_double_count": retry_deduped and retry_counts_unchanged,
            "small_sample_courses_are_guarded": small_sample_guarded,
            "rework_top_is_well_sampled_low_rate_course": top_is_well_sampled_target
            and tiny_not_at_top,
            "concurrent_readbacks_have_no_errors": timing["error_count"] == 0,
            "p95_within_250ms": timing["p95_seconds"] is not None
            and timing["p95_seconds"] <= P95_LIMIT_SECONDS,
            "peak_rss_within_256_mib": peak_rss_mib <= MEMORY_LIMIT_MIB,
        }
        report = {
            "status": "passed" if all(checks.values()) else "failed",
            "database": db_path,
            "seed_generation": seed["generation"],
            "records_replayed": replay["records"],
            "replay": {key: replay[key] for key in (
                "batch_key", "generation", "applied_exposures", "applied_receipts",
                "duplicate_receipts", "applied_reports", "courses", "replayed")},
            "readback_totals": readback["totals"],
            "reconciliation": readback["reconciliation"],
            "story_batch": scenario["expected"]["story_batch"],
            "batch_reports": readback["batch_reports"],
            "rework_top": [{"rank": course["rank"], "course_id": course["course_id"],
                            "exposures": course["exposures"], "completions": course["completions"],
                            "completion_rate": course["completion_rate"],
                            "shrunk_rate": course["shrunk_rate"],
                            "wilson_lower": course["wilson_lower"],
                            "evidence": course["evidence"]}
                           for course in rework["ranking"][:5]],
            "watch": [{"course_id": course["course_id"], "exposures": course["exposures"],
                       "completions": course["completions"], "completion_rate": course["completion_rate"]}
                      for course in rework["watch"]],
            "chunked": {"chunk_size": chunked["chunk_size"], "chunks": chunked["chunks"],
                        "counts_checksum": chunked["counts_checksum"]},
            "retry": {"duplicate_batch": retry.get("duplicate_batch"),
                      "applied_receipts": retry.get("applied_receipts"),
                      "counts_unchanged": retry_counts_unchanged},
            "concurrency": timing,
            "memory": {"peak_rss_mib": peak_rss_mib, "limit_mib": MEMORY_LIMIT_MIB},
            "thresholds": {"p95_seconds_max": P95_LIMIT_SECONDS, "workers": workers,
                            "records": records},
            "checks": checks,
            "count_mismatches": count_mismatches,
        }
        if not all(checks.values()):
            raise BenchmarkFailed("Completion acceptance benchmark failed", report)
        return report
    finally:
        if owns_database and directory is not None:
            shutil.rmtree(directory, ignore_errors=True)
