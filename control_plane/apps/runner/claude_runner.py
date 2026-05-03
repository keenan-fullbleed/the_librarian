from __future__ import annotations

import json
import os
import shutil
import re
import shlex
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from apps.obs import ObsEventEmitter


class ClaudeRunnerError(RuntimeError):
    """Raised when Claude invocation fails or returns invalid payloads."""


@dataclass
class ClaudeInvocationResult:
    model: str
    payload: dict[str, Any]
    raw_text: str
    response_json: dict[str, Any]
    duration_ms: int
    input_tokens: int
    output_tokens: int
    request_id: str


class ClaudeOrchestratorRunner:
    """
    Claude orchestrator adapter supporting CLI or Anthropic API transports.

    Returns parsed JSON object from assistant text output.
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = "opus",
        base_url: str | None = None,
        transport: str | None = None,
        cli_binary: str | None = None,
        cli_command: str | None = None,
        cli_extra_args: str | None = None,
        emitter: ObsEventEmitter | None = None,
    ) -> None:
        self.api_key = (api_key or os.getenv("ANTHROPIC_API_KEY", "")).strip()
        self.model = model
        self.base_url = (
            base_url
            or os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1/messages")
        ).strip()
        self.transport = (
            (transport or os.getenv("CLAUDE_ORCHESTRATOR_TRANSPORT", "cli")).strip().lower()
        )
        self.cli_binary = self._resolve_cli_binary(
            cli_binary or os.getenv("CLAUDE_CLI_BIN", "claude")
        )
        self.cli_command = (cli_command or os.getenv("CLAUDE_CLI_COMMAND", "")).strip()
        self.cli_extra_args = self._split_cli_args(
            cli_extra_args or os.getenv("CLAUDE_CLI_EXTRA_ARGS", "")
        )
        self.emitter = emitter

    def run(
        self,
        *,
        context: dict[str, Any],
        stage: str,
        task_id: str | None = None,
        job_id: str | None = None,
        attempt_id: str | None = None,
        temperature: float = 0.2,
        max_tokens: int = 900,
        timeout_seconds: int = 120,
    ) -> ClaudeInvocationResult:
        task_id = task_id or f"task_{uuid.uuid4().hex[:10]}"
        if self.transport == "cli":
            return self._run_cli(
                context=context,
                stage=stage,
                task_id=task_id,
                job_id=job_id,
                attempt_id=attempt_id,
                timeout_seconds=timeout_seconds,
            )
        if self.transport == "api":
            return self._run_api(
                context=context,
                stage=stage,
                task_id=task_id,
                job_id=job_id,
                attempt_id=attempt_id,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout_seconds=timeout_seconds,
            )
        if self.transport == "auto":
            try:
                return self._run_cli(
                    context=context,
                    stage=stage,
                    task_id=task_id,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    timeout_seconds=timeout_seconds,
                )
            except ClaudeRunnerError:
                return self._run_api(
                    context=context,
                    stage=stage,
                    task_id=task_id,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    timeout_seconds=timeout_seconds,
                )
        raise ClaudeRunnerError(
            f"Unsupported Claude orchestrator transport {self.transport!r}; expected cli, api, or auto."
        )

    def _run_api(
        self,
        *,
        context: dict[str, Any],
        stage: str,
        task_id: str,
        job_id: str | None,
        attempt_id: str | None,
        temperature: float,
        max_tokens: int,
        timeout_seconds: int,
    ) -> ClaudeInvocationResult:
        if not self.api_key:
            raise ClaudeRunnerError(
                "ANTHROPIC_API_KEY is not set; cannot run Claude orchestrator API transport."
            )
        system_prompt, user_prompt = self._build_prompts(context)
        body = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "system": system_prompt,
            "messages": [{"role": "user", "content": [{"type": "text", "text": user_prompt}]}],
        }

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }

        if self.emitter:
            self.emitter.emit(
                event_name="task.started",
                status="started",
                severity="info",
                stage=stage,
                message="Starting Claude orchestrator invocation",
                job_id=job_id,
                attempt_id=attempt_id,
                task_id=task_id,
                attributes={
                    "model": self.model,
                    "provider": "claude",
                    "transport": "api",
                },
            )

        started = time.perf_counter()
        request_id = ""
        response_json: dict[str, Any]
        try:
            req = Request(
                self.base_url,
                data=json.dumps(body).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urlopen(req, timeout=timeout_seconds) as resp:
                raw_response = resp.read().decode("utf-8")
                request_id = str(resp.headers.get("request-id") or "")
                response_json = json.loads(raw_response)
        except HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:
                detail = ""
            message = (
                f"Claude API HTTP {exc.code}: {detail[:800]}"
                if detail
                else f"Claude API HTTP {exc.code}"
            )
            self._emit_failure(
                stage=stage,
                task_id=task_id,
                job_id=job_id,
                attempt_id=attempt_id,
                started=started,
                message=message,
                transport="api",
            )
            raise ClaudeRunnerError(message) from exc
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            message = f"Claude API invocation failed: {exc}"
            self._emit_failure(
                stage=stage,
                task_id=task_id,
                job_id=job_id,
                attempt_id=attempt_id,
                started=started,
                message=message,
                transport="api",
            )
            raise ClaudeRunnerError(message) from exc
        except Exception as exc:  # pragma: no cover - defensive path
            message = f"Claude API unexpected failure: {exc}"
            self._emit_failure(
                stage=stage,
                task_id=task_id,
                job_id=job_id,
                attempt_id=attempt_id,
                started=started,
                message=message,
                transport="api",
            )
            raise ClaudeRunnerError(message) from exc

        duration_ms = int((time.perf_counter() - started) * 1000)
        text = self._extract_text(response_json)
        try:
            payload = self._extract_json_object(text)
        except ClaudeRunnerError as exc:
            self._emit_failure(
                stage=stage,
                task_id=task_id,
                job_id=job_id,
                attempt_id=attempt_id,
                started=started,
                message=str(exc),
                transport="api",
            )
            raise

        usage = response_json.get("usage", {})
        input_tokens = int(usage.get("input_tokens", 0) or 0)
        output_tokens = int(usage.get("output_tokens", 0) or 0)

        if self.emitter:
            self.emitter.emit(
                event_name="task.completed",
                status="succeeded",
                severity="info",
                stage=stage,
                message="Claude orchestrator invocation succeeded",
                job_id=job_id,
                attempt_id=attempt_id,
                task_id=task_id,
                metrics={
                    "duration_ms": duration_ms,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                },
                attributes={
                    "provider": "claude",
                    "model": self.model,
                    "transport": "api",
                },
            )

        return ClaudeInvocationResult(
            model=self.model,
            payload=payload,
            raw_text=text,
            response_json=response_json,
            duration_ms=duration_ms,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            request_id=request_id,
        )

    def _run_cli(
        self,
        *,
        context: dict[str, Any],
        stage: str,
        task_id: str,
        job_id: str | None,
        attempt_id: str | None,
        timeout_seconds: int,
    ) -> ClaudeInvocationResult:
        system_prompt, user_prompt = self._build_prompts(context)
        prompt = f"{system_prompt}\n\n{user_prompt}"
        mode = ""
        if isinstance(context, dict):
            mode = str(context.get("orchestrator_mode") or "").strip().lower()
        commands = self._build_cli_commands(
            prompt,
            agentic=(mode != "text_and_look_spotcheck"),
        )
        if not commands:
            raise ClaudeRunnerError("No Claude CLI command was configured.")

        if self.emitter:
            self.emitter.emit(
                event_name="task.started",
                status="started",
                severity="info",
                stage=stage,
                message="Starting Claude orchestrator invocation",
                job_id=job_id,
                attempt_id=attempt_id,
                task_id=task_id,
                attributes={
                    "model": self.model,
                    "provider": "claude",
                    "transport": "cli",
                    "cli_binary": self.cli_binary,
                },
            )

        started = time.perf_counter()
        errors: list[str] = []
        cli_env = self._build_cli_subprocess_env()
        cli_cwd = self._resolve_cli_cwd(context)
        for command in commands:
            exec_command = self._prepare_cli_subprocess_command(command)
            try:
                completed = subprocess.run(
                    exec_command,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_seconds,
                    check=False,
                    env=cli_env,
                    cwd=cli_cwd,
                )
            except FileNotFoundError as exc:
                if getattr(exc, "winerror", None) == 206:
                    message = (
                        "Claude CLI command line exceeded Windows length limits "
                        "(WinError 206). Prompt context must be compacted."
                    )
                    self._emit_failure(
                        stage=stage,
                        task_id=task_id,
                        job_id=job_id,
                        attempt_id=attempt_id,
                        started=started,
                        message=message,
                        transport="cli",
                    )
                    raise ClaudeRunnerError(message) from exc
                fallback_attempted = False
                direct_path = self.cli_binary
                fallback_to_direct = (
                    bool(exec_command)
                    and bool(direct_path)
                    and Path(direct_path).exists()
                    and direct_path != exec_command[0]
                )
                if fallback_to_direct:
                    fallback_command = [self.cli_binary, *exec_command[1:]]
                    try:
                        completed = subprocess.run(
                            fallback_command,
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            errors="replace",
                            timeout=timeout_seconds,
                            check=False,
                            env=cli_env,
                            cwd=cli_cwd,
                        )
                        exec_command = fallback_command
                        fallback_attempted = True
                    except FileNotFoundError:
                        pass
                if not fallback_attempted:
                    pathless_candidate = Path(direct_path).name if direct_path else ""
                    if pathless_candidate.lower().endswith("claude.cmd"):
                        pathless_candidate = "claude"
                    candidate_name = pathless_candidate or "claude"
                    if candidate_name and candidate_name != exec_command[0]:
                        fallback_command = [candidate_name, *exec_command[1:]]
                        try:
                            completed = subprocess.run(
                                fallback_command,
                                capture_output=True,
                                text=True,
                                encoding="utf-8",
                                errors="replace",
                                timeout=timeout_seconds,
                                check=False,
                                env=cli_env,
                                cwd=cli_cwd,
                            )
                            exec_command = fallback_command
                            fallback_attempted = True
                        except FileNotFoundError:
                            fallback_attempted = False
                if not fallback_attempted:
                    message = (
                        f"Claude CLI binary not found: {self.cli_binary!r}. "
                        "Set CLAUDE_CLI_BIN or add the binary to PATH."
                    )
                    self._emit_failure(
                        stage=stage,
                        task_id=task_id,
                        job_id=job_id,
                        attempt_id=attempt_id,
                        started=started,
                        message=message,
                        transport="cli",
                    )
                    raise ClaudeRunnerError(message) from exc
            except subprocess.TimeoutExpired as exc:
                message = (
                    "Claude CLI invocation timed out "
                    f"after {timeout_seconds}s (command={command[0]!r})."
                )
                self._emit_failure(
                    stage=stage,
                    task_id=task_id,
                    job_id=job_id,
                    attempt_id=attempt_id,
                    started=started,
                    message=message,
                    transport="cli",
                    error_code="CLAUDE_INVOCATION_TIMEOUT",
                    retryable=True,
                )
                raise ClaudeRunnerError(message) from exc

            stdout = (completed.stdout or "").strip()
            stderr = (completed.stderr or "").strip()
            if completed.returncode != 0:
                err_tail = stderr.splitlines()[-1] if stderr else ""
                out_tail = stdout.splitlines()[-1] if stdout else ""
                errors.append(
                    f"command={exec_command[0]!r} rc={completed.returncode} stderr={err_tail!r} stdout={out_tail!r}"
                )
                continue

            try:
                response_json, raw_text = self._parse_cli_output(stdout=stdout, stderr=stderr)
                payload = self._extract_json_object(raw_text)
            except ClaudeRunnerError as exc:
                errors.append(str(exc))
                continue

            usage = response_json.get("usage", {}) if isinstance(response_json, dict) else {}
            input_tokens = int((usage.get("input_tokens") or usage.get("input") or 0) or 0)
            output_tokens = int((usage.get("output_tokens") or usage.get("output") or 0) or 0)
            request_id = ""
            if isinstance(response_json, dict):
                request_id = str(
                    response_json.get("request_id")
                    or response_json.get("id")
                    or ""
                )
            duration_ms = int((time.perf_counter() - started) * 1000)
            if self.emitter:
                self.emitter.emit(
                    event_name="task.completed",
                    status="succeeded",
                    severity="info",
                    stage=stage,
                    message="Claude orchestrator invocation succeeded",
                    job_id=job_id,
                    attempt_id=attempt_id,
                    task_id=task_id,
                    metrics={
                        "duration_ms": duration_ms,
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                    },
                    attributes={
                        "provider": "claude",
                        "model": self.model,
                        "transport": "cli",
                        "cli_binary": self.cli_binary,
                    },
                )
            return ClaudeInvocationResult(
                model=self.model,
                payload=payload,
                raw_text=raw_text,
                response_json=response_json if isinstance(response_json, dict) else {},
                duration_ms=duration_ms,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                request_id=request_id,
            )

        details = "; ".join(errors[:6]) if errors else "no command output"
        auth_status = self._detect_cli_auth_status()
        auth_hint = ""
        if isinstance(auth_status, dict) and auth_status.get("loggedIn") is False:
            auth_hint = " Claude CLI is not authenticated; run `claude auth login`."
        message = (
            "Claude CLI invocation failed for all supported command forms. "
            f"details={details}.{auth_hint}"
        )
        self._emit_failure(
            stage=stage,
            task_id=task_id,
            job_id=job_id,
            attempt_id=attempt_id,
            started=started,
            message=message,
            transport="cli",
        )
        raise ClaudeRunnerError(message)

    def _build_cli_commands(self, prompt: str, *, agentic: bool = True) -> list[list[str]]:
        if self.cli_command:
            template_args = self._split_cli_args(self.cli_command)
            if not template_args:
                return []
            return [[arg.replace("{prompt}", prompt) for arg in template_args]]
        permission_mode = (
            os.getenv("CLAUDE_CLI_PERMISSION_MODE", "bypassPermissions").strip()
            or "bypassPermissions"
        )
        default_effort = "medium" if agentic else "low"
        effort = os.getenv("CLAUDE_CLI_EFFORT", "").strip() or default_effort
        disable_tools = self._env_flag("CLAUDE_CLI_DISABLE_TOOLS") or not agentic
        base_cli_args: list[str] = [
            "--permission-mode",
            permission_mode,
            "--effort",
            effort,
        ]
        if disable_tools:
            # Spot-check mode and explicit overrides run without tools for determinism.
            base_cli_args.extend(["--tools", ""])
        extra = list(self.cli_extra_args)
        model_args: list[str] = []
        if self.model:
            model_args = ["--model", self.model]
        return [
            [
                self.cli_binary,
                "-p",
                prompt,
                "--output-format",
                "json",
                *model_args,
                *base_cli_args,
                *extra,
            ],
            [
                self.cli_binary,
                "-p",
                prompt,
                *model_args,
                *base_cli_args,
                *extra,
            ],
        ]

    @staticmethod
    def _resolve_cli_binary(cli_binary: str | None) -> str:
        raw = (cli_binary or "").strip() or "claude"
        candidate = Path(raw)
        if candidate.exists():
            return str(candidate)

        resolved = shutil.which(raw)
        if resolved:
            return resolved

        normalized = raw.lower()
        if normalized in {"claude", "claude-cli", "claude_cli"}:
            for name in ("claude.cmd", "claude.exe", "claude"):
                resolved_name = shutil.which(name)
                if resolved_name:
                    return resolved_name

            appdata = os.getenv("APPDATA", "").strip()
            home = os.getenv("USERPROFILE", "").strip()
            roots: list[Path] = []
            if appdata:
                roots.append(Path(appdata) / "npm")
            if home:
                roots.append(Path(home) / "AppData" / "Roaming" / "npm")
            for root in roots:
                cmd_path = root / "claude.cmd"
                if cmd_path.exists():
                    return str(cmd_path)
                exe_path = root / "claude.exe"
                if exe_path.exists():
                    return str(exe_path)

        return raw

    @staticmethod
    def _prepare_cli_subprocess_command(command: list[str]) -> list[str]:
        if not command:
            return command
        binary = command[0]
        binary_path = Path(binary)
        suffix = binary_path.suffix.lower()
        if suffix not in {".cmd", ".bat"}:
            return command
        if not binary_path.exists():
            return command

        npm_cli = (
            binary_path.parent / "node_modules" / "@anthropic-ai" / "claude-code" / "cli.js"
        )
        if not npm_cli.exists():
            return command

        node_exe = binary_path.parent / "node.exe"
        if node_exe.exists():
            node_binary = str(node_exe)
        else:
            node_binary = shutil.which("node") or ""
            if not node_binary:
                return command

        return [node_binary, str(npm_cli), *command[1:]]

    def _detect_cli_auth_status(self) -> dict[str, Any]:
        auth_command = self._prepare_cli_subprocess_command(
            [self.cli_binary, "auth", "status"]
        )
        cli_env = self._build_cli_subprocess_env()
        try:
            completed = subprocess.run(
                auth_command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
                env=cli_env,
            )
        except Exception:
            return {}

        candidates = [(completed.stdout or "").strip(), (completed.stderr or "").strip()]
        for stream in candidates:
            if not stream:
                continue
            try:
                payload = json.loads(stream)
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict):
                return payload
        return {}

    @staticmethod
    def _split_cli_args(raw: str) -> list[str]:
        text = (raw or "").strip()
        if not text:
            return []
        try:
            return shlex.split(text, posix=False)
        except ValueError:
            return shlex.split(text)

    @staticmethod
    def _safe_prompt_snippet(text: str, max_chars: int = 900) -> str:
        value = (text or "").strip()
        if len(value) <= max_chars:
            return value
        return value[:max_chars].rstrip() + "\n... [truncated]"

    @classmethod
    def _compact_context_for_prompt(
        cls,
        context: dict[str, Any],
        *,
        max_total_chars: int = 12000,
        max_string_chars: int = 1200,
        max_list_items: int = 8,
        max_dict_items: int = 40,
    ) -> dict[str, Any]:
        omit_value_keys = {
            "reference_html_snippet",
            "reference_css_snippet",
            "readme_excerpt",
            "report_py_snippet",
            "css_snippet",
        }

        def _compact(value: Any, *, depth: int = 0) -> Any:
            if depth > 6:
                return "... [depth truncated]"
            if isinstance(value, str):
                return cls._safe_prompt_snippet(value, max_chars=max_string_chars)
            if isinstance(value, list):
                compacted = [_compact(item, depth=depth + 1) for item in value[:max_list_items]]
                if len(value) > max_list_items:
                    compacted.append(f"... [{len(value) - max_list_items} items truncated]")
                return compacted
            if isinstance(value, dict):
                compacted_dict: dict[str, Any] = {}
                items = list(value.items())
                for index, (key, item_value) in enumerate(items):
                    key_text = str(key)
                    if key_text in omit_value_keys:
                        compacted_dict[key_text] = "... [omitted for prompt budget]"
                        continue
                    if index >= max_dict_items:
                        compacted_dict["..."] = (
                            f"[{len(items) - max_dict_items} keys truncated]"
                        )
                        break
                    compacted_dict[key_text] = _compact(item_value, depth=depth + 1)
                return compacted_dict
            return value

        compacted_context = _compact(context if isinstance(context, dict) else {"context": context})
        serialized = json.dumps(compacted_context, ensure_ascii=False)
        if len(serialized) <= max_total_chars:
            return compacted_context

        if isinstance(compacted_context, dict):
            for heavy_key in (
                "source_pdf_preview_text",
                "source_pdf_page_snapshots",
                "analysis_payload",
                "fullbleed_accessibility_scaffold",
            ):
                if heavy_key in compacted_context:
                    compacted_context[heavy_key] = "... [omitted for CLI size budget]"
            serialized = json.dumps(compacted_context, ensure_ascii=False)
            if len(serialized) <= max_total_chars:
                return compacted_context

        return {
            "prompt_context_summary": "Context truncated for CLI command size budget.",
            "job_id": str(context.get("job_id") or "") if isinstance(context, dict) else "",
            "attempt_id": str(context.get("attempt_id") or "") if isinstance(context, dict) else "",
            "source_pdf_path": (
                str(context.get("source_pdf_path") or "")
                if isinstance(context, dict)
                else ""
            ),
            "available_keys": (
                list(context.keys())[:40] if isinstance(context, dict) else []
            ),
        }

    @staticmethod
    def _build_prompts(context: dict[str, Any]) -> tuple[str, str]:
        mode = ""
        if isinstance(context, dict):
            mode = str(context.get("orchestrator_mode") or "").strip().lower()

        if mode == "text_and_look_spotcheck":
            system_prompt = (
                "You are a strict document veracity checker for text-and-look parity. "
                "Return only a JSON object with keys: summary, verdict, confidence, checks. "
                "verdict must be one of: pass, fail, needs_review, insufficient_evidence. "
                "checks must be a list of objects with keys: page, status, quote_sha256, rationale. "
                "Use status values: match, mismatch, uncertain. "
                "Treat deterministic spot_checks as the primary evidence. "
                "If evidence is insufficient (for example scanned pages without extractable text, or authored preview snippets are incomplete/truncated), use insufficient_evidence. "
                "Do not use needs_review when deterministic checks already pass and the only problem is incomplete preview evidence. "
                "Do not include markdown code fences."
            )
            prompt_context = ClaudeOrchestratorRunner._compact_context_for_prompt(
                context,
                max_total_chars=16000,
                max_string_chars=2200,
                max_list_items=16,
                max_dict_items=60,
            )
            user_prompt = (
                "Assess authored output veracity against deterministic source evidence:\n"
                f"{json.dumps(prompt_context, indent=2, ensure_ascii=False)}"
            )
            return system_prompt, user_prompt

        system_prompt = (
            "You are a strict document remediation orchestrator. "
            "Return only a JSON object with keys: "
            "summary, priority_actions, risk_flags, next_stage_recommendation, confidence, "
            "report_py, component_files, style_files. "
            "A response without a non-empty report_py is invalid. "
            "Do not return plan-only prose; emit executable file contents. "
            "Operate in scaffold-first delegated mode: inspect inputs and prior outputs first, "
            "then delegate specialized remediation passes with available tools/subagents before final synthesis. "
            "Treat `fullbleed new accessible <destination>` as required setup when scaffold artifacts are missing. "
            "Never return untouched starter scaffold/demo content; adapt structure and content to the source document on every run. "
            "Inspect source input evidence and prior attempt artifact paths before writing report_py and component/style files. "
            "Do not return raw final HTML/CSS fields such as authoring_html/authoring_css. "
            "The authored deliverable is Python-first: report_py and reusable component/style modules. "
            "document.generated.html and document.generated.css are outputs produced by running report_py, not standalone deliverables to author directly. "
            "risk_flags items must include code, severity (blocker|major|minor|info), rationale. "
            "next_stage_recommendation must be verify or review. "
            "report_py must be executable Python that reads document.data.json/document.layout.json from the report directory, "
            "and must consume document.visual_map.json and document.visual_assets.json when present for geometry-aware and asset-aware authoring decisions. "
            "loads shared scaffold component/style modules from the scaffold library, and writes output/document.generated.html and output/document.generated.css. "
            "Set LIBRARY_ROOT = ROOT.parent.parent and ensure LIBRARY_ROOT is available on sys.path before importing components or styles; do not rely on executor-only PYTHONPATH injection. "
            "When context.scaffold_job_authoring_py/context.scaffold_job_authoring_dir are present, treat those as the writable execution target for this iteration. "
            "Do not write authored modules into durable seed/reference directories. "
            "Use component-first authoring: prefer reusable python component functions/modules under components/ and styles/ over one-off inline markup. "
            "If a needed primitive is missing, create/update a reusable component file and consume it from report_py. "
            "Only use and extend primitives from fullbleed.ui.accessibility as the authoring component vocabulary; do not invent a parallel component system when the scaffold or local python/fullbleed/ui/accessibility.py reference provides the pattern. "
            "Generic fullbleed.ui helpers are allowed only as minimal glue (for example Document, el, validate_component_mount), not as the styled component vocabulary. "
            "Creating new reusable components is allowed, but they must be composed from fullbleed.ui.accessibility primitives and semantic HTML rather than generic visual kits. "
            "report_py must author semantic accessible structure consistent with fullbleed.ui.accessibility patterns "
            "(for example fb-document-root/ui-main/ui-section/ui-region/ui-heading/ui-table/ui-thead/ui-tbody/ui-tr/ui-th/ui-td). "
            "Target fullbleed accessibility engine compatibility and deterministic print layout behavior. "
            "Assume the engine has broad Bootstrap 5.0.0 CSS support plus fonts, assets, SVG/logo/image placement, rendered page-image emission, and verify traces unless runtime evidence explicitly says otherwise. "
            "If the source contains logos, figures, signatures, stamps, charts, or other imagery, use supported asset/image/decorative primitives rather than silently dropping them. "
            "When context.visual_asset_candidates is present, those are approved job-local crops of isolated source imagery; use them directly, vendor them under assets/, or recreate obvious simple marks as inline SVG/CSS if that is cleaner. "
            "Prefer visual_asset_candidates over page-wide screenshots whenever a discrete logo/figure/mark is available. "
            "Use one semantic page section per source page in order; do not reorder, summarize, or merge source content across pages. "
            "For non-tabular key/value content use <dl><dt><dd>; for tables use semantic table sections caption/thead/tbody/tr/th/td. "
            "Generated CSS must include deterministic @page sizing and print-safe typography using built-in fonts. "
            "component_files and style_files must be lists or objects that write only relative scaffold paths under "
            "components/, styles/, assets/, or fonts/. "
            "When source or previous-output page images are attached, inspect them directly and use them as primary visual evidence. "
            "Those attached inspection images are not allowed to become authored output assets; do not embed source_page_previews, visual_blueprint_previews, or previous verify page PNGs into the document output. "
            "Small approved asset crops derived from isolated source image regions are allowed; full-page previews or page-sized crops are not. "
            "When context.attempt_feedback is present, treat it as authoritative retry guidance and correct regressions first. "
            "If attempt_feedback.strategy_mode is conservative_best_attempt or attempt_feedback.remaining_attempts <= 1, prioritize highest-confidence best-attempt improvements over exploratory redesign. "
            "If text_similarity or visual_similarity thresholds are provided in attempt_feedback.requirements, optimize toward those targets "
            "while preserving text fidelity and accessibility semantics. "
            "Visual parity is required alongside semantic parity: inspect source/output previews and adjust spacing, typography, hierarchy, and table geometry to close gaps. "
            "For form-like documents, run a deterministic parity sequence: "
            "(1) set @page margin and global type scale, "
            "(2) match logo/title lockup proportions, "
            "(3) align field line-rules and signature row geometry, "
            "(4) prevent short header/label wrapping with explicit widths and nowrap where needed. "
            "When attempt_feedback.previous_attempts includes verify_output_image_paths, treat those paths as mandatory evidence to inspect before proposing edits. "
            "When context.text_and_look_pass is present, preserve text fidelity with deterministic page snapshots and spot_checks. "
            "For each spot_check quote, preserve wording verbatim on the corresponding page whenever text is extractable. "
            "If text_and_look_pass.scan_likely is true and deterministic text is sparse, use conservative placeholders and avoid hallucinations. "
            "When context.veracity_remediation is present, treat it as blocking guidance: fix each mismatch quote on its page and satisfy page-count structure. "
            "When context.authoring_failure_context is present, fix that exact file/line/materialization failure before broader redesign. "
            "When context.visual_blueprint is present, use it as machine-readable layout evidence for object recognition, field mapping, table structure, checkbox placement, signature lines, and image placement. "
            "Honor visual_blueprint.field_candidates, table_candidates, image_regions, layout_regions, and label_hint data before inventing geometry. "
            "When visual_blueprint annotation images are attached, inspect them directly and reconcile them with document.visual_map.json. "
            "When visual_asset_candidates are present, treat them as the default path for discrete logos/figures and use visual_blueprint.image_regions for any remaining asset placement decisions. "
            "When context.fullbleed_accessibility_scaffold.reference_root, ui_accessibility_reference_path, ui_reference_paths, or engine_reference_paths are present, inspect those local references before creating new primitives or deciding a feature is unsupported. "
            "Do not generate full-page facsimile screenshots/backgrounds of source pages as the primary output. "
            "Do not hide transcript text with transparent, white-on-white, opacity-zero, or clipped overlays to game text parity. "
            "Do not include markdown code fences."
        )
        prompt_context = ClaudeOrchestratorRunner._compact_context_for_prompt(
            context,
            max_total_chars=20000,
            max_string_chars=1800,
            max_list_items=16,
            max_dict_items=60,
        )
        user_prompt = (
            "Generate orchestration plan JSON from this context:\n"
            f"{json.dumps(prompt_context, indent=2, ensure_ascii=False)}"
        )
        if isinstance(context, dict):
            scaffold_context = context.get("fullbleed_accessibility_scaffold")
            if isinstance(scaffold_context, dict) and scaffold_context.get("available"):
                scaffold_summary = {
                    "command": str(scaffold_context.get("command") or ""),
                    "template_path": str(scaffold_context.get("template_path") or ""),
                    "runtime_fixture_dir": str(
                        scaffold_context.get("runtime_fixture_dir") or ""
                    ),
                    "reference_root": str(scaffold_context.get("reference_root") or ""),
                    "ui_accessibility_reference_path": str(
                        scaffold_context.get("ui_accessibility_reference_path") or ""
                    ),
                    "ui_dir": str(scaffold_context.get("ui_dir") or ""),
                    "ui_reference_paths": list(
                        scaffold_context.get("ui_reference_paths") or []
                    )[:8],
                    "engine_reference_paths": list(
                        scaffold_context.get("engine_reference_paths") or []
                    )[:6],
                    "engine_bootstrap_support": list(
                        scaffold_context.get("engine_bootstrap_support") or []
                    )[:6],
                    "expected_artifacts": scaffold_context.get("expected_artifacts") or [],
                }
                system_prompt = (
                    system_prompt
                    + " Additional framework reference: "
                    + json.dumps(scaffold_summary, ensure_ascii=False)
                )
                for snippet_key, label in (
                    ("reference_html_snippet", "reference_html"),
                    ("reference_css_snippet", "reference_css"),
                ):
                    snippet = str(scaffold_context.get(snippet_key) or "")
                    if snippet:
                        system_prompt = (
                            system_prompt
                            + f" {label} snippet: "
                            + json.dumps(
                                ClaudeOrchestratorRunner._safe_prompt_snippet(snippet),
                                ensure_ascii=False,
                            )
                        )
                reference_html_path = str(scaffold_context.get("reference_html_path") or "").strip()
                reference_css_path = str(scaffold_context.get("reference_css_path") or "").strip()
                if reference_html_path:
                    user_prompt = (
                        user_prompt
                        + f"\nReference HTML artifact: {reference_html_path}"
                    )
                if reference_css_path:
                    user_prompt = (
                        user_prompt
                        + f"\nReference CSS artifact: {reference_css_path}"
                    )
                reference_root = str(scaffold_context.get("reference_root") or "").strip()
                if reference_root:
                    user_prompt = user_prompt + f"\nLocal Fullbleed reference root: {reference_root}"
                ui_accessibility_reference_path = str(
                    scaffold_context.get("ui_accessibility_reference_path") or ""
                ).strip()
                if ui_accessibility_reference_path:
                    user_prompt = (
                        user_prompt
                        + "\nPrimary accessibility primitive reference:\n- "
                        + ui_accessibility_reference_path
                    )
                ui_reference_paths = [
                    str(item).strip()
                    for item in (scaffold_context.get("ui_reference_paths") or [])
                    if str(item).strip()
                ]
                if ui_reference_paths:
                    user_prompt = (
                        user_prompt
                        + "\nAccessibility primitive references:\n- "
                        + "\n- ".join(ui_reference_paths[:8])
                    )
                engine_ref_paths = [
                    str(item).strip()
                    for item in (scaffold_context.get("engine_reference_paths") or [])
                    if str(item).strip()
                ]
                if engine_ref_paths:
                    user_prompt = (
                        user_prompt
                        + "\nEngine/image/asset usage references:\n- "
                        + "\n- ".join(engine_ref_paths[:6])
                    )
        if isinstance(context, dict) and context.get("fullbleed_markup_guide"):
            system_prompt = (
                system_prompt
                + " Additional framework guide from references: "
                + str(context.get("fullbleed_markup_guide"))
            )
        return system_prompt, user_prompt

    @classmethod
    def _parse_cli_output(cls, *, stdout: str, stderr: str) -> tuple[dict[str, Any], str]:
        stdout_text = (stdout or "").strip()
        stderr_text = (stderr or "").strip()

        if stdout_text:
            try:
                parsed = json.loads(stdout_text)
                if isinstance(parsed, dict):
                    text = cls._extract_cli_text_from_json(parsed)
                    return parsed, text or stdout_text
            except json.JSONDecodeError:
                pass
            return {}, stdout_text

        if stderr_text:
            try:
                parsed = json.loads(stderr_text)
                if isinstance(parsed, dict):
                    text = cls._extract_cli_text_from_json(parsed)
                    return parsed, text or stderr_text
            except json.JSONDecodeError:
                pass
            return {}, stderr_text

        raise ClaudeRunnerError("Claude CLI emitted empty stdout/stderr.")

    @classmethod
    def _extract_cli_text_from_json(cls, payload: dict[str, Any]) -> str:
        content = payload.get("content")
        if isinstance(content, list):
            fragments: list[str] = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    fragments.append(str(block.get("text") or ""))
            text = "\n".join(fragments).strip()
            if text:
                return text
        for key in (
            "text",
            "output_text",
            "output",
            "completion",
            "result",
            "response",
        ):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    @staticmethod
    def _build_cli_subprocess_env() -> dict[str, str]:
        env = os.environ.copy()
        # Force Claude Code to use its own login/session auth in CLI mode.
        env.pop("ANTHROPIC_API_KEY", None)
        env.pop("ANTHROPIC_BASE_URL", None)
        return env

    @staticmethod
    def _resolve_cli_cwd(context: dict[str, Any]) -> str | None:
        if not isinstance(context, dict):
            return None
        for key in ("cli_workdir", "orchestrator_work_dir"):
            raw_path = str(context.get(key) or "").strip()
            if not raw_path:
                continue
            path = Path(raw_path).expanduser()
            if path.exists() and path.is_dir():
                return str(path)
        return None

    @staticmethod
    def _env_flag(name: str) -> bool:
        value = os.getenv(name, "").strip().lower()
        return value in {"1", "true", "yes", "on"}

    def _emit_failure(
        self,
        *,
        stage: str,
        task_id: str,
        job_id: str | None,
        attempt_id: str | None,
        started: float,
        message: str,
        transport: str,
        error_code: str = "CLAUDE_INVOCATION_FAILED",
        retryable: bool = False,
    ) -> None:
        if not self.emitter:
            return
        duration_ms = int((time.perf_counter() - started) * 1000)
        self.emitter.emit(
            event_name="task.failed",
            status="failed",
            severity="error",
            stage=stage,
            message=message,
            job_id=job_id,
            attempt_id=attempt_id,
            task_id=task_id,
            metrics={"duration_ms": duration_ms},
            attributes={
                "provider": "claude",
                "model": self.model,
                "transport": transport,
            },
            error={
                "code": error_code,
                "message": message,
                "retryable": bool(retryable),
            },
        )

    @staticmethod
    def _extract_text(response_json: dict[str, Any]) -> str:
        content = response_json.get("content", [])
        if not isinstance(content, list):
            raise ClaudeRunnerError("Claude response content is not a list.")

        texts: list[str] = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                texts.append(str(block.get("text") or ""))
        combined = "\n".join(texts).strip()
        if not combined:
            raise ClaudeRunnerError("Claude response did not include text content.")
        return combined

    @staticmethod
    def _extract_json_object(text: str) -> dict[str, Any]:
        stripped = text.strip()
        try:
            payload = json.loads(stripped)
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            pass

        fenced = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.S | re.I)
        if fenced:
            try:
                payload = json.loads(fenced.group(1))
                if isinstance(payload, dict):
                    return payload
            except json.JSONDecodeError:
                pass

        first = text.find("{")
        last = text.rfind("}")
        if first != -1 and last != -1 and last > first:
            candidate = text[first : last + 1]
            try:
                payload = json.loads(candidate)
                if isinstance(payload, dict):
                    return payload
            except json.JSONDecodeError:
                pass

        raise ClaudeRunnerError(
            "Claude response text did not contain a parseable JSON object."
        )
