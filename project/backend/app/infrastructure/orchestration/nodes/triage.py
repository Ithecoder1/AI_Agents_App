"""Zero-I/O Triage Command node for lightweight intent classification and gate routing."""

from __future__ import annotations

from typing import Any, ClassVar, Literal, NoReturn

from app.application.tools.registry import DynamicToolRegistry
from app.application.tools.retriever import ToolRetriever
from app.application.triage import CascadingTriageService
from app.domain.errors import ToolPermissionError
from app.domain.graph_state import (
    INTENT_DIRECT_QA,
    INTENT_ENGINEERING_PIPELINE,
    PHASE_ARCHITECT,
    STATUS_RUNNING,
    GraphState,
)
from app.domain.ports import ROLE_TRIAGE, IProfileClassifier
from app.infrastructure.orchestration.state import (
    ExecutionLogManager,
    SkillRegistry,
    TriageProfileResolver,
    TriageSnapshot,
)
from app.infrastructure.orchestration.subgraphs.base import BaseGraphNode


class TriageNode(BaseGraphNode):
    """Zero-I/O fast-gate router classifying prompt intent without touching the filesystem."""

    ALLOWED_TOOLS: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self,
        profile_classifier: IProfileClassifier,
        skill_registry: SkillRegistry,
        log_manager: ExecutionLogManager,
        *,
        tool_registry: DynamicToolRegistry | None = None,
        triage_service: CascadingTriageService | None = None,
        profile_resolver: TriageProfileResolver | None = None,
        thin_gate: bool = False,
    ) -> None:
        self._profile_classifier = profile_classifier
        self._skill_registry = skill_registry
        self._log_manager = log_manager
        self._tool_registry = tool_registry
        self._triage_service = triage_service
        self._profile_resolver = profile_resolver
        self._thin_gate = thin_gate

    @property
    def name(self) -> str:
        return "triage_node"

    @property
    def allowed_tools(self) -> tuple[str, ...]:
        """Triage holds zero filesystem or execution tools under least privilege."""
        return self.ALLOWED_TOOLS

    @staticmethod
    def resolve_operational_path(intent: str) -> Literal["DIRECT_QA", "ENGINEERING_PIPELINE"]:
        """Collapse fine-grained intent into fast-gate ``DIRECT_QA`` vs ``ENGINEERING_PIPELINE``."""
        return "DIRECT_QA" if intent == INTENT_DIRECT_QA else "ENGINEERING_PIPELINE"

    def execute_tool(self, tool_name: str, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Reject any file or execution tool invocation attempted during Triage."""
        raise ToolPermissionError(
            role=ROLE_TRIAGE,
            tool_name=tool_name,
            reason="TriageNode is a zero-I/O fast gate and has no file or execution tools.",
        )

    def classify_prompt(self, user_prompt: str) -> dict[str, Any]:
        """Classify solely from ``user_prompt`` into ``DIRECT_QA`` vs ``ENGINEERING_PIPELINE``."""
        profile, _decision = self._profile_classifier.classify_intent_with_decision(
            user_prompt.strip(),
            triage_service=self._triage_service,
        )
        return {
            "intent": self.resolve_operational_path(str(profile.intent)),
            "target_files": [],
            "status": STATUS_RUNNING,
        }

    @property
    def allowed_tools(self) -> tuple[str, ...]:
        """Triage holds zero filesystem or execution tools under least privilege."""
        return self.ALLOWED_TOOLS

    @staticmethod
    def resolve_operational_path(intent: str) -> Literal["DIRECT_QA", "ENGINEERING_PIPELINE"]:
        """Collapse fine-grained intent into fast-gate ``DIRECT_QA`` vs ``ENGINEERING_PIPELINE``."""
        return (
            "DIRECT_QA"
            if intent == INTENT_DIRECT_QA
            else "ENGINEERING_PIPELINE"
        )

    def execute_tool(self, tool_name: str, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Reject any file or execution tool invocation attempted during Triage."""
        raise ToolPermissionError(
            role=ROLE_TRIAGE,
            tool_name=tool_name,
            reason="TriageNode is a zero-I/O fast gate and has no file or execution tools.",
        )

    def classify_prompt(self, user_prompt: str) -> dict[str, Any]:
        """Classify solely from ``user_prompt`` into ``DIRECT_QA`` vs ``ENGINEERING_PIPELINE``."""
        profile, _decision = self._profile_classifier.classify_intent_with_decision(
            user_prompt.strip(),
            triage_service=self._triage_service,
        )
        return {
            "intent": self.resolve_operational_path(str(profile.intent)),
            "target_files": [],
            "status": STATUS_RUNNING,
        }

    def execute(self, state: GraphState) -> dict[str, Any]:
        """Classify intent strictly from prompt text without touching workspace files."""
        req = state.get("user_requirement", "").strip()
        profile, decision = self._profile_classifier.classify_intent_with_decision(
            req,
            triage_service=self._triage_service,
        )
        operational_path = self.resolve_operational_path(str(profile.intent))

        skill_names = (
            self._profile_resolver.refine_profile_skills(profile, profile.intent)
            if self._profile_resolver is not None
            else tuple(profile.skills)
        )
        resolved_skills = self._skill_registry.resolve_for_profile(skill_names)
        working_state: GraphState = {
            **state,
            "active_skills": list(skill_names),
            "subgraph_results": dict(state.get("subgraph_results") or {}),
        }
        for skill in resolved_skills:
            skill_update = skill.apply_to_state(working_state)
            working_state["active_skills"] = list(skill_update["active_skills"])
            working_state["subgraph_results"] = dict(skill_update["subgraph_results"])

        active_tools_meta: list[dict[str, Any]] = []
        if (
            not self._thin_gate
            and operational_path != INTENT_DIRECT_QA
            and self._tool_registry is not None
            and profile.task_type != "DIRECT_QA"
            and not profile.tool_policy.is_tool_less
        ):
            retriever = ToolRetriever(self._tool_registry, policy=profile.tool_policy)
            skill_query = self._skill_registry.build_tool_query(
                profile.skills,
                fallback_query=profile.tool_query or req,
            )
            if skill_query:
                retriever.search_available_tools(
                    skill_query,
                    limit=profile.tool_policy.max_active_tools,
                )
            if req:
                retriever.search_available_tools(
                    req,
                    limit=profile.tool_policy.max_active_tools,
                )
            active_tools_meta = [
                {"name": tool.name, "category": tool.category, "summary": tool.summary}
                for tool in retriever.get_active_tools()
            ]

        active_skills = list(working_state.get("active_skills") or [])
        snapshot = TriageSnapshot.from_classification(
            profile=profile,
            decision=decision,
            active_skills=active_skills,
            tools_count=len(active_tools_meta),
        )
        snapshot_dict = snapshot.to_dict()

        resolved_intent = (
            (
                INTENT_DIRECT_QA
                if operational_path == INTENT_DIRECT_QA
                else INTENT_ENGINEERING_PIPELINE
            )
            if self._thin_gate
            else str(profile.intent)
        )
        resolved_task_type = (
            ("DIRECT_QA" if operational_path == INTENT_DIRECT_QA else "FULL_PIPELINE")
            if self._thin_gate
            else str(profile.task_type)
        )

        log_details = {**snapshot_dict, "active_tools_count": len(active_tools_meta)}
        log_details.pop("tools_count", None)

        logs = self._log_manager.append_to_logs(
            list(working_state.get("execution_logs") or []),
            agent="ceo_triage",
            phase=PHASE_ARCHITECT,
            message=(
                f"Triage: Classified intent='{resolved_intent}' "
                f"(path='{operational_path}', task_type='{resolved_task_type}', "
                f"tier={decision.tier}, confidence={decision.confidence:.3f}, "
                f"fast_path={profile.fast_path})."
            ),
            details=log_details,
        )

        sub_results = dict(working_state.get("subgraph_results") or {})
        sub_results["triage"] = snapshot_dict

        return {
            **working_state,
            "intent": resolved_intent,
            "task_type": resolved_task_type,
            "execution_profile": profile.to_dict(),
            "current_node": self.name,
            "status": STATUS_RUNNING,
            "target_files": [],
            "active_tools": active_tools_meta,
            "subgraph_results": sub_results,
            "execution_logs": logs,
        }

    async def __call__(self, state: GraphState) -> dict[str, Any]:
        """Execute zero-I/O triage classification directly without thread-pool overhead."""
        return self.execute(state)


__all__ = ["TriageNode"]
