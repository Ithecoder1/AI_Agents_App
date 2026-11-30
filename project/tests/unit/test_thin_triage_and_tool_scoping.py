"""Unit tests verifying Thin-Gate Zero-I/O Triage, Architect discovery, and RBAC tool scoping."""

from __future__ import annotations

import builtins
import json
import os
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from app.application.tools.registry import DynamicToolRegistry
from app.application.triage import (
    DEFAULT_RESOURCE_ALLOCATION,
    VALID_TRIAGE_INTENTS,
    CallableMicroLLMClient,
    CascadingTriageService,
    Tier1HeuristicFilter,
    Tier3MicroLLMClassifier,
    TriageDecision,
    TriageIntent,
)
from app.domain.enums import EventType, TaskStatus
from app.domain.errors import ToolPermissionError
from app.domain.graph_state import (
    INTENT_DIRECT_QA,
    INTENT_ENGINEERING_PIPELINE,
    PHASE_COMPLETED,
    STATUS_COMPLETED,
    STATUS_RUNNING,
    GraphState,
    create_initial_graph_state,
)
from app.domain.models import (
    AgentProviderConfig,
    ExecutionResult,
    ExecutionTask,
    HealthStatus,
    StreamEvent,
)
from app.domain.ports import ICodeWorkspaceRunner, TestRunResult
from app.domain.ports.agent_provider import ProviderCapabilities
from app.domain.tools import ToolDescriptor
from app.infrastructure.orchestration import (
    ArchitectNode,
    ArchitectSubGraphBuilder,
    ArchitectToolbox,
    BlueprintGeneratorService,
    CoderNode,
    CoderQASubGraphBuilder,
    CoderToolbox,
    CodeSynthesisService,
    DiffPatcherTool,
    ExecutionLogManager,
    FileWriterTool,
    LocalCodeWorkspaceRunner,
    MasterGraphBuilder,
    OrchestratorConfigLoader,
    ProjectDiscoveryService,
    PytestExecutionRunner,
    QANode,
    QAToolbox,
    RoleToolFactory,
    SkillRegistry,
    TestResultEvaluator,
    TriageNode,
    TriageProfileResolver,
)
from langgraph.checkpoint.memory import MemorySaver


class _StubSemanticRouter:
    """Deterministic Tier 2 router keeping triage tests offline and fast."""

    def __init__(self) -> None:
        self._is_warmed = True

    @property
    def is_warmed(self) -> bool:
        return self._is_warmed

    def warmup(self) -> None:
        self._is_warmed = True

    def score_routes(self, user_prompt: str) -> dict[TriageIntent, float]:
        _ = user_prompt
        return dict.fromkeys(VALID_TRIAGE_INTENTS, 0.1)

    def evaluate(self, user_prompt: str) -> TriageDecision | None:
        lower = user_prompt.lower()
        if any(kw in lower for kw in ("build", "billing", "service", "refactor")):
            intent: TriageIntent = "ARCHITECT_PIPELINE"
        elif any(kw in lower for kw in ("fix", "bug", "pytest")):
            intent = "CODE_TEST_FIX"
        else:
            return None
        alloc = DEFAULT_RESOURCE_ALLOCATION[intent]
        return TriageDecision(
            intent=intent,
            confidence=0.95,
            requires_workspace_manifest=alloc.requires_workspace_manifest,
            target_model_tier=alloc.target_model_tier,
            token_budget=alloc.token_budget,
            tier=2,
            latency_ms=0.2,
            matched_route=intent,
            reason=f"Stub route matched {intent}",
        )


def _make_stub_triage_service() -> CascadingTriageService:
    payload = json.dumps(
        {
            "intent": "ARCHITECT_PIPELINE",
            "confidence": 0.92,
            "requires_workspace_manifest": True,
            "target_model_tier": "reasoning",
            "token_budget": 4096,
        }
    )
    return CascadingTriageService(
        tier1_filter=Tier1HeuristicFilter(),
        semantic_router=cast(Any, _StubSemanticRouter()),
        micro_llm=Tier3MicroLLMClassifier(client=CallableMicroLLMClient(lambda _s, _u: payload)),
        auto_warmup=True,
    )


class _RecordingProvider:
    """Minimal IAgentProvider stub recording dispatched prompts and active_tools."""

    def __init__(self, response_text: str = "42") -> None:
        self.config = AgentProviderConfig(
            id="mock-provider",
            kind="mock",
            display_name="MockProvider",
        )
        self._response_text = response_text
        self.calls: list[tuple[str, Any]] = []

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities()

    def is_available(self) -> bool:
        return True

    async def execute(
        self,
        task: ExecutionTask,
        *,
        active_tools: Any = None,
        retrieval_policy: Any = None,
    ) -> ExecutionResult:
        _ = retrieval_policy
        self.calls.append((task.prompt_snapshot.user_prompt, active_tools))
        return ExecutionResult(
            task_id=task.id,
            status=TaskStatus.SUCCEEDED,
            provider_id=self.config.id,
            output_text=self._response_text,
        )

    async def stream_execute(
        self,
        task: ExecutionTask,
        *,
        active_tools: Any = None,
        retrieval_policy: Any = None,
    ) -> AsyncIterator[StreamEvent]:
        res = await self.execute(
            task,
            active_tools=active_tools,
            retrieval_policy=retrieval_policy,
        )
        yield StreamEvent(task_id=task.id, seq=0, type=EventType.TOKEN, text=res.output_text)
        yield StreamEvent(task_id=task.id, seq=1, type=EventType.DONE)

    async def cancel(self, task_id: str) -> None:
        _ = task_id

    async def approve(self, task_id: str) -> bool:
        _ = task_id
        return True

    async def aclose(self) -> None:
        return None

    async def health_check(self) -> HealthStatus:
        return HealthStatus.up()


class _StubWorkspaceRunner(ICodeWorkspaceRunner):
    """In-memory / pinned-dir workspace runner avoiding subprocess pytest execution."""

    def __init__(self, root_dir: Path, *, test_result: TestRunResult | None = None) -> None:
        self._delegate = LocalCodeWorkspaceRunner(base_workspace_dir=root_dir)
        self._root_dir = root_dir
        self._test_result = test_result or TestRunResult.passed("2 passed")
        self.test_calls: list[Path] = []

    def resolve_project_dir(self, project_id: str) -> Path:
        _ = project_id
        return self._root_dir

    def write_files(self, target_dir: Path, files: Mapping[str, str]) -> list[str]:
        return self._delegate.write_files(target_dir, files)

    def read_files(
        self,
        target_dir: Path,
        extensions: tuple[str, ...] = (".py", ".json", ".yaml", ".yml", ".md", ".txt"),
    ) -> dict[str, str]:
        return self._delegate.read_files(target_dir, extensions=extensions)

    def summarize_code(
        self,
        files: Mapping[str, str],
        max_lines_per_file: int = 50,
        strip_comments: bool = True,
    ) -> str:
        return self._delegate.summarize_code(
            files,
            max_lines_per_file=max_lines_per_file,
            strip_comments=strip_comments,
        )

    def run_tests(self, target_dir: Path, timeout_s: float = 30.0) -> TestRunResult:
        _ = timeout_s
        self.test_calls.append(target_dir)
        return self._test_result


def _block_disk_io(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Disk I/O is strictly forbidden during TriageNode execution")

    monkeypatch.setattr(Path, "open", _forbid)
    monkeypatch.setattr(Path, "read_text", _forbid)
    monkeypatch.setattr(Path, "read_bytes", _forbid)
    monkeypatch.setattr(Path, "iterdir", _forbid)
    monkeypatch.setattr(Path, "rglob", _forbid)
    monkeypatch.setattr(Path, "glob", _forbid)
    monkeypatch.setattr(os, "scandir", _forbid)
    monkeypatch.setattr(os, "walk", _forbid)
    monkeypatch.setattr(builtins, "open", _forbid)


@pytest.mark.asyncio
async def test_triage_node_executes_with_zero_disk_io_and_no_file_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    classifier = OrchestratorConfigLoader.default()
    skills = SkillRegistry.default()
    triage_svc = _make_stub_triage_service()
    triage_node = TriageNode(
        profile_classifier=classifier,
        skill_registry=skills,
        log_manager=ExecutionLogManager(),
        triage_service=triage_svc,
        profile_resolver=TriageProfileResolver(classifier),
        thin_gate=True,
    )

    assert triage_node.allowed_tools == ()
    for forbidden in (
        "file_read",
        "file_writer",
        "project_tree",
        "manifest_reader",
        "pytest_runner",
    ):
        with pytest.raises(ToolPermissionError):
            triage_node.execute_tool(forbidden)

    _block_disk_io(monkeypatch)

    qa_decision = triage_node.classify_prompt("hi")
    assert qa_decision == {
        "intent": INTENT_DIRECT_QA,
        "target_files": [],
        "status": STATUS_RUNNING,
    }

    eng_decision = triage_node.classify_prompt("Build a billing engine")
    assert eng_decision == {
        "intent": INTENT_ENGINEERING_PIPELINE,
        "target_files": [],
        "status": STATUS_RUNNING,
    }

    qa_out = cast("GraphState", await triage_node(create_initial_graph_state("hi")))
    assert qa_out["intent"] == INTENT_DIRECT_QA
    assert qa_out["target_files"] == []
    assert qa_out["active_tools"] == []
    assert qa_out["status"] == STATUS_RUNNING

    eng_out = cast(
        "GraphState",
        triage_node.execute(create_initial_graph_state("Build a billing engine")),
    )
    assert eng_out["intent"] == INTENT_ENGINEERING_PIPELINE
    assert eng_out["target_files"] == []
    assert eng_out["active_tools"] == []
    assert eng_out["status"] == STATUS_RUNNING
    assert eng_out["subgraph_results"]["triage"]["operational_path"] == INTENT_ENGINEERING_PIPELINE


def test_direct_qa_routes_directly_to_executor_without_workspace_io(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_dir = tmp_path / "unused_ws"
    workspace_dir.mkdir(parents=True)
    (workspace_dir / "secret.py").write_text("SECRET = 1\n", encoding="utf-8")

    read_attempts: list[str] = []

    def _forbid_workspace_read(*_args: Any, **_kwargs: Any) -> Any:
        read_attempts.append("read")
        raise AssertionError("DIRECT_QA must never inspect workspace files")

    monkeypatch.setattr(
        "app.infrastructure.orchestration.adapters.local_workspace."
        "WorkspaceFileManager.get_filtered_tree",
        _forbid_workspace_read,
    )
    monkeypatch.setattr(
        "app.infrastructure.orchestration.adapters.local_workspace."
        "WorkspaceFileManager.read_single_file",
        _forbid_workspace_read,
    )
    monkeypatch.setattr(
        "app.infrastructure.orchestration.adapters.local_workspace.WorkspaceFileManager.read_files",
        _forbid_workspace_read,
    )

    provider = _RecordingProvider(response_text="1 + 1 equals 2.")
    tool_registry = DynamicToolRegistry(
        [ToolDescriptor("view_file", "filesystem", "View source file contents")]
    )
    compiled = MasterGraphBuilder(
        checkpointer=cast(Any, MemorySaver()),
        workspace_runner=_StubWorkspaceRunner(workspace_dir),
        profile_classifier=OrchestratorConfigLoader.default(),
        skill_registry=SkillRegistry.default(),
        tool_registry=tool_registry,
        triage_service=_make_stub_triage_service(),
        provider=cast(Any, provider),
        thin_triage=True,
    ).compile(checkpointer=MemorySaver())

    transitions: list[str] = []
    config = {"configurable": {"thread_id": "thin-direct-qa"}}
    initial = create_initial_graph_state("hi", project_id="thin-direct-qa", auto_approve=True)
    for chunk in compiled.stream(initial, config=cast(Any, config), stream_mode="updates"):
        if isinstance(chunk, dict):
            transitions.extend(str(node_name) for node_name in chunk)

    final_state = dict(compiled.get_state(cast(Any, config)).values)
    assert transitions == ["triage_node", "executor_node"]
    assert final_state["intent"] == INTENT_DIRECT_QA
    assert final_state["active_tools"] == []
    assert final_state["target_files"] == []
    assert final_state["status"] == STATUS_COMPLETED
    assert final_state["current_phase"] == PHASE_COMPLETED
    assert read_attempts == []
    assert len(provider.calls) == 1
    assert provider.calls[0][1] is None


def test_architect_node_discovers_workspace_populates_target_files_and_blocks_writes(
    tmp_path: Path,
) -> None:
    workspace_dir = tmp_path / "discovery_ws"
    (workspace_dir / ".vibe").mkdir(parents=True)
    (workspace_dir / ".vibe" / "manifest.yaml").write_text(
        "name: billing-service\n"
        "entrypoints:\n"
        "  - src/billing.py\n"
        "target_files:\n"
        "  - src/billing.py\n"
        "  - tests/test_billing.py\n",
        encoding="utf-8",
    )
    (workspace_dir / "src").mkdir()
    (workspace_dir / "src" / "billing.py").write_text(
        "def compute_invoice(amount: int) -> int:\n    return amount\n",
        encoding="utf-8",
    )
    (workspace_dir / "tests").mkdir()
    (workspace_dir / "tests" / "test_billing.py").write_text(
        "def test_billing() -> None:\n    assert True\n",
        encoding="utf-8",
    )
    # Ignored noise directories must never leak into discovered tree or target_files
    for ignored_dir, fname in (
        (".git", "HEAD"),
        ("node_modules/pkg", "index.js"),
        ("__pycache__", "billing.cpython-312.pyc"),
        (".venv", "pyvenv.cfg"),
    ):
        noise = workspace_dir / ignored_dir
        noise.mkdir(parents=True)
        (noise / fname).write_text("noise", encoding="utf-8")

    runner = _StubWorkspaceRunner(workspace_dir)
    builder = ArchitectSubGraphBuilder(workspace_runner=runner)
    architect_node: ArchitectNode = builder.architect_node

    assert architect_node.allowed_tools == ("file_read", "project_tree", "manifest_reader")
    with pytest.raises(ToolPermissionError) as exc_write:
        architect_node.write_files(workspace_dir, {"src/hack.py": "x"})
    assert isinstance(exc_write.value, PermissionError)

    with pytest.raises(ToolPermissionError):
        architect_node.run_tests(workspace_dir)

    with pytest.raises(ToolPermissionError):
        architect_node.execute_tool("file_writer")

    with pytest.raises(ToolPermissionError):
        architect_node.execute_tool("pytest_runner")

    with pytest.raises(ToolPermissionError):
        ArchitectToolbox([FileWriterTool(workspace_runner=runner)])

    compiled = builder.compile()
    state = create_initial_graph_state(
        "Design billing service architecture",
        project_id="disc-1",
    )
    out = dict(compiled.invoke(state))

    assert "src/billing.py" in out["target_files"]
    assert "tests/test_billing.py" in out["target_files"]
    assert not any(
        any(noise in path for noise in (".git", "node_modules", "__pycache__", ".venv"))
        for path in out["target_files"]
    )
    discovery = out["subgraph_results"]["architecture_discovery"]
    assert discovery["manifest"]["name"] == "billing-service"
    assert "src/billing.py" in discovery["project_tree"]
    assert not any("node_modules" in path or ".git" in path for path in discovery["project_tree"])
    assert "Discovered Workspace Context" in str(out["architecture_spec"])
    assert isinstance(
        ProjectDiscoveryService(builder.architect_toolbox, workspace_runner=runner),
        ProjectDiscoveryService,
    )


def test_coder_node_enforces_workspace_and_target_files_sandbox_and_rejects_pytest(
    tmp_path: Path,
) -> None:
    workspace_dir = tmp_path / "coder_ws"
    workspace_dir.mkdir(parents=True)
    runner = _StubWorkspaceRunner(workspace_dir)
    tool_factory = RoleToolFactory(runner)
    coder_toolbox = tool_factory.create_coder_toolbox()

    coder = CoderNode(
        workspace_runner=runner,
        synthesis_service=CodeSynthesisService(),
        log_manager=ExecutionLogManager(),
        coder_toolbox=coder_toolbox,
    )
    assert coder.allowed_tools == ("file_read", "file_writer", "diff_patcher")

    # Reject constructor-time or runtime test/shell execution tools
    with pytest.raises(ToolPermissionError):
        CoderToolbox([PytestExecutionRunner(workspace_runner=runner)])
    with pytest.raises(ToolPermissionError):
        coder.run_tests(workspace_dir)
    with pytest.raises(ToolPermissionError):
        coder.run_command("pytest -q")
    with pytest.raises(ToolPermissionError):
        coder.execute_tool("pytest_runner")

    # Enforce workspace containment and target_files bounds
    written = coder.write_scoped_files(
        workspace_dir,
        {"app/engine.py": "def add(a: int, b: int) -> int:\n    return a + b\n"},
        target_files=["app/engine.py", "tests/test_engine.py"],
    )
    assert written == ["app/engine.py"]
    assert "return a + b" in coder.read_scoped_file(workspace_dir, "app/engine.py")

    patched = coder.patch_scoped_file(
        workspace_dir,
        "app/engine.py",
        "return a + b",
        "return a + b + 0",
        target_files=["app/engine.py"],
    )
    assert patched == "app/engine.py"

    with pytest.raises(ToolPermissionError):
        coder.write_scoped_files(
            workspace_dir,
            {"app/unauthorized.py": "x = 1\n"},
            target_files=["app/engine.py"],
        )

    with pytest.raises(ToolPermissionError):
        coder.patch_scoped_file(
            workspace_dir,
            "app/unauthorized.py",
            "x = 1",
            "x = 2",
            target_files=["app/engine.py"],
        )

    with pytest.raises(ValueError, match=r"Unsafe|traversal|Absolute"):
        coder.write_scoped_files(
            workspace_dir,
            {"../escaped.py": "bad = True\n"},
            target_files=["../escaped.py"],
        )


def test_qa_node_executes_tests_and_rejects_file_writes(tmp_path: Path) -> None:
    workspace_dir = tmp_path / "qa_ws"
    workspace_dir.mkdir(parents=True)
    (workspace_dir / "app.py").write_text("VALUE = 10\n", encoding="utf-8")

    runner = _StubWorkspaceRunner(workspace_dir, test_result=TestRunResult.passed("1 passed"))
    qa_toolbox = RoleToolFactory(runner).create_qa_toolbox()
    qa_node = QANode(
        workspace_runner=runner,
        evaluator=TestResultEvaluator(),
        log_manager=ExecutionLogManager(),
        qa_toolbox=qa_toolbox,
    )

    assert qa_node.allowed_tools == ("file_read", "pytest_runner")
    assert "VALUE = 10" in qa_node.read_scoped_file(workspace_dir, "app.py")

    with pytest.raises(ToolPermissionError):
        QAToolbox([FileWriterTool(workspace_runner=runner)])
    with pytest.raises(ToolPermissionError):
        QAToolbox([DiffPatcherTool()])
    with pytest.raises(ToolPermissionError):
        qa_node.write_files(workspace_dir, {"app.py": "VALUE = 999\n"})
    with pytest.raises(ToolPermissionError):
        qa_node.patch_file(workspace_dir, "app.py", "VALUE = 10", "VALUE = 999")
    with pytest.raises(ToolPermissionError):
        qa_node.execute_tool("file_writer")
    with pytest.raises(ToolPermissionError):
        qa_node.execute_tool("diff_patcher")

    state = create_initial_graph_state("Verify workspace", project_id="qa-1")
    result_state = qa_node.execute(state)
    assert runner.test_calls == [workspace_dir]
    assert result_state["status"] == STATUS_COMPLETED
    assert result_state["test_results"] == "PASSED: All tests succeeded."


def test_master_graph_end_to_end_thin_triage_architect_discovery_and_scoped_coder_qa(
    tmp_path: Path,
) -> None:
    workspace_dir = tmp_path / "e2e_ws"
    workspace_dir.mkdir(parents=True)
    runner = _StubWorkspaceRunner(workspace_dir, test_result=TestRunResult.passed("2 passed"))

    compiled = MasterGraphBuilder(
        checkpointer=cast(Any, MemorySaver()),
        workspace_runner=runner,
        profile_classifier=OrchestratorConfigLoader.default(),
        skill_registry=SkillRegistry.default(),
        triage_service=_make_stub_triage_service(),
        thin_triage=True,
    ).compile(checkpointer=MemorySaver())

    transitions: list[tuple[str, dict[str, Any]]] = []
    config = {"configurable": {"thread_id": "e2e-thin-rbac"}}
    initial = create_initial_graph_state(
        "Build a complete arithmetic service",
        project_id="e2e-thin-rbac",
        auto_approve=True,
    )
    for chunk in compiled.stream(initial, config=cast(Any, config), stream_mode="updates"):
        if isinstance(chunk, dict):
            for node_name, snap in chunk.items():
                transitions.append((str(node_name), dict(snap)))

    assert [name for name, _ in transitions] == [
        "triage_node",
        "planner_node",
        "subgraph_router_node",
        "architect_subgraph",
        "coder_qa_subgraph",
    ]
    assert transitions[0][1]["intent"] == INTENT_ENGINEERING_PIPELINE
    assert transitions[0][1]["target_files"] == []
    assert transitions[3][1]["target_files"] == [
        "app/__init__.py",
        "app/engine.py",
        "tests/__init__.py",
        "tests/test_engine.py",
    ]

    final_state = dict(compiled.get_state(cast(Any, config)).values)
    assert final_state["status"] == STATUS_COMPLETED
    assert final_state["current_phase"] == PHASE_COMPLETED
    assert runner.test_calls == [workspace_dir]
    assert (workspace_dir / "app" / "engine.py").is_file()
    assert isinstance(BlueprintGeneratorService(), BlueprintGeneratorService)
    assert isinstance(CoderQASubGraphBuilder(runner), CoderQASubGraphBuilder)
