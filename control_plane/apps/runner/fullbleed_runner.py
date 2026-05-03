import json
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from apps.obs import ContractValidationError, ObsEventEmitter


class FullbleedRunnerError(RuntimeError):
    """Raised when a Fullbleed command invocation fails policy or contract checks."""


@dataclass
class FullbleedInvocationResult:
    command: list[str]
    return_code: int
    payload: dict[str, Any]
    stdout: str
    stderr: str
    duration_ms: int


class FullbleedRunner:
    """
    Machine-safe adapter for Fullbleed CLI.

    Guarantees:
    - `--json-only` is always used.
    - Optional fail-on and budget flags are consistently applied.
    - Output payload is JSON and can be asserted for expected schema and `ok`.
    - Task events are emitted as contract-valid observability events when emitter is present.
    """

    def __init__(
        self,
        *,
        binary: str = "fullbleed",
        working_dir: Path | None = None,
        emitter: ObsEventEmitter | None = None,
    ) -> None:
        self.binary = binary
        self.working_dir = working_dir
        self.emitter = emitter

    def run(
        self,
        *,
        subcommand: Iterable[str],
        stage: str,
        task_id: str | None = None,
        job_id: str | None = None,
        attempt_id: str | None = None,
        expected_schema: str | None = None,
        require_ok: bool = True,
        fail_on: list[str] | None = None,
        budget_max_pages: int | None = None,
        budget_max_bytes: int | None = None,
        budget_max_ms: int | None = None,
        deterministic_hash_path: str | None = None,
        repro_record_path: str | None = None,
        repro_check_path: str | None = None,
        extra_args: list[str] | None = None,
        timeout_seconds: int = 900,
    ) -> FullbleedInvocationResult:
        task_id = task_id or f"task_{uuid.uuid4().hex[:10]}"
        cmd = [self.binary, "--json-only", *list(subcommand)]

        if fail_on:
            for check in fail_on:
                cmd.extend(["--fail-on", check])
        if budget_max_pages is not None:
            cmd.extend(["--budget-max-pages", str(budget_max_pages)])
        if budget_max_bytes is not None:
            cmd.extend(["--budget-max-bytes", str(budget_max_bytes)])
        if budget_max_ms is not None:
            cmd.extend(["--budget-max-ms", str(budget_max_ms)])
        if deterministic_hash_path:
            cmd.extend(["--deterministic-hash", deterministic_hash_path])
        if repro_record_path:
            cmd.extend(["--repro-record", repro_record_path])
        if repro_check_path:
            cmd.extend(["--repro-check", repro_check_path])
        if extra_args:
            cmd.extend(extra_args)

        if self.emitter:
            self.emitter.emit(
                event_name="task.started",
                status="started",
                severity="info",
                stage=stage,
                message="Starting Fullbleed invocation",
                job_id=job_id,
                attempt_id=attempt_id,
                task_id=task_id,
                attributes={"command": cmd},
            )

        started = time.perf_counter()
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=str(self.working_dir) if self.working_dir else None,
            timeout=timeout_seconds,
            check=False,
        )
        duration_ms = int((time.perf_counter() - started) * 1000)
        payload = self._parse_json_payload(proc.stdout, proc.stderr)

        try:
            self._assert_result(
                payload=payload,
                return_code=proc.returncode,
                expected_schema=expected_schema,
                require_ok=require_ok,
            )
        except Exception as exc:
            if self.emitter:
                self.emitter.emit(
                    event_name="task.failed",
                    status="failed",
                    severity="error",
                    stage=stage,
                    message=str(exc),
                    job_id=job_id,
                    attempt_id=attempt_id,
                    task_id=task_id,
                    metrics={"duration_ms": duration_ms},
                    attributes={"return_code": proc.returncode},
                    error={
                        "code": "FULLBLEED_INVOCATION_FAILED",
                        "message": str(exc),
                        "retryable": False,
                    },
                )
            raise FullbleedRunnerError(str(exc)) from exc

        if self.emitter:
            artifact_ref = self._artifact_ref_from_payload(payload)
            artifacts = [artifact_ref] if artifact_ref else None
            self.emitter.emit(
                event_name="task.completed",
                status="succeeded",
                severity="info",
                stage=stage,
                message="Fullbleed invocation succeeded",
                job_id=job_id,
                attempt_id=attempt_id,
                task_id=task_id,
                metrics={"duration_ms": duration_ms},
                artifacts=artifacts,
            )

        return FullbleedInvocationResult(
            command=cmd,
            return_code=proc.returncode,
            payload=payload,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration_ms=duration_ms,
        )

    @staticmethod
    def _parse_json_payload(stdout: str, stderr: str) -> dict[str, Any]:
        stdout_text = (stdout or "").strip()
        stderr_text = (stderr or "").strip()
        candidate_streams = [stdout_text, stderr_text]

        for text in candidate_streams:
            if not text:
                continue
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                # Some binaries may emit non-json lines before payload; use last JSON-like line.
                lines = [line.strip() for line in text.splitlines() if line.strip()]
                for line in reversed(lines):
                    if line.startswith("{") and line.endswith("}"):
                        return json.loads(line)

        if not stdout_text and not stderr_text:
            raise FullbleedRunnerError(
                "Fullbleed emitted empty stdout/stderr under --json-only."
            )

        stderr_tail = stderr_text.splitlines()[-1] if stderr_text else ""
        raise FullbleedRunnerError(
            f"Could not parse JSON payload from Fullbleed output. stderr_tail={stderr_tail!r}"
        )

    @staticmethod
    def _assert_result(
        *,
        payload: dict[str, Any],
        return_code: int,
        expected_schema: str | None,
        require_ok: bool,
    ) -> None:
        if return_code != 0:
            payload_code = payload.get("code")
            payload_message = payload.get("message")
            raise FullbleedRunnerError(
                "Fullbleed exited with code "
                f"{return_code}; payload schema={payload.get('schema')!r}; "
                f"code={payload_code!r}; message={payload_message!r}"
            )
        schema = payload.get("schema")
        if expected_schema and schema != expected_schema:
            raise FullbleedRunnerError(
                f"Expected schema {expected_schema!r}, got {schema!r}"
            )
        if require_ok and ("ok" in payload) and (not bool(payload.get("ok"))):
            raise FullbleedRunnerError("Fullbleed payload reported ok=false.")

    @staticmethod
    def _artifact_ref_from_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
        for key in ("out", "pdf_path", "output_path"):
            if key in payload and isinstance(payload[key], str):
                path = payload[key]
                if Path(path).suffix.lower() == ".pdf":
                    return {"kind": "pdf", "path": path}
        return None


def assert_stage_result_contract(stage_result: dict[str, Any]) -> None:
    """
    Optional helper for callers that produce `obs.stage_result.v1` payloads.
    """
    from apps.obs import ContractValidator

    validator = ContractValidator()
    try:
        validator.validate("obs.stage_result.v1", stage_result)
    except ContractValidationError as exc:
        raise FullbleedRunnerError(str(exc)) from exc
