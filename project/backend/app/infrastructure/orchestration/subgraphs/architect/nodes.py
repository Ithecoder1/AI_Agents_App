"""Command-pattern callable graph nodes for the Architecture Design sub-graph."""

from __future__ import annotations

import asyncio
from typing import Any, NoReturn

from app.domain.graph_state import (
    PHASE_ARCHITECT,
    PHASE_COMPLETED,
    STATUS_COMPLETED,
    GraphState,
)
from app.domain.ports import ICodeWorkspaceRunner
from app.infrastructure.orchestration.adapters.scoped_tools import (
    ArchitectToolbox,
    RoleToolFactory,
)
from app.infrastructure.orchestration.state import ExecutionLogManager
from app.infrastructure.orchestration.subgraphs.architect.services import (
    BlueprintGeneratorService,
    BlueprintSchemaValidator,
    ProjectDiscoveryService,
    RequirementsParserService,
)
from app.infrastructure.orchestration.subgraphs.base import BaseGraphNode


class RequirementsParserNode(BaseGraphNode):
    """Parses user requirements into structured architecture metadata."""

    def __init__(
        self,
        parser: RequirementsParserService,
        log_manager: ExecutionLogManager,
    ) -> None:
        self._parser = parser
        self._log_manager = log_manager

    @property
    def name(self) -> str:
        return "requirements_parser_node"

    def execute(self, state: GraphState) -> dict[str, Any]:
        """Parse requirements synchronously and record execution log entry."""
        parsed = self._parser.parse(state.get("user_requirement", ""))
        sub_results = dict(state.get("subgraph_results") or {})
        sub_results["architecture_requirements"] = parsed

        logs = self._log_manager.append_to_logs(
            list(state.get("execution_logs") or []),
            agent="architect",
            phase=PHASE_ARCHITECT,
            message=f"Architect: Parsed requirements for domain '{parsed['domain_type']}'.",
            details=parsed,
        )
        return {
            **state,
            "current_node": self.name,
            "subgraph_results": sub_results,
            "execution_logs": logs,
        }

    async def __call__(self, state: GraphState) -> dict[str, Any]:
        """Execute requirements parsing asynchronously."""
        return self.execute(state)


class BlueprintGeneratorNode(BaseGraphNode):
    """Discovers workspace context read-only and synthesizes modular blueprints + target_files."""

    def __init__(
        self,
        generator: BlueprintGeneratorService,
        log_manager: ExecutionLogManager,
        *,
        architect_toolbox: ArchitectToolbox | None = None,
        workspace_runner: ICodeWorkspaceRunner | None = None,
        discovery_service: ProjectDiscoveryService | None = None,
    ) -> None:
        self._generator = generator
        self._log_manager = log_manager
        self._toolbox = (
            architect_toolbox
            if architect_toolbox is not None
            else RoleToolFactory(workspace_runner).create_architect_toolbox()
        )
        self._discovery_service = (
            discovery_service
            if discovery_service is not None
            else ProjectDiscoveryService(self._toolbox, workspace_runner=workspace_runner)
        )

    @property
    def name(self) -> str:
        return "blueprint_generator_node"

    @property
    def toolbox(self) -> ArchitectToolbox:
        """Read-only RBAC toolbox scoped to Architect discovery."""
        return self._toolbox

    @property
    def allowed_tools(self) -> tuple[str, ...]:
        """Authorized read-only tool names available to this Architect node."""
        return self._toolbox.allowed_tool_names

    def execute_tool(self, tool_name: str, *args: Any, **kwargs: Any) -> Any:
        """Invoke an authorized read-only discovery tool or raise ``ToolPermissionError``."""
        tool = self._toolbox.require_tool(tool_name)
        if tool_name == "file_read":
            return tool.read_file(*args, **kwargs)  # type: ignore[attr-defined]
        if tool_name == "project_tree":
            return tool.get_tree(*args, **kwargs)  # type: ignore[attr-defined]
        return tool.read_manifest(*args, **kwargs)  # type: ignore[attr-defined]

    def write_files(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Reject write attempts via read-only ``ArchitectToolbox``."""
        self._toolbox.write_files(*args, **kwargs)

    def run_tests(self, *args: Any, **kwargs: Any) -> NoReturn:
        """Reject test execution attempts via read-only ``ArchitectToolbox``."""
        self._toolbox.run_tests(*args, **kwargs)

    def execute(self, state: GraphState) -> dict[str, Any]:
        """Discover project files read-only, synthesize blueprint, and set ``target_files``."""
        req = state.get("user_requirement", "")
        project_id = state.get("project_id", "vibe-app")
        discovery = self._discovery_service.discover(req, project_id)
        spec = self._generator.generate(req, discovery=discovery)

        sub_results = dict(state.get("subgraph_results") or {})
        sub_results["architecture_discovery"] = discovery.to_summary_dict()

        target_files = list(discovery.target_files)
        logs = self._log_manager.append_to_logs(
            list(state.get("execution_logs") or []),
            agent="architect",
            phase=PHASE_ARCHITECT,
            message="Architect: Generated architecture specification and module layout.",
            details={
                "spec_lines": len(spec.splitlines()),
                "discovered_tree_count": len(discovery.project_tree),
                "target_files": target_files,
            },
        )
        return {
            **state,
            "architecture_spec": spec,
            "target_files": target_files,
            "subgraph_results": sub_results,
            "current_node": self.name,
            "execution_logs": logs,
        }

    async def __call__(self, state: GraphState) -> dict[str, Any]:
        """Offload read-only discovery and blueprint synthesis to a worker thread."""
        return await asyncio.to_thread(self.execute, state)


ArchitectNode = BlueprintGeneratorNode


class SchemaValidatorNode(BaseGraphNode):
    """Validates synthesized architecture blueprints and finalizes architecture-only flows."""

    def __init__(
        self,
        validator: BlueprintSchemaValidator,
        log_manager: ExecutionLogManager,
    ) -> None:
        self._validator = validator
        self._log_manager = log_manager

    @property
    def name(self) -> str:
        return "schema_validator_node"

    def execute(self, state: GraphState) -> dict[str, Any]:
        """Validate architecture spec, update completed tasks, and determine completion state."""
        spec = state.get("architecture_spec") or ""
        is_valid = self._validator.validate(spec)

        completed = list(state.get("completed_tasks") or [])
        if is_valid and "architecture" not in completed:
            completed.append("architecture")

        sub_results = dict(state.get("subgraph_results") or {})
        sub_results["architecture_spec_valid"] = is_valid

        logs = self._log_manager.append_to_logs(
            list(state.get("execution_logs") or []),
            agent="architect",
            phase=PHASE_ARCHITECT,
            message="Architect: Validated architecture blueprint schemas and contracts.",
            details={"valid": is_valid},
        )

        next_state: dict[str, Any] = {
            **state,
            "completed_tasks": completed,
            "subgraph_results": sub_results,
            "current_node": self.name,
            "execution_logs": logs,
        }
        if is_valid and self._validator.is_architecture_only(state):
            next_state["status"] = STATUS_COMPLETED
            next_state["current_phase"] = PHASE_COMPLETED
        return next_state

    async def __call__(self, state: GraphState) -> dict[str, Any]:
        """Execute architecture schema validation asynchronously."""
        return self.execute(state)


__all__ = [
    "ArchitectNode",
    "BlueprintGeneratorNode",
    "RequirementsParserNode",
    "SchemaValidatorNode",
]
