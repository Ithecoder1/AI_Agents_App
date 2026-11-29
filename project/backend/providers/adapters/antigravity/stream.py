"""Stream parsing for Antigravity CLI NDJSON output."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from app.domain.enums import EventType
from app.domain.models import StreamEvent, Usage


class TaskIdentity(Protocol):
    """Minimal task identity needed to stamp emitted domain StreamEvents."""

    @property
    def id(self) -> str: ...

    @property
    def attempt(self) -> int: ...


@dataclass(slots=True)
class TurnParseState:
    """Mutable per-turn accumulator tracked while parsing NDJSON output lines."""

    seen_result_usage: bool = False
    fallback_usage: Usage | None = None
    has_error: bool = False
    finish_reason: str = "stop"
    done_extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class LineParseResult:
    """Parsed domain events and turn-boundary signal for a single NDJSON stdout line."""

    events: tuple[StreamEvent, ...] = ()
    turn_complete: bool = False
    is_error: bool = False


_TYPE_EVENT_MAP: dict[str, EventType] = {
    "token": EventType.TOKEN,
    "text": EventType.TOKEN,
    "text_delta": EventType.TOKEN,
    "thought": EventType.THOUGHT,
    "thinking": EventType.THOUGHT,
    "tool_call": EventType.TOOL_CALL,
    "tool_result": EventType.TOOL_RESULT,
    "status": EventType.STATUS,
    "plan": EventType.PLAN,
    "artifact": EventType.ARTIFACT,
    "usage": EventType.USAGE,
    "log": EventType.LOG,
    "error": EventType.ERROR,
}


class AntigravityStreamParser:
    """Parses real-time NDJSON output lines from ``agy`` subprocesses."""

    def __init__(
        self,
        event_factory: Callable[..., StreamEvent],
    ) -> None:
        self._event = event_factory

    def parse_line(
        self,
        line: str,
        task: TaskIdentity,
        state: TurnParseState,
        *,
        error_sink: list[str] | None = None,
    ) -> LineParseResult:
        """Parse a single stripped NDJSON line into zero or more domain StreamEvents."""
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            return LineParseResult(
                events=(
                    self._event(
                        task,
                        EventType.LOG,
                        line=line,
                        text=line,
                        message=line,
                        stream="stdout",
                        raw_payload={"raw": line},
                    ),
                )
            )

        if not isinstance(payload, dict):
            return LineParseResult(
                events=(
                    self._event(
                        task,
                        EventType.LOG,
                        line=line,
                        text=line,
                        message=line,
                        stream="stdout",
                        raw_payload={"raw": payload},
                    ),
                )
            )

        if "event" in payload:
            return self._parse_agy_event(payload, task, state, error_sink=error_sink)

        return self._parse_typed_event(payload, line, task, state, error_sink=error_sink)

    def finalize_turn(
        self,
        task: TaskIdentity,
        state: TurnParseState,
        *,
        emit_done: bool = False,
    ) -> list[StreamEvent]:
        """Produce end-of-turn fallback usage and optional terminal DONE event."""
        events: list[StreamEvent] = []
        if not state.seen_result_usage and state.fallback_usage is not None:
            events.append(
                self._event(
                    task,
                    EventType.USAGE,
                    **state.fallback_usage.to_dict(),
                )
            )
        if emit_done and not state.has_error:
            done_data: dict[str, Any] = {**state.done_extra, "finish_reason": state.finish_reason}
            events.append(self._event(task, EventType.DONE, **done_data))
        return events

    def _parse_agy_event(
        self,
        payload: dict[str, Any],
        task: TaskIdentity,
        state: TurnParseState,
        *,
        error_sink: list[str] | None = None,
    ) -> LineParseResult:
        event_name = str(payload.get("event", ""))
        events: list[StreamEvent] = []

        if event_name == "init":
            init_meta = payload.get("init", {})
            if not isinstance(init_meta, dict):
                init_meta = {}
            conv_id = payload.get("conversation_id", "")
            init_event_data: dict[str, object] = {
                "state": "running",
                "conversation_id": conv_id,
                "tools_count": len(init_meta.get("tools", [])),
                "raw_payload": payload,
            }
            if init_meta.get("model"):
                init_event_data["model"] = init_meta["model"]
            events.append(self._event(task, EventType.STATUS, **init_event_data))
            return LineParseResult(events=tuple(events))

        if event_name == "step_update":
            step = payload.get("step_update", {})
            if not isinstance(step, dict):
                return LineParseResult()
            step_type = step.get("step_type")
            step_state = step.get("state")

            thought = step.get("thought_delta") or step.get("thinking_delta") or step.get("thought")
            if thought:
                events.append(
                    self._event(
                        task,
                        EventType.THOUGHT,
                        text=thought,
                        raw_payload=payload,
                    )
                )

            if step_type == "tool":
                tool_info = step.get("tool_info", {})
                if not isinstance(tool_info, dict):
                    tool_info = {}
                tool_name = step.get("tool_name") or tool_info.get("name", "tool")
                if step_state == "ACTIVE":
                    p_params = tool_info.get("parameters", {})
                    p_str = (
                        ", ".join(f"{k}={v!r}" for k, v in p_params.items())
                        if isinstance(p_params, dict)
                        else str(p_params)
                    )
                    events.append(
                        self._event(
                            task,
                            EventType.LOG,
                            text=f"[Tool: {tool_name}] {p_str}",
                            stream="stdout",
                            level="info",
                            raw_payload=payload,
                        )
                    )
                    events.append(
                        self._event(
                            task,
                            EventType.TOOL_CALL,
                            name=tool_name,
                            args=p_params if isinstance(p_params, dict) else {},
                            raw_payload=payload,
                        )
                    )
                elif step_state == "DONE":
                    out = tool_info.get("output", "")
                    preview = str(out).strip().replace("\n", " ")
                    if len(preview) > 120:
                        preview = preview[:117] + "..."
                    events.append(
                        self._event(
                            task,
                            EventType.LOG,
                            text=f"[Tool Result] {preview}",
                            stream="stdout",
                            level="info",
                            raw_payload=payload,
                        )
                    )
                    events.append(
                        self._event(
                            task,
                            EventType.TOOL_RESULT,
                            name=tool_name,
                            result=out,
                            raw_payload=payload,
                        )
                    )

            step_usage = step.get("usage")
            if isinstance(step_usage, dict):
                state.fallback_usage = Usage(
                    prompt_tokens=int(step_usage.get("input_tokens", 0)),
                    completion_tokens=int(step_usage.get("output_tokens", 0)),
                    reasoning_tokens=int(step_usage.get("thinking_tokens", 0)),
                    cost_usd=0.0,
                )

            text_delta = step.get("text_delta")
            if text_delta:
                events.append(
                    self._event(
                        task,
                        EventType.TOKEN,
                        text=text_delta,
                        raw_payload=payload,
                    )
                )

            return LineParseResult(events=tuple(events))

        if event_name == "result":
            res = payload.get("result", {})
            if not isinstance(res, dict):
                res = {}
            is_err = False
            res_error = res.get("error")
            if isinstance(res_error, str) and res_error.strip():
                is_err = True
                state.has_error = True
                if error_sink is not None:
                    error_sink.append(res_error.strip())
            elif str(res.get("status", "")).upper() in ("ERROR", "FAILED"):
                is_err = True
                state.has_error = True
                if error_sink is not None:
                    error_sink.append(f"agy turn failed with status {res.get('status')}")

            usage_data = res.get("usage", {})
            if isinstance(usage_data, dict):
                usage = Usage(
                    prompt_tokens=int(usage_data.get("input_tokens", 0)),
                    completion_tokens=int(usage_data.get("output_tokens", 0)),
                    reasoning_tokens=int(usage_data.get("thinking_tokens", 0)),
                    cost_usd=0.0,
                )
                state.seen_result_usage = True
                events.append(
                    self._event(
                        task,
                        EventType.USAGE,
                        **usage.to_dict(),
                        raw_payload=payload,
                    )
                )
            return LineParseResult(events=tuple(events), turn_complete=True, is_error=is_err)

        if event_name == "error":
            raw_err = payload.get("error")
            if isinstance(raw_err, dict):
                err_msg = str(raw_err.get("message") or raw_err.get("error") or json.dumps(raw_err))
            elif isinstance(raw_err, str) and raw_err.strip():
                err_msg = raw_err.strip()
            else:
                err_msg = str(payload.get("message") or json.dumps(payload))
            state.has_error = True
            if error_sink is not None and err_msg.strip():
                error_sink.append(err_msg.strip())
            events.append(
                self._event(
                    task,
                    EventType.ERROR,
                    error=err_msg,
                    raw_payload=payload,
                )
            )
            return LineParseResult(events=tuple(events), turn_complete=True, is_error=True)

        if event_name in ("done", "turn_completed"):
            finish = payload.get("finish_reason")
            if isinstance(finish, str) and finish:
                state.finish_reason = finish
            state.done_extra = {"raw_payload": payload}
            return LineParseResult(turn_complete=True)

        return LineParseResult()

    def _parse_typed_event(
        self,
        payload: dict[str, Any],
        raw_line: str,
        task: TaskIdentity,
        state: TurnParseState,
        *,
        error_sink: list[str] | None = None,
    ) -> LineParseResult:
        raw_type = str(payload.get("type", "log")).lower()
        raw_status = str(payload.get("status", "")).upper()
        turn_complete = (
            raw_type in ("done", "turn_completed", "result") or raw_status == "COMPLETED"
        )

        if raw_type in ("done", "turn_completed", "result"):
            is_err = False
            err_msg = payload.get("error")
            if isinstance(err_msg, str) and err_msg.strip():
                is_err = True
                state.has_error = True
                if error_sink is not None:
                    error_sink.append(err_msg.strip())

            events: list[StreamEvent] = []
            usage_data = payload.get("usage")
            if isinstance(usage_data, dict):
                usage = Usage(
                    prompt_tokens=int(
                        usage_data.get("prompt_tokens") or usage_data.get("input_tokens") or 0
                    ),
                    completion_tokens=int(
                        usage_data.get("completion_tokens") or usage_data.get("output_tokens") or 0
                    ),
                    reasoning_tokens=int(
                        usage_data.get("reasoning_tokens") or usage_data.get("thinking_tokens") or 0
                    ),
                    cost_usd=float(usage_data.get("cost_usd") or 0.0),
                )
                state.seen_result_usage = True
                events.append(
                    self._event(
                        task,
                        EventType.USAGE,
                        **usage.to_dict(),
                        raw_payload=payload,
                    )
                )

            finish = payload.get("finish_reason")
            if isinstance(finish, str) and finish:
                state.finish_reason = finish
            extra_done = {k: v for k, v in payload.items() if k not in ("type", "finish_reason")}
            extra_done["raw_payload"] = payload
            state.done_extra = extra_done
            return LineParseResult(events=tuple(events), turn_complete=True, is_error=is_err)

        mapped = _TYPE_EVENT_MAP.get(raw_type, EventType.LOG)
        data: dict[str, Any] = {
            k: v for k, v in payload.items() if k not in ("type", "task_id", "attempt")
        }
        data.setdefault("raw_payload", payload)

        if mapped is EventType.TOKEN:
            text_val = payload.get("text") or payload.get("delta") or payload.get("content") or ""
            data["text"] = str(text_val)
        elif mapped is EventType.THOUGHT:
            text_val = payload.get("text") or payload.get("thought") or payload.get("delta") or ""
            data["text"] = str(text_val)
        elif mapped is EventType.USAGE:
            usage = Usage(
                prompt_tokens=int(payload.get("prompt_tokens", payload.get("input_tokens", 0))),
                completion_tokens=int(
                    payload.get("completion_tokens", payload.get("output_tokens", 0))
                ),
                reasoning_tokens=int(
                    payload.get("reasoning_tokens", payload.get("thinking_tokens", 0))
                ),
                cost_usd=float(payload.get("cost_usd", 0.0)),
            )
            state.seen_result_usage = True
            data.update(usage.to_dict())
        elif mapped is EventType.LOG:
            msg = payload.get("message") or payload.get("text") or raw_line
            data.setdefault("text", str(msg))
            data.setdefault("message", str(msg))
            data.setdefault("stream", "stdout")
        elif mapped is EventType.ERROR:
            err_msg = str(payload.get("error") or payload.get("message") or raw_line)
            data["error"] = err_msg
            state.has_error = True
            if error_sink is not None and err_msg.strip():
                error_sink.append(err_msg.strip())

        return LineParseResult(
            events=(self._event(task, mapped, **data),),
            turn_complete=turn_complete,
            is_error=(mapped is EventType.ERROR),
        )

    async def parse_stream(
        self,
        stdout: asyncio.StreamReader | AsyncIterator[bytes],
        task: TaskIdentity,
        *,
        error_sink: list[str] | None = None,
    ) -> AsyncIterator[StreamEvent]:
        """Parse an entire byte-line stream until EOF (legacy/single-shot helper)."""
        state = TurnParseState()
        async for raw_line in stdout:
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            parsed = self.parse_line(line, task, state, error_sink=error_sink)
            for ev in parsed.events:
                yield ev

        for ev in self.finalize_turn(task, state, emit_done=False):
            yield ev
