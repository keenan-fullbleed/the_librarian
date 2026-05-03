import json
import socket
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator


class ContractValidationError(RuntimeError):
    """Raised when a payload fails contract validation."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@dataclass
class SchemaRegistry:
    schema_root: Path

    @classmethod
    def from_repo_root(cls) -> "SchemaRegistry":
        repo_root = Path(__file__).resolve().parents[3]
        return cls(schema_root=repo_root / "contracts" / "schemas")

    def load(self, alias_or_name: str) -> dict[str, Any]:
        aliases = {
            "obs.event.v1": "obs.event.v1.json",
            "obs.stage_result.v1": "obs.stage_result.v1.json",
            "artifact_manifest.v1": "artifact_manifest.v1.json",
            "obs.run_summary.v1": "obs.run_summary.v1.json",
            "review.decision.v1": "review.decision.v1.json",
            "review.package.v1": "review.package.v1.json",
            "orchestrator.plan.v1": "orchestrator.plan.v1.json",
            "quality.gate_report.v1": "quality.gate_report.v1.json",
        }
        file_name = aliases.get(alias_or_name, alias_or_name)
        path = self.schema_root / file_name
        if not path.exists():
            raise FileNotFoundError(f"Schema not found: {path}")
        with path.open("r", encoding="utf-8") as f:
            return json.load(f)


class ContractValidator:
    def __init__(self, registry: SchemaRegistry | None = None) -> None:
        self.registry = registry or SchemaRegistry.from_repo_root()
        self._validators: dict[str, Draft202012Validator] = {}

    def _get_validator(self, schema_alias: str) -> Draft202012Validator:
        if schema_alias not in self._validators:
            schema = self.registry.load(schema_alias)
            self._validators[schema_alias] = Draft202012Validator(schema)
        return self._validators[schema_alias]

    def validate(self, schema_alias: str, payload: dict[str, Any]) -> None:
        validator = self._get_validator(schema_alias)
        errors = sorted(validator.iter_errors(payload), key=lambda e: e.path)
        if not errors:
            return
        messages = []
        for err in errors:
            location = ".".join(str(x) for x in err.path) if err.path else "<root>"
            messages.append(f"{location}: {err.message}")
        raise ContractValidationError(
            f"Payload failed {schema_alias} validation: {'; '.join(messages)}"
        )


class ObsEventEmitter:
    """
    NDJSON emitter that validates each event against `obs.event.v1`.
    """

    def __init__(
        self,
        run_id: str,
        output_path: Path,
        service: str,
        validator: ContractValidator | None = None,
    ) -> None:
        self.run_id = run_id
        self.output_path = output_path
        self.service = service
        self.validator = validator or ContractValidator()
        self.host = socket.gethostname()
        self.trace_id = uuid.uuid4().hex
        self.counter = 0
        output_path.parent.mkdir(parents=True, exist_ok=True)

    def emit(
        self,
        *,
        event_name: str,
        status: str,
        severity: str,
        stage: str,
        message: str | None = None,
        job_id: str | None = None,
        attempt_id: str | None = None,
        task_id: str | None = None,
        metrics: dict[str, Any] | None = None,
        attributes: dict[str, Any] | None = None,
        artifacts: list[dict[str, Any]] | None = None,
        error: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self.counter += 1
        payload = {
            "schema": "org.the_librarian.obs.event.v1",
            "event_id": f"{self.run_id}_{self.counter:06d}",
            "event_ts": _utc_now_iso(),
            "run_id": self.run_id,
            "trace_id": self.trace_id,
            "span_id": uuid.uuid4().hex[:16],
            "service": self.service,
            "host": self.host,
            "job_id": job_id,
            "attempt_id": attempt_id,
            "task_id": task_id,
            "stage": stage,
            "event_name": event_name,
            "status": status,
            "severity": severity,
            "message": message,
            "metrics": metrics,
            "attributes": attributes,
            "artifacts": artifacts,
            "error": error,
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        self.validator.validate("obs.event.v1", payload)
        with self.output_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return payload
