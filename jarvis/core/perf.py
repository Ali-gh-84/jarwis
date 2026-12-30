"""Per-request performance profiling (Phase 3).

Every incoming request gets a correlation id (the existing ``request_id``) and a
``RequestProfiler`` that accumulates high-resolution (``time.perf_counter``) stage
timings and a few non-sensitive facts (route, model name, number of tool schemas,
number of model round trips, tool names, model loaded state, success/timeout).

Design rules:

* The profiler never stores message contents, typed text, contact names, passwords,
  cookies or tokens. Only whitelisted fact keys can be recorded.
* Timing calls are cheap (one ``perf_counter`` per stage) and never raise.
* A single ``performance`` JSONL event is written at the end of a request when
  ``JARVIS_ENABLE_PERFORMANCE_LOGGING`` is enabled.
* ``summarize_records`` turns the logged events into p50/p95/average/max latency and
  per-stage / per-tool aggregates without any external dependency.
"""

from __future__ import annotations

import contextlib
import json
import math
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

# Only these fact keys are ever recorded. Anything else is ignored so a caller can
# never accidentally log a message body or a credential through the profiler.
ALLOWED_FACTS = frozenset(
    {
        "route",
        "category",
        "model",
        "tools_included",
        "llm_rounds",
        "tool_names",
        "model_loaded",
        "model_load_ms",
        "prompt_tokens",
        "eval_tokens",
        "success",
        "timeout",
        "error_code",
        "deterministic_response",
        "typing_sent",
    }
)

MAX_TOOL_NAMES = 12


def _round_ms(value: float) -> float:
    return round(max(0.0, value), 2)


class RequestProfiler:
    """Accumulates stage timings (milliseconds) and safe facts for one request."""

    def __init__(self, request_id: str, *, started: float | None = None) -> None:
        self.request_id = request_id
        self.started = started if started is not None else time.perf_counter()
        self._lock = threading.Lock()
        self.stages: dict[str, float] = {}
        self.facts: dict[str, Any] = {}
        self.llm_rounds = 0

    # -- stages ------------------------------------------------------------
    def add(self, stage: str, ms: float) -> None:
        if ms < 0:
            ms = 0.0
        with self._lock:
            self.stages[stage] = self.stages.get(stage, 0.0) + ms

    def since(self, stage: str, moment: float) -> None:
        """Record the time elapsed since ``moment`` (a perf_counter value)."""

        self.add(stage, (time.perf_counter() - moment) * 1000.0)

    @contextlib.contextmanager
    def stage(self, name: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            self.since(name, started)

    def count_llm_round(self) -> int:
        with self._lock:
            self.llm_rounds += 1
            return self.llm_rounds

    # -- facts -------------------------------------------------------------
    def fact(self, key: str, value: Any) -> None:
        if key not in ALLOWED_FACTS:
            return
        if key == "tool_names":
            names = [str(item) for item in (value or [])]
            value = names[:MAX_TOOL_NAMES]
        with self._lock:
            self.facts[key] = value

    def add_tool_name(self, name: str) -> None:
        with self._lock:
            names = list(self.facts.get("tool_names") or [])
            if name and name not in names and len(names) < MAX_TOOL_NAMES:
                names.append(name)
                self.facts["tool_names"] = names

    # -- output ------------------------------------------------------------
    def total_ms(self) -> float:
        return (time.perf_counter() - self.started) * 1000.0

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            stages = {name: _round_ms(value) for name, value in self.stages.items()}
            facts = dict(self.facts)
            rounds = self.llm_rounds
        return {
            "correlation_id": self.request_id,
            "total_ms": _round_ms(self.total_ms()),
            "stages_ms": stages,
            "llm_rounds": rounds,
            **{key: value for key, value in facts.items() if key != "llm_rounds"},
        }


def log_performance(
    logger: Any,
    profiler: RequestProfiler | None,
    *,
    enabled: bool = True,
) -> dict[str, Any] | None:
    """Write one ``performance`` event. Never raises and never fails a request."""

    if not enabled or profiler is None:
        return None
    try:
        payload = profiler.to_dict()
        if "llm_rounds" in payload and payload.get("llm_rounds") in (0, None):
            payload.pop("llm_rounds", None)
        else:
            payload.setdefault("llm_rounds", profiler.llm_rounds)
        return logger.info("performance", **payload)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Aggregation (report generation)
# ---------------------------------------------------------------------------


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[low]
    fraction = rank - low
    return ordered[low] * (1 - fraction) + ordered[high] * fraction


def _stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"count": 0, "avg_ms": 0.0, "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0}
    return {
        "count": len(values),
        "avg_ms": round(sum(values) / len(values), 2),
        "p50_ms": round(percentile(values, 50), 2),
        "p95_ms": round(percentile(values, 95), 2),
        "max_ms": round(max(values), 2),
    }


def summarize_records(records: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate ``performance`` log records into a report-ready summary."""

    totals: list[float] = []
    stages: dict[str, list[float]] = {}
    by_route: dict[str, list[float]] = {}
    by_category: dict[str, list[float]] = {}
    by_tool: dict[str, list[float]] = {}
    cold: list[float] = []
    warm: list[float] = []
    rounds: list[float] = []
    tools_count: list[float] = []

    for record in records:
        if record.get("event") != "performance":
            continue
        try:
            total = float(record.get("total_ms") or 0.0)
        except (TypeError, ValueError):
            continue
        totals.append(total)
        route = str(record.get("route") or "unknown")
        by_route.setdefault(route, []).append(total)
        category = str(record.get("category") or "")
        if category:
            by_category.setdefault(category, []).append(total)
        if record.get("model_loaded") is False:
            cold.append(total)
        elif record.get("model_loaded") is True:
            warm.append(total)
        if isinstance(record.get("llm_rounds"), int):
            rounds.append(float(record["llm_rounds"]))
        if isinstance(record.get("tools_included"), int):
            tools_count.append(float(record["tools_included"]))
        for name, value in (record.get("stages_ms") or {}).items():
            try:
                stages.setdefault(str(name), []).append(float(value))
            except (TypeError, ValueError):
                continue
        for name in record.get("tool_names") or []:
            by_tool.setdefault(str(name), []).append(total)

    return {
        "requests": len(totals),
        "total": _stats(totals),
        "stages": {name: _stats(values) for name, values in sorted(stages.items())},
        "by_route": {name: _stats(values) for name, values in sorted(by_route.items())},
        "by_category": {name: _stats(values) for name, values in sorted(by_category.items())},
        "by_tool_e2e": {name: _stats(values) for name, values in sorted(by_tool.items())},
        "cold_start": _stats(cold),
        "warm": _stats(warm),
        "llm_rounds": _stats(rounds),
        "tools_included": _stats(tools_count),
    }


def load_records(path: str | Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    target = Path(path)
    if not target.is_file():
        return records
    for line in target.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI helper
    import sys

    args = list(sys.argv[1:] if argv is None else argv)
    path = args[0] if args else "logs/jarvis.jsonl"
    summary = summarize_records(load_records(path))
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
