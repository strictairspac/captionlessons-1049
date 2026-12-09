"""逐课曝光回读与返工排序。

辅导员要从曝光（impressions.ids）和完成回执（responses 中 event='completed'）
排出需要返工的字幕课。本模块在既有两张原始表之上提供：

* ``replay_records``：把“曝光与回执”记录流在一个事务内写回原始表；
  批次键 + 确定性主键保证“重试同一批回执不重复计”，同键不同内容直接冲突。
* ``readback``：固定一个发布代次，聚合每门课的曝光数、完成数、完成率，
  并给出与原始回执的对账结果（逐课计数之和必须等于原始行计数）。
* ``readback_chunked`` / ``aggregate_course_counts`` / ``merge_course_counts``：
  同一批曝光分几次查回时，分块计数相加与一次全量回读逐课一致——
  完成率永远由合并后的全局计数计算，绝不对分块比率做平均。
* ``rework_report`` / ``rank_courses``：用向全局先验收缩的比率与 Wilson
  置信下界排序。曝光很少的课会被向先验拉回并标记为证据不足，
  不会因为一两次未完成就排到返工队列最前。

所有函数都接收一个已打开的 sqlite 连接；服务层负责事务与连接生命周期。
"""

from collections import Counter, defaultdict
import math
import random
import sqlite3
from uuid import uuid4

from app import releases
from app.errors import BusinessError, Conflict, Missing
from app.feedback import EVENTS
from app.jsoncodec import digest, dump, integer, load, text

COMPLETED = "completed"

MAX_REPLAY_RECORDS = 20_000
MAX_COURSES_PER_EXPOSURE = 500
COURSE_ID_MAX = 120
BATCH_KEY_MAX = 96

DEFAULT_MIN_EXPOSURES = 5
DEFAULT_PRIOR_STRENGTH = 10.0
DEFAULT_CONFIDENCE = 0.95
_Z_VALUES = {0.90: 1.6448536269514722, 0.95: 1.959963984540054, 0.99: 2.5758293035489004}

_EXPOSURE_TYPES = {"exposure", "impression", "expose", "曝光", "曝光记录"}
_RECEIPT_TYPES = {"receipt", "response", "feedback", "回执", "完成回执"}
_REPORT_TYPES = {"batch_report", "batch_summary", "batch_claim", "batch_status",
                 "batch", "整批回执", "批次上报"}


def _course_id(value, label="course_id"):
    if not isinstance(value, str) or not value.strip():
        raise BusinessError(f"{label} must be a non-empty course identifier")
    value = value.strip()
    if len(value) > COURSE_ID_MAX or any(ord(ch) < 32 for ch in value):
        raise BusinessError(f"{label} has an invalid identifier")
    return value


def _course_list(value, label):
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_COURSES_PER_EXPOSURE:
        raise BusinessError(f"{label} must contain 1–{MAX_COURSES_PER_EXPOSURE} courses")
    courses, seen = [], set()
    for raw in value:
        course = _course_id(raw, label)
        if course not in seen:
            seen.add(course)
            courses.append(course)
    return courses


def _optional_id(raw, *names):
    for name in names:
        value = raw.get(name)
        if isinstance(value, str) and value.strip():
            return text(value, name, 120)
    return None


def _parse_record(raw, index):
    if not isinstance(raw, dict):
        raise BusinessError(f"record {index} must be a JSON object")
    kind = raw.get("type") or raw.get("kind")
    if not isinstance(kind, str):
        raise BusinessError(f"record {index} is missing type")
    kind_key = kind.strip().lower()
    if kind_key in _EXPOSURE_TYPES:
        courses = _course_list(
            raw.get("courses") or raw.get("course_ids") or raw.get("item_ids")
            or raw.get("items") or raw.get("ids"), "courses")
        return "exposure", {
            "exposure_id": _optional_id(raw, "exposure_id", "impression_id", "batch_id", "id"),
            "actor": _optional_id(raw, "actor"),
            "courses": courses,
            "generation": raw.get("generation"),
        }
    if kind_key in _RECEIPT_TYPES:
        exposure_id = _optional_id(raw, "exposure_id", "impression_id", "batch_id", "exposure")
        if exposure_id is None:
            raise BusinessError(f"record {index} receipt requires exposure_id")
        course = _course_id(raw.get("course_id") or raw.get("item_id") or raw.get("course")
                            or raw.get("item"), "course_id")
        event = raw.get("event", COMPLETED)
        if event not in EVENTS:
            raise BusinessError(f"record {index} has unknown feedback event")
        return "receipt", {
            "exposure_id": exposure_id,
            "course_id": course,
            "event": event,
        }
    if kind_key in _REPORT_TYPES:
        batch_id = _optional_id(raw, "batch_id", "batch_key", "id")
        if batch_id is None:
            raise BusinessError(f"record {index} batch report requires batch_id")
        courses = []
        if raw.get("courses") is not None or raw.get("course_ids") is not None:
            courses = _course_list(raw.get("courses") or raw.get("course_ids"), "report courses")
        reported = raw.get("reported_completed", len(courses))
        if reported is None:
            reported = len(courses)
        if type(reported) is not int or not 0 <= reported <= 1_000_000:
            raise BusinessError(f"record {index} reported_completed must be a non-negative integer")
        return "report", {
            "batch_id": batch_id,
            "reported_completed": reported,
            "courses": courses,
            "raw": raw,
        }
    raise BusinessError(f"record {index} has unknown type: {kind}")


def _generation_for(db, generation):
    if generation is None:
        current = releases.active(db)
        if current is None:
            raise Missing("Publish a catalog before replaying exposure receipts")
        return current["generation"]
    return releases.get_release(db, integer(generation, "generation", 1))["generation"]


def replay_records(db, actor, records, *, batch_key=None, generation=None):
    """Atomically apply one replay batch.

    The caller owns the transaction (see ``CatalogService.replay``).  Retrying the
    same ``batch_key`` with identical records returns the stored result and writes
    nothing; reusing a key with different content raises :class:`Conflict`.
    """
    actor_name = text(actor, "actor", 80)
    if not isinstance(records, list) or not 1 <= len(records) <= MAX_REPLAY_RECORDS:
        raise BusinessError(f"Supply 1–{MAX_REPLAY_RECORDS} exposure and receipt records")
    if batch_key is not None:
        batch_key = text(batch_key, "batch_key", BATCH_KEY_MAX)
    parsed = [_parse_record(record, index) for index, record in enumerate(records)]
    target_generation = _generation_for(db, generation)

    fingerprint = digest(records) if batch_key is not None else None
    if batch_key is not None:
        saved = db.execute("SELECT fingerprint, result FROM replay_batches WHERE batch_key=?",
                           (batch_key,)).fetchone()
        if saved is not None:
            if saved["fingerprint"] != fingerprint:
                raise Conflict("Batch key was reused for different records",
                                details={"batch_key": batch_key})
            return {**load(saved["result"]), "replayed": False, "duplicate_batch": True}

    # Pass 1: exposures and batch claims, so receipts may reference records in any order.
    exposure_courses = {}
    applied_exposures = 0
    for kind, data in parsed:
        if kind != "exposure":
            continue
        exp_id = data["exposure_id"] or uuid4().hex
        row = db.execute("SELECT ids FROM impressions WHERE id=?", (exp_id,)).fetchone()
        if row is None:
            # Every record in the batch is attributed to the one pinned target
            # generation, so a readback of that generation sees the whole batch.
            db.execute("INSERT INTO impressions(id,actor,generation,ids) VALUES (?,?,?,?)",
                      (exp_id, data["actor"] or actor_name, target_generation,
                       dump(data["courses"])))
            applied_exposures += 1
            exposure_courses[exp_id] = data["courses"]
        else:
            exposure_courses[exp_id] = load(row["ids"])

    applied_reports = 0
    for kind, data in parsed:
        if kind != "report":
            continue
        db.execute(
            "INSERT OR IGNORE INTO batch_reports(batch_id,generation,actor,reported_completed,"
            "courses,payload) VALUES (?,?,?,?,?,?)",
            (data["batch_id"], target_generation, actor_name, data["reported_completed"],
             dump(data["courses"]), dump(data["raw"])))
        applied_reports += 1

    # Pass 2: per-course receipts.  The responses primary key makes repeats count once.
    applied_receipts = 0
    duplicate_receipts = 0
    for kind, data in parsed:
        if kind != "receipt":
            continue
        exp_id, course, event = data["exposure_id"], data["course_id"], data["event"]
        if exp_id not in exposure_courses:
            row = db.execute("SELECT ids FROM impressions WHERE id=?", (exp_id,)).fetchone()
            if row is None:
                raise BusinessError(f"Receipt references unknown exposure {exp_id}")
            exposure_courses[exp_id] = load(row["ids"])
        if course not in exposure_courses[exp_id]:
            raise BusinessError("Receipt course was absent from its exposure batch",
                                details={"exposure_id": exp_id, "course_id": course})
        inserted = db.execute(
            "INSERT OR IGNORE INTO responses(impression,item,event) VALUES (?,?,?)",
            (exp_id, course, event)).rowcount == 1
        if inserted:
            applied_receipts += 1
        else:
            duplicate_receipts += 1

    course_count = len({course for courses in exposure_courses.values() for course in courses})
    result = {
        "batch_key": batch_key,
        "generation": target_generation,
        "records": len(parsed),
        "applied_exposures": applied_exposures,
        "applied_receipts": applied_receipts,
        "duplicate_receipts": duplicate_receipts,
        "applied_reports": applied_reports,
        "courses": course_count,
        "replayed": True,
    }
    if batch_key is not None:
        db.execute(
            "INSERT INTO replay_batches(batch_key,fingerprint,actor,generation,record_count,result) "
            "VALUES (?,?,?,?,?,?)",
            (batch_key, fingerprint, actor_name, target_generation, len(parsed), dump(result)))
    return result


def aggregate_course_counts(impressions, responses):
    """Pure additive aggregation.

    ``impressions`` yields ``(impression_id, [course_id, ...])``; ``responses``
    yields ``(impression_id, course_id, event)``.  Returns
    ``{course_id: {"exposures": n, "completions": c}}`` plus an event counter.
    Counts are distinct impression–course pairs, matching the primary key grain
    of ``responses`` and the deduped ``impressions.ids`` list.
    """
    exposed_by_impression = {}
    course_impressions = defaultdict(set)
    for impression_id, courses in impressions:
        unique = list(dict.fromkeys(courses))
        exposed_by_impression[impression_id] = unique
        for course in unique:
            course_impressions[course].add(impression_id)

    completed_by_course = defaultdict(set)
    event_counts = Counter()
    for impression_id, course, event in responses:
        event_counts[event] += 1
        if event == COMPLETED:
            completed_by_course[course].add(impression_id)

    counts = {}
    for course, impressions_set in course_impressions.items():
        counts[course] = {
            "exposures": len(impressions_set),
            "completions": len(completed_by_course.get(course, set()) & impressions_set),
        }
    for course, impressions_set in completed_by_course.items():
        if course not in counts:
            counts[course] = {"exposures": 0, "completions": len(impressions_set)}
    return counts, dict(event_counts)


def merge_course_counts(parts):
    """Merge per-chunk counts.  Chunks partition impressions, so sums are exact."""
    merged = defaultdict(lambda: {"exposures": 0, "completions": 0})
    for part in parts:
        for course, counts in part.items():
            merged[course]["exposures"] += counts["exposures"]
            merged[course]["completions"] += counts["completions"]
    return {course: dict(values) for course, values in merged.items()}


def _course_titles(db, generation):
    titles = {}
    for row in db.execute("SELECT document_id, body FROM release_documents WHERE generation=?",
                          (generation,)):
        try:
            body = load(row["body"])
        except BusinessError:
            continue
        if isinstance(body, dict) and isinstance(body.get("title"), str):
            titles[row["document_id"]] = body["title"]
    return titles


def _course_rows(counts, titles):
    rows = []
    for course_id in sorted(counts):
        exposures = counts[course_id]["exposures"]
        completions = counts[course_id]["completions"]
        rows.append({
            "course_id": course_id,
            "title": titles.get(course_id),
            "exposures": exposures,
            "completions": completions,
            "failures": exposures - completions,
            "completion_rate": round(completions / exposures, 6) if exposures else None,
        })
    return rows


def _load_generation_observations(db, generation):
    impression_rows = db.execute(
        "SELECT id, ids FROM impressions WHERE generation=? ORDER BY id", (generation,)).fetchall()
    impressions = []
    exposure_sets = {}
    for row in impression_rows:
        try:
            courses = load(row["ids"])
        except BusinessError as error:
            raise Conflict("Stored exposure snapshot is unreadable",
                           details={"generation": generation}) from error
        if (not isinstance(courses, list)
                or any(not isinstance(course, str) or not course.strip()
                       or len(course) > COURSE_ID_MAX or any(ord(ch) < 32 for ch in course)
                       for course in courses)):
            raise Conflict("Stored exposure snapshot failed validation",
                           details={"generation": generation, "impression": row["id"]})
        impressions.append((row["id"], courses))
        exposure_sets[row["id"]] = courses

    response_rows = db.execute(
        "SELECT r.impression, r.item, r.event FROM responses r "
        "JOIN impressions i ON i.id = r.impression "
        "WHERE i.generation=? ORDER BY r.impression, r.item, r.event", (generation,)).fetchall()
    responses = []
    raw_completed = 0
    for row in response_rows:
        impression_id, course, event = row["impression"], row["item"], row["event"]
        if event not in EVENTS:
            raise Conflict("Stored receipt has an unknown event", details={"event": event})
        if impression_id not in exposure_sets or course not in exposure_sets[impression_id]:
            raise Conflict("Stored receipt is not backed by its exposure", details={
                "generation": generation, "impression": impression_id, "course": course})
        responses.append((impression_id, course, event))
        if event == COMPLETED:
            raw_completed += 1
    return impressions, responses, raw_completed


def _batch_reports(db, generation):
    reports = []
    rows = db.execute(
        "SELECT batch_id, reported_completed, courses FROM batch_reports "
        "WHERE generation=? ORDER BY batch_id", (generation,)).fetchall()
    for row in rows:
        batch_id = row["batch_id"]
        try:
            declared_courses = load(row["courses"])
        except BusinessError:
            declared_courses = []
        actual_completed = None
        batch_course_count = None
        impression = db.execute("SELECT ids FROM impressions WHERE id=?", (batch_id,)).fetchone()
        if impression is not None:
            batch_courses = load(impression["ids"])
            batch_course_count = len(batch_courses)
            actual_completed = db.execute(
                "SELECT COUNT(*) FROM responses WHERE impression=? AND event=?",
                (batch_id, COMPLETED)).fetchone()[0]
        reported = row["reported_completed"]
        reports.append({
            "batch_id": batch_id,
            "reported_completed": reported,
            "declared_course_count": len(declared_courses) if isinstance(declared_courses, list) else None,
            "batch_course_count": batch_course_count,
            "actual_completed": actual_completed,
            "all_reported_complete": (reported == batch_course_count
                                      if reported is not None and batch_course_count is not None else None),
            "all_receipts_complete": (actual_completed == batch_course_count
                                      if actual_completed is not None and batch_course_count is not None else None),
        })
    return reports


def _python_course_counts(db, generation):
    """Strict row-by-row aggregation used as the JSON1 fallback / validator."""
    impressions, responses, raw_completed = _load_generation_observations(db, generation)
    counts, event_counts = aggregate_course_counts(impressions, responses)
    exposure_pairs = sum(len(courses_ids) for _, courses_ids in impressions)
    return counts, event_counts, raw_completed, exposure_pairs


_COURSE_AGGREGATE_SQL = """
WITH exp AS (
    SELECT i.id AS impression_id, je.value AS course_id
    FROM impressions AS i, json_each(i.ids) AS je
    WHERE i.generation = ?
),
done AS (
    SELECT r.impression AS impression_id, r.item AS course_id
    FROM responses AS r
    JOIN impressions AS i ON i.id = r.impression
    WHERE i.generation = ? AND r.event = 'completed'
)
SELECT e.course_id AS course_id,
       COUNT(DISTINCT e.impression_id) AS exposures,
       COUNT(DISTINCT d.impression_id) AS completions
FROM exp AS e
LEFT JOIN done AS d ON d.impression_id = e.impression_id AND d.course_id = e.course_id
GROUP BY e.course_id
"""

_INTEGRITY_SQL = """
SELECT
    (SELECT COUNT(*) FROM impressions WHERE generation = ?) AS impression_batches,
    (SELECT COALESCE(SUM(json_array_length(ids)), 0) FROM impressions WHERE generation = ?) AS exposure_pairs,
    (SELECT COUNT(*) FROM responses r JOIN impressions i ON i.id = r.impression
      WHERE i.generation = ? AND r.event = 'completed') AS raw_completed,
    (SELECT COUNT(*) FROM responses r JOIN impressions i ON i.id = r.impression
      WHERE i.generation = ? AND r.event = 'completed'
        AND NOT EXISTS (SELECT 1 FROM json_each(i.ids) AS je WHERE je.value = r.item)) AS orphan
"""


def ensure_projection(db):
    """Create the trigger-maintained per-generation course count projection.

    Triggers keep ``course_counts`` transactionally aligned with the raw
    ``impressions``/``responses`` rows on every write path (service replay,
    feedback and direct SQL).  The readback hot path is then a primary-key
    range scan instead of a full JSON explode.  A one-time backfill covers
    databases that already held observations before the projection existed.
    """
    db.execute(
        "CREATE TABLE IF NOT EXISTS course_counts ("
        "generation INTEGER NOT NULL, course_id TEXT NOT NULL, "
        "exposures INTEGER NOT NULL DEFAULT 0 CHECK(exposures >= 0), "
        "completions INTEGER NOT NULL DEFAULT 0 CHECK(completions >= 0), "
        "PRIMARY KEY (generation, course_id))")
    db.execute(
        "CREATE TRIGGER IF NOT EXISTS course_counts_impression_ai "
        "AFTER INSERT ON impressions "
        "BEGIN "
        "INSERT INTO course_counts(generation, course_id, exposures, completions) "
        "SELECT NEW.generation, je.value, 1, 0 FROM json_each(NEW.ids) AS je "
        "WHERE je.value IS NOT NULL "
        "ON CONFLICT(generation, course_id) DO UPDATE SET "
        "exposures = course_counts.exposures + 1; "
        "END")
    db.execute(
        "CREATE TRIGGER IF NOT EXISTS course_counts_response_ai "
        "AFTER INSERT ON responses "
        "WHEN NEW.event = 'completed' "
        "BEGIN "
        "INSERT INTO course_counts(generation, course_id, exposures, completions) "
        "SELECT i.generation, NEW.item, 0, 1 FROM impressions AS i "
        "WHERE i.id = NEW.impression "
        "ON CONFLICT(generation, course_id) DO UPDATE SET "
        "completions = course_counts.completions + 1; "
        "END")
    if db.execute("SELECT COUNT(*) FROM course_counts").fetchone()[0] == 0:
        db.execute(
            "INSERT INTO course_counts(generation, course_id, exposures, completions) "
            "SELECT e.generation, e.course_id, e.exposures, "
            "COALESCE(d.completions, 0) FROM ("
            "  SELECT i.generation AS generation, je.value AS course_id, "
            "         COUNT(DISTINCT i.id) AS exposures "
            "  FROM impressions AS i, json_each(i.ids) AS je "
            "  GROUP BY i.generation, je.value"
            ") AS e "
            "LEFT JOIN ("
            "  SELECT i.generation AS generation, r.item AS course_id, "
            "         COUNT(DISTINCT r.impression) AS completions "
            "  FROM responses AS r JOIN impressions AS i ON i.id = r.impression "
            "  WHERE r.event = 'completed' "
            "    AND EXISTS (SELECT 1 FROM json_each(i.ids) AS je WHERE je.value = r.item) "
            "  GROUP BY i.generation, r.item"
            ") AS d ON d.generation = e.generation AND d.course_id = e.course_id")


def _projected_counts(db, generation):
    rows = db.execute(
        "SELECT course_id, exposures, completions FROM course_counts "
        "WHERE generation=? ORDER BY course_id", (generation,)).fetchall()
    return {row["course_id"]: {"exposures": row["exposures"], "completions": row["completions"]}
            for row in rows}


def _load_readback_counts(db, generation):
    """Prefer the trigger projection; cross-check totals against raw rows and
    fall back to set-based aggregation when the projection is unavailable or
    drifted (e.g. a database opened before the triggers existed)."""
    try:
        counts = _projected_counts(db, generation)
        integrity = dict(db.execute(
            _INTEGRITY_SQL, (generation, generation, generation, generation)).fetchone())
        event_rows = db.execute(
            "SELECT r.event AS event, COUNT(*) AS total FROM responses r "
            "JOIN impressions i ON i.id=r.impression WHERE i.generation=? GROUP BY r.event",
            (generation,)).fetchall()
        event_counts = {row["event"]: row["total"] for row in event_rows}
        projected_exposures = sum(item["exposures"] for item in counts.values())
        projected_completions = sum(item["completions"] for item in counts.values())
        if (integrity["orphan"] == 0
                and projected_exposures == integrity["exposure_pairs"]
                and projected_completions == integrity["raw_completed"]):
            return counts, event_counts, integrity
    except sqlite3.OperationalError:
        pass
    return _sql_course_counts(db, generation)


def _sql_course_counts(db, generation):
    """Set-based aggregation over the raw tables (fast path for concurrent reads)."""
    try:
        aggregate_rows = db.execute(_COURSE_AGGREGATE_SQL, (generation, generation)).fetchall()
        integrity = db.execute(_INTEGRITY_SQL,
                               (generation, generation, generation, generation)).fetchone()
        event_rows = db.execute(
            "SELECT r.event AS event, COUNT(*) AS total FROM responses r "
            "JOIN impressions i ON i.id=r.impression WHERE i.generation=? GROUP BY r.event",
            (generation,)).fetchall()
    except sqlite3.OperationalError as error:
        if "json_each" not in str(error) and "json_" not in str(error):
            raise Conflict("Stored observations cannot be aggregated",
                           details={"generation": generation}) from error
        counts, event_counts, raw_completed, exposure_pairs = _python_course_counts(db, generation)
        return counts, event_counts, {
            "impression_batches": sum(1 for _ in db.execute(
                "SELECT 1 FROM impressions WHERE generation=?", (generation,))),
            "exposure_pairs": exposure_pairs, "raw_completed": raw_completed, "orphan": 0}

    counts = {row["course_id"]: {"exposures": row["exposures"], "completions": row["completions"]}
              for row in aggregate_rows}
    event_counts = {row["event"]: row["total"] for row in event_rows}
    return counts, event_counts, dict(integrity)


def readback(db, generation=None):
    """Full per-course readback for one pinned release generation."""
    generation = _generation_for(db, generation)
    counts, event_counts, integrity = _load_readback_counts(db, generation)
    courses = _course_rows(counts, _course_titles(db, generation))

    total_exposures = sum(item["exposures"] for item in courses)
    total_completions = sum(item["completions"] for item in courses)
    totals = {
        "courses": len(courses),
        "impression_batches": integrity["impression_batches"],
        "exposures": total_exposures,
        "completions": total_completions,
        "failures": total_exposures - total_completions,
        "completion_rate": round(total_completions / total_exposures, 6) if total_exposures else None,
        "receipts": sum(event_counts.values()),
        "events": dict(sorted(event_counts.items())),
    }
    reconciliation = {
        "ok": integrity["orphan"] == 0
        and total_exposures == integrity["exposure_pairs"]
        and total_completions == integrity["raw_completed"],
        "exposure_pairs": integrity["exposure_pairs"],
        "raw_completed_receipts": integrity["raw_completed"],
        "orphan_completed_receipts": integrity["orphan"],
        "counts_checksum": digest([[course_id, counts[course_id]["exposures"],
                                    counts[course_id]["completions"]]
                                   for course_id in sorted(counts)]),
        "note": "Per-course sums tie to impressions.ids and completed responses rows.",
    }
    return {
        "generation": generation,
        "courses": courses,
        "totals": totals,
        "reconciliation": reconciliation,
        "batch_reports": _batch_reports(db, generation),
    }


def readback_chunked(db, generation=None, chunk_size=64):
    """Keyset-paginate the generation's exposures and merge per-chunk counts.

    Each chunk is aggregated independently and the additive parts are merged;
    the resulting per-course rates are therefore identical to ``readback``.
    """
    generation = _generation_for(db, generation)
    chunk_size = integer(chunk_size, "chunk_size", 1, 10_000)
    merged = {}
    chunk_meta = []
    after_id = ""
    while True:
        rows = db.execute(
            "SELECT id, ids FROM impressions WHERE generation=? AND id>? ORDER BY id LIMIT ?",
            (generation, after_id, chunk_size)).fetchall()
        if not rows:
            break
        impression_ids = [row["id"] for row in rows]
        placeholders = ",".join("?" for _ in impression_ids)
        response_rows = db.execute(
            f"SELECT impression,item,event FROM responses WHERE impression IN ({placeholders}) "
            "ORDER BY impression,item,event", impression_ids).fetchall()
        impressions = [(row["id"], load(row["ids"])) for row in rows]
        responses = [(row["impression"], row["item"], row["event"]) for row in response_rows]
        counts, _ = aggregate_course_counts(impressions, responses)
        part = {course: dict(values) for course, values in counts.items()}
        for course, values in part.items():
            target = merged.setdefault(course, {"exposures": 0, "completions": 0})
            target["exposures"] += values["exposures"]
            target["completions"] += values["completions"]
        chunk_meta.append({"impressions": len(rows), "courses": len(counts)})
        after_id = rows[-1]["id"]
        if len(rows) < chunk_size:
            break

    courses = _course_rows(merged, _course_titles(db, generation))
    total_exposures = sum(item["exposures"] for item in courses)
    total_completions = sum(item["completions"] for item in courses)
    return {
        "generation": generation,
        "chunked": True,
        "chunk_size": chunk_size,
        "chunks": chunk_meta,
        "courses": courses,
        "totals": {
            "courses": len(courses),
            "impression_batches": sum(chunk["impressions"] for chunk in chunk_meta),
            "exposures": total_exposures,
            "completions": total_completions,
            "failures": total_exposures - total_completions,
            "completion_rate": round(total_completions / total_exposures, 6) if total_exposures else None,
        },
        "counts_checksum": digest([[course_id, merged[course_id]["exposures"],
                                    merged[course_id]["completions"]]
                                   for course_id in sorted(merged)]),
    }


def readback_view(db, params=None):
    params = object_or_empty(params)
    generation = params.get("generation")
    if generation is not None:
        generation = integer(generation, "generation", 1)
    chunk_size = params.get("chunk_size")
    if chunk_size is not None:
        return readback_chunked(db, generation, integer(chunk_size, "chunk_size", 1, 10_000))
    return readback(db, generation)


def wilson_lower(completions, exposures, confidence=DEFAULT_CONFIDENCE):
    """Lower Wilson score bound for a binomial completion rate."""
    if exposures <= 0:
        return None
    z = _Z_VALUES.get(round(float(confidence), 2), _Z_VALUES[DEFAULT_CONFIDENCE])
    p = completions / exposures
    z2 = z * z
    denominator = 1 + z2 / exposures
    center = (p + z2 / (2 * exposures)) / denominator
    margin = z * math.sqrt(p * (1 - p) / exposures + z2 / (4 * exposures * exposures)) / denominator
    return max(0.0, min(1.0, center - margin))


def _float_param(params, name, default, low, high):
    value = params.get(name, default)
    if type(value) is bool or not isinstance(value, (int, float)):
        raise BusinessError(f"{name} must be a number")
    value = float(value)
    if not math.isfinite(value) or not low <= value <= high:
        raise BusinessError(f"{name} must be between {low} and {high}")
    return value


def rank_courses(courses, *, min_exposures=DEFAULT_MIN_EXPOSURES,
                 prior_strength=DEFAULT_PRIOR_STRENGTH, prior_rate=None,
                 confidence=DEFAULT_CONFIDENCE, limit=None):
    """Rank courses for rework.

    The primary key is the completion rate after shrinking toward the global
    rate with ``prior_strength`` pseudo-observations: a 0/1 or 0/2 course is
    pulled toward the population and cannot outrank a well-sampled course with
    a genuinely low rate.  Wilson lower bound and larger sample size break
    ties in favour of courses whose poor completion is better evidenced.
    Courses below ``min_exposures`` are additionally isolated in ``watch``.
    """
    min_exposures = integer(min_exposures, "min_exposures", 0, 100_000)
    prior_strength = _float_param({"prior_strength": prior_strength}, "prior_strength",
                                 DEFAULT_PRIOR_STRENGTH, 0.0, 10_000.0)
    confidence = _float_param({"confidence": confidence}, "confidence",
                               DEFAULT_CONFIDENCE, 0.5, 0.999)
    if limit is not None:
        limit = integer(limit, "limit", 1, 500)

    total_exposures = sum(course["exposures"] for course in courses)
    total_completions = sum(course["completions"] for course in courses)
    if prior_rate is None:
        prior_rate = total_completions / total_exposures if total_exposures else 0.5
    prior_rate = min(1.0, max(0.0, float(prior_rate)))

    ranked = []
    for course in courses:
        exposures = course["exposures"]
        completions = course["completions"]
        raw_rate = completions / exposures if exposures else None
        shrunk = ((completions + prior_strength * prior_rate)
                  / (exposures + prior_strength)) if exposures + prior_strength > 0 else prior_rate
        lower = wilson_lower(completions, exposures, confidence) if exposures else None
        insufficient = exposures < min_exposures
        ranked.append({
            **course,
            "completion_rate": round(raw_rate, 6) if raw_rate is not None else None,
            "shrunk_rate": round(shrunk, 6),
            "wilson_lower": round(lower, 6) if lower is not None else None,
            "prior_rate": round(prior_rate, 6),
            "evidence": "insufficient" if insufficient else "adequate",
            "insufficient_evidence": insufficient,
            "_sort": (shrunk, lower if lower is not None else 1.0, -exposures,
                      raw_rate if raw_rate is not None else 1.0, course["course_id"]),
        })
    ranked.sort(key=lambda item: item["_sort"])
    for item in ranked:
        item.pop("_sort")

    queue = [item for item in ranked if not item["insufficient_evidence"]]
    watch = [item for item in ranked if item["insufficient_evidence"]]
    if limit is not None:
        queue = queue[:limit]
    # The counselor's rework list is the adequately evidenced queue.  The
    # single ``ranking`` view presents that queue first and the low-sample
    # watch tier afterwards, so a one-or-two-miss course can never occupy the
    # top of the overall ordering even if its raw rate is zero.
    ranking = queue + watch
    for position, item in enumerate(ranking, start=1):
        item["rank"] = position
    return {
        "ranking": ranking,
        "queue": queue,
        "watch": watch,
        "rule": {
            "method": "empirical-prior-shrinkage-then-wilson",
            "order": "adequate tier first; shrunk_rate asc, wilson_lower asc, "
                     "exposures desc, rate asc, course_id asc within tier",
            "min_exposures": min_exposures,
            "prior_strength": prior_strength,
            "prior_rate": round(prior_rate, 6),
            "confidence": confidence,
        },
    }


def object_or_empty(params):
    if params is None:
        return {}
    if type(params) is not dict:
        raise BusinessError("readback parameters must be an object")
    return params


def rework_report(db, params=None):
    params = object_or_empty(params)
    generation = params.get("generation")
    if generation is not None:
        generation = integer(generation, "generation", 1)
    report = readback(db, generation)
    ranking = rank_courses(
        report["courses"],
        min_exposures=params.get("min_exposures", DEFAULT_MIN_EXPOSURES),
        prior_strength=params.get("prior_strength", DEFAULT_PRIOR_STRENGTH),
        prior_rate=params.get("prior_rate"),
        confidence=params.get("confidence", DEFAULT_CONFIDENCE),
        limit=params.get("limit"),
    )
    return {**report, **ranking}


# ---------------------------------------------------------------------------
# Deterministic replay scenario used by the acceptance benchmark and tests.
# ---------------------------------------------------------------------------

SCENARIO_COURSES = [f"RW-{index:02d}" for index in range(1, 11)]

# Final per-course (exposures, completions).  RW-03 is the well-sampled,
# genuinely low-completion rework target; RW-09/RW-10 are the tiny samples
# that must not jump to the top.
SCENARIO_TARGETS = {
    "RW-01": (600, 594),
    "RW-02": (520, 156),
    "RW-03": (480, 96),
    "RW-04": (420, 84),
    "RW-05": (380, 114),
    "RW-06": (300, 60),
    "RW-07": (260, 78),
    "RW-08": (120, 24),
    "RW-09": (2, 0),
    "RW-10": (1, 0),
}
SCENARIO_TOTAL_RECORDS = 5_000
SCENARIO_REPORT = {
    "type": "batch_report",
    "batch_id": "BATCH-SEARCH-1",
    "courses": list(SCENARIO_COURSES),
    "reported_completed": len(SCENARIO_COURSES),
    "note": "整批视图上报十门课全部完成，逐课完成回执只有一门",
}


def build_scenario(total_records=SCENARIO_TOTAL_RECORDS):
    """Build a deterministic 5,000-record exposure/receipt stream.

    The opening search batch exposes all ten courses at once; its raw
    per-course completion receipts cover exactly RW-01 (one in ten).  The
    remaining records grow every course to its planned sample size and pad
    with non-completion ``selected`` receipts so the stream has exactly
    ``total_records`` rows.
    """
    total_records = integer(total_records, "total_records", 4_281, 20_000)
    records = [dict(SCENARIO_REPORT)]
    # The one search that brings out all ten courses.
    records.append({"type": "exposure", "exposure_id": "BATCH-SEARCH-1",
                   "actor": "coach-morning", "courses": list(SCENARIO_COURSES)})
    records.append({"type": "receipt", "exposure_id": "BATCH-SEARCH-1",
                   "course_id": "RW-01", "event": COMPLETED,
                   "receipt_id": "RCP-STORY-01"})

    pairs = [("BATCH-SEARCH-1", course) for course in SCENARIO_COURSES]
    for course_id in SCENARIO_COURSES:
        final_exposures, final_completions = SCENARIO_TARGETS[course_id]
        extra_exposures = final_exposures - 1  # the story batch already exposed it once
        extra_completions = final_completions - (1 if course_id == "RW-01" else 0)
        for index in range(extra_exposures):
            exposure_id = f"EXP-{course_id}-{index:04d}"
            records.append({"type": "exposure", "exposure_id": exposure_id,
                           "courses": [course_id]})
            pairs.append((exposure_id, course_id))
            if index < extra_completions:
                records.append({"type": "receipt", "exposure_id": exposure_id,
                                "course_id": course_id, "event": COMPLETED,
                                "receipt_id": f"RCP-{course_id}-{index:04d}"})

    core_records = len(records)
    noise_count = total_records - core_records
    if noise_count < 0:
        raise BusinessError("Scenario plan already exceeds the requested record count")
    rng = random.Random(20261209)
    noise_pairs = rng.sample(pairs, min(noise_count, len(pairs)))
    for index, (exposure_id, course_id) in enumerate(noise_pairs):
        records.append({"type": "receipt", "exposure_id": exposure_id,
                        "course_id": course_id, "event": "selected",
                        "receipt_id": f"RCP-NOISE-{index:04d}"})
    if len(records) != total_records:
        raise BusinessError("Scenario generation did not reach the requested record count")

    expected = {
        "records": total_records,
        "courses": {course_id: {"exposures": values[0], "completions": values[1]}
                    for course_id, values in SCENARIO_TARGETS.items()},
        "exposure_pairs": sum(values[0] for values in SCENARIO_TARGETS.values()),
        "completed_receipts": sum(values[1] for values in SCENARIO_TARGETS.values()),
        "story_batch": {"batch_id": "BATCH-SEARCH-1", "courses": 10,
                        "completed_in_batch": 1, "reported_completed": 10},
        "top_rework_course": "RW-03",
        "low_sample_courses": ["RW-09", "RW-10"],
    }
    return {"records": records, "expected": expected}


# Semantic aliases for callers that prefer the task vocabulary.
course_readback = readback
readback_courses = readback
completion_readback = readback
replay_batch = replay_records
ingest_replay = replay_records
rank_rework = rework_report
rework_queue_report = rework_report
