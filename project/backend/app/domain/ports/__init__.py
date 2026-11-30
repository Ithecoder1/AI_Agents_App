"""Ports (interfaces) the application depends on; adapters in infrastructure implement them."""

from app.domain.ports.agent_provider import IAgentProvider, ProviderDeps, ProviderFactory
from app.domain.ports.artifacts import ArtifactStore
from app.domain.ports.chat import ChatRepository
from app.domain.ports.events import EventBus, EventStore
from app.domain.ports.orchestrator import (
    ROLE_ARCHITECT,
    ROLE_CODER,
    ROLE_QA,
    ROLE_TRIAGE,
    AgentRole,
    ICodeWorkspaceRunner,
    IDiffPatcherTool,
    IFileReadTool,
    IFileWriterTool,
    IManifestReaderTool,
    IMermaidWorkflowVisualizer,
    INodeEventMapper,
    IOrchestratorCheckpointer,
    IOrchestratorEngine,
    IOrchestratorEngineFactory,
    IProfileClassifier,
    IProjectTreeTool,
    IPytestExecutionRunner,
    IRoleScopedToolSet,
    ITurnOrchestrator,
    TestRunResult,
)
from app.domain.ports.queue import TaskQueue
from app.domain.ports.repositories import PromptRepository, TaskRepository
from app.domain.ports.secrets import SecretResolver
from app.domain.ports.workspace import IManifestParser

__all__ = [
    "ROLE_ARCHITECT",
    "ROLE_CODER",
    "ROLE_QA",
    "ROLE_TRIAGE",
    "AgentRole",
    "ArtifactStore",
    "ChatRepository",
    "EventBus",
    "EventStore",
    "IAgentProvider",
    "ICodeWorkspaceRunner",
    "IDiffPatcherTool",
    "IFileReadTool",
    "IFileWriterTool",
    "IManifestParser",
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
    "PromptRepository",
    "ProviderDeps",
    "ProviderFactory",
    "SecretResolver",
    "TaskQueue",
    "TaskRepository",
    "TestRunResult",
]
