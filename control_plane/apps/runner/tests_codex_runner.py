from __future__ import annotations

import json
import io
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.runner.codex_runner import CodexRunner


class CodexRunnerTests(SimpleTestCase):
    @patch("apps.runner.codex_runner.subprocess.Popen")
    def test_run_passes_large_prompt_via_stdin(self, mock_popen) -> None:
        captured = {}

        class _FakePopen:
            def __init__(self, command, **kwargs):
                index = command.index("--output-last-message")
                output_path = Path(command[index + 1])
                output_path.write_text(
                    '{"schema":"org.the_librarian.librarian_inspection.v1","verdict":"iterate"}',
                    encoding="utf-8",
                )
                stdin_handle = kwargs.get("stdin")
                captured["stdin_payload"] = stdin_handle.read() if stdin_handle is not None else ""
                self.stdout = io.StringIO('{"event":"agent_message_delta","text":"inspecting"}\n')
                self.stderr = io.StringIO("")
                self.returncode = 0

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.returncode = -9

        mock_popen.side_effect = _FakePopen

        runner = CodexRunner(
            cli_binary="codex",
            model="gpt-5.3-codex-spark",
            effort="medium",
        )
        oversized_context = {"blob": "x" * 120_000}
        result = runner.run(
            prompt="Return strict JSON.",
            context=oversized_context,
            timeout_seconds=10,
            workdir=Path("."),
        )

        self.assertEqual(result.payload.get("verdict"), "iterate")

        called_args, called_kwargs = mock_popen.call_args
        command = called_args[0]
        self.assertEqual(command[-1], "-")
        stdin_payload = str(captured.get("stdin_payload") or "")
        self.assertIn("CONTEXT_JSON_START", stdin_payload)
        self.assertGreater(len(stdin_payload), 120_000)
        self.assertFalse(any("x" * 2000 in str(part) for part in command))

    @patch("apps.runner.codex_runner.subprocess.Popen")
    def test_run_writes_debug_bundle(self, mock_popen) -> None:
        class _FakePopen:
            def __init__(self, command, **kwargs):
                index = command.index("--output-last-message")
                output_path = Path(command[index + 1])
                output_path.write_text(
                    '{"schema":"org.the_librarian.librarian_inspection.v1","verdict":"iterate"}',
                    encoding="utf-8",
                )
                self.stdout = io.StringIO('{"event":"agent_message_delta","text":"inspecting"}\n')
                self.stderr = io.StringIO("")
                self.returncode = 0

            def wait(self, timeout=None):
                return self.returncode

            def kill(self):
                self.returncode = -9

        mock_popen.side_effect = _FakePopen

        runner = CodexRunner(
            cli_binary="codex",
            model="gpt-5.3-codex-spark",
            effort="medium",
        )
        with tempfile.TemporaryDirectory() as td:
            debug_dir = Path(td) / "debug"
            result = runner.run(
                prompt="Return strict JSON.",
                timeout_seconds=10,
                workdir=Path(td),
                debug_dir=debug_dir,
            )

            debug_bundle = result.debug_bundle or {}
            manifest_path = Path(str((debug_bundle.get("paths") or {}).get("invocation_manifest_path") or ""))
            payload_path = Path(str((debug_bundle.get("paths") or {}).get("payload_path") or ""))
            stdout_path = Path(str(((debug_bundle.get("attempts") or [{}])[0]).get("stdout_path") or ""))

            self.assertTrue(manifest_path.exists())
            self.assertTrue(payload_path.exists())
            self.assertTrue(stdout_path.exists())

            manifest_payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest_payload.get("status"), "succeeded")
            self.assertTrue(any(item == "--json" for item in manifest_payload.get("command_candidates", [])[0]))
            self.assertEqual(json.loads(payload_path.read_text(encoding="utf-8")).get("verdict"), "iterate")
            self.assertIn("agent_message_delta", stdout_path.read_text(encoding="utf-8"))
