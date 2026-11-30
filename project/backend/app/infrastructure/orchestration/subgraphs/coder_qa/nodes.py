"""Command-pattern callable graph nodes for the Code-Test-Fix sub-graph."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

from app.application.tools.registry import DynamicToolRegistry
from app.application.tools.retriever import ToolRetriever
from app.domain.graph_state import PHASE_CODER, PHASE_DEVOPS, PHASE_QA, GraphState
from app.domain.ports import ICodeWorkspaceRunner
from app.infrastructure.orchestration.adapters.scoped_tools import (
    CoderToolbox,
    QAToolbox,
    RoleToolFactory,
)
from app.infrastructure.orchestration.state import ExecutionLogManager
from app.infrastructure.orchestration.subgraphs.base import BaseGraphNode
from app.infrastructure.orchestration.subgraphs.coder_qa.services import (
    CodeSynthesisService,
    DevOpsEnvironmentService,
    TestResultEvaluator,
)


class CoderNode(BaseGraphNode):
    """Synthesizes/patches files within workspace and ``target_files`` RBAC sandbox."""

    def __init__(
        self,
        workspace_runner: ICodeWorkspaceRunner,
        synthesis_service: CodeSynthesisService,
        log_manager: ExecutionLogManager,
        *,
        coder_toolbox: CoderToolbox | None = None,
        tool_registry: DynamicToolRegistry | None = None,
        simulate_initial_bug: bool = False,
    ) -> None:
        self._workspace_runner = workspace_runner
        self._synthesis_service = synthesis_service
        self._log_manager = log_manager
        self._toolbox = (
            coder_toolbox
            if coder_toolbox is not None
            else RoleToolFactory(workspace_runner).create_coder_toolbox()
        )
        self._tool_registry = tool_registry
        self._simulate_initial_bug = simulate_initial_bug

    @property
    def name(self) -> str:
        return "coder_node"

    @property
    def toolbox(self) -> CoderToolbox:
        """Read/write sandboxed RBAC toolbox scoped to Coder operations."""
        return self._toolbox

    @property
    def allowed_tools(self) -> tuple[str, ...]:
        """Authorized tool names available to this Coder node."""
        return self._toolbox.allowed_tool_names

    def read_scoped_file(self, project_dir: Path, rel_path: str) -> str:
        """Read a workspace-contained file via ``CoderToolbox``."""
        return self._toolbox.read_file(project_dir, rel_path)

    def write_scoped_files(
        self,
        project_dir: Path,
        files: Mapping[str, str],
        *,
        target_files: Sequence[str] | None = None,
    ) -> list[str]:
        """Write files bounded to workspace containment and optional ``target_files``."""
        return self._toolbox.write_files(project_dir, files, allowed_files=target_files)

    def patch_scoped_file(
        self,
        project_dir: Path,
        rel_path: str,
        old_text: str,
        new_text: str,
        *,
        target_files: Sequence[str] | None = None,
    ) -> str:
        """Apply an atomic patch bounded to ``target_files`` and workspace root."""
        return self._toolbox.patch_file(
            project_dir,
            rel_path,
            old_text,
            new_text,
            allowed_files=target_files,
        )

    def execute_tool(self, tool_name: str, *args: Any, **kwargs: Any) -> Any:
        """Invoke an authorized Coder tool or raise ``ToolPermissionError``."""
        tool = self._toolbox.require_tool(tool_name)
        if tool_name == "file_read":
            return tool.read_file(*args, **kwargs)  # type: ignore[attr-defined]
        if tool_name == "file_writer":
            return tool.write_files(*args, **kwargs)  # type: ignore[attr-defined]
        return tool.patch_file(*args, **kwargs)  # type: ignore[attr-defined]

    def run_tests(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Reject pytest/test execution attempts made by Coder."""
        self._toolbox.run_tests(*args, **kwargs)

    def run_command(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Reject shell command execution attempts made by Coder."""
        self._toolbox.run_command(*args, **kwargs)

    def execute(self, state: GraphState) -> dict[str, Any]:
        """Generate or patch code via ``CoderToolbox`` within ``target_files`` scope."""
        project_id = state.get("project_id", "vibe-app")
        project_dir = self._workspace_runner.resolve_project_dir(project_id)
        retry_count = int(state.get("retry_count", 0))
        has_error = bool(state.get("error_message"))

        active_tools_meta: list[dict[str, Any]] = []
        if self._tool_registry is not None:
            retriever = ToolRetriever(self._tool_registry)
            tool_matches = retriever.search_available_tools("file write view edit")
            active_tools_meta = [
                {"name": t["name"], "category": t["category"], "summary": t["summary"]}
                for t in tool_matches
                if t["category"] != "terminal"
                and "pytest" not in t["name"].lower()
                and "run_command" not in t["name"].lower()
            ]

        existing_files = dict(state.get("code_files") or {})
        req = state.get("user_requirement", "")
        if has_error and retry_count > 0:
            error_msg = state.get("error_message") or ""
            generated = self._synthesis_service.apply_self_correction(req, error_msg)
            log_msg = (
                "Coder: Applying self-correction patch based on QA traceback "
                f"(Attempt #{retry_count})."
            )
        else:
            generated = self._synthesis_service.synthesize(
                req,
                simulate_bug=self._simulate_initial_bug,
            )
            log_msg = "Coder: Implemented core source files and test fixtures."

        target_files = [str(p) for p in (state.get("target_files") or [])]
        self._toolbox.write_files(
            project_dir,
            generated,
            allowed_files=target_files or None,
        )
        merged_files = {**existing_files, **generated}

        completed = list(state.get("completed_tasks") or [])
        if "code" not in completed:
            completed.append("code")

        logs = self._log_manager.append_to_logs(
            list(state.get("execution_logs") or []),
            agent="coder",
            phase=PHASE_CODER,
            message=log_msg,
            details={"written_files": list(generated.keys()), "attempt": retry_count},
        )

        sub_results = dict(state.get("subgraph_results") or {})
        sub_results["coder"] = {
            "written_files": list(generated.keys()),
            "retry_count": retry_count,
            "status": "ready_for_test",
            "allowed_tools": list(self._toolbox.allowed_tool_names),
            "scoped_target_files": target_files,
        }

        return {
            **state,
            "code_files": merged_files,
            "completed_tasks": completed,
            "active_tools": active_tools_meta,
            "subgraph_results": sub_results,
            "current_node": self.name,
            "current_phase": PHASE_DEVOPS,
            "execution_logs": logs,
        }

    async def __call__(self, state: GraphState) -> dict[str, Any]:
        """Offload workspace code synthesis and scoped disk writes to a worker thread."""
        return await asyncio.to_thread(self.execute, state)


class DevOpsTestNode(BaseGraphNode):
    """Provisions workspace requirements and harness artifacts via ``ICodeWorkspaceRunner``."""

    def __init__(
        self,
        workspace_runner: ICodeWorkspaceRunner,
        devops_service: DevOpsEnvironmentService,
        log_manager: ExecutionLogManager,
    ) -> None:
        self._workspace_runner = workspace_runner
        self._devops_service = devops_service
        self._log_manager = log_manager

    @property
    def name(self) -> str:
        return "devops_test_node"

    def execute(self, state: GraphState) -> dict[str, Any]:
        """Write DevOps environment files into the workspace and advance to QA phase."""
        project_id = state.get("project_id", "vibe-app")
        project_dir = self._workspace_runner.resolve_project_dir(project_id)
        devops_files = self._devops_service.build_environment_files(project_id)
        self._workspace_runner.write_files(project_dir, devops_files)

        merged_files = {**dict(state.get("code_files") or {}), **devops_files}
        completed = list(state.get("completed_tasks") or [])
        if "devops" not in completed:
            completed.append("devops")

        logs = self._log_manager.append_to_logs(
            list(state.get("execution_logs") or []),
            agent="devops",
            phase=PHASE_DEVOPS,
            message="DevOps: Configured requirements.txt and pytest execution harness.",
            details={"configured_files": list(devops_files.keys())},
        )

        sub_results = dict(state.get("subgraph_results") or {})
        sub_results["devops"] = {"status": "configured"}

        return {
            **state,
            "code_files": merged_files,
            "completed_tasks": completed,
            "current_node": self.name,
            "current_phase": PHASE_QA,
            "subgraph_results": sub_results,
            "execution_logs": logs,
        }

    async def __call__(self, state: GraphState) -> dict[str, Any]:
        """Offload workspace DevOps file provisioning to a worker thread."""
        return await asyncio.to_thread(self.execute, state)


class EvaluatorNode(BaseGraphNode):
    """Executes automated test suite through scoped ``QAToolbox`` and evaluates verdict."""

    def __init__(
        self,
        workspace_runner: ICodeWorkspaceRunner,
        evaluator: TestResultEvaluator,
        log_manager: ExecutionLogManager,
        *,
        qa_toolbox: QAToolbox | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self._workspace_runner = workspace_runner
        self._evaluator = evaluator
        self._log_manager = log_manager
        self._toolbox = (
            qa_toolbox
            if qa_toolbox is not None
            else RoleToolFactory(workspace_runner).create_qa_toolbox()
        )
        self._timeout_s = timeout_s

    @property
    def name(self) -> str:
        return "evaluator_node"

    @property
    def toolbox(self) -> QAToolbox:
        """Read/execute RBAC toolbox scoped to QA verification."""
        return self._toolbox

    @property
    def allowed_tools(self) -> tuple[str, ...]:
        """Authorized tool names available to this QA node."""
        return self._toolbox.allowed_tool_names

    def read_scoped_file(self, project_dir: Path, rel_path: str) -> str:
        """Inspect a contained file read-only via ``QAToolbox``."""
        return self._toolbox.read_file(project_dir, rel_path)

    def execute_tool(self, tool_name: str, *args: Any, **kwargs: Any) -> Any:
        """Invoke an authorized QA tool or raise ``ToolPermissionError``."""
        tool = self._toolbox.require_tool(tool_name)
        if tool_name == "file_read":
            return tool.read_file(*args, **kwargs)  # type: ignore[attr-defined]
        return tool.run_tests(*args, **kwargs)  # type: ignore[attr-defined]

    def write_files(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Reject file modification attempts made by QA."""
        self._toolbox.write_files(*args, **kwargs)

    def patch_file(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Reject file patch attempts made by QA."""
        self._toolbox.patch_file(*args, **kwargs)

    def execute(self, state: GraphState) -> dict[str, Any]:
        """Run workspace tests via ``QAToolbox`` and translate outcome into state transitions."""
        project_id = state.get("project_id", "vibe-app")
        project_dir = self._workspace_runner.resolve_project_dir(project_id)
        run_result = self._toolbox.run_tests(project_dir, timeout_s=self._timeout_s)
        return self._evaluator.evaluate(state, run_result, self._log_manager)

    async def __call__(self, state: GraphState) -> dict[str, Any]:
        """Offload test execution and verdict evaluation to a worker thread."""
        return await asyncio.to_thread(self.execute, state)


QANode = EvaluatorNode

__all__ = [
    "CoderNode",
    "DevOpsTestNode",
    "EvaluatorNode",
    "QANode",
]
