"""Composition root helpers: turn config files into a populated :class:`ProviderRegistry`."""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine

from app.application.chat_sessions import ChatSessionService
from app.application.chat_turns import ChatTurnService
from app.application.registry import ProviderRegistry, ProviderState
from app.application.settings import AppSettings
from app.application.tools import DynamicToolRegistry
from app.application.triage import CascadingTriageService, bootstrap_triage_service
from app.application.workspace_manager import WorkspaceManager
from app.domain.ports.agent_provider import ProviderDeps
from app.infrastructure.config import (
    EnvSecretResolver,
    load_environment,
    load_provider_configs,
    load_settings,
)
from app.infrastructure.orchestration import (
    MermaidWorkflowVisualizer,
    OrchestratorEngineFactory,
    StartupNodeEventMapper,
    TurnOrchestratorService,
)
from app.infrastructure.persistence import (
    SqlAlchemyChatRepository,
    create_engine,
    create_session_factory,
    resolve_database_url,
    upgrade_database,
)
from app.infrastructure.workspace import YamlManifestParser

_log = logging.getLogger(__name__)


def repo_root() -> Path:
    """``<project>/`` -- this file is ``<project>/backend/app/api/composition.py``."""
    root = Path(__file__).resolve().parents[3]
    backend = root / "backend"
    if str(backend) not in sys.path:
        sys.path.insert(0, str(backend))
    return root


def build_registry(
    config_dir: Path, env: Mapping[str, str]
) -> tuple[ProviderRegistry, AppSettings]:
    """Load settings + providers and register everything.

    Provider problems never abort startup; they appear as ``FAILED`` entries.
    """
    settings = load_settings(config_dir, env)
    engine_factory = OrchestratorEngineFactory()
    default_engine = engine_factory.create(
        workspace_dir=config_dir.parent / "projects",
        checkpoint_path=config_dir.parent / "logs" / "company_state.json",
    )
    registry = ProviderRegistry(
        ProviderDeps(
            secrets=EnvSecretResolver(env),
            orchestrator_engine=default_engine,
            orchestrator_engine_factory=engine_factory,
            mermaid_visualizer=MermaidWorkflowVisualizer(),
            node_event_mapper_factory=StartupNodeEventMapper,
        )
    )

    result = load_provider_configs(config_dir / "providers.yaml", env)
    for config in result.configs:
        registry.register(config)
    for failure in result.failures:
        registry.register_failure(failure.provider_id, failure.reason, failure.config)

    for entry in registry.entries():
        level = logging.WARNING if entry.state is ProviderState.FAILED else logging.INFO
        _log.log(
            level, "provider %-24s %-8s %s", entry.config.id, entry.state.value, entry.error or ""
        )
    return registry, settings


def default_registry() -> tuple[ProviderRegistry, AppSettings]:
    root = repo_root()
    env = load_environment(root / ".env")
    return build_registry(root / "config", env)


def build_workspace_manager(
    root: Path | None = None,
    projects_root: Path | None = None,
) -> WorkspaceManager:
    project_root = repo_root()
    base = root or project_root
    resolved_projects_root = (
        projects_root
        if projects_root is not None
        else (project_root.parent / "projects" if base.resolve() == project_root else None)
    )
    return WorkspaceManager(
        base,
        manifest_parser=YamlManifestParser(),
        projects_root=resolved_projects_root,
    )


def default_workspace_manager() -> WorkspaceManager:
    return build_workspace_manager(repo_root())


def default_triage_service() -> CascadingTriageService:
    """Warm-bootstrap the local CPU semantic triage service once at startup."""
    return bootstrap_triage_service()


def load_tool_registry(config_dir: Path) -> DynamicToolRegistry:
    catalog_path = config_dir / "antigravity_tools_catalog.json"
    if catalog_path.is_file():
        import json

        try:
            with open(catalog_path, encoding="utf-8") as f:
                data = json.load(f)
            return DynamicToolRegistry.from_catalog_dict(data)
        except Exception as exc:
            _log.warning("Failed to load tool catalog from %s: %s", catalog_path, exc)
    return DynamicToolRegistry()


def build_chat_services(
    settings: AppSettings,
    registry: ProviderRegistry,
    workspace_manager: WorkspaceManager,
    root: Path | None = None,
    tool_registry: DynamicToolRegistry | None = None,
) -> tuple[AsyncEngine, SqlAlchemyChatRepository, ChatSessionService, ChatTurnService]:
    base = root or repo_root()
    url = resolve_database_url(settings.storage.db_url, base)
    upgrade_database(url)
    engine = create_engine(url)
    session_factory = create_session_factory(engine)
    chat_repo = SqlAlchemyChatRepository(session_factory)
    chat_session_service = ChatSessionService(chat_repo)
    tools = tool_registry if tool_registry is not None else load_tool_registry(base / "config")
    turn_orchestrator = TurnOrchestratorService(tool_registry=tools)
    chat_turn_service = ChatTurnService(
        chat_session_service,
        chat_repo,
        registry,
        workspace_manager,
        tool_registry=tools,
        turn_orchestrator=turn_orchestrator,
    )
    return engine, chat_repo, chat_session_service, chat_turn_service


def default_chat_services(
    settings: AppSettings,
    registry: ProviderRegistry,
    workspace_manager: WorkspaceManager,
) -> tuple[AsyncEngine, SqlAlchemyChatRepository, ChatSessionService, ChatTurnService]:
    return build_chat_services(settings, registry, workspace_manager, repo_root())
