"""Orchestration domain ports and value objects (pure stdlib + app.domain)."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar, Literal, Protocol, runtime_checkable

from app.domain.graph_state import GraphState
from app.domain.models import ExecutionTask, StreamEvent
from app.domain.ports.agent_provider import IAgentProvider
from app.domain.tools import ToolDescriptor

AgentRole = Literal["triage", "architect", "coder", "qa"]

ROLE_TRIAGE: AgentRole = "triage"
ROLE_ARCHITECT: AgentRole = "architect"
ROLE_CODER: AgentRole = "coder"
ROLE_QA: AgentRole = "qa"


@dataclass(frozen=True, slots=True)
class TestRunResult:
    """Structured outcome of an isolated workspace test suite run."""

    __test__: ClassVar[bool] = False

    success: bool
    combined_output: str
    clean_traceback: str | None = None

    @classmethod
    def passed(cls, combined_output: str = "All tests passed.") -> TestRunResult:
        """Construct a passing test run result."""
        return cls(success=True, combined_output=combined_output, clean_traceback=None)

    @classmethod
    def failed(cls, combined_output: str, clean_traceback: str | None = None) -> TestRunResult:
        """Construct a failing test run result with optional cleaned traceback."""
        return cls(
            success=False,
            combined_output=combined_output,
            clean_traceback=clean_traceback if clean_traceback is not None else combined_output,
        )

    @classmethod
    def timed_out(cls, timeout_s: float) -> TestRunResult:
        """Construct a timed-out test run result."""
        msg = f"Test execution timed out after {timeout_s}s"
        return cls(success=False, combined_output=msg, clean_traceback=msg)

    @property
    def summary_line(self) -> str:
        """Return the first non-empty output line or a canonical pass/fail marker."""
        for line in self.combined_output.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
        return "PASSED" if self.success else "FAILED"

    def to_dict(self) -> dict[str, Any]:
        """Serialize test run result into a JSON-compatible dictionary."""
        return {
            "success": self.success,
            "combined_output": self.combined_output,
            "clean_traceback": self.clean_traceback,
        }


@runtime_checkable
class ITurnOrchestrator(Protocol):
    """Port for streaming intent-driven orchestration turns over an IAgentProvider."""

    def stream_turn(
        self,
        task: ExecutionTask,
        provider: IAgentProvider,
        *,
        require_approval: bool = False,
        approval_event: asyncio.Event | None = None,
        cancel_event: asyncio.Event | None = None,
        active_tools: list[ToolDescriptor] | tuple[ToolDescriptor, ...] | None = None,
    ) -> AsyncIterator[StreamEvent]: ...


@runtime_checkable
class IOrchestratorEngine(Protocol):
    """Port for synchronous and streaming execution of the multi-agent master graph."""

    def run_master_workflow(
        self,
        user_requirement: str,
        project_id: str = "vibe-app",
        provider: IAgentProvider | None = None,
        tool_registry: Any | None = None,
        resume_if_possible: bool = True,
        reset_state: bool = False,
    ) -> GraphState: ...

    def astream_nodes(
        self,
        user_requirement: str,
        project_id: str = "vibe-app",
        resume_if_possible: bool = True,
        reset_state: bool = False,
        use_master_graph: bool = True,
        tool_registry: Any | None = None,
    ) -> AsyncIterator[tuple[str, GraphState]]: ...


@runtime_checkable
class IOrchestratorCheckpointer(Protocol):
    """Port for persisting, loading, and hydrating resumable orchestration state."""

    def save(self, state: GraphState, filepath: Path | str | None = None) -> Path: ...

    def load(self, filepath: Path | str | None = None) -> GraphState | None: ...

    def can_resume(self, state: GraphState | None) -> bool: ...

    def hydrate(self, state: GraphState) -> GraphState: ...


@runtime_checkable
class ICodeWorkspaceRunner(Protocol):
    """Port isolating local workspace filesystem mutations and test runner execution."""

    def resolve_project_dir(self, project_id: str) -> Path: ...

    def write_files(self, target_dir: Path, files: Mapping[str, str]) -> list[str]: ...

    def read_files(
        self,
        target_dir: Path,
        extensions: tuple[str, ...] = (".py", ".json", ".yaml", ".yml", ".md", ".txt"),
    ) -> dict[str, str]: ...

    def summarize_code(
        self,
        files: Mapping[str, str],
        max_lines_per_file: int = 50,
        strip_comments: bool = True,
    ) -> str: ...

    def run_tests(self, target_dir: Path, timeout_s: float = 30.0) -> TestRunResult: ...


@runtime_checkable
class IProfileClassifier(Protocol):
    """Port for classifying prompts into execution profiles and looking up profile configs."""

    def classify_intent_with_decision(
        self,
        requirement: str,
        *,
        is_lightweight: bool = False,
        triage_service: Any | None = None,
    ) -> tuple[Any, Any]: ...

    def get_profile(self, intent_or_task_type: str) -> Any: ...


@runtime_checkable
class IMermaidWorkflowVisualizer(Protocol):
    """Port for rendering deterministic intent-aware Mermaid workflow diagrams."""

    def generate(
        self,
        user_requirement: str,
        *,
        status: str = "WAITING_APPROVAL",
        provider_name: str = "Agent",
        intent: str | None = None,
    ) -> str: ...


@runtime_checkable
class INodeEventMapper(Protocol):
    """Port translating LangGraph node snapshots into UI-facing domain ``StreamEvent`` items."""

    @property
    def plan_steps(self) -> list[dict[str, str]]: ...

    def map_node(
        self,
        task_id: str,
        attempt: int,
        node_name: str,
        state_snapshot: GraphState,
    ) -> list[StreamEvent]: ...


@runtime_checkable
class IFileReadTool(Protocol):
    """Port for read-only workspace file inspection."""

    tool_name: str

    def read_file(self, target_dir: Path, rel_path: str) -> str: ...


@runtime_checkable
class IProjectTreeTool(Protocol):
    """Port for filtered workspace directory tree discovery."""

    tool_name: str

    def get_tree(
        self, target_dir: Path, *, max_depth: int = 4, max_entries: int = 200
    ) -> list[str]: ...


@runtime_checkable
class IManifestReaderTool(Protocol):
    """Port for reading workspace manifest metadata."""

    tool_name: str

    def read_manifest(self, target_dir: Path) -> dict[str, Any]: ...


@runtime_checkable
class IFileWriterTool(Protocol):
    """Port for workspace-contained and optionally target-scoped file writes."""

    tool_name: str

    def write_files(
        self,
        target_dir: Path,
        files: Mapping[str, str],
        *,
        allowed_files: Sequence[str] | None = None,
    ) -> list[str]: ...


@runtime_checkable
class IDiffPatcherTool(Protocol):
    """Port for targeted diff/patch edits within workspace containment."""

    tool_name: str

    def patch_file(
        self,
        target_dir: Path,
        rel_path: str,
        old_text: str,
        new_text: str,
        *,
        allowed_files: Sequence[str] | None = None,
    ) -> str: ...


@runtime_checkable
class IPytestExecutionRunner(Protocol):
    """Port for isolated pytest verification execution."""

    tool_name: str

    def run_tests(self, target_dir: Path, *, timeout_s: float = 30.0) -> TestRunResult: ...


@runtime_checkable
class IRoleScopedToolSet(Protocol):
    """Port enforcing role-based tool scoping and access assertions."""

    role: AgentRole
    allowed_tool_names: tuple[str, ...]

    def has_tool(self, tool_name: str) -> bool: ...

    def require_tool(self, tool_name: str) -> Any: ...


@runtime_checkable
class IOrchestratorEngineFactory(Protocol):
    """Factory port creating workspace-scoped ``IOrchestratorEngine`` instances."""

    def create(
        self,
        *,
        workspace_dir: Path,
        checkpoint_path: Path,
        max_retries: int = 3,
    ) -> IOrchestratorEngine: ...


__all__ = [
    "ROLE_ARCHITECT",
    "ROLE_CODER",
    "ROLE_QA",
    "ROLE_TRIAGE",
    "AgentRole",
    "ICodeWorkspaceRunner",
    "IDiffPatcherTool",
    "IFileReadTool",
    "IFileWriterTool",
    "IManifestReaderTool",
    "IMermaidWorkflowVisualizer",
    "INodeEventMapper",
    "IOrchestratorCheckpointer",
    "IOrchestratorEngine",
    "IOrchestratorEngineFactory",
    "IProfileClassifier",
    "IProjectTreeTool",
    "IPytestExecutionRunner",
    "IRoleScopedToolSet",
    "ITurnOrchestrator",
    "TestRunResult",
]
