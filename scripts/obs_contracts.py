#!/usr/bin/env python3
"""
Observability contract utilities.

Commands:
- validate-json
- validate-ndjson
- summarize-events
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

from jsonschema import Draft202012Validator


ROOT = Path(__file__).resolve().parents[1]
SCHEMA_DIR = ROOT / "contracts" / "schemas"

SCHEMA_ALIASES = {
    "obs.event.v1": SCHEMA_DIR / "obs.event.v1.json",
    "obs.stage_result.v1": SCHEMA_DIR / "obs.stage_result.v1.json",
    "artifact_manifest.v1": SCHEMA_DIR / "artifact_manifest.v1.json",
    "obs.run_summary.v1": SCHEMA_DIR / "obs.run_summary.v1.json",
    "review.decision.v1": SCHEMA_DIR / "review.decision.v1.json",
    "review.package.v1": SCHEMA_DIR / "review.package.v1.json",
    "orchestrator.plan.v1": SCHEMA_DIR / "orchestrator.plan.v1.json",
    "quality.gate_report.v1": SCHEMA_DIR / "quality.gate_report.v1.json",
}


def load_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def resolve_schema_path(schema_ref: str) -> Path:
    if schema_ref in SCHEMA_ALIASES:
        return SCHEMA_ALIASES[schema_ref]
    candidate = Path(schema_ref)
    if candidate.is_file():
        return candidate
    raise FileNotFoundError(f"Unknown schema: {schema_ref}")


def iter_ndjson(path: Path) -> Iterable[Tuple[int, Dict[str, Any]]]:
    with path.open("r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, start=1):
            line = line.strip()
            if not line:
                continue
            yield line_no, json.loads(line)


def validate_payload(payload: Any, schema: Dict[str, Any]) -> List[str]:
    validator = Draft202012Validator(schema)
    errors = []
    for err in sorted(validator.iter_errors(payload), key=lambda e: e.path):
        loc = ".".join(str(x) for x in err.path) if err.path else "<root>"
        errors.append(f"{loc}: {err.message}")
    return errors


def cmd_validate_json(args: argparse.Namespace) -> int:
    schema = load_json(resolve_schema_path(args.schema))
    payload = load_json(Path(args.input))
    errors = validate_payload(payload, schema)
    if errors:
        print(f"invalid: {len(errors)} error(s)")
        for e in errors:
            print(f"- {e}")
        return 1
    print("valid")
    return 0


def cmd_validate_ndjson(args: argparse.Namespace) -> int:
    schema = load_json(resolve_schema_path(args.schema))
    total = 0
    failed = 0
    all_errors: List[str] = []
    for line_no, payload in iter_ndjson(Path(args.input)):
        total += 1
        errors = validate_payload(payload, schema)
        if errors:
            failed += 1
            all_errors.append(f"line {line_no}:")
            for e in errors:
                all_errors.append(f"  - {e}")
            if args.fail_fast:
                break
    if failed:
        print(f"invalid: {failed}/{total} record(s) failed schema")
        for msg in all_errors[: args.max_errors]:
            print(msg)
        return 1
    print(f"valid: {total} record(s)")
    return 0


def _percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return float(values[0])
    values = sorted(values)
    idx = int(round((p / 100.0) * (len(values) - 1)))
    idx = max(0, min(idx, len(values) - 1))
    return float(values[idx])


def cmd_summarize_events(args: argparse.Namespace) -> int:
    in_path = Path(args.input)
    records: List[Dict[str, Any]] = [payload for _, payload in iter_ndjson(in_path)]
    if not records:
        raise RuntimeError(f"No events found in {in_path}")

    statuses = Counter()
    severities = Counter()
    stages = Counter()
    events = Counter()
    stage_status: Dict[str, Counter] = defaultdict(Counter)
    durations: List[float] = []
    run_ids = Counter()

    for rec in records:
        statuses[str(rec.get("status", "unknown"))] += 1
        severities[str(rec.get("severity", "unknown"))] += 1
        stages[str(rec.get("stage", "unknown"))] += 1
        events[str(rec.get("event_name", "unknown"))] += 1
        stage_status[str(rec.get("stage", "unknown"))][str(rec.get("status", "unknown"))] += 1
        run_ids[str(rec.get("run_id", "unknown"))] += 1

        metric_duration = None
        metrics = rec.get("metrics")
        if isinstance(metrics, dict) and "duration_ms" in metrics:
            try:
                metric_duration = float(metrics["duration_ms"])
            except Exception:
                metric_duration = None
        if metric_duration is not None and metric_duration >= 0:
            durations.append(metric_duration)

    started_utc = records[0].get("event_ts")
    ended_utc = records[-1].get("event_ts")
    # Fallback if timestamps are missing.
    if not started_utc:
        started_utc = datetime.now(timezone.utc).isoformat()
    if not ended_utc:
        ended_utc = datetime.now(timezone.utc).isoformat()

    by_stage = {
        stage: {
            "started": int(c.get("started", 0)),
            "succeeded": int(c.get("succeeded", 0)),
            "failed": int(c.get("failed", 0)),
        }
        for stage, c in stage_status.items()
    }

    summary = {
        "schema": "org.the_librarian.obs.run_summary.v1",
        "run_id": run_ids.most_common(1)[0][0],
        "started_utc": started_utc,
        "ended_utc": ended_utc,
        "duration_ms": int(sum(durations)) if durations else 0,
        "status": "failed" if statuses.get("failed", 0) > 0 else "succeeded",
        "totals": {
            "events": len(records),
            "artifacts": sum(len(rec.get("artifacts", [])) for rec in records if isinstance(rec.get("artifacts"), list)),
            "jobs": len({rec.get("job_id") for rec in records if rec.get("job_id")}),
            "successes": int(statuses.get("succeeded", 0)),
            "failures": int(statuses.get("failed", 0)),
            "retries": int(statuses.get("retrying", 0)),
        },
        "by_stage": by_stage,
        "metrics": {
            "avg_duration_ms": float(statistics.mean(durations)) if durations else 0.0,
            "p95_duration_ms": _percentile(durations, 95.0),
        },
        "counts": {
            "by_event_name": dict(events),
            "by_status": dict(statuses),
            "by_severity": dict(severities),
            "by_stage": dict(stages),
        },
        "generated_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "source_file": str(in_path),
    }

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
        f.write("\n")
    print(f"wrote {out_path}")

    # Validate generated summary against summary schema.
    schema = load_json(resolve_schema_path("obs.run_summary.v1"))
    errors = validate_payload(summary, schema)
    if errors:
        print("warning: generated summary does not validate:")
        for e in errors:
            print(f"- {e}")
        return 1
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Observability contract tooling")
    sub = parser.add_subparsers(dest="command", required=True)

    p_vj = sub.add_parser("validate-json", help="Validate a JSON file against a schema")
    p_vj.add_argument("--schema", required=True, help="Schema alias or file path")
    p_vj.add_argument("--input", required=True, help="JSON input file")
    p_vj.set_defaults(func=cmd_validate_json)

    p_vn = sub.add_parser("validate-ndjson", help="Validate an NDJSON file against a schema")
    p_vn.add_argument("--schema", required=True, help="Schema alias or file path")
    p_vn.add_argument("--input", required=True, help="NDJSON input file")
    p_vn.add_argument("--fail-fast", action="store_true", help="Stop at first invalid record")
    p_vn.add_argument("--max-errors", type=int, default=50, help="Max errors to print")
    p_vn.set_defaults(func=cmd_validate_ndjson)

    p_se = sub.add_parser("summarize-events", help="Build a run summary from event NDJSON")
    p_se.add_argument("--input", required=True, help="Event NDJSON")
    p_se.add_argument("--output", required=True, help="Summary JSON output")
    p_se.set_defaults(func=cmd_summarize_events)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
