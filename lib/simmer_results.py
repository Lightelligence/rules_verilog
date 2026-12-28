#!/usr/bin/env python
"""Local simmer result history helpers."""

import datetime
import json
import math
import os
import sys
import uuid
from contextlib import contextmanager

from lib import simmer_state

RESULTS_DIRECTORY = ".simmer"
RESULTS_FILENAME = "results.json"
LEGACY_RESULTS_FILENAME = ".simmer_results.json"
SCHEMA_VERSION = 5
MAX_RUNS = 100
HISTORY_SEPARATOR = "-" * 64
COLOR_GREEN = "\033[0;32m"
COLOR_RED = "\033[0;31m"
COLOR_YELLOW = "\033[0;33m"
COLOR_NC = "\033[0m"


def results_path(project_dir):
    return os.path.join(project_dir, RESULTS_DIRECTORY, RESULTS_FILENAME)


def legacy_results_path(project_dir):
    return os.path.join(project_dir, LEGACY_RESULTS_FILENAME)


def format_command(argv):
    return simmer_state.format_command(argv)


def _timestamp():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _run_id():
    return uuid.uuid4().hex


def _duration_seconds(value):
    if value is None:
        return None
    try:
        duration = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(duration) or duration < 0:
        return None
    return round(duration, 3)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _records(value):
    if not isinstance(value, list):
        return []
    return [record for record in value if isinstance(record, dict)]


def _safe_int(value, default=0):
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_text(value):
    return value if isinstance(value, str) else ""


def _job_time_interval(job, stopped_at=None):
    started_at = getattr(job, "job_start_time", None)
    finished_at = getattr(job, "job_stop_time", None) or stopped_at
    if started_at is None or finished_at is None:
        return None
    try:
        started_at_s = started_at.timestamp()
        finished_at_s = finished_at.timestamp()
    except (AttributeError, OSError, OverflowError, ValueError):
        return None
    if finished_at_s < started_at_s:
        return None
    return started_at_s, finished_at_s


def _record_job_interval(record, job, stopped_at=None):
    interval = _job_time_interval(job, stopped_at=stopped_at)
    if interval is not None:
        record["_elapsed_interval_s"] = list(interval)


def _job_duration_seconds(job, status, stopped_at=None):
    """Return a job's wall duration, recovering an interrupted live interval."""
    duration = _duration_seconds(getattr(job, "duration_s", None))
    if status != "INTERRUPTED":
        return duration
    if duration is not None and duration > 0:
        return duration

    interval = _job_time_interval(job, stopped_at=stopped_at)
    if interval is not None:
        return _duration_seconds(interval[1] - interval[0])
    # Job.duration_s is 0 when a job has no stop time.  Without a start time
    # there is no observed wall interval, so retain that fact as unknown.
    return None if duration == 0 else duration


def _consume_elapsed_time(records):
    intervals = []
    for record in records:
        interval = record.pop("_elapsed_interval_s", None)
        if not isinstance(interval, list) or len(interval) != 2:
            continue
        start, stop = interval
        if not all(isinstance(value, (int, float)) and math.isfinite(value) for value in interval):
            continue
        if stop >= start:
            intervals.append((start, stop))
    if not intervals:
        return None

    intervals.sort()
    elapsed_s = 0.0
    current_start, current_stop = intervals[0]
    for start, stop in intervals[1:]:
        if start <= current_stop:
            current_stop = max(current_stop, stop)
            continue
        elapsed_s += current_stop - current_start
        current_start, current_stop = start, stop
    elapsed_s += current_stop - current_start
    return round(elapsed_s, 3)


def _finalize_timing(run):
    timing = run.setdefault("timing", {})
    compile_elapsed_s = _consume_elapsed_time(run.get("compile", []))
    tests = run.get("tests", [])
    started_tests = [test for test in tests if test.get("simulation_started", True)]
    for test in tests:
        if not test.get("simulation_started", True):
            test.pop("_elapsed_interval_s", None)
    simulate_elapsed_s = _consume_elapsed_time(started_tests)
    if compile_elapsed_s is not None:
        timing["compile_elapsed_s"] = compile_elapsed_s
    else:
        timing.setdefault("compile_elapsed_s", None)
    if simulate_elapsed_s is not None:
        timing["simulate_elapsed_s"] = simulate_elapsed_s
    else:
        timing.setdefault("simulate_elapsed_s", None)

    compile_records = run.get("compile", [])
    cache_reused = bool(compile_records) and all(
        bool(record.get("metrics", {}).get("compile_cache_hit")) for record in compile_records)
    timing["compile_reused"] = bool(timing.get("compile_reused") or cache_reused)


def _collect_benches(run):
    stored_benches = run.get("benches", [])
    benches = set(bench for bench in stored_benches
                  if isinstance(bench, str)) if isinstance(stored_benches, list) else set()
    for record in _records(run.get("compile")) + _records(run.get("tests")):
        bench = record.get("bench")
        if isinstance(bench, str) and bench:
            benches.add(bench)
    return sorted(benches)


@contextmanager
def _store_lock(path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".lock", "a+b") as lock:
        if os.name == "nt":
            import msvcrt
            lock.seek(0, os.SEEK_END)
            if lock.tell() == 0:
                lock.write(b"\0")
                lock.flush()
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_UN)


def create_run(argv, rcfg, planned_tests, run_context=None):
    options = getattr(rcfg, "options", None)
    run_context = run_context or {}
    lsf = run_context.get("lsf") or simmer_state.capture_lsf_context()
    return {
        "run_id": run_context.get("run_id") or _run_id(),
        "started_at": run_context.get("started_at") or _timestamp(),
        "finished_at": None,
        "command": run_context.get("command") or simmer_state.format_submission_command(argv, lsf=lsf),
        "argv": list(argv),
        "lsf": lsf,
        "project_dir": rcfg.proj_dir,
        "regression_dir": rcfg.regression_dir,
        "planned_tests": planned_tests,
        "status": "RUNNING",
        "regression_log": None,
        "summary": {
            "passed": 0,
            "failed": 0,
            "interrupted": 0,
            "skipped": 0,
            "total": planned_tests,
        },
        "compile": [],
        "tests": [],
        "benches": [],
        "launch_failures": [],
        "timing": {
            "compile_elapsed_s": None,
            "simulate_elapsed_s": None,
            "compile_reused": bool(getattr(options, "no_compile", False)),
        },
    }


def _upsert_by_key(items, key, value):
    for index, item in enumerate(items):
        if item.get(key) == value.get(key):
            items[index] = value
            return
    items.append(value)


class _TestRecords(list):
    """Ordered, JSON-compatible records with an in-memory lookup index."""

    def __init__(self, records=()):
        super().__init__(records)
        self._index = None

    @staticmethod
    def _key(record):
        return record.get("target"), record.get("iteration"), record.get("seed")

    def upsert(self, record):
        if self._index is None:
            self._index = {}
            for position, existing in enumerate(self):
                # Keep first-match behavior for pre-existing duplicate keys.
                self._index.setdefault(self._key(existing), position)
        key = self._key(record)
        position = self._index.get(key)
        if position is None:
            self._index[key] = len(self)
            super().append(record)
        else:
            super().__setitem__(position, record)

    # Ordinary list edits invalidate positions. Upsert maintains the index
    # directly; JSON serialization still sees only the ordered records.
    def __setitem__(self, key, value):
        self._index = None
        return super().__setitem__(key, value)

    def __delitem__(self, key):
        self._index = None
        return super().__delitem__(key)

    def append(self, value):
        self._index = None
        return super().append(value)

    def extend(self, values):
        self._index = None
        return super().extend(values)

    def insert(self, position, value):
        self._index = None
        return super().insert(position, value)

    def pop(self, position=-1):
        self._index = None
        return super().pop(position)

    def remove(self, value):
        self._index = None
        return super().remove(value)

    def clear(self):
        self._index = None
        return super().clear()

    def reverse(self):
        self._index = None
        return super().reverse()

    def sort(self, *args, **kwargs):
        self._index = None
        return super().sort(*args, **kwargs)

    def __iadd__(self, values):
        self._index = None
        return super().__iadd__(values)

    def __imul__(self, count):
        self._index = None
        return super().__imul__(count)


def record_compile_job(run, vcomp_job, status=None):
    if run is None:
        return
    job_status = getattr(vcomp_job, "jobstatus", None)
    record_status = status or getattr(job_status, "name", job_status)
    stopped_at = None
    if record_status == "INTERRUPTED" and getattr(vcomp_job, "job_stop_time", None) is None:
        stopped_at = datetime.datetime.now()
    compile_record = {
        "bench": vcomp_job.name,
        "vcomp_target": vcomp_job.bazel_vcomp_target,
        "status": record_status,
        "compile_dir": vcomp_job.job_dir,
        "cmp_log": vcomp_job.log_path,
        "duration_s": _job_duration_seconds(vcomp_job, record_status, stopped_at=stopped_at),
        "metrics": getattr(vcomp_job, "compile_metrics", {}),
        "error_message": getattr(vcomp_job, "error_message", None),
    }
    _record_job_interval(compile_record, vcomp_job, stopped_at=stopped_at)
    # Key by compile directory: analog variants of one bench share vcomp_target
    # but compile into distinct libraries and must not overwrite each other.
    _upsert_by_key(run["compile"], "compile_dir", compile_record)


def record_test_job(run, test_job, waves_script=None, waves_path=None, status=None, simulation_started=None):
    if run is None:
        return
    job_status = getattr(test_job, "jobstatus", None)
    record_status = status or getattr(job_status, "name", job_status)
    stopped_at = None
    if record_status == "INTERRUPTED" and getattr(test_job, "job_stop_time", None) is None:
        stopped_at = datetime.datetime.now()
    waves_enabled = test_job.rcfg.options.waves is not None and (not getattr(
        test_job.rcfg.options, "checkpoint", None) or bool(getattr(test_job.rcfg.options, "checkpoint_probes", None)))
    waves = {"enabled": waves_enabled}
    if waves_enabled:
        if waves_script is None:
            waves_script = getattr(test_job, "run_wave_script_path", None)
        if waves_path is None:
            waves_path = getattr(test_job, "wave_artifact_path", None)
        waves.update({
            "path": waves_path,
            "run_script": waves_script,
            "exists": bool(waves_path and os.path.exists(waves_path)),
        })

    wall_duration_s = _job_duration_seconds(test_job, record_status, stopped_at=stopped_at)
    simulation_duration_s = getattr(test_job, "simulation_duration_s", None)
    if simulation_started is None:
        simulation_started = simulation_duration_s is not None
    test_record = {
        "bench": test_job.vcomper.name,
        "test": test_job.name,
        "target": test_job.target,
        "vcomp_target": test_job.vcomper.bazel_vcomp_target,
        "iteration": test_job.iteration,
        "seed": getattr(test_job, "seed", None),
        "status": record_status,
        "simulation_started": bool(simulation_started),
        "duration_s": _duration_seconds(simulation_duration_s),
        "wall_duration_s": wall_duration_s,
        "compile_dir": test_job.vcomper.job_dir,
        "sim_dir": test_job.job_dir,
        "stdout_log": getattr(test_job, "_log_path", None),
        "cmp_log": test_job.vcomper.log_path,
        "waves": waves,
        "error_message": getattr(test_job, "error_message", None),
    }
    _record_job_interval(test_record, test_job, stopped_at=stopped_at)
    records = run["tests"]
    if not isinstance(records, _TestRecords):
        records = run["tests"] = _TestRecords(records)
    records.upsert(test_record)


def finalize_run(run, regression_log_path=None, backend_finalize_failed=False, coverage_merge_failed=False):
    if run is None:
        return
    run["finished_at"] = _timestamp()
    run["regression_log"] = regression_log_path
    run["finalization"] = {
        "coverage_merge_failed": bool(coverage_merge_failed),
        "other_failed": bool(backend_finalize_failed),
    }

    tests = run.get("tests", [])
    planned_tests = int(run.get("planned_tests") or len(tests))
    passed = sum(1 for test in tests if test.get("status") == "PASSED")
    failed = sum(1 for test in tests if test.get("status") == "FAILED")
    interrupted = sum(1 for test in tests if test.get("status") == "INTERRUPTED")
    skipped = max(0, planned_tests - len(tests))

    run["summary"] = {
        "passed": passed,
        "failed": failed,
        "interrupted": interrupted,
        "skipped": skipped,
        "total": planned_tests,
    }
    _finalize_timing(run)
    run["benches"] = _collect_benches(run)

    if backend_finalize_failed or coverage_merge_failed:
        run["status"] = "FAILED"
        return

    if tests:
        if failed:
            run["status"] = "FAILED"
        elif interrupted:
            run["status"] = "INTERRUPTED"
        elif skipped:
            run["status"] = "PARTIAL"
        else:
            run["status"] = "PASSED"
        return

    if any(item.get("status") == "FAILED" for item in run.get("compile", [])):
        run["status"] = "COMPILE_FAILED"
    elif run.get("launch_failures"):
        run["status"] = "FAILED"
    else:
        run["status"] = "NO_SIM_RUN"


def _empty_store():
    return {
        "schema_version": SCHEMA_VERSION,
        "last_run": None,
        "runs": [],
    }


def _read_store(path):
    if not os.path.exists(path):
        return _empty_store()
    with open(path, "r", encoding="utf-8") as filep:
        store = json.load(filep)
    runs = store.get("runs", []) if isinstance(store, dict) else None
    if not isinstance(runs, list) or any(not isinstance(run, dict) for run in runs):
        raise ValueError("Invalid simmer history structure in {}".format(path))
    store.setdefault("schema_version", SCHEMA_VERSION)
    store.setdefault("last_run", None)
    store.setdefault("runs", [])
    return store


def _write_store(path, store):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temp_path = "{}.{}.{}.tmp".format(path, os.getpid(), uuid.uuid4().hex)
    try:
        with open(temp_path, "w", encoding="utf-8") as filep:
            json.dump(store, filep, indent=2)
            filep.write("\n")
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def _quarantine_store(path):
    corrupt_path = "{}.corrupt.{}".format(path, datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
    os.replace(path, corrupt_path)
    print("Warning: moved invalid simmer history to {}".format(corrupt_path), file=sys.stderr)
    return corrupt_path


def _merge_stores(legacy_store, current_store, max_runs=MAX_RUNS):
    merged_runs = []
    run_positions = {}
    for run in legacy_store.get("runs", []) + current_store.get("runs", []):
        run_id = _safe_text(run.get("run_id"))
        if run_id and run_id in run_positions:
            merged_runs[run_positions[run_id]] = run
            continue
        if run_id:
            run_positions[run_id] = len(merged_runs)
        merged_runs.append(run)
    merged_runs = [
        run for _, run in sorted(
            enumerate(merged_runs),
            key=lambda item: (
                _safe_text(item[1].get("finished_at")) or _safe_text(item[1].get("started_at")),
                item[0],
            ),
        )
    ][-max_runs:]
    return {
        "schema_version": SCHEMA_VERSION,
        "last_run": merged_runs[-1] if merged_runs else None,
        "runs": merged_runs,
    }


def _migrate_legacy_store_locked(project_dir, path):
    legacy_path = legacy_results_path(project_dir)
    if not os.path.exists(legacy_path):
        return
    with _store_lock(legacy_path):
        if not os.path.exists(legacy_path):
            return
        try:
            legacy_store = _read_store(legacy_path)
        except (json.JSONDecodeError, ValueError):
            _quarantine_store(legacy_path)
            return
        current_store = _read_store(path)
        _write_store(path, _merge_stores(legacy_store, current_store))
        try:
            os.remove(legacy_path)
        except OSError:
            return
    try:
        os.remove(legacy_path + ".lock")
    except OSError:
        pass


def _load_store_locked(project_dir, path):
    _migrate_legacy_store_locked(project_dir, path)
    return _read_store(path)


def load_store(project_dir):
    path = results_path(project_dir)
    if not os.path.exists(path) and not os.path.exists(legacy_results_path(project_dir)):
        return _empty_store()
    with _store_lock(path):
        return _load_store_locked(project_dir, path)


def should_save_run(run):
    """Return whether at least one simulation produced a result record."""
    return bool(run and any(test.get("simulation_started", True) for test in run.get("tests", [])))


def save_run(project_dir, run, max_runs=MAX_RUNS):
    if not should_save_run(run):
        return False
    stored_run = dict(run)
    if int(run.get("planned_tests") or len(run["tests"])) > 1 and len(run["tests"]) > 1:
        representative = next(
            (test for test in run["tests"] if test.get("status") == "FAILED"),
            next((test for test in run["tests"] if test.get("status") == "INTERRUPTED"), run["tests"][0]),
        )
        stored_run["tests"] = [representative]
    path = results_path(project_dir)
    with _store_lock(path):
        try:
            store = _load_store_locked(project_dir, path)
        except (json.JSONDecodeError, ValueError):
            _quarantine_store(path)
            store = _load_store_locked(project_dir, path)
        runs = [item for item in store.get("runs", []) if item.get("run_id") != stored_run.get("run_id")]
        runs.append(stored_run)
        store = {
            "schema_version": SCHEMA_VERSION,
            "last_run": stored_run,
            "runs": runs[-max_runs:],
        }
        _write_store(path, store)
    return True


def _select_compile_log(run):
    tests = _records(run.get("tests"))
    failed_tests = [test for test in tests if test.get("status") == "FAILED"]
    if failed_tests and failed_tests[0].get("cmp_log"):
        return failed_tests[0]["cmp_log"]
    if tests and tests[0].get("cmp_log"):
        return tests[0]["cmp_log"]
    compile_records = _records(run.get("compile"))
    if compile_records:
        return compile_records[0].get("cmp_log") or "-"
    return "-"


def _select_result_log(run):
    tests = _records(run.get("tests"))
    if not tests:
        return "-"
    if _safe_int(run.get("planned_tests"), len(tests)) > 1:
        return run.get("regression_log") or "-"
    return tests[0].get("stdout_log") or "-"


def _select_waves_script(run):
    tests = _records(run.get("tests"))
    if _safe_int(run.get("planned_tests"), len(tests)) != 1 or not tests:
        return None
    waves = _mapping(tests[0].get("waves"))
    return waves.get("run_script") if waves.get("enabled") else "-"


def _color_word(word, color, use_color):
    if not use_color:
        return word
    return "{}{}{}".format(color, word, COLOR_NC)


def _format_test_summary(run, use_color=False):
    summary = _mapping(run.get("summary"))
    passed = max(0, _safe_int(summary.get("passed")))
    failed = max(0, _safe_int(summary.get("failed")))
    interrupted = max(0, _safe_int(summary.get("interrupted")))
    skipped = max(0, _safe_int(summary.get("skipped")))
    total = max(0, _safe_int(summary.get("total"), _safe_int(run.get("planned_tests"))))
    if total <= 1:
        return None

    passed_text = _color_word("passed", COLOR_GREEN, use_color)
    details = ["{} {}".format(passed, passed_text)]
    if failed:
        failed_text = _color_word("failed", COLOR_RED, use_color)
        details.append("{} {}".format(failed, failed_text))
    if interrupted:
        interrupted_text = _color_word("interrupted", COLOR_YELLOW, use_color)
        details.append("{} {}".format(interrupted, interrupted_text))
    if skipped:
        details.append("{} skipped".format(skipped))
    return "[tests: {}]".format(" | ".join(details))


def _resolve_use_color(use_color):
    if use_color is None:
        return sys.stdout.isatty()
    return use_color


def _color_status(status, use_color):
    if not use_color:
        return status
    if status == "PASSED":
        return "{}{}{}".format(COLOR_GREEN, status, COLOR_NC)
    if status == "FAILED":
        return "{}{}{}".format(COLOR_RED, status, COLOR_NC)
    if status == "PARTIAL":
        return "{}{}{}".format(COLOR_YELLOW, status, COLOR_NC)
    return status


def _format_duration(duration_s):
    duration_s = _duration_seconds(duration_s)
    if duration_s is None:
        return "-"
    total_seconds = int(duration_s)
    hours = total_seconds // 3600
    minutes = (total_seconds % 3600) // 60
    seconds = total_seconds % 60
    return "{:02d}:{:02d}:{:02d}".format(hours, minutes, seconds)


def _format_timing(run):
    timing = _mapping(run.get("timing"))
    if timing.get("compile_reused"):
        compile_duration = "reused"
    else:
        compile_duration = _format_duration(timing.get("compile_elapsed_s"))
    simulate_duration = _format_duration(timing.get("simulate_elapsed_s"))
    return "[compile {} | simulate {}]".format(compile_duration, simulate_duration)


def _summary_count(value):
    value = _safe_int(value, None)
    if value is None:
        return None
    return max(0, value)


def _summary_text(value, default="-"):
    if value is None:
        return default
    try:
        text = str(value)
    except Exception:
        return default
    text = text.replace("\r", " ").replace("\n", " ").strip()
    return text or default


def _summary_duration(value):
    if isinstance(value, bool):
        return "-"
    return _format_duration(value)


def _summary_record_duration(record, key, allow_interval=True):
    value = record.get(key)
    if value is not None or not allow_interval:
        return value
    interval = record.get("_elapsed_interval_s")
    if not isinstance(interval, list) or len(interval) != 2:
        return None
    start, stop = interval
    if not all(
            isinstance(item, (int, float)) and not isinstance(item, bool) and math.isfinite(item) for item in interval):
        return None
    return stop - start if stop >= start else None


def _summary_status(record):
    status = _summary_text(record.get("status"), "").upper()
    return status


def _summary_test_counts(run, records):
    summary = _mapping(run.get("summary"))
    status_counts = {
        "passed": sum(1 for record in records if _summary_status(record) == "PASSED"),
        "failed": sum(1 for record in records if _summary_status(record) == "FAILED"),
        "interrupted": sum(1 for record in records if _summary_status(record) == "INTERRUPTED"),
    }
    total = _summary_count(summary.get("total"))
    if total is None:
        total = _summary_count(run.get("planned_tests"))
    if total is None:
        total = len(records)

    counts = {}
    for key in ("passed", "failed", "interrupted"):
        counts[key] = _summary_count(summary.get(key))
        if counts[key] is None:
            counts[key] = status_counts[key]
    not_run = _summary_count(summary.get("skipped"))
    if not_run is None:
        not_run = max(0, total - sum(counts.values()))
    return total, counts["passed"], counts["failed"], counts["interrupted"], not_run


def _summary_test_line(record):
    status = _summary_status(record) or "-"
    bench = _summary_text(record.get("bench"))
    test = _summary_text(record.get("test"))
    iteration = _summary_text(record.get("iteration"))
    seed = _summary_text(record.get("seed"))
    wall = _summary_duration(_summary_record_duration(record, "wall_duration_s"))
    if record.get("simulation_started") is False:
        simulated = "-"
    else:
        simulated = _summary_duration(_summary_record_duration(record, "duration_s", allow_interval=False))
    return "  {} {}:{} iteration={} seed={} wall={} sim={}".format(
        status,
        bench,
        test,
        iteration,
        seed,
        wall,
        simulated,
    )


def _summary_test_artifacts(record):
    lines = [
        "    stdout log: {}".format(_summary_text(record.get("stdout_log"))),
        "    cmp log: {}".format(_summary_text(record.get("cmp_log"))),
    ]
    waves = _mapping(record.get("waves"))
    if waves.get("enabled"):
        lines.append("    waves: path={} run_script={} (integrity unverified)".format(
            _summary_text(waves.get("path")),
            _summary_text(waves.get("run_script")),
        ))
    error_message = _summary_text(record.get("error_message"), "")
    if error_message:
        lines.append("    error: {}".format(error_message))
    return lines


def _summary_compile_line(record):
    status = _summary_status(record) or "-"
    bench = _summary_text(record.get("bench"))
    target = _summary_text(record.get("vcomp_target"))
    elapsed = _summary_duration(_summary_record_duration(record, "duration_s"))
    return "  {} bench={} target={} elapsed={}".format(status, bench, target, elapsed)


def format_interrupted_summary(run, reason="SIGINT", shutdown_complete=True):
    """Format a no-I/O snapshot for a run interrupted during execution."""
    known_run = isinstance(run, dict)
    if not known_run:
        run = {}
    tests = _records(run.get("tests"))
    compile_records = _records(run.get("compile"))

    reason_text = _summary_text(reason)
    lines = ["Interrupted run summary", "reason: {}".format(reason_text)]
    if shutdown_complete:
        lines.append("shutdown: complete")
    else:
        lines.append("WARNING: shutdown incomplete; some jobs may still be running or resources may remain active.")

    if known_run:
        total, passed, failed, interrupted, not_run = _summary_test_counts(run, tests)
        counts_text = "total={} passed={} failed={} interrupted={} not-run={}".format(
            total,
            passed,
            failed,
            interrupted,
            not_run,
        )
    else:
        counts_text = "total=- passed=- failed=- interrupted=- not-run=-"
    lines.append("tests: {}".format(counts_text))

    detail_tests = [record for record in tests if _summary_status(record) in ("INTERRUPTED", "FAILED")]
    if detail_tests:
        lines.append("test details:")
        for record in detail_tests:
            lines.append(_summary_test_line(record))
            lines.extend(_summary_test_artifacts(record))

    detail_compile = [record for record in compile_records if _summary_status(record) in ("INTERRUPTED", "FAILED")]
    if detail_compile:
        lines.append("compile details:")
        for record in detail_compile:
            lines.append(_summary_compile_line(record))
            lines.append("    cmp log: {}".format(_summary_text(record.get("cmp_log"))))
            error_message = _summary_text(record.get("error_message"), "")
            if error_message:
                lines.append("    error: {}".format(error_message))

    if known_run:
        regression_log = _summary_text(run.get("regression_log"), "")
        if regression_log:
            lines.append("regression log: {}".format(regression_log))
    return "\n".join(lines)


def _is_failed_history_run(run):
    return (run.get("status") in ("FAILED", "COMPILE_FAILED")
            or _safe_int(_mapping(run.get("summary")).get("failed")) > 0)


def _filter_history_runs(runs, bench=None, failed_only=False):
    filtered = []
    for run in runs:
        if bench is not None and bench not in _collect_benches(run):
            continue
        if failed_only and not _is_failed_history_run(run):
            continue
        filtered.append(run)
    return filtered


def format_history(project_dir, count, use_color=None, bench=None, failed_only=False):
    use_color = _resolve_use_color(use_color)
    try:
        store = load_store(project_dir)
    except (OSError, ValueError) as exc:
        return "Unable to read simmer history: {}".format(exc)
    runs = store.get("runs", [])
    if not runs:
        return "No simmer history found."
    runs = _filter_history_runs(runs, bench=bench, failed_only=failed_only)
    if not runs:
        return "No matching simmer history found."

    entries = []
    recent_runs = runs[-count:]
    for index, run in zip(range(len(recent_runs), 0, -1), recent_runs):
        lines = []
        heading = [
            "[{}] {}".format(index,
                             run.get("finished_at") or run.get("started_at") or "-"),
            _color_status(run.get("status", "-"), use_color),
        ]
        test_summary = _format_test_summary(run, use_color=use_color)
        if test_summary is not None:
            heading.append(test_summary)
        heading.append(_format_timing(run))
        lines.append("  ".join(heading))
        lines.append("cmd:     {}".format(run.get("command") or "-"))
        lsf_summary = simmer_state.format_lsf_summary(run.get("lsf"))
        if lsf_summary:
            lines.append("lsf:     {}".format(lsf_summary))
        lines.append("compile: {}".format(_select_compile_log(run)))
        lines.append("result:  {}".format(_select_result_log(run)))
        waves_script = _select_waves_script(run)
        if waves_script is not None:
            lines.append("waves:   {}".format(waves_script or "-"))
        entries.append("\n".join(lines))
    return "\n\n{}\n\n".format(HISTORY_SEPARATOR).join(entries)


def print_history(project_dir, count, use_color=None, bench=None, failed_only=False):
    print(format_history(project_dir, count, use_color=use_color, bench=bench, failed_only=failed_only))
