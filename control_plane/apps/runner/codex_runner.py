from __future__ import annotations

import json
import os
import shlex
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from apps.obs import ObsEventEmitter


class CodexRunnerError(RuntimeError):
    """Raised when Codex CLI invocation fails or returns invalid payloads."""

    def __init__(
        self,
        message: str,
        *,
        debug_bundle: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.debug_bundle = debug_bundle or {}


@dataclass
class CodexInvocationResult:
    model: str
    payload: dict[str, Any]
    raw_text: str
    response_json: dict[str, Any]
    duration_ms: int
    request_id: str
    debug_bundle: dict[str, Any] | None = None


class CodexRunner:
    """
    Codex CLI adapter for non-interactive JSON inspection tasks.

    The prompt must instruct the model to return one top-level JSON object.
    """

    def __init__(
        self,
        *,
        model: str = "gpt-5.3-codex-spark",
        effort: str = "medium",
        cli_binary: str | None = None,
        cli_extra_args: str | None = None,
        emitter: ObsEventEmitter | None = None,
    ) -> None:
        self.model = (model or "gpt-5.3-codex-spark").strip()
        self.effort = (effort or "medium").strip().lower()
        self.cli_binary = (cli_binary or os.getenv("CODEX_CLI_BIN", "codex")).strip() or "codex"
        self.cli_extra_args = self._split_cli_args(
            cli_extra_args or os.getenv("CODEX_CLI_EXTRA_ARGS", "")
        )
        self.emitter = emitter

    def run(
        self,
        *,
        prompt: str,
        context: dict[str, Any] | None = None,
        image_paths: list[str | Path] | None = None,
        stage: str = "review",
        task_id: str | None = None,
        job_id: str | None = None,
        attempt_id: str | None = None,
        timeout_seconds: int = 240,
        workdir: str | Path | None = None,
        debug_dir: str | Path | None = None,
    ) -> CodexInvocationResult:
        task_id = task_id or f"task_{uuid.uuid4().hex[:10]}"
        request_id = uuid.uuid4().hex
        cwd = str(Path(workdir).resolve()) if workdir else None
        prompt_text = self._build_prompt(prompt=prompt, context=context)
        tmp_dir = Path(tempfile.mkdtemp(prefix="codex_runner_"))
        last_message_path = tmp_dir / "last_message.txt"
        prompt_input_path = tmp_dir / "prompt_input.txt"
        prompt_input_path.write_text(prompt_text, encoding="utf-8")
        started = time.perf_counter()
        attached_images = self._normalize_image_paths(image_paths)
        debug_bundle = self._initialize_debug_bundle(
            debug_dir=debug_dir,
            request_id=request_id,
            stage=stage,
            task_id=task_id,
            job_id=job_id,
            attempt_id=attempt_id,
            prompt_text=prompt_text,
            context=context,
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            attached_images=attached_images,
            last_message_path=last_message_path,
        )

        if self.emitter:
            self.emitter.emit(
                event_name="task.started",
                status="started",
                severity="info",
                stage=stage,
                message="Starting Codex librarian invocation",
                job_id=job_id,
                attempt_id=attempt_id,
                task_id=task_id,
                attributes={
                    "provider": "codex",
                    "model": self.model,
                    "effort": self.effort,
                    "image_count": len(attached_images),
                },
            )

        command_candidates = self._build_command_candidates(
            last_message_path=last_message_path,
            image_paths=attached_images,
        )
        self._write_debug_invocation_manifest(
            debug_bundle=debug_bundle,
            command_candidates=command_candidates,
        )

        last_error = ""
        for index, cmd in enumerate(command_candidates):
            command_debug = self._register_command_attempt(
                debug_bundle=debug_bundle,
                command=cmd,
                candidate_index=index,
            )
            try:
                stdout, stderr, returncode = self._run_command_streaming(
                    command=cmd,
                    prompt_input_path=prompt_input_path,
                    cwd=cwd,
                    timeout_seconds=timeout_seconds,
                    command_debug=command_debug,
                )
            except FileNotFoundError as exc:
                self._finalize_command_attempt(
                    command_debug=command_debug,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    error_message=str(exc),
                )
                self._write_debug_error_summary(
                    debug_bundle=debug_bundle,
                    message=str(exc),
                )
                raise CodexRunnerError(
                    f"Codex CLI binary not found: {self.cli_binary!r}. "
                    "Set CODEX_CLI_BIN or add codex to PATH.",
                    debug_bundle=debug_bundle,
                ) from exc
            except subprocess.TimeoutExpired as exc:
                duration_ms = int((time.perf_counter() - started) * 1000)
                message = (
                    "Codex CLI invocation timed out "
                    f"after {timeout_seconds}s (command={self.cli_binary!r})."
                )
                self._finalize_command_attempt(
                    command_debug=command_debug,
                    duration_ms=duration_ms,
                    stdout=getattr(exc, "stdout", "") or "",
                    stderr=getattr(exc, "stderr", "") or "",
                    error_message=message,
                    timed_out=True,
                )
                self._write_debug_error_summary(
                    debug_bundle=debug_bundle,
                    message=message,
                )
                self._emit_failure(
                    stage=stage,
                    task_id=task_id,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    duration_ms=duration_ms,
                    message=message,
                )
                raise CodexRunnerError(message, debug_bundle=debug_bundle) from exc

            raw_text = self._read_last_message_or_stdout(
                last_message_path=last_message_path,
                stdout=stdout,
            )
            self._finalize_command_attempt(
                command_debug=command_debug,
                duration_ms=int((time.perf_counter() - started) * 1000),
                stdout=stdout,
                stderr=stderr,
                raw_text=raw_text,
                returncode=int(returncode),
            )

            if returncode != 0:
                last_error = self._truncate(f"{stderr}\n{stdout}".strip(), 1200)
                # One fallback pass without effort config for older CLI builds.
                if index + 1 < len(command_candidates):
                    continue
                message = (
                    "Codex CLI invocation failed "
                    f"(exit={returncode}): {last_error or 'no output'}"
                )
                self._write_debug_error_summary(
                    debug_bundle=debug_bundle,
                    message=message,
                )
                self._emit_failure(
                    stage=stage,
                    task_id=task_id,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    message=message,
                )
                raise CodexRunnerError(message, debug_bundle=debug_bundle)

            try:
                payload = self._extract_json_object(raw_text)
            except CodexRunnerError as exc:
                last_error = str(exc)
                self._write_debug_error_summary(
                    debug_bundle=debug_bundle,
                    message=last_error,
                )
                if index + 1 < len(command_candidates):
                    continue
                self._emit_failure(
                    stage=stage,
                    task_id=task_id,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    duration_ms=int((time.perf_counter() - started) * 1000),
                    message=last_error,
                )
                raise CodexRunnerError(last_error, debug_bundle=debug_bundle) from exc

            duration_ms = int((time.perf_counter() - started) * 1000)
            response_json = {
                "stdout": self._truncate(stdout, 12000),
                "stderr": self._truncate(stderr, 12000),
                "returncode": returncode,
            }
            self._write_debug_success_summary(
                debug_bundle=debug_bundle,
                payload=payload,
                raw_text=raw_text,
                response_json=response_json,
                duration_ms=duration_ms,
            )
            if self.emitter:
                self.emitter.emit(
                    event_name="task.completed",
                    status="succeeded",
                    severity="info",
                    stage=stage,
                    message="Codex librarian invocation succeeded",
                    job_id=job_id,
                    attempt_id=attempt_id,
                    task_id=task_id,
                    attributes={
                        "provider": "codex",
                        "model": self.model,
                        "effort": self.effort,
                        "duration_ms": duration_ms,
                        "image_count": len(attached_images),
                    },
                )
            return CodexInvocationResult(
                model=self.model,
                payload=payload,
                raw_text=raw_text,
                response_json=response_json,
                duration_ms=duration_ms,
                request_id=request_id,
                debug_bundle=debug_bundle,
            )

        self._write_debug_error_summary(
            debug_bundle=debug_bundle,
            message=last_error or "Codex invocation failed.",
        )
        raise CodexRunnerError(
            last_error or "Codex invocation failed.",
            debug_bundle=debug_bundle,
        )

    @staticmethod
    def _split_cli_args(raw: str) -> list[str]:
        text = (raw or "").strip()
        if not text:
            return []
        return shlex.split(text, posix=False)

    def _build_command_candidates(
        self,
        *,
        last_message_path: Path,
        image_paths: list[Path],
    ) -> list[list[str]]:
        base = [
            self.cli_binary,
            "exec",
            "--skip-git-repo-check",
            "--json",
            "--sandbox",
            "read-only",
            "--model",
            self.model,
            "--output-last-message",
            str(last_message_path),
        ]
        for image_path in image_paths:
            base.extend(["--image", str(image_path)])
        if self.cli_extra_args:
            base.extend(self.cli_extra_args)

        with_effort = list(base)
        if self.effort:
            with_effort.extend(["-c", f"model_reasoning_effort=\"{self.effort}\""])
        # Always pass prompt via stdin (`-`) so very large context payloads
        # do not overflow Windows command-line length limits.
        with_effort.append("-")

        without_effort = list(base)
        without_effort.append("-")

        if with_effort == without_effort:
            return [with_effort]
        return [with_effort, without_effort]

    @staticmethod
    def _normalize_image_paths(image_paths: list[str | Path] | None) -> list[Path]:
        if not image_paths:
            return []
        normalized: list[Path] = []
        seen: set[str] = set()
        for raw in image_paths:
            text = str(raw or "").strip()
            if not text:
                continue
            path = Path(text).expanduser()
            try:
                resolved = path.resolve()
            except Exception:
                resolved = path
            if not resolved.exists() or not resolved.is_file():
                continue
            key = str(resolved).lower()
            if key in seen:
                continue
            seen.add(key)
            normalized.append(resolved)
        return normalized

    @staticmethod
    def _build_prompt(*, prompt: str, context: dict[str, Any] | None) -> str:
        prompt_text = (prompt or "").strip()
        if context is None:
            return prompt_text
        context_json = json.dumps(context, ensure_ascii=True, indent=2, sort_keys=True)
        return (
            f"{prompt_text}\n\n"
            "Machine-readable context follows. Treat it as source of truth.\n"
            "CONTEXT_JSON_START\n"
            f"{context_json}\n"
            "CONTEXT_JSON_END\n"
        )

    @staticmethod
    def _read_last_message_or_stdout(*, last_message_path: Path, stdout: str) -> str:
        if last_message_path.exists():
            text = last_message_path.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return text
        return (stdout or "").strip()

    @staticmethod
    def _extract_json_object(text: str) -> dict[str, Any]:
        raw = (text or "").strip()
        if not raw:
            raise CodexRunnerError("Codex response did not include text output.")

        # Strict JSON object is preferred.
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

        # Support fenced JSON payloads.
        if "```" in raw:
            parts = raw.split("```")
            for block in parts:
                candidate = block.strip()
                if candidate.lower().startswith("json"):
                    candidate = candidate[4:].strip()
                if not candidate:
                    continue
                try:
                    parsed = json.loads(candidate)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    return parsed

        decoder = json.JSONDecoder()
        for index, char in enumerate(raw):
            if char != "{":
                continue
            try:
                parsed, _ = decoder.raw_decode(raw[index:])
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed

        snippet = CodexRunner._truncate(raw, 800)
        raise CodexRunnerError(
            "Codex response text did not contain a parseable JSON object. "
            f"snippet={snippet!r}"
        )

    @staticmethod
    def _truncate(text: str, limit: int) -> str:
        if len(text) <= limit:
            return text
        return text[: max(0, limit - 3)] + "..."

    def _run_command_streaming(
        self,
        *,
        command: list[str],
        prompt_input_path: Path,
        cwd: str | None,
        timeout_seconds: int,
        command_debug: dict[str, Any],
    ) -> tuple[str, str, int]:
        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []

        with prompt_input_path.open("r", encoding="utf-8", errors="replace") as prompt_input_handle:
            process = subprocess.Popen(
                command,
                stdin=prompt_input_handle,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=cwd,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            try:
                stdout_thread = threading.Thread(
                    target=self._drain_stream_to_debug_file,
                    args=(
                        process.stdout,
                        self._debug_path_or_none(command_debug.get("stdout_path")),
                        stdout_chunks,
                    ),
                    daemon=True,
                )
                stderr_thread = threading.Thread(
                    target=self._drain_stream_to_debug_file,
                    args=(
                        process.stderr,
                        self._debug_path_or_none(command_debug.get("stderr_path")),
                        stderr_chunks,
                    ),
                    daemon=True,
                )
                stdout_thread.start()
                stderr_thread.start()
                try:
                    returncode = process.wait(timeout=timeout_seconds)
                except subprocess.TimeoutExpired as exc:
                    process.kill()
                    try:
                        process.wait(timeout=5)
                    except Exception:
                        pass
                    stdout_thread.join(timeout=5)
                    stderr_thread.join(timeout=5)
                    exc.stdout = "".join(stdout_chunks)
                    exc.stderr = "".join(stderr_chunks)
                    raise
                stdout_thread.join(timeout=5)
                stderr_thread.join(timeout=5)
            finally:
                if process.stdout is not None:
                    try:
                        process.stdout.close()
                    except Exception:
                        pass
                if process.stderr is not None:
                    try:
                        process.stderr.close()
                    except Exception:
                        pass

        return "".join(stdout_chunks), "".join(stderr_chunks), int(returncode)

    @staticmethod
    def _debug_path_or_none(raw_path: Any) -> Path | None:
        path_text = str(raw_path or "").strip()
        if not path_text:
            return None
        return Path(path_text)

    @staticmethod
    def _drain_stream_to_debug_file(
        stream: Any,
        path: Path | None,
        chunks: list[str],
    ) -> None:
        if stream is None:
            return
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = path.open("a", encoding="utf-8", errors="replace")
        else:
            handle = None
        try:
            try:
                for chunk in iter(stream.readline, ""):
                    if chunk == "":
                        break
                    chunks.append(chunk)
                    if handle is not None:
                        handle.write(chunk)
                        handle.flush()
            except Exception:
                return
        finally:
            if handle is not None:
                handle.close()

    def _initialize_debug_bundle(
        self,
        *,
        debug_dir: str | Path | None,
        request_id: str,
        stage: str,
        task_id: str,
        job_id: str | None,
        attempt_id: str | None,
        prompt_text: str,
        context: dict[str, Any] | None,
        cwd: str | None,
        timeout_seconds: int,
        attached_images: list[Path],
        last_message_path: Path,
    ) -> dict[str, Any]:
        bundle: dict[str, Any] = {
            "request_id": request_id,
            "paths": {},
            "attempts": [],
        }
        if not debug_dir:
            return bundle
        root = Path(debug_dir)
        root.mkdir(parents=True, exist_ok=True)
        prompt_path = root / "codex.prompt.txt"
        prompt_path.write_text(prompt_text, encoding="utf-8")
        context_path = root / "codex.context.json"
        if isinstance(context, dict):
            context_path.write_text(
                json.dumps(context, ensure_ascii=True, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        manifest_path = root / "codex.invocation.json"
        bundle["root"] = str(root)
        bundle["paths"] = {
            "prompt_text_path": str(prompt_path),
            "context_json_path": str(context_path) if context_path.exists() else "",
            "invocation_manifest_path": str(manifest_path),
            "last_message_path": str(last_message_path),
        }
        bundle["manifest"] = {
            "schema": "org.the_librarian.codex_invocation_debug.v1",
            "request_id": request_id,
            "provider": "codex",
            "model": self.model,
            "effort": self.effort,
            "cli_binary": self.cli_binary,
            "cli_extra_args": list(self.cli_extra_args),
            "stage": stage,
            "task_id": task_id,
            "job_id": job_id,
            "attempt_id": attempt_id,
            "cwd": cwd,
            "timeout_seconds": int(timeout_seconds),
            "image_paths": [str(item) for item in attached_images],
            "prompt_path": str(prompt_path),
            "context_path": str(context_path) if context_path.exists() else "",
            "last_message_path": str(last_message_path),
            "command_candidates": [],
            "attempts": [],
        }
        return bundle

    @staticmethod
    def _write_text_if_present(path: Path, text: str) -> str:
        if not text:
            return ""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", errors="replace")
        return str(path)

    @staticmethod
    def _write_json_if_present(path: Path, payload: dict[str, Any]) -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(payload, ensure_ascii=True, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return str(path)

    def _write_debug_invocation_manifest(
        self,
        *,
        debug_bundle: dict[str, Any],
        command_candidates: list[list[str]],
    ) -> None:
        manifest = debug_bundle.get("manifest")
        invocation_path = str((debug_bundle.get("paths") or {}).get("invocation_manifest_path") or "")
        if not isinstance(manifest, dict) or not invocation_path:
            return
        manifest["command_candidates"] = [list(cmd) for cmd in command_candidates]
        self._write_json_if_present(Path(invocation_path), manifest)

    def _register_command_attempt(
        self,
        *,
        debug_bundle: dict[str, Any],
        command: list[str],
        candidate_index: int,
    ) -> dict[str, Any]:
        root_text = str(debug_bundle.get("root") or "").strip()
        command_debug: dict[str, Any] = {
            "candidate_index": int(candidate_index),
            "command": list(command),
            "stdout_path": "",
            "stderr_path": "",
            "raw_text_path": "",
            "result_path": "",
        }
        if not root_text:
            return command_debug
        root = Path(root_text)
        result_path = root / f"codex.command_{candidate_index + 1}.result.json"
        command_debug["stdout_path"] = str(root / f"codex.command_{candidate_index + 1}.stdout.log")
        command_debug["stderr_path"] = str(root / f"codex.command_{candidate_index + 1}.stderr.log")
        command_debug["raw_text_path"] = str(root / f"codex.command_{candidate_index + 1}.raw.txt")
        command_debug["result_path"] = str(result_path)
        Path(command_debug["stdout_path"]).touch()
        Path(command_debug["stderr_path"]).touch()
        Path(command_debug["raw_text_path"]).touch()
        result_payload = {
            "schema": "org.the_librarian.codex_command_attempt.v1",
            "candidate_index": int(candidate_index),
            "command": list(command),
            "status": "running",
            "stdout_path": command_debug["stdout_path"],
            "stderr_path": command_debug["stderr_path"],
            "raw_text_path": command_debug["raw_text_path"],
        }
        self._write_json_if_present(result_path, result_payload)
        manifest = debug_bundle.get("manifest")
        if isinstance(manifest, dict):
            attempts = manifest.get("attempts")
            if not isinstance(attempts, list):
                attempts = []
                manifest["attempts"] = attempts
            attempts.append(command_debug)
            invocation_path = str((debug_bundle.get("paths") or {}).get("invocation_manifest_path") or "")
            if invocation_path:
                self._write_json_if_present(Path(invocation_path), manifest)
        attempts_list = debug_bundle.get("attempts")
        if isinstance(attempts_list, list):
            attempts_list.append(command_debug)
        return command_debug

    def _finalize_command_attempt(
        self,
        *,
        command_debug: dict[str, Any],
        duration_ms: int,
        stdout: str = "",
        stderr: str = "",
        raw_text: str = "",
        returncode: int | None = None,
        error_message: str = "",
        timed_out: bool = False,
    ) -> None:
        stdout_path = str(command_debug.get("stdout_path") or "").strip()
        stderr_path = str(command_debug.get("stderr_path") or "").strip()
        raw_text_path = str(command_debug.get("raw_text_path") or "").strip()
        result_path = str(command_debug.get("result_path") or "").strip()
        if stdout_path:
            command_debug["stdout_path"] = self._write_text_if_present(Path(stdout_path), stdout)
        if stderr_path:
            command_debug["stderr_path"] = self._write_text_if_present(Path(stderr_path), stderr)
        if raw_text_path:
            command_debug["raw_text_path"] = self._write_text_if_present(Path(raw_text_path), raw_text)
        if result_path:
            result_payload = {
                "schema": "org.the_librarian.codex_command_attempt.v1",
                "candidate_index": int(command_debug.get("candidate_index") or 0),
                "command": list(command_debug.get("command") or []),
                "duration_ms": int(duration_ms),
                "returncode": returncode,
                "timed_out": bool(timed_out),
                "status": (
                    "timed_out"
                    if timed_out
                    else ("failed" if error_message or (returncode not in (None, 0)) else "succeeded")
                ),
                "stdout_path": str(command_debug.get("stdout_path") or ""),
                "stderr_path": str(command_debug.get("stderr_path") or ""),
                "raw_text_path": str(command_debug.get("raw_text_path") or ""),
                "error": error_message or "",
            }
            self._write_json_if_present(Path(result_path), result_payload)

    def _write_debug_success_summary(
        self,
        *,
        debug_bundle: dict[str, Any],
        payload: dict[str, Any],
        raw_text: str,
        response_json: dict[str, Any],
        duration_ms: int,
    ) -> None:
        root_text = str(debug_bundle.get("root") or "").strip()
        manifest = debug_bundle.get("manifest")
        if not root_text or not isinstance(manifest, dict):
            return
        root = Path(root_text)
        payload_path = self._write_json_if_present(root / "codex.payload.json", payload)
        raw_text_path = self._write_text_if_present(root / "codex.response.raw.txt", raw_text)
        response_path = self._write_json_if_present(root / "codex.response.json", response_json)
        manifest["status"] = "succeeded"
        manifest["duration_ms"] = int(duration_ms)
        manifest["payload_path"] = payload_path
        manifest["raw_text_path"] = raw_text_path
        manifest["response_json_path"] = response_path
        invocation_path = str((debug_bundle.get("paths") or {}).get("invocation_manifest_path") or "")
        if invocation_path:
            self._write_json_if_present(Path(invocation_path), manifest)
        paths = debug_bundle.get("paths")
        if isinstance(paths, dict):
            paths["payload_path"] = payload_path
            paths["raw_text_path"] = raw_text_path
            paths["response_json_path"] = response_path

    def _write_debug_error_summary(
        self,
        *,
        debug_bundle: dict[str, Any],
        message: str,
    ) -> None:
        manifest = debug_bundle.get("manifest")
        invocation_path = str((debug_bundle.get("paths") or {}).get("invocation_manifest_path") or "")
        if not isinstance(manifest, dict) or not invocation_path:
            return
        manifest["status"] = "failed"
        manifest["error"] = str(message or "")
        self._write_json_if_present(Path(invocation_path), manifest)

    def _emit_failure(
        self,
        *,
        stage: str,
        task_id: str,
        job_id: str | None,
        attempt_id: str | None,
        duration_ms: int,
        message: str,
    ) -> None:
        if not self.emitter:
            return
        self.emitter.emit(
            event_name="task.completed",
            status="failed",
            severity="error",
            stage=stage,
            message=message,
            job_id=job_id,
            attempt_id=attempt_id,
            task_id=task_id,
            attributes={
                "provider": "codex",
                "model": self.model,
                "effort": self.effort,
                "duration_ms": duration_ms,
            },
        )
