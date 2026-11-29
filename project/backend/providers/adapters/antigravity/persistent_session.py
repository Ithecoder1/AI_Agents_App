"""Persistent multi-turn NDJSON process session worker for Antigravity (`agy`).

Maintains a single long-lived ``agy`` subprocess per active session using piped
``--input-format stream-json --output-format stream-json`` communication so consecutive
turns reuse warm in-memory state without cold-start delays.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import subprocess
import sys
import threading
from collections import deque
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import IO, Protocol

from app.domain.enums import EventType
from app.domain.errors import ExecutionCancelledError, ProviderUnavailableError
from app.domain.models import ExecutionTask, StreamEvent

from providers.adapters.antigravity.stream import (
    AntigravityStreamParser,
    TaskIdentity,
    TurnParseState,
)


@dataclass(frozen=True, slots=True)
class _TurnTaskRef:
    """Lightweight TaskIdentity used when execute_turn is invoked without an ExecutionTask."""

    id: str
    attempt: int = 1


class _AsyncWriter(Protocol):
    def write(self, data: bytes) -> object: ...
    async def drain(self) -> None: ...
    def close(self) -> None: ...


class _AsyncReader(Protocol):
    async def readline(self) -> bytes: ...


class _ProcessLike(Protocol):
    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    @property
    def stdin(self) -> _AsyncWriter | None: ...

    @property
    def stdout(self) -> _AsyncReader | None: ...

    @property
    def stderr(self) -> _AsyncReader | None: ...

    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    async def wait(self) -> int: ...


class _PopenStdinAdapter:
    """Async StreamWriter-compatible wrapper around a blocking ``subprocess.Popen.stdin``."""

    def __init__(self, stream: IO[bytes]) -> None:
        self._stream = stream
        self._pending = bytearray()
        self._closed = False

    def write(self, data: bytes) -> None:
        if self._closed:
            raise BrokenPipeError("stdin is closed")
        self._pending.extend(data)

    async def drain(self) -> None:
        if not self._pending:
            return
        chunk = bytes(self._pending)
        self._pending.clear()
        await asyncio.to_thread(self._write_and_flush, chunk)

    def _write_and_flush(self, chunk: bytes) -> None:
        self._stream.write(chunk)
        self._stream.flush()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(OSError, ValueError):
            self._stream.close()

    async def wait_closed(self) -> None:
        return None


class _QueueReaderAdapter:
    """Async StreamReader-compatible adapter fed by a daemon thread reading blocking pipes."""

    def __init__(self, stream: IO[bytes], loop: asyncio.AbstractEventLoop) -> None:
        self._queue: asyncio.Queue[bytes] = asyncio.Queue()
        self._eof = False
        self._thread = threading.Thread(
            target=self._pump,
            args=(stream, loop, self._queue),
            daemon=True,
        )
        self._thread.start()

    @staticmethod
    def _pump(
        stream: IO[bytes],
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[bytes],
    ) -> None:
        try:
            for line in iter(stream.readline, b""):
                if loop.is_closed():
                    break
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(queue.put_nowait, line)
        except (OSError, ValueError):
            pass
        finally:
            with contextlib.suppress(OSError, ValueError):
                stream.close()
            if not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(queue.put_nowait, b"")

    async def readline(self) -> bytes:
        if self._eof:
            return b""
        chunk = await self._queue.get()
        if not chunk:
            self._eof = True
        return chunk


class _PopenProcessAdapter:
    """Persistent fallback process wrapper for event loops without subprocess support."""

    def __init__(self, popen: subprocess.Popen[bytes], loop: asyncio.AbstractEventLoop) -> None:
        self._popen = popen
        self._stdin = _PopenStdinAdapter(popen.stdin) if popen.stdin is not None else None
        self._stdout = _QueueReaderAdapter(popen.stdout, loop) if popen.stdout is not None else None
        self._stderr = _QueueReaderAdapter(popen.stderr, loop) if popen.stderr is not None else None

    @property
    def pid(self) -> int:
        return self._popen.pid

    @property
    def returncode(self) -> int | None:
        return self._popen.poll()

    @property
    def stdin(self) -> _AsyncWriter | None:
        return self._stdin

    @property
    def stdout(self) -> _AsyncReader | None:
        return self._stdout

    @property
    def stderr(self) -> _AsyncReader | None:
        return self._stderr

    def terminate(self) -> None:
        self._popen.terminate()

    def kill(self) -> None:
        self._popen.kill()

    async def wait(self) -> int:
        return await asyncio.to_thread(self._popen.wait)


def _spawn_popen_sync(
    cmd: list[str],
    cwd: str,
    env: dict[str, str],
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=env,
    )


def _run_taskkill_sync(pid: int) -> None:
    subprocess.run(
        ["taskkill", "/T", "/F", "/PID", str(pid)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


def build_user_turn_payload(prompt: str) -> dict[str, object]:
    """Construct the ``agy`` stream-json NDJSON user turn envelope."""
    return {
        "event": "user",
        "message": {"content": prompt},
    }


def format_user_turn_ndjson(prompt: str) -> str:
    """Serialize one user prompt turn as an NDJSON line for ``agy --input-format stream-json``."""
    return json.dumps(build_user_turn_payload(prompt), ensure_ascii=False) + "\n"


def _default_event_factory(
    task: TaskIdentity, event_type: EventType, **data: object
) -> StreamEvent:
    return StreamEvent(task_id=task.id, attempt=task.attempt, type=event_type, data=data)


def _close_subprocess_transport(proc: _ProcessLike) -> None:
    """Close asyncio's internal subprocess transport cleanly on Windows Proactor loops."""
    transport = getattr(proc, "_transport", None)
    if transport is not None and hasattr(transport, "close"):
        with contextlib.suppress(OSError, RuntimeError):
            transport.close()


class AntigravityPersistentWorker:
    """Manages a persistent ``agy`` NDJSON worker subprocess across consecutive turns."""

    def __init__(
        self,
        executable: str,
        workspace_dir: str,
        skip_permissions: bool = True,
        *,
        extra_args: Sequence[str] = (),
        env: Mapping[str, str] | None = None,
        provider_id: str = "antigravity",
        command: Sequence[str] | None = None,
    ) -> None:
        self.executable = executable
        self.workspace_dir = workspace_dir
        self.skip_permissions = skip_permissions
        self._extra_args = tuple(extra_args)
        self._env = dict(env) if env is not None else None
        self._provider_id = provider_id
        self._explicit_command = tuple(command) if command is not None else None
        self._process: _ProcessLike | None = None
        self._lock = asyncio.Lock()
        self._stderr_task: asyncio.Task[None] | None = None
        self._turn_stderr: deque[str] = deque(maxlen=200)
        self._last_returncode: int | None = None
        self._last_stdin_payload: str | None = None
        self._cancelled_task_ids: set[str] = set()
        self._default_parser = AntigravityStreamParser(event_factory=_default_event_factory)

    @property
    def command(self) -> tuple[str, ...]:
        """Exact command-line argv used to launch this persistent worker."""
        if self._explicit_command is not None:
            return self._explicit_command

        base_flags = [
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
        ]
        if sys.platform == "win32" and self.executable.lower().endswith((".cmd", ".bat")):
            cmd = ["cmd.exe", "/c", self.executable, *base_flags]
        else:
            cmd = [self.executable, *base_flags]

        if self.skip_permissions:
            cmd.append("--dangerously-skip-permissions")
        if self._extra_args:
            cmd.extend(self._extra_args)
        return tuple(cmd)

    @property
    def pid(self) -> int | None:
        """OS PID of the running subprocess, or ``None`` if not started."""
        if self._process is None:
            return None
        return self._process.pid

    @property
    def is_alive(self) -> bool:
        """Whether the underlying subprocess is currently running."""
        return self._process is not None and self._process.returncode is None

    @property
    def last_returncode(self) -> int | None:
        """Return code observed when the subprocess last exited."""
        if self._process is not None and self._process.returncode is not None:
            return self._process.returncode
        return self._last_returncode

    @property
    def last_stderr(self) -> str:
        """Stderr output captured during the most recent turn."""
        return "".join(self._turn_stderr).strip()

    @property
    def last_stdin_payload(self) -> str | None:
        """Last NDJSON input line sent to stdin (truncated for safe diagnostics)."""
        return self._last_stdin_payload

    async def ensure_started(self) -> None:
        """Start the persistent ``agy`` subprocess if not already running."""
        if self._process is not None and self._process.returncode is None:
            return

        await self._cancel_stderr_task()

        cmd = list(self.command)
        env = dict(self._env) if self._env is not None else os.environ.copy()

        try:
            proc: _ProcessLike = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.workspace_dir,
                env=env,
            )
        except NotImplementedError:
            loop = asyncio.get_running_loop()
            try:
                popen = await asyncio.to_thread(_spawn_popen_sync, cmd, self.workspace_dir, env)
            except OSError as exc:
                raise ProviderUnavailableError(
                    f"Failed to start agy process ({self.executable}): {exc}",
                    provider_id=self._provider_id,
                    details={
                        "provider_id": self._provider_id,
                        "executed_command": subprocess.list2cmdline(cmd),
                        "troubleshooting_hints": [
                            f"Verify the executable `{self.executable}` exists and is on PATH.",
                            "On Windows, configure `executable` to point to native `agy.exe`.",
                        ],
                    },
                ) from exc
            proc = _PopenProcessAdapter(popen, loop)
        except OSError as exc:
            raise ProviderUnavailableError(
                f"Failed to start agy process ({self.executable}): {exc}",
                provider_id=self._provider_id,
                details={
                    "provider_id": self._provider_id,
                    "executed_command": subprocess.list2cmdline(cmd),
                    "troubleshooting_hints": [
                        f"Verify the executable `{self.executable}` exists and is on PATH.",
                        "On Windows, configure `executable` to point to native `agy.exe`.",
                    ],
                },
            ) from exc

        self._process = proc
        self._last_returncode = None
        if proc.stderr is not None:
            self._stderr_task = asyncio.create_task(self._drain_stderr(proc.stderr))

    async def _drain_stderr(self, stderr: _AsyncReader) -> None:
        """Continuously drain stderr in the background to avoid OS pipe buffer deadlocks."""
        try:
            while True:
                line = await stderr.readline()
                if not line:
                    break
                self._turn_stderr.append(line.decode("utf-8", errors="replace"))
        except asyncio.CancelledError:
            return
        except (OSError, ValueError):
            return

    async def _cancel_stderr_task(self) -> None:
        task = self._stderr_task
        self._stderr_task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _flush_stderr_after_exit(self) -> None:
        task = self._stderr_task
        if task is None:
            return
        if not task.done():
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=0.5)
        if task.done():
            self._stderr_task = None

    async def _reap_dead_process(self, proc: _ProcessLike) -> int | None:
        if proc.returncode is None:
            with contextlib.suppress(
                TimeoutError, asyncio.TimeoutError, ProcessLookupError, OSError
            ):
                await asyncio.wait_for(proc.wait(), timeout=1.0)
        await self._flush_stderr_after_exit()
        self._last_returncode = proc.returncode
        _close_subprocess_transport(proc)
        if self._process is proc:
            self._process = None
        return self._last_returncode

    async def execute_turn(
        self,
        prompt: str,
        task_id: str,
        *,
        attempt: int = 1,
        task: ExecutionTask | None = None,
        parser: AntigravityStreamParser | None = None,
        error_sink: list[str] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Send one NDJSON prompt turn to the persistent process and stream its events."""
        task_ref: TaskIdentity = task if task is not None else _TurnTaskRef(task_id, attempt)
        active_parser = parser if parser is not None else self._default_parser

        async with self._lock:
            if task_id in self._cancelled_task_ids:
                self._cancelled_task_ids.discard(task_id)
                raise ExecutionCancelledError(
                    "Execution cancelled by client", provider_id=self._provider_id
                )

            await self.ensure_started()
            if task_id in self._cancelled_task_ids:
                await self.terminate()
                raise ExecutionCancelledError(
                    "Execution cancelled by client", provider_id=self._provider_id
                )
            proc = self._process
            if proc is None or proc.stdin is None or proc.stdout is None:
                raise ProviderUnavailableError(
                    "agy persistent process stdio pipes are unavailable",
                    provider_id=self._provider_id,
                )

            self._turn_stderr.clear()
            self._last_returncode = None
            state = TurnParseState()
            payload = format_user_turn_ndjson(prompt)
            stripped_payload = payload.strip()
            self._last_stdin_payload = (
                stripped_payload[:2000] + "... [truncated]"
                if len(stripped_payload) > 2000
                else stripped_payload
            )

            try:
                try:
                    proc.stdin.write(payload.encode("utf-8"))
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError, OSError) as exc:
                    if task_id in self._cancelled_task_ids:
                        raise ExecutionCancelledError(
                            "Execution cancelled by client", provider_id=self._provider_id
                        ) from None
                    rc = await self._reap_dead_process(proc)
                    yield StreamEvent.create(
                        task_ref.id,
                        task_ref.attempt,
                        EventType.ERROR,
                        error=f"agy process stdin closed unexpectedly: {exc}",
                        returncode=rc,
                        stderr=self.last_stderr,
                    )
                    return

                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        if task_id in self._cancelled_task_ids:
                            raise ExecutionCancelledError(
                                "Execution cancelled by client", provider_id=self._provider_id
                            )
                        rc = await self._reap_dead_process(proc)
                        yield StreamEvent.create(
                            task_ref.id,
                            task_ref.attempt,
                            EventType.ERROR,
                            error="agy process terminated unexpectedly",
                            returncode=rc,
                            stderr=self.last_stderr,
                        )
                        break

                    line_str = line.decode("utf-8", errors="replace").strip()
                    if not line_str:
                        continue

                    parsed = active_parser.parse_line(
                        line_str,
                        task_ref,
                        state,
                        error_sink=error_sink,
                    )
                    for event in parsed.events:
                        yield event

                    if parsed.turn_complete:
                        if task_id in self._cancelled_task_ids:
                            raise ExecutionCancelledError(
                                "Execution cancelled by client", provider_id=self._provider_id
                            )
                        for final_event in active_parser.finalize_turn(
                            task_ref,
                            state,
                            emit_done=not state.has_error,
                        ):
                            yield final_event
                        break

            except asyncio.CancelledError:
                self._cancelled_task_ids.add(task_id)
                await self.terminate()
                raise ExecutionCancelledError(
                    "Execution cancelled by client", provider_id=self._provider_id
                ) from None
            finally:
                self._cancelled_task_ids.discard(task_id)

    async def cancel_task(self, task_id: str) -> None:
        """Mark *task_id* as cancelled and terminate the active subprocess tree."""
        self._cancelled_task_ids.add(task_id)
        await self.terminate()

    async def terminate(self) -> None:
        """Force-terminate the subprocess tree cleanly (Windows ``taskkill /T /F`` or POSIX)."""
        proc = self._process
        self._process = None
        if proc is None:
            await self._cancel_stderr_task()
            return

        if proc.stdin is not None:
            with contextlib.suppress(OSError, RuntimeError):
                proc.stdin.close()

        try:
            if proc.returncode is None:
                if sys.platform == "win32" and proc.pid:
                    await self._taskkill_tree(proc)
                else:
                    proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), timeout=2.0)
                    except (TimeoutError, asyncio.TimeoutError):
                        with contextlib.suppress(ProcessLookupError, OSError):
                            proc.kill()
                        with contextlib.suppress(
                            TimeoutError, asyncio.TimeoutError, ProcessLookupError, OSError
                        ):
                            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except (ProcessLookupError, OSError):
            pass
        finally:
            self._last_returncode = proc.returncode
            _close_subprocess_transport(proc)
            await self._cancel_stderr_task()

    async def _taskkill_tree(self, proc: _ProcessLike) -> None:
        """Terminate a Windows process and all child processes via ``taskkill /T /F``."""
        pid = proc.pid
        try:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/T",
                "/F",
                "/PID",
                str(pid),
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=5.0)
        except NotImplementedError:
            await asyncio.to_thread(_run_taskkill_sync, pid)
        except (OSError, TimeoutError, asyncio.TimeoutError):
            with contextlib.suppress(ProcessLookupError, OSError):
                proc.kill()

        with contextlib.suppress(TimeoutError, asyncio.TimeoutError, ProcessLookupError, OSError):
            await asyncio.wait_for(proc.wait(), timeout=2.0)

    async def aclose(self, *, timeout_s: float = 3.0) -> None:
        """Gracefully close stdin, wait up to ``timeout_s`` seconds, then terminate if alive."""
        proc = self._process
        if proc is None:
            await self._cancel_stderr_task()
            return

        if proc.returncode is None:
            if proc.stdin is not None:
                with contextlib.suppress(OSError, RuntimeError):
                    proc.stdin.close()
                wait_closed = getattr(proc.stdin, "wait_closed", None)
                if callable(wait_closed):
                    with contextlib.suppress(
                        OSError, RuntimeError, TimeoutError, asyncio.TimeoutError
                    ):
                        res = wait_closed()
                        if inspect.isawaitable(res):
                            await asyncio.wait_for(res, timeout=0.5)
            try:
                await asyncio.wait_for(proc.wait(), timeout=timeout_s)
            except (TimeoutError, asyncio.TimeoutError):
                await self.terminate()
                return
            except (ProcessLookupError, OSError):
                pass

        self._last_returncode = proc.returncode
        self._process = None
        _close_subprocess_transport(proc)
        await self._cancel_stderr_task()
