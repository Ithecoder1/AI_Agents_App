"""Unit and contract tests for AntigravityProvider and AntigravityPersistentWorker."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from app.domain.enums import EventType, ExecutionMode
from app.domain.errors import (
    AuthenticationError,
    ExecutionCancelledError,
    InvalidRequestError,
    ProviderTimeoutError,
    RateLimitedError,
    TransientProviderError,
)
from app.domain.models import (
    AgentProviderConfig,
    MetricsEvent,
    TextDeltaEvent,
    ThoughtEvent,
    ToolCallEvent,
    ToolResultEvent,
)
from app.domain.ports.agent_provider import IAgentProvider
from app.domain.tools import ToolDescriptor
from providers.adapters.antigravity import AntigravityPersistentWorker, AntigravityProvider

from tests.contract.provider_contract import ProviderContractTests
from tests.factories import make_deps, running_task


def _make_provider(**options: object) -> AntigravityProvider:
    config = AgentProviderConfig(
        id="antigravity",
        kind="antigravity",
        display_name="Antigravity Headless",
        adapter="providers.adapters.antigravity:AntigravityProvider",
        options=options,
    )
    deps = make_deps()
    return AntigravityProvider(config, deps)


def _make_mock_process(
    stdout_lines: Sequence[bytes] = (),
    stderr_lines: Sequence[bytes] = (),
    *,
    returncode: int | None = None,
    exit_code: int = 0,
    feed_eof_stdout: bool = False,
    pid: int = 4242,
) -> tuple[MagicMock, list[bytes]]:
    """Build a mock asyncio.subprocess.Process capturing stdin payloads."""
    written: list[bytes] = []
    proc = MagicMock()
    proc.pid = pid
    proc.returncode = returncode

    stdin_mock = MagicMock()
    stdin_mock.write = MagicMock(side_effect=written.append)
    stdin_mock.drain = AsyncMock(return_value=None)
    stdin_mock.close = MagicMock()
    stdin_mock.wait_closed = AsyncMock(return_value=None)
    proc.stdin = stdin_mock

    stdout_reader = asyncio.StreamReader()
    for line in stdout_lines:
        stdout_reader.feed_data(line)
    if feed_eof_stdout:
        stdout_reader.feed_eof()
    proc.stdout = stdout_reader

    stderr_reader = asyncio.StreamReader()
    for line in stderr_lines:
        stderr_reader.feed_data(line)
    stderr_reader.feed_eof()
    proc.stderr = stderr_reader

    async def _wait() -> int:
        proc.returncode = exit_code
        return exit_code

    proc.wait = AsyncMock(side_effect=_wait)
    proc.terminate = MagicMock()
    proc.kill = MagicMock()
    return proc, written


def _extract_stdin_prompts(written: list[bytes]) -> list[str]:
    joined = b"".join(written).decode("utf-8")
    prompts: list[str] = []
    for raw_line in joined.splitlines():
        if raw_line.strip():
            payload = json.loads(raw_line)
            assert payload["event"] == "user"
            assert isinstance(payload["message"], dict)
            prompts.append(str(payload["message"]["content"]))
    return prompts


_FAKE_AGY_SCRIPT = r"""
import json
import os
import sys
import time

args = sys.argv[1:]
if args and args[0] == "models":
    sys.exit(0)

slow_delay = float(os.environ.get("FAKE_AGY_DELAY_S", "0"))
ignore_eof = os.environ.get("FAKE_AGY_IGNORE_EOF", "0") == "1"
completion_mode = os.environ.get("FAKE_AGY_COMPLETION", "result")

turn = 0
history = []

while True:
    raw = sys.stdin.readline()
    if not raw:
        if ignore_eof:
            time.sleep(30)
        break
    raw = raw.strip()
    if not raw:
        continue
    msg = json.loads(raw)
    inner_msg = msg.get("message")
    if msg.get("event") != "user" or not isinstance(inner_msg, dict) or "content" not in inner_msg:
        err_text = "invalid input schema: missing field 'event'=='user' or 'message.content'"
        sys.stdout.write(
            json.dumps({"event": "error", "error": err_text}) + "\n"
        )
        sys.stdout.flush()
        sys.exit(1)
    prompt = str(inner_msg["content"])
    turn += 1
    history.append(prompt)

    if slow_delay > 0:
        sys.stdout.write(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {"step_type": "agent_response", "text_delta": "starting..."},
                }
            )
            + "\n"
        )
        sys.stdout.flush()
        time.sleep(slow_delay)

    if completion_mode == "result":
        sys.stdout.write(
            json.dumps(
                {
                    "event": "init",
                    "conversation_id": f"conv-{os.getpid()}",
                    "init": {"tools": ["view_file"], "pid": os.getpid()},
                }
            )
            + "\n"
        )
        text_line = (
            f"turn={turn}|pid={os.getpid()}|history={len(history)}|{prompt}"
        )
        sys.stdout.write(
            json.dumps(
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "agent_response",
                        "text_delta": text_line,
                    },
                }
            )
            + "\n"
        )
        sys.stdout.write(
            json.dumps(
                {
                    "event": "result",
                    "result": {
                        "status": "SUCCESS",
                        "usage": {"input_tokens": 10 * turn, "output_tokens": 5 * turn},
                    },
                }
            )
            + "\n"
        )
    elif completion_mode == "turn_completed":
        prev_prompt = history[-2] if len(history) > 1 else ""
        token_text = f"turn={turn}|pid={os.getpid()}|prev={prev_prompt}|{prompt}"
        sys.stdout.write(
            json.dumps(
                {
                    "type": "token",
                    "text": token_text,
                    "pid": os.getpid(),
                }
            )
            + "\n"
        )
        sys.stdout.write(
            json.dumps({"type": "turn_completed", "pid": os.getpid(), "turn": turn}) + "\n"
        )
    elif completion_mode == "status_completed":
        sys.stdout.write(
            json.dumps({"type": "token", "text": f"ok:{prompt}", "pid": os.getpid()}) + "\n"
        )
        sys.stdout.write(
            json.dumps({"type": "status", "status": "COMPLETED", "pid": os.getpid()}) + "\n"
        )
    sys.stdout.flush()
"""


def _create_fake_agy_shim(directory: Path, *, name: str = "fake_agy") -> Path:
    """Create a runnable cross-platform fake ``agy`` executable shim backed by Python."""
    script_path = directory / f"{name}.py"
    script_path.write_text(_FAKE_AGY_SCRIPT, encoding="utf-8")

    if sys.platform == "win32":
        shim = directory / f"{name}.cmd"
        shim.write_text(
            f'@echo off\r\n"{sys.executable}" -u "{script_path}" %*\r\n',
            encoding="utf-8",
        )
        return shim

    shim = directory / name
    shim.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -u "{script_path}" "$@"\n',
        encoding="utf-8",
    )
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    return shim


# --------------------------------------------------------------------------- #
# Provider Contract Suite (tests/contract/provider_contract.py)
# --------------------------------------------------------------------------- #


class TestAntigravityProviderContract(ProviderContractTests):
    """Run the full IAgentProvider contract suite against persistent AntigravityProvider."""

    _tmp_dir: Path | None = None
    _shim_path: Path | None = None
    _slow_shim_path: Path | None = None

    @classmethod
    def setup_class(cls) -> None:
        cls._tmp_dir = Path(tempfile.mkdtemp(prefix="agy_contract_"))
        cls._shim_path = _create_fake_agy_shim(cls._tmp_dir, name="fake_agy_fast")

        slow_script = cls._tmp_dir / "fake_agy_slow.py"
        slow_script.write_text(
            "import os\nos.environ['FAKE_AGY_DELAY_S'] = '5.0'\n" + _FAKE_AGY_SCRIPT,
            encoding="utf-8",
        )
        if sys.platform == "win32":
            slow_shim = cls._tmp_dir / "fake_agy_slow.cmd"
            slow_shim.write_text(
                f'@echo off\r\n"{sys.executable}" -u "{slow_script}" %*\r\n',
                encoding="utf-8",
            )
        else:
            slow_shim = cls._tmp_dir / "fake_agy_slow"
            slow_shim.write_text(
                f'#!/bin/sh\nexec "{sys.executable}" -u "{slow_script}" "$@"\n',
                encoding="utf-8",
            )
            slow_shim.chmod(slow_shim.stat().st_mode | stat.S_IEXEC)
        cls._slow_shim_path = slow_shim

    @classmethod
    def teardown_class(cls) -> None:
        if cls._tmp_dir is not None:
            import shutil

            shutil.rmtree(cls._tmp_dir, ignore_errors=True)

    def build(self, secret: str) -> IAgentProvider:
        assert self._shim_path is not None
        # Note: AntigravityProvider's persistent process remembers turn count across turns,
        # so contract test_execute_matches_folded_stream expects identical text for identical
        # prompts. Use status_completed mode where output is deterministic "ok:<prompt>".
        assert self._tmp_dir is not None
        det_script = self._tmp_dir / "fake_agy_det.py"
        if not det_script.exists():
            det_script.write_text(
                "import os\nos.environ['FAKE_AGY_COMPLETION'] = 'status_completed'\n"
                + _FAKE_AGY_SCRIPT,
                encoding="utf-8",
            )
        if sys.platform == "win32":
            det_shim = self._tmp_dir / "fake_agy_det.cmd"
            if not det_shim.exists():
                det_shim.write_text(
                    f'@echo off\r\n"{sys.executable}" -u "{det_script}" %*\r\n',
                    encoding="utf-8",
                )
        else:
            det_shim = self._tmp_dir / "fake_agy_det"
            if not det_shim.exists():
                det_shim.write_text(
                    f'#!/bin/sh\nexec "{sys.executable}" -u "{det_script}" "$@"\n',
                    encoding="utf-8",
                )
                det_shim.chmod(det_shim.stat().st_mode | stat.S_IEXEC)

        return _make_provider(
            executable=str(det_shim),
            discover_models=False,
            api_key=secret,
        )

    def build_slow(self) -> IAgentProvider | None:
        assert self._slow_shim_path is not None
        return _make_provider(
            executable=str(self._slow_shim_path),
            discover_models=False,
        )


# --------------------------------------------------------------------------- #
# Persistent Process Session Worker Unit Tests
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_persistent_worker_reuses_same_pid_across_consecutive_turns(tmp_path: Path) -> None:
    """Consecutive turns must execute on the exact same persistent OS process (unchanged PID)."""
    shim = _create_fake_agy_shim(tmp_path, name="worker_stateful")
    env = os.environ.copy()
    env["FAKE_AGY_COMPLETION"] = "turn_completed"

    worker = AntigravityPersistentWorker(
        executable=str(shim),
        workspace_dir=str(tmp_path),
        skip_permissions=True,
        env=env,
    )

    try:
        cmd = worker.command
        assert "--input-format" in cmd
        assert "stream-json" in cmd
        assert "--output-format" in cmd
        assert "--dangerously-skip-permissions" in cmd
        assert "-p" not in cmd
        assert "--print" not in cmd

        events_1 = [e async for e in worker.execute_turn("first prompt", "task-1")]
        pid_1 = worker.pid
        assert pid_1 is not None
        assert worker.is_alive
        assert events_1[-1].type is EventType.DONE
        tok_1 = next(e for e in events_1 if e.type is EventType.TOKEN)
        child_pid_1 = tok_1.data["pid"]
        assert "turn=1|" in str(tok_1.data["text"])
        assert "first prompt" in str(tok_1.data["text"])

        events_2 = [e async for e in worker.execute_turn("second prompt", "task-2")]
        pid_2 = worker.pid
        assert pid_2 == pid_1
        assert worker.is_alive
        assert events_2[-1].type is EventType.DONE
        tok_2 = next(e for e in events_2 if e.type is EventType.TOKEN)
        assert tok_2.data["pid"] == child_pid_1
        assert "turn=2|" in str(tok_2.data["text"])
        assert "prev=first prompt|" in str(tok_2.data["text"])

        events_3 = [e async for e in worker.execute_turn("third prompt", "task-3")]
        assert worker.pid == pid_1
        tok_3 = next(e for e in events_3 if e.type is EventType.TOKEN)
        assert tok_3.data["pid"] == child_pid_1
        assert "turn=3|" in str(tok_3.data["text"])
        assert "prev=second prompt|" in str(tok_3.data["text"])
    finally:
        await worker.aclose()

    assert not worker.is_alive
    assert worker.pid is None


@pytest.mark.asyncio
async def test_persistent_worker_serializes_concurrent_turns_with_lock(tmp_path: Path) -> None:
    """asyncio.Lock must serialize concurrent turns so stdio messages never interleave."""
    shim = _create_fake_agy_shim(tmp_path, name="worker_locked")
    env = os.environ.copy()
    env["FAKE_AGY_DELAY_S"] = "0.1"
    env["FAKE_AGY_COMPLETION"] = "result"

    worker = AntigravityPersistentWorker(
        executable=str(shim),
        workspace_dir=str(tmp_path),
        skip_permissions=True,
        env=env,
    )

    try:

        async def run_one(prompt: str, tid: str) -> list[str]:
            return [
                str(e.data.get("text", ""))
                async for e in worker.execute_turn(prompt, tid)
                if e.type is EventType.TOKEN
            ]

        res_a, res_b = await asyncio.gather(
            run_one("alpha", "t-a"),
            run_one("beta", "t-b"),
        )
        text_a = "".join(res_a)
        text_b = "".join(res_b)
        assert "alpha" in text_a and "beta" not in text_a
        assert "beta" in text_b and "alpha" not in text_b
        # One ran as turn=1 and the other as turn=2 on the same live process
        assert ("turn=1|" in text_a and "turn=2|" in text_b) or (
            "turn=2|" in text_a and "turn=1|" in text_b
        )
        assert worker.is_alive
    finally:
        await worker.aclose()


@pytest.mark.asyncio
async def test_persistent_worker_aclose_terminates_hung_process_after_timeout(
    tmp_path: Path,
) -> None:
    """aclose() must close stdin, wait up to timeout_s, and force-terminate if still alive."""
    shim = _create_fake_agy_shim(tmp_path, name="worker_hung")
    env = os.environ.copy()
    env["FAKE_AGY_IGNORE_EOF"] = "1"
    env["FAKE_AGY_COMPLETION"] = "turn_completed"

    worker = AntigravityPersistentWorker(
        executable=str(shim),
        workspace_dir=str(tmp_path),
        skip_permissions=True,
        env=env,
    )

    try:
        events = [e async for e in worker.execute_turn("stay alive", "t-hung")]
        assert events[-1].type is EventType.DONE
        assert worker.is_alive
    finally:
        # Process ignores stdin EOF; aclose with short timeout must fall back to terminate()
        await worker.aclose(timeout_s=0.15)
    assert not worker.is_alive
    assert worker.pid is None


@pytest.mark.asyncio
async def test_persistent_worker_windows_terminate_uses_taskkill_tree() -> None:
    """On Windows, terminate() must invoke ``taskkill /T /F /PID <pid>``."""
    worker = AntigravityPersistentWorker(
        executable="agy.exe",
        workspace_dir=".",
        skip_permissions=True,
    )
    mock_proc, _ = _make_mock_process(returncode=None, pid=98765)
    worker._process = mock_proc

    mock_killer = MagicMock()
    mock_killer.wait = AsyncMock(return_value=0)

    with (
        patch("providers.adapters.antigravity.persistent_session.sys.platform", "win32"),
        patch("asyncio.create_subprocess_exec", return_value=mock_killer) as mock_exec,
    ):
        await worker.terminate()

    assert mock_exec.called
    assert mock_exec.call_args[0] == ("taskkill", "/T", "/F", "/PID", "98765")
    assert mock_proc.stdin.close.called
    assert worker._process is None


@pytest.mark.asyncio
async def test_provider_reuses_worker_per_session_and_purges_on_cancel(tmp_path: Path) -> None:
    """AntigravityProvider reuses one persistent worker per session and isolates sessions."""
    shim = _create_fake_agy_shim(tmp_path, name="provider_sessions")
    provider = _make_provider(executable=str(shim), discover_models=False)

    try:
        t1 = running_task(user="hello one", extra={"session_id": "sess-1"})
        ev1 = [e async for e in provider.stream_execute(t1)]
        w1 = provider._workers["sess-1"]
        pid1 = w1.pid
        assert pid1 is not None
        assert any(
            "turn=1|" in str(e.data.get("text", "")) for e in ev1 if e.type is EventType.TOKEN
        )

        t2 = running_task(user="hello two", extra={"session_id": "sess-1"})
        ev2 = [e async for e in provider.stream_execute(t2)]
        assert provider._workers["sess-1"] is w1
        assert w1.pid == pid1
        assert any(
            "turn=2|" in str(e.data.get("text", "")) for e in ev2 if e.type is EventType.TOKEN
        )

        # Different session gets a separate worker with a distinct PID
        t3 = running_task(user="other session", extra={"session_id": "sess-2"})
        ev3 = [e async for e in provider.stream_execute(t3)]
        w2 = provider._workers["sess-2"]
        assert w2 is not w1
        assert w2.pid != pid1
        assert any(
            "turn=1|" in str(e.data.get("text", "")) for e in ev3 if e.type is EventType.TOKEN
        )

        # Cancel an in-flight slow turn and confirm worker is purged and respawned on next turn
        slow_env_script = tmp_path / "slow_cancel.py"
        slow_env_script.write_text(
            "import os\nos.environ['FAKE_AGY_DELAY_S'] = '5.0'\n" + _FAKE_AGY_SCRIPT,
            encoding="utf-8",
        )
        if sys.platform == "win32":
            slow_shim = tmp_path / "slow_cancel.cmd"
            slow_shim.write_text(
                f'@echo off\r\n"{sys.executable}" -u "{slow_env_script}" %*\r\n',
                encoding="utf-8",
            )
        else:
            slow_shim = tmp_path / "slow_cancel"
            slow_shim.write_text(
                f'#!/bin/sh\nexec "{sys.executable}" -u "{slow_env_script}" "$@"\n',
                encoding="utf-8",
            )
            slow_shim.chmod(slow_shim.stat().st_mode | stat.S_IEXEC)

        slow_provider = _make_provider(executable=str(slow_shim), discover_models=False)
        try:
            cancel_task = running_task(user="slow turn", extra={"session_id": "sess-cancel"})
            stream = slow_provider.stream_execute(cancel_task)
            first = await stream.__anext__()
            assert first.type is EventType.STATUS

            async def drain() -> None:
                async for _ in stream:
                    pass

            runner = asyncio.create_task(drain())
            await asyncio.sleep(0.1)
            await slow_provider.cancel(cancel_task.id)
            with pytest.raises(ExecutionCancelledError):
                await asyncio.wait_for(runner, timeout=3.0)
            assert "sess-cancel" not in slow_provider._workers
        finally:
            await slow_provider.aclose()
    finally:
        await provider.aclose()

    assert provider._workers == {}


# --------------------------------------------------------------------------- #
# Core AntigravityProvider Adapter Tests (Refactored to Persistent Protocol)
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_health_check_detects_executable() -> None:
    provider = _make_provider(executable="agy")
    with patch("shutil.which", return_value="C:\\Fake\\agy.exe"):
        status = await provider.health_check()
        assert status.ok

    with patch("shutil.which", return_value=None):
        status_down = await provider.health_check()
        assert not status_down.ok
        assert "not found" in (status_down.reason or "")


@pytest.mark.asyncio
async def test_stream_execute_maps_ndjson_events() -> None:
    provider = _make_provider(executable="agy")
    task = running_task(user="what is this project?")

    ndjson_lines = [
        (
            b'{"event":"init","conversation_id":"c-123",'
            b'"init":{"tools":["view_file"],"permission_mode":"request-review"}}\n'
        ),
        (
            b'{"event":"step_update","step_update":{"step_type":"agent_response",'
            b'"thought_delta":"Analyzing codebase..."}}\n'
        ),
        (
            b'{"event":"step_update","step_update":{"step_type":"tool","state":"ACTIVE",'
            b'"tool_name":"view_file","tool_info":{"parameters":{"AbsolutePath":"README.md"}}}}\n'
        ),
        (
            b'{"event":"step_update","step_update":{"step_type":"tool","state":"DONE",'
            b'"tool_name":"view_file","tool_info":{"output":"Project README content"}}}\n'
        ),
        (
            b'{"event":"step_update","step_update":{"step_type":"agent_response",'
            b'"text_delta":"Vibe Forge is "}}\n'
        ),
        (
            b'{"event":"step_update","step_update":{"step_type":"agent_response",'
            b'"text_delta":"an AI execution platform."}}\n'
        ),
        (
            b'{"event":"result","result":{"status":"SUCCESS","duration_seconds":1.2,'
            b'"usage":{"input_tokens":120,"output_tokens":15}}}\n'
        ),
    ]

    mock_process, written = _make_mock_process(ndjson_lines)

    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        events = [e async for e in provider.stream_execute(task)]

        call_args = mock_exec.call_args[0]
        assert "--input-format" in call_args
        assert "--output-format" in call_args
        assert "-p" not in call_args
        assert "--print" not in call_args

    prompts = _extract_stdin_prompts(written)
    assert len(prompts) == 1
    assert "what is this project?" in prompts[0]

    event_types = [e.type for e in events]
    assert EventType.STATUS in event_types
    assert EventType.THOUGHT in event_types
    assert EventType.TOOL_CALL in event_types
    assert EventType.TOOL_RESULT in event_types
    assert EventType.TOKEN in event_types
    assert EventType.USAGE in event_types
    assert EventType.DONE in event_types
    assert sum(t is EventType.DONE for t in event_types) == 1

    tool_call_event = next(e for e in events if e.type is EventType.TOOL_CALL)
    assert tool_call_event.data["name"] == "view_file"
    assert tool_call_event.data["args"]["AbsolutePath"] == "README.md"
    assert "raw_payload" in tool_call_event.data

    usage_event = next(e for e in events if e.type is EventType.USAGE)
    assert usage_event.data["prompt_tokens"] == 120
    assert usage_event.data["completion_tokens"] == 15

    await provider.aclose()


@pytest.mark.asyncio
async def test_direct_qa_mode_bypasses_tool_injection() -> None:
    provider = _make_provider(executable="agy")
    task = running_task(user="DIRECT_QA: What is 2+2?")

    mock_process, written = _make_mock_process(
        [
            b'{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"4"}}\n',
            b'{"event":"result","result":{"status":"SUCCESS","usage":{"input_tokens":35,"output_tokens":2}}}\n',
        ]
    )

    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        events = [e async for e in provider.stream_execute(task)]

        assert mock_exec.called
        call_args = mock_exec.call_args[0]
        assert "-p" not in call_args
        assert "--input-format" in call_args
        assert "--output-format" in call_args
        assert "--mode" in call_args
        assert "plan" in call_args
        assert "--disable-slash-commands" in call_args
        assert "--effort" in call_args
        assert "low" in call_args

    prompts = _extract_stdin_prompts(written)
    assert any("DIRECT_QA: What is 2+2?" in p for p in prompts)
    assert any("[CONSTRAINT: Direct answer only" in p for p in prompts)

    status_event = next(e for e in events if e.type is EventType.STATUS)
    assert "direct_qa (0-tool)" in status_event.data.get("mode", "")

    tokens = [str(e.data.get("text", "")) for e in events if e.type is EventType.TOKEN]
    assert "".join(tokens) == "4"
    await provider.aclose()


@pytest.mark.asyncio
async def test_restricted_tools_maps_flags_and_decorates_prompt() -> None:
    provider = _make_provider(executable="agy")
    task = running_task(user="read the readme", extra={"tools": ["view_file"]})

    mock_process, written = _make_mock_process(
        [b'{"event":"result","result":{"status":"SUCCESS"}}\n']
    )

    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        _ = [e async for e in provider.stream_execute(task)]
        assert mock_exec.called
        call_args = mock_exec.call_args[0]
        assert "--mode" in call_args
        assert "plan" in call_args
        assert "--disable-slash-commands" in call_args

    prompts = _extract_stdin_prompts(written)
    assert any("[ALLOWED TOOLS STRICT WHITELIST: view_file." in p for p in prompts)
    await provider.aclose()


@pytest.mark.asyncio
async def test_write_tools_whitelist_allows_execution_mode() -> None:
    provider = _make_provider(executable="agy")
    task = running_task(user="edit the readme", extra={"tools": ["edit_file", "view_file"]})

    mock_process, written = _make_mock_process(
        [b'{"event":"result","result":{"status":"SUCCESS"}}\n']
    )

    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        _ = [e async for e in provider.stream_execute(task)]
        assert mock_exec.called
        call_args = mock_exec.call_args[0]
        assert "--mode" not in call_args
        assert "--disable-slash-commands" in call_args

    prompts = _extract_stdin_prompts(written)
    assert any("[ALLOWED TOOLS STRICT WHITELIST: edit_file, view_file." in p for p in prompts)
    await provider.aclose()


@pytest.mark.asyncio
async def test_passthrough_arguments_forwarded() -> None:
    provider = _make_provider(executable="agy")
    task = running_task(
        user="what is this?",
        extra={"extra_args": ["--new-project", "--disable-slash-commands", "-p", "ignored"]},
    )

    mock_process, _ = _make_mock_process([b'{"event":"result","result":{"status":"SUCCESS"}}\n'])

    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        _ = [e async for e in provider.stream_execute(task)]
        assert mock_exec.called
        call_args = mock_exec.call_args[0]
        assert "--new-project" in call_args
        assert "--disable-slash-commands" in call_args
        assert "-p" not in call_args

    await provider.aclose()


@pytest.mark.asyncio
async def test_universal_active_tools_contract() -> None:
    provider = _make_provider(executable="agy")
    task = running_task(
        user="read file",
        execution_mode=ExecutionMode.DYNAMIC_JIT,
        active_tools=(ToolDescriptor("read_file", "fs", "Read file"),),
    )

    mock_process, written = _make_mock_process(
        [b'{"event":"result","result":{"status":"SUCCESS"}}\n']
    )

    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        _ = [e async for e in provider.stream_execute(task)]
        assert mock_exec.called
        call_args = mock_exec.call_args[0]
        assert "--mode" in call_args
        assert "plan" in call_args
        assert "--disable-slash-commands" in call_args

    prompts = _extract_stdin_prompts(written)
    assert any("[ALLOWED TOOLS STRICT WHITELIST: read_file." in p for p in prompts)
    await provider.aclose()


@pytest.mark.asyncio
async def test_antigravity_telemetry_observer() -> None:
    provider = _make_provider(executable="agy")
    seen_telemetry: list[object] = []
    provider.add_observer(seen_telemetry.append)

    task = running_task(user="observe session")

    ndjson_lines = [
        b'{"event":"step_update","step_update":{"step_type":"agent_response",'
        b'"thought_delta":"pondering"}}\n',
        b'{"event":"step_update","step_update":{"step_type":"tool","state":"ACTIVE",'
        b'"tool_name":"view_file","tool_info":{"parameters":{"path":"a.py"}}}}\n',
        b'{"event":"step_update","step_update":{"step_type":"tool","state":"DONE",'
        b'"tool_name":"view_file","tool_info":{"output":"done"}}}\n',
        b'{"event":"step_update","step_update":{"step_type":"agent_response",'
        b'"text_delta":"result text"}}\n',
        b'{"event":"result","result":{"status":"SUCCESS",'
        b'"usage":{"input_tokens":50,"output_tokens":10}}}\n',
    ]
    mock_process, _ = _make_mock_process(ndjson_lines)

    with patch("asyncio.create_subprocess_exec", return_value=mock_process):
        _ = [e async for e in provider.stream_execute(task)]

    event_types = [type(e) for e in seen_telemetry]
    assert ThoughtEvent in event_types
    assert ToolCallEvent in event_types
    assert ToolResultEvent in event_types
    assert TextDeltaEvent in event_types
    assert MetricsEvent in event_types
    await provider.aclose()


@pytest.mark.asyncio
async def test_antigravity_sdk_mode() -> None:
    provider = _make_provider(mode="sdk")
    status = await provider.health_check()
    assert status.ok

    task = running_task(user="hello sdk")
    events = [e async for e in provider.stream_execute(task)]
    types = [e.type for e in events]
    assert EventType.STATUS in types
    assert EventType.TOKEN in types
    assert EventType.USAGE in types
    assert EventType.DONE in types
    assert any("Antigravity SDK" in str(e.data.get("text", "")) for e in events)


@pytest.mark.asyncio
async def test_antigravity_error_taxonomy_mapping() -> None:
    provider = _make_provider(executable="agy")
    task = running_task(user="fail please")

    cases: list[tuple[bytes, type[Exception]]] = [
        (b"Error: 429 rate limit exceeded\n", RateLimitedError),
        (b"Error: 401 unauthorized or permission denied\n", AuthenticationError),
        (b"Error: connection timed out\n", ProviderTimeoutError),
        (b"Error: unexpected internal failure\n", TransientProviderError),
    ]

    for stderr_line, exc_cls in cases:
        mock_process, _ = _make_mock_process(
            stdout_lines=[],
            stderr_lines=[stderr_line],
            returncode=None,
            exit_code=1,
            feed_eof_stdout=True,
        )
        with (
            patch("asyncio.create_subprocess_exec", return_value=mock_process),
            pytest.raises(exc_cls),
        ):
            _ = [e async for e in provider.stream_execute(task)]

    await provider.aclose()


@pytest.mark.asyncio
async def test_antigravity_direct_qa_mode_cli_flags() -> None:
    provider = _make_provider(executable="agy")
    task = running_task(
        user="hi",
        execution_mode=ExecutionMode.DIRECT_QA,
        extra={"direct_qa": True},
    )

    mock_process, written = _make_mock_process(
        [b'{"event":"result","result":{"status":"SUCCESS"}}\n']
    )

    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        events = [e async for e in provider.stream_execute(task)]
        assert mock_exec.called
        assert events[0].type == EventType.STATUS
        assert "executed_command" in events[0].data
        assert "--input-format stream-json" in events[0].data["executed_command"]
        assert "--output-format stream-json" in events[0].data["executed_command"]
        call_args = list(mock_exec.call_args[0])
        assert "-p" not in call_args
        assert "--mode" in call_args
        mode_idx = call_args.index("--mode")
        assert call_args[mode_idx + 1] == "plan"
        assert "--disable-slash-commands" in call_args
        assert "--effort" in call_args
        effort_idx = call_args.index("--effort")
        assert call_args[effort_idx + 1] == "low"

    prompts = _extract_stdin_prompts(written)
    assert any("[CONSTRAINT: Direct answer only." in p for p in prompts)
    await provider.aclose()


@pytest.mark.asyncio
async def test_antigravity_popen_fallback_on_not_implemented_error() -> None:
    provider = _make_provider(executable="agy")
    task = running_task(user="hi")

    mock_popen = MagicMock()
    mock_popen.pid = 7777
    mock_popen.poll.return_value = None
    mock_popen.stdin = MagicMock()
    mock_popen.stdout.readline.side_effect = [
        b'{"event":"init","init":{"tools":[]}}\n',
        b'{"event":"step_update","step_update":{"step_type":"agent_response","text_delta":"Hello!"}}\n',
        b'{"event":"result","result":{"status":"SUCCESS"}}\n',
        b"",
    ]
    mock_popen.stderr.readline.side_effect = [b""]
    mock_popen.wait.return_value = 0

    with (
        patch(
            "asyncio.create_subprocess_exec",
            side_effect=NotImplementedError("Windows selector loop"),
        ),
        patch("subprocess.Popen", return_value=mock_popen) as mock_popen_cls,
    ):
        events = [e async for e in provider.stream_execute(task)]
        assert mock_popen_cls.called
        assert mock_popen.stdin.write.called
        event_types = [e.type for e in events]
        assert EventType.STATUS in event_types
        assert EventType.TOKEN in event_types
        assert EventType.DONE in event_types
        assert any("Hello!" in str(e.data.get("text", "")) for e in events)

    await provider.aclose()


def test_antigravity_default_capabilities_expose_current_agy_models() -> None:
    provider = _make_provider(executable="agy")
    models = provider.capabilities.models
    assert models[0] == "default"
    for expected in (
        "gemini-4-neon-high",
        "gemini-4-neon-xhigh",
        "gemini-4-carbon-high",
        "gemini-4-argon-high",
        "gemini-4-hydrogen-xhigh",
        "gemini-pro-orchestrator-neon",
        "gemini-pro-orchestrator",
        "gemini-3.8-flash-high",
        "claude-opus-5-5-high",
        "claude-sonnet-5-5-high",
        "gpt-oss-120b-medium",
    ):
        assert expected in models


@pytest.mark.asyncio
async def test_stream_execute_passes_selected_model_flag() -> None:
    provider = _make_provider(executable="agy", default_model="gemini-3.8-flash-low")
    task = running_task(
        user="summarize",
        model="claude-sonnet-5-5-high",
        extra={"extra_args": ["--model", "should-not-duplicate", "--new-project"]},
    )

    mock_process, _ = _make_mock_process(
        [
            b'{"event":"init","conversation_id":"c-1","init":{"model":"claude-sonnet-5-5-high","tools":[]}}\n',
            b'{"event":"result","result":{"status":"SUCCESS"}}\n',
        ]
    )

    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        events = [e async for e in provider.stream_execute(task)]
        call_args = list(mock_exec.call_args[0])
        assert call_args.count("--model") == 1
        assert call_args[call_args.index("--model") + 1] == "claude-sonnet-5-5-high"
        assert "--new-project" in call_args

    status_events = [e for e in events if e.type is EventType.STATUS]
    assert any(e.data.get("model") == "claude-sonnet-5-5-high" for e in status_events)
    await provider.aclose()


@pytest.mark.asyncio
async def test_stream_execute_falls_back_to_default_model_and_skips_literal_default() -> None:
    provider_with_default = _make_provider(executable="agy", default_model="gemini-4-neon-high")
    provider_plain = _make_provider(executable="agy", default_model="default")

    task = running_task(user="hello")
    proc1, _ = _make_mock_process([b'{"event":"result","result":{"status":"SUCCESS"}}\n'])
    with patch("asyncio.create_subprocess_exec", return_value=proc1) as mock_exec:
        _ = [e async for e in provider_with_default.stream_execute(task)]
        call_args = list(mock_exec.call_args[0])
        assert "--model" in call_args
        assert call_args[call_args.index("--model") + 1] == "gemini-4-neon-high"

    proc2, _ = _make_mock_process([b'{"event":"result","result":{"status":"SUCCESS"}}\n'])
    with patch("asyncio.create_subprocess_exec", return_value=proc2) as mock_exec:
        _ = [e async for e in provider_plain.stream_execute(task)]
        call_args = list(mock_exec.call_args[0])
        assert "--model" not in call_args

    await provider_with_default.aclose()
    await provider_plain.aclose()


def test_parse_agy_models_output() -> None:
    from providers.adapters.antigravity.models import parse_agy_models_output

    raw = (
        "Fetching available models...\n"
        "gemini-4-neon-high\tGemini 4 Neon (High)\n"
        "claude-opus-5-5-high\tClaude Opus 5.5 (High)\n"
        "gemini-4-neon-high\tDuplicate Should Be Ignored\n"
        "\n"
    )
    assert parse_agy_models_output(raw) == ("gemini-4-neon-high", "claude-opus-5-5-high")


@pytest.mark.asyncio
async def test_refresh_models_discovers_live_agy_models(tmp_path: object) -> None:
    fake_bin = Path(str(tmp_path)) / "agy.exe"
    fake_bin.write_text("", encoding="utf-8")

    provider = _make_provider(executable=str(fake_bin), discover_models=True)

    with (
        patch.object(provider, "_resolve_executable", return_value=str(fake_bin)),
        patch(
            "providers.adapters.antigravity.adapter.discover_agy_models",
            new=AsyncMock(return_value=("gemini-4-neon-xhigh", "claude-opus-5-5-high")),
        ) as mock_discover,
    ):
        status = await provider.health_check()
        assert status.ok
        assert mock_discover.await_count == 1
        assert provider.capabilities.models == (
            "default",
            "gemini-4-neon-xhigh",
            "claude-opus-5-5-high",
        )
        await provider.refresh_models()
        assert mock_discover.await_count == 1


@pytest.mark.asyncio
async def test_direct_qa_with_explicit_model_omits_conflicting_effort_flag() -> None:
    provider = _make_provider(executable="agy")
    task = running_task(
        user="hi",
        model="gemini-4-neon-medium",
        execution_mode=ExecutionMode.DIRECT_QA,
        extra={"direct_qa": True, "mode": "plan"},
    )

    mock_process, _ = _make_mock_process([b'{"event":"result","result":{"status":"SUCCESS"}}\n'])

    with patch("asyncio.create_subprocess_exec", return_value=mock_process) as mock_exec:
        _ = [e async for e in provider.stream_execute(task)]
        call_args = list(mock_exec.call_args[0])
        assert "--model" in call_args
        assert call_args[call_args.index("--model") + 1] == "gemini-4-neon-medium"
        assert "--effort" not in call_args

    await provider.aclose()


@pytest.mark.asyncio
async def test_ndjson_result_error_classified_as_invalid_request() -> None:
    provider = _make_provider(executable="agy")
    task = running_task(user="hi", model="gemini-4-neon-medium")

    mock_process, _ = _make_mock_process(
        [
            b'{"event":"result","result":{"status":"ERROR",'
            b'"error":"invalid model selection: --model gemini-4-neon-medium '
            b'conflicts with --effort=low"}}\n'
        ],
        returncode=None,
        exit_code=1,
    )

    with (
        patch("asyncio.create_subprocess_exec", return_value=mock_process),
        pytest.raises(InvalidRequestError, match="conflicts with --effort=low") as exc_info,
    ):
        _ = [e async for e in provider.stream_execute(task)]

    assert exc_info.value.details is not None
    assert exc_info.value.details["troubleshooting_hints"]
    assert exc_info.value.details["executed_command"]
    assert exc_info.value.details["stdin_payload"]
    await provider.aclose()


@pytest.mark.asyncio
async def test_ndjson_protocol_error_event_attaches_troubleshooting_details() -> None:
    """Protocol/schema errors from agy emit InvalidRequestError with troubleshoot diagnostics."""
    provider = _make_provider(executable="agy")
    task = running_task(user="hello")

    mock_process, written = _make_mock_process(
        [
            b'{"event":"error","error":"missing field \'event\' in stream-json input"}\n',
        ],
        returncode=None,
        exit_code=1,
    )

    with (
        patch("asyncio.create_subprocess_exec", return_value=mock_process),
        pytest.raises(InvalidRequestError, match="missing field 'event'") as exc_info,
    ):
        _ = [e async for e in provider.stream_execute(task)]

    # Verify the stdin envelope actually sent the valid user event schema
    sent = json.loads(b"".join(written).decode("utf-8").strip())
    assert sent["event"] == "user"
    assert isinstance(sent["message"], dict)
    assert "hello" in sent["message"]["content"]

    info = exc_info.value.to_info().to_dict()
    assert info["code"] == "invalid_request"
    details = info["details"]
    assert isinstance(details, dict)
    assert details["exit_code"] == 1
    assert '"event": "user"' in str(details["stdin_payload"])
    assert any('{"event": "user"' in hint for hint in details["troubleshooting_hints"])
    await provider.aclose()
