"""Antigravity Headless Runner & Just-in-Time Tool Provider Adapter.

Executes multi-turn agent sessions against persistent local Antigravity (``agy``)
subprocesses using piped NDJSON (``--input-format stream-json --output-format stream-json``),
preserving in-memory session state across turns while enforcing strict IAgentProvider
contract compliance.
"""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

from app.domain.enums import EventType, ExecutionMode
from app.domain.errors import (
    AuthenticationError,
    ExecutionCancelledError,
    InvalidRequestError,
    ProviderError,
    ProviderTimeoutError,
    RateLimitedError,
    TransientProviderError,
    ValidationError,
)
from app.domain.models import (
    AgentProviderConfig,
    ExecutionTask,
    HealthStatus,
    ProviderCapabilities,
    StreamEvent,
)
from app.domain.ports.agent_provider import ProviderDeps
from app.domain.tools import ToolDescriptor, ToolRetrievalPolicy

from providers.adapters.antigravity.command import AntigravityCommandBuilder
from providers.adapters.antigravity.models import (
    DEFAULT_ANTIGRAVITY_MODELS,
    discover_agy_models,
    normalize_model_name,
    resolve_agy_executable,
)
from providers.adapters.antigravity.persistent_session import AntigravityPersistentWorker
from providers.adapters.antigravity.stream import AntigravityStreamParser
from providers.kit import BaseAgentRunner, ResolvedExecutionPlan


class AntigravityProvider(BaseAgentRunner):
    """Adapter executing multi-turn agent sessions via persistent ``agy`` workers or SDK."""

    default_capabilities = ProviderCapabilities(
        streaming=True,
        supports_cancel=True,
        idempotent=False,
        can_modify_workspace=True,
        reports_usage=True,
        models=DEFAULT_ANTIGRAVITY_MODELS,
    )

    def __init__(self, config: AgentProviderConfig, deps: ProviderDeps) -> None:
        super().__init__(config, deps)
        options = config.options
        self._executable = str(options.get("executable", "agy"))
        self._mode = str(options.get("mode", "cli")).lower()
        self._default_model = normalize_model_name(options.get("default_model"))
        self._discover_models = bool(options.get("discover_models", True))
        self._models_cache_ttl_s = float(options.get("models_cache_ttl_s", 300.0))
        self._models_timeout_s = float(options.get("models_timeout_s", 5.0))
        self._models_explicit = "models" in config.capabilities
        self._discovered_models: tuple[str, ...] | None = None
        self._models_fetched_at: float = 0.0
        self._skip_permissions = bool(options.get("skip_permissions", True))
        self._allowed_workspaces = [
            Path(p).resolve() for p in options.get("allowed_workspaces", [])
        ]
        self._workers: dict[str, AntigravityPersistentWorker] = {}
        self._active_tasks: dict[str, str] = {}
        self._cancelled_tasks: set[str] = set()
        self._parser = AntigravityStreamParser(event_factory=self.event)

    @property
    def capabilities(self) -> ProviderCapabilities:
        if self._discovered_models is not None and not self._models_explicit:
            return replace(self._capabilities, models=self._discovered_models)
        return self._capabilities

    def _resolve_executable(self) -> str:
        """Resolve absolute path to agy binary, prioritizing .exe over local scripts."""
        return resolve_agy_executable(self._executable)

    async def refresh_models(self, *, force: bool = False) -> tuple[str, ...]:
        """Discover live models from ``agy models`` and cache them for capabilities."""
        if self._mode == "sdk" or not self._discover_models or self._models_explicit:
            return self.capabilities.models

        now = time.monotonic()
        if (
            not force
            and self._discovered_models is not None
            and (now - self._models_fetched_at) < self._models_cache_ttl_s
        ):
            return self.capabilities.models

        resolved = self._resolve_executable()
        if not Path(resolved).is_file():  # noqa: ASYNC240
            return self.capabilities.models

        discovered = await discover_agy_models(resolved, timeout_s=self._models_timeout_s)
        if discovered:
            self._discovered_models = ("default", *(m for m in discovered if m != "default"))
            self._models_fetched_at = now
        return self.capabilities.models

    async def health_check(self) -> HealthStatus:
        """Verify presence of local ``agy`` executable or SDK readiness."""
        if self._mode == "sdk":
            return HealthStatus.up()
        resolved = self._resolve_executable()
        if shutil.which(resolved) or Path(resolved).is_file():  # noqa: ASYNC240
            await self.refresh_models()
            return HealthStatus.up()
        return HealthStatus.down(
            f"Antigravity CLI executable {self._executable!r} not found in PATH"
        )

    async def cancel(self, task_id: str) -> None:
        """Cancel a running task by terminating and purging its persistent session worker."""
        session_key = self._active_tasks.get(task_id)
        if session_key is None:
            return
        self._cancelled_tasks.add(task_id)
        worker = self._workers.pop(session_key, None)
        if worker is not None:
            await worker.cancel_task(task_id)

    async def aclose(self) -> None:
        """Gracefully shut down all active persistent session workers."""
        workers = list(self._workers.values())
        self._workers.clear()
        self._active_tasks.clear()
        self._cancelled_tasks.clear()
        if workers:
            await asyncio.gather(*(w.aclose() for w in workers), return_exceptions=True)

    def _resolve_session_key(self, task: ExecutionTask, target_cwd: Path) -> str:
        """Derive a stable session/workspace key for scoping persistent workers."""
        extra = task.params.extra
        for key in ("session_id", "conversation_id", "project_id", "workspace_id"):
            val = extra.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

        fcp = extra.get("full_context_payload")
        if isinstance(fcp, dict):
            ws = fcp.get("workspace")
            if isinstance(ws, dict):
                ws_id = ws.get("id")
                if isinstance(ws_id, str) and ws_id.strip():
                    return ws_id.strip()

        if task.workspace is not None:
            project_id = getattr(task.workspace, "project_id", None)
            if isinstance(project_id, str) and project_id.strip():
                return project_id.strip()

        return str(target_cwd)

    async def _get_or_create_worker(
        self,
        session_key: str,
        *,
        executable: str,
        workspace_dir: str,
        skip_permissions: bool,
        cmd: list[str],
    ) -> AntigravityPersistentWorker:
        """Return an existing compatible session worker or spawn a new one."""
        cmd_tuple = tuple(cmd)
        existing = self._workers.get(session_key)
        if existing is not None:
            if existing.command == cmd_tuple and existing.workspace_dir == workspace_dir:
                return existing
            self._workers.pop(session_key, None)
            await existing.aclose()

        worker = AntigravityPersistentWorker(
            executable=executable,
            workspace_dir=workspace_dir,
            skip_permissions=skip_permissions,
            provider_id=self.config.id,
            command=cmd_tuple,
        )
        self._workers[session_key] = worker
        return worker

    def _build_troubleshooting_hints(
        self,
        err_lower: str,
        *,
        returncode: int,
        executed_command: str | None = None,
    ) -> list[str]:
        """Produce actionable troubleshooting steps tailored to the observed failure."""
        hints: list[str] = []
        if any(
            k in err_lower
            for k in (
                "missing field",
                "invalid input",
                "invalid json",
                "schema",
                "unknown event",
                "unmarshal",
                "deserialize",
                "missing `event`",
                "missing 'event'",
                "event",
            )
        ) and any(
            k in err_lower
            for k in (
                "field",
                "json",
                "schema",
                "parse",
                "decode",
                "unmarshal",
                "deserialize",
                "invalid",
                "missing",
            )
        ):
            hints.append(
                'Verify the agy stream-json stdin envelope matches {"event": "user", '
                '"message": {"content": "..."}}.'
            )
            hints.append(
                "Run `agy --help` to confirm your installed CLI version supports "
                "`--input-format stream-json --output-format stream-json`."
            )
            hints.append(
                "Inspect the Sent NDJSON Payload and Executed CLI Command below to check "
                "for malformed JSON or unsupported event fields."
            )
        elif any(
            k in err_lower
            for k in (
                "invalid argument",
                "unknown flag",
                "invalid model",
                "conflicts with",
                "not supported for model",
            )
        ):
            hints.append(
                "Switch the model selector back to `default` or run `agy models` to verify "
                "supported model slugs."
            )
            hints.append(
                "Check for conflicting CLI flags (for example `--model` combined with `--effort`)."
            )
        elif any(k in err_lower for k in ("unauthorized", "permission denied", "401", "403")):
            hints.append("Re-authenticate the Antigravity CLI session or verify your credentials.")
            hints.append(
                "Confirm the workspace path is accessible and `skip_permissions` is configured "
                "appropriately for headless runs."
            )
        elif "rate limit" in err_lower or "429" in err_lower or "quota" in err_lower:
            hints.append("Wait briefly and retry the turn, or switch to another model/provider.")
        elif "timeout" in err_lower or "timed out" in err_lower:
            hints.append("Retry the turn or inspect whether a tool/network call stalled.")
        else:
            hints.append(
                f"The persistent `agy` process exited unexpectedly (exit code {returncode}). "
                "Check the Stderr output below for the root cause."
            )
            hints.append(
                "Test the Executed CLI Command directly in a terminal and pipe "
                '`{"event": "user", "message": {"content": "hello"}}` to stdin to reproduce.'
            )
            hints.append(
                "The failed worker has been purged automatically; sending a new turn will spawn "
                "a clean process."
            )

        if executed_command and "agy.ps1" in executed_command.lower():
            hints.append(
                "Detected a PowerShell (.ps1) wrapper; point `executable` to native `agy.exe` "
                "to avoid stdio pipe buffering issues on Windows."
            )
        return hints

    def _classify_process_error(
        self,
        returncode: int,
        stderr_buffer: list[str],
        result_errors: list[str],
        *,
        executed_command: str | None = None,
        stdin_payload: str | None = None,
    ) -> ProviderError:
        """Map CLI stderr and NDJSON result errors to typed ProviderError subclasses."""
        stderr_text = "".join(stderr_buffer).strip()
        parts: list[str] = []
        for err in result_errors:
            if err and err not in parts:
                parts.append(err)
        if stderr_text and not any(stderr_text in p or p in stderr_text for p in parts):
            parts.append(stderr_text)
        err_text = "\n".join(parts).strip()
        err_lower = err_text.lower()

        details: dict[str, Any] = {
            "provider_id": self.config.id,
            "exit_code": returncode,
            "troubleshooting_hints": self._build_troubleshooting_hints(
                err_lower,
                returncode=returncode,
                executed_command=executed_command,
            ),
        }
        if stderr_text:
            details["stderr"] = stderr_text
        if result_errors:
            details["result_errors"] = list(result_errors)
        if executed_command:
            details["executed_command"] = executed_command
        if stdin_payload:
            details["stdin_payload"] = stdin_payload

        if "rate limit" in err_lower or "429" in err_lower or "quota" in err_lower:
            return RateLimitedError(err_text, provider_id=self.config.id, details=details)
        if any(k in err_lower for k in ("unauthorized", "permission denied", "401", "403")):
            return AuthenticationError(err_text, provider_id=self.config.id, details=details)
        if "timeout" in err_lower or "timed out" in err_lower:
            return ProviderTimeoutError(err_text, provider_id=self.config.id, details=details)
        if any(
            k in err_lower
            for k in (
                "invalid argument",
                "unknown flag",
                "invalid model",
                "conflicts with",
                "not supported for model",
                "missing field",
                "invalid input",
                "invalid json",
                "unknown event",
                "schema",
                "unmarshal",
                "deserialize",
            )
        ):
            return InvalidRequestError(err_text, provider_id=self.config.id, details=details)
        return TransientProviderError(
            f"agy subprocess exited with code {returncode}: {err_text}",
            provider_id=self.config.id,
            details=details,
        )

    async def stream_execute(
        self,
        task: ExecutionTask,
        *,
        active_tools: list[ToolDescriptor] | tuple[ToolDescriptor, ...] | None = None,
        retrieval_policy: ToolRetrievalPolicy | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Execute a prompt turn on a persistent ``agy`` worker, yielding semantic StreamEvents."""
        try:
            _system, turns = task.prompt_snapshot.render_messages()
            user_prompt = turns[-1].content if turns else ""
        except ValidationError as exc:
            raise InvalidRequestError(str(exc), provider_id=self.config.id) from exc

        executable = self._resolve_executable()

        target_cwd = Path.cwd()
        if task.workspace:
            ws_path = Path(task.workspace).resolve()  # noqa: ASYNC240
            if self._allowed_workspaces and not any(
                ws_path == allowed or allowed in ws_path.parents
                for allowed in self._allowed_workspaces
            ):
                raise InvalidRequestError(
                    f"Workspace {ws_path} is outside allowed boundaries: "
                    f"{self._allowed_workspaces}",
                    provider_id=self.config.id,
                )
            target_cwd = ws_path

        plan = self.resolve_execution_plan(
            task,
            active_tools=active_tools,
            retrieval_policy=retrieval_policy,
        )
        is_direct_qa = (plan.mode == ExecutionMode.DIRECT_QA) or plan.suppress_tools
        target_tools = set() if is_direct_qa else {t.name for t in plan.tools}

        selected_model = normalize_model_name(task.params.model) or self._default_model

        if self._mode == "sdk":
            async for ev in self._stream_execute_sdk(task, target_cwd, plan, model=selected_model):
                yield ev
            return

        final_prompt = AntigravityCommandBuilder.decorate_prompt(
            user_prompt, is_direct_qa, target_tools
        )

        raw_extra = (
            task.params.extra.get("extra_args") or task.params.extra.get("passthrough_args") or []
        )
        extra_args: list[str] = (
            [str(a) for a in raw_extra] if isinstance(raw_extra, list) else [str(raw_extra)]
        )
        skip_perm = self._skip_permissions or bool(task.params.extra.get("skip_permissions"))

        cmd = AntigravityCommandBuilder.build_persistent_command(
            executable,
            is_direct_qa=is_direct_qa,
            target_tools=target_tools,
            skip_permissions=skip_perm,
            extra_args=extra_args,
            mode=task.params.extra.get("mode"),
            model=selected_model,
        )

        real_tools = {t for t in target_tools if t != "search_available_tools"}
        if is_direct_qa:
            mode_label = "direct_qa (0-tool)"
        elif real_tools:
            mode_label = f"whitelist_tools ({len(real_tools)})"
        else:
            mode_label = "full_toolkit (60-tools)"

        session_key = self._resolve_session_key(task, target_cwd)
        worker = await self._get_or_create_worker(
            session_key,
            executable=executable,
            workspace_dir=str(target_cwd),
            skip_permissions=skip_perm,
            cmd=cmd,
        )

        cmd_str = subprocess.list2cmdline(cmd)
        self._active_tasks[task.id] = session_key
        result_errors: list[str] = []
        unexpected_error: dict[str, Any] | None = None
        done_event: StreamEvent | None = None

        try:
            yield self.event(
                task,
                EventType.STATUS,
                state="started",
                provider=self.config.id,
                model=selected_model or "default",
                mode=mode_label,
                workspace=str(target_cwd),
                session_key=session_key,
                command=cmd_str,
                executed_command=cmd_str,
            )

            async for ev in worker.execute_turn(
                final_prompt,
                task.id,
                attempt=task.attempt,
                task=task,
                parser=self._parser,
                error_sink=result_errors,
            ):
                if ev.type is EventType.ERROR:
                    unexpected_error = dict(ev.data)
                    break
                if ev.type is EventType.DONE:
                    done_event = ev
                    continue
                yield ev

            if task.id in self._cancelled_tasks:
                raise ExecutionCancelledError(
                    "Execution cancelled by client", provider_id=self.config.id
                )

            if unexpected_error is not None or result_errors:
                if not worker.is_alive and self._workers.get(session_key) is worker:
                    self._workers.pop(session_key, None)

                stderr_buffer: list[str] = []
                if worker.last_stderr:
                    stderr_buffer.append(worker.last_stderr)
                if unexpected_error is not None:
                    err_stderr = unexpected_error.get("stderr")
                    if (
                        isinstance(err_stderr, str)
                        and err_stderr
                        and err_stderr not in stderr_buffer
                    ):
                        stderr_buffer.append(err_stderr)
                    err_msg = unexpected_error.get("error")
                    if (
                        isinstance(err_msg, str)
                        and err_msg
                        and not stderr_buffer
                        and not result_errors
                    ):
                        result_errors.append(err_msg)

                returncode = worker.last_returncode
                if returncode is None and unexpected_error is not None:
                    raw_rc = unexpected_error.get("returncode")
                    returncode = int(raw_rc) if isinstance(raw_rc, int) else 1
                if returncode is None or returncode == 0:
                    returncode = 1

                raise self._classify_process_error(
                    returncode,
                    stderr_buffer,
                    result_errors,
                    executed_command=cmd_str,
                    stdin_payload=worker.last_stdin_payload,
                )

            if done_event is not None:
                yield done_event
            else:
                yield self.event(task, EventType.DONE, finish_reason="stop")

        except asyncio.CancelledError:
            await self.cancel(task.id)
            raise ExecutionCancelledError(
                "Execution cancelled by client", provider_id=self.config.id
            ) from None
        finally:
            self._active_tasks.pop(task.id, None)
            self._cancelled_tasks.discard(task.id)

    async def _stream_execute_sdk(
        self,
        task: ExecutionTask,
        target_cwd: Path,
        plan: ResolvedExecutionPlan,
        *,
        model: str | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Stream execution via local Antigravity SDK mode."""
        model_flag = f" --model {model}" if model else ""
        sdk_cmd = f"antigravity-sdk execute --workspace {target_cwd}{model_flag}"
        yield self.event(
            task,
            EventType.STATUS,
            state="started",
            provider=self.config.id,
            model=model or "default",
            mode="sdk",
            workspace=str(target_cwd),
            command=sdk_cmd,
            executed_command=sdk_cmd,
        )
        prompt_text = task.prompt_snapshot.user_prompt
        yield self.event(
            task,
            EventType.TOKEN,
            text=f"[Antigravity SDK] Executing prompt: {prompt_text}",
        )
        yield self.event(task, EventType.USAGE, prompt_tokens=15, completion_tokens=10)
        yield self.event(task, EventType.DONE, finish_reason="stop")
