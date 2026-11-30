"""Role-based scoped tools and RBAC toolboxes enforcing least privilege across agents."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, ClassVar, NoReturn

import yaml

from app.domain.errors import ToolPermissionError
from app.domain.ports import (
    ROLE_ARCHITECT,
    ROLE_CODER,
    ROLE_QA,
    AgentRole,
    ICodeWorkspaceRunner,
    TestRunResult,
)
from app.infrastructure.orchestration.adapters.local_workspace import (
    LocalCodeWorkspaceRunner,
    PytestSubprocessRunner,
    WorkspaceFileManager,
)


def _normalize_rel_path(rel_path: str) -> str:
    """Normalize a workspace-relative path and reject traversal or absolute paths."""
    cleaned = rel_path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/"):
        raise ValueError(f"Absolute or empty relative path not allowed: {rel_path!r}")
    candidate = Path(cleaned)
    if candidate.is_absolute() or bool(candidate.anchor) or ".." in candidate.parts:
        raise ValueError(f"Unsafe relative path: {rel_path!r}")
    return candidate.as_posix()


class BaseScopedTool:
    """Base descriptor/wrapper for a capability-scoped infrastructure tool."""

    tool_name: ClassVar[str] = "base_tool"
    capability: ClassVar[str] = "none"
    description: ClassVar[str] = ""

    def to_metadata(self) -> dict[str, Any]:
        """Serialize tool metadata for execution logs and UI inspection."""
        return {
            "name": self.tool_name,
            "category": self.capability,
            "summary": self.description,
        }


class FileReadTool(BaseScopedTool):
    """Read-only workspace file inspection tool bound to ``WorkspaceFileManager``."""

    tool_name: ClassVar[str] = "file_read"
    capability: ClassVar[str] = "read"
    description: ClassVar[str] = "Read contents of a contained workspace file."

    def __init__(self, file_manager: WorkspaceFileManager | None = None) -> None:
        self._file_manager = file_manager if file_manager is not None else WorkspaceFileManager()

    def read_file(
        self,
        target_dir: Path,
        rel_path: str,
        *,
        max_chars: int = 32_000,
    ) -> str:
        """Read ``rel_path`` inside ``target_dir`` while enforcing path containment."""
        return self._file_manager.read_single_file(target_dir, rel_path, max_chars=max_chars)


class ProjectTreeTool(BaseScopedTool):
    """Read-only filtered directory tree discovery tool."""

    tool_name: ClassVar[str] = "project_tree"
    capability: ClassVar[str] = "read"
    description: ClassVar[str] = "List filtered workspace files excluding noise directories."

    def __init__(self, file_manager: WorkspaceFileManager | None = None) -> None:
        self._file_manager = file_manager if file_manager is not None else WorkspaceFileManager()

    def get_tree(
        self,
        target_dir: Path,
        *,
        max_depth: int = 4,
        max_entries: int = 200,
    ) -> list[str]:
        """Return bounded, sorted relative POSIX paths inside ``target_dir``."""
        return self._file_manager.get_filtered_tree(
            target_dir,
            max_depth=max_depth,
            max_entries=max_entries,
        )


class ManifestReaderTool(BaseScopedTool):
    """Read-only parser for ``.vibe/manifest.yaml`` workspace metadata."""

    tool_name: ClassVar[str] = "manifest_reader"
    capability: ClassVar[str] = "read"
    description: ClassVar[str] = "Read structured workspace metadata from .vibe/manifest.yaml."
    _DEFAULT_MANIFEST_PATH: ClassVar[str] = ".vibe/manifest.yaml"

    def __init__(self, file_manager: WorkspaceFileManager | None = None) -> None:
        self._file_manager = file_manager if file_manager is not None else WorkspaceFileManager()

    def read_manifest(
        self,
        target_dir: Path,
        *,
        rel_path: str = _DEFAULT_MANIFEST_PATH,
    ) -> dict[str, Any]:
        """Parse YAML manifest inside ``target_dir`` if present, else return ``{}``."""
        if not target_dir.is_dir():
            return {}
        try:
            raw = self._file_manager.read_single_file(target_dir, rel_path)
        except FileNotFoundError:
            return {}
        parsed = yaml.safe_load(raw)
        if not isinstance(parsed, dict):
            return {}
        return {str(key): value for key, value in parsed.items()}


class FileWriterTool(BaseScopedTool):
    """Workspace-contained and target-scoped atomic file writer for Coder agents."""

    tool_name: ClassVar[str] = "file_writer"
    capability: ClassVar[str] = "write"
    description: ClassVar[str] = "Atomically write files inside contained target_files scope."

    def __init__(
        self,
        *,
        workspace_runner: ICodeWorkspaceRunner | None = None,
        file_manager: WorkspaceFileManager | None = None,
    ) -> None:
        self._workspace_runner = workspace_runner
        if file_manager is not None:
            self._file_manager = file_manager
        elif isinstance(workspace_runner, LocalCodeWorkspaceRunner):
            self._file_manager = workspace_runner.file_manager
        else:
            self._file_manager = WorkspaceFileManager()

    def write_files(
        self,
        target_dir: Path,
        files: Mapping[str, str],
        *,
        allowed_files: Sequence[str] | None = None,
    ) -> list[str]:
        """Validate containment and ``allowed_files`` scope, then persist ``files``."""
        allowed_set = (
            {_normalize_rel_path(path) for path in allowed_files}
            if allowed_files is not None and len(allowed_files) > 0
            else None
        )
        for rel_path in files:
            normalized = _normalize_rel_path(rel_path)
            self._file_manager._resolve_contained_path(target_dir, normalized)
            if allowed_set is not None and normalized not in allowed_set:
                raise ToolPermissionError(
                    role=ROLE_CODER,
                    tool_name=self.tool_name,
                    reason=(
                        f"Write target {rel_path!r} is outside authorized target_files scope "
                        f"{sorted(allowed_set)}."
                    ),
                )

        if self._workspace_runner is not None:
            return self._workspace_runner.write_files(target_dir, files)
        return self._file_manager.write_files(target_dir, files)


class DiffPatcherTool(BaseScopedTool):
    """Workspace-contained targeted diff/patch editor for Coder agents."""

    tool_name: ClassVar[str] = "diff_patcher"
    capability: ClassVar[str] = "write"
    description: ClassVar[str] = "Apply atomic inline diff patches to scoped workspace files."

    def __init__(self, file_manager: WorkspaceFileManager | None = None) -> None:
        self._file_manager = file_manager if file_manager is not None else WorkspaceFileManager()

    def patch_file(
        self,
        target_dir: Path,
        rel_path: str,
        old_text: str,
        new_text: str,
        *,
        allowed_files: Sequence[str] | None = None,
    ) -> str:
        """Validate target scope and apply ``old_text`` -> ``new_text`` patch atomically."""
        normalized = _normalize_rel_path(rel_path)
        self._file_manager._resolve_contained_path(target_dir, normalized)
        if allowed_files is not None and len(allowed_files) > 0:
            allowed_set = {_normalize_rel_path(path) for path in allowed_files}
            if normalized not in allowed_set:
                raise ToolPermissionError(
                    role=ROLE_CODER,
                    tool_name=self.tool_name,
                    reason=(
                        f"Patch target {rel_path!r} is outside authorized target_files scope "
                        f"{sorted(allowed_set)}."
                    ),
                )
        return self._file_manager.apply_diff_patch(target_dir, normalized, old_text, new_text)


class PytestExecutionRunner(BaseScopedTool):
    """Isolated pytest runner scoped exclusively to QA verification agents."""

    tool_name: ClassVar[str] = "pytest_runner"
    capability: ClassVar[str] = "execute"
    description: ClassVar[str] = "Execute isolated pytest suite in workspace directory."

    def __init__(
        self,
        *,
        workspace_runner: ICodeWorkspaceRunner | None = None,
        pytest_runner: PytestSubprocessRunner | None = None,
    ) -> None:
        self._workspace_runner = workspace_runner
        if pytest_runner is not None:
            self._pytest_runner = pytest_runner
        elif isinstance(workspace_runner, LocalCodeWorkspaceRunner):
            self._pytest_runner = workspace_runner.pytest_runner
        else:
            self._pytest_runner = PytestSubprocessRunner()

    def run_tests(self, target_dir: Path, *, timeout_s: float = 30.0) -> TestRunResult:
        """Run pytest through ``workspace_runner`` or ``PytestSubprocessRunner``."""
        if self._workspace_runner is not None:
            return self._workspace_runner.run_tests(target_dir, timeout_s=timeout_s)
        return self._pytest_runner.run(target_dir, timeout_s=timeout_s)


class BaseRoleToolbox:
    """Enforces constructor-time and runtime RBAC allowlists for agent toolboxes."""

    ROLE: ClassVar[AgentRole]
    ALLOWED_TOOL_TYPES: ClassVar[tuple[type[BaseScopedTool], ...]]

    def __init__(self, tools: Sequence[BaseScopedTool]) -> None:
        validated: dict[str, BaseScopedTool] = {}
        for tool in tools:
            if not isinstance(tool, self.ALLOWED_TOOL_TYPES):
                raise ToolPermissionError(
                    role=self.ROLE,
                    tool_name=tool.tool_name,
                    reason=(
                        f"Role {self.ROLE!r} cannot be provisioned with tool {tool.tool_name!r} "
                        f"({type(tool).__name__})."
                    ),
                )
            validated[tool.tool_name] = tool
        self._tools = validated

    @property
    def role(self) -> AgentRole:
        """Orchestration role guarded by this toolbox."""
        return self.ROLE

    @property
    def allowed_tool_names(self) -> tuple[str, ...]:
        """Tuple of authorized tool names bound to this toolbox."""
        return tuple(self._tools.keys())

    @property
    def tools(self) -> Mapping[str, BaseScopedTool]:
        """Mapping of authorized tool names to scoped tool instances."""
        return dict(self._tools)

    def has_tool(self, tool_name: str) -> bool:
        """Return ``True`` if ``tool_name`` is permitted and provisioned."""
        return tool_name in self._tools

    def require_tool(self, tool_name: str) -> BaseScopedTool:
        """Return the tool for ``tool_name`` or raise ``ToolPermissionError``."""
        tool = self._tools.get(tool_name)
        if tool is None:
            raise ToolPermissionError(
                role=self.ROLE,
                tool_name=tool_name,
                reason=f"Role {self.ROLE!r} is forbidden from invoking tool {tool_name!r}.",
            )
        return tool

    def assert_allowed(
        self,
        tool_or_name: str | BaseScopedTool | type[BaseScopedTool],
    ) -> None:
        """Verify that a tool name, instance, or class is allowed for this role."""
        if isinstance(tool_or_name, str):
            self.require_tool(tool_or_name)
            return
        if isinstance(tool_or_name, type):
            if not issubclass(tool_or_name, self.ALLOWED_TOOL_TYPES):
                raise ToolPermissionError(
                    role=self.ROLE,
                    tool_name=tool_or_name.tool_name,
                    reason=f"Role {self.ROLE!r} forbids tool class {tool_or_name.__name__}.",
                )
            return
        if not isinstance(tool_or_name, self.ALLOWED_TOOL_TYPES):
            raise ToolPermissionError(
                role=self.ROLE,
                tool_name=tool_or_name.tool_name,
                reason=f"Role {self.ROLE!r} forbids tool {tool_or_name.tool_name!r}.",
            )


class ArchitectToolbox(BaseRoleToolbox):
    """Read-only toolbox for Architect discovery (read, tree, manifest; no write/exec)."""

    ROLE: ClassVar[AgentRole] = ROLE_ARCHITECT
    ALLOWED_TOOL_TYPES: ClassVar[tuple[type[BaseScopedTool], ...]] = (
        FileReadTool,
        ProjectTreeTool,
        ManifestReaderTool,
    )

    def read_file(
        self,
        target_dir: Path,
        rel_path: str,
        *,
        max_chars: int = 32_000,
    ) -> str:
        """Read a contained file via the provisioned ``FileReadTool``."""
        tool = self.require_tool(FileReadTool.tool_name)
        assert isinstance(tool, FileReadTool)
        return tool.read_file(target_dir, rel_path, max_chars=max_chars)

    def get_project_tree(
        self,
        target_dir: Path,
        *,
        max_depth: int = 4,
        max_entries: int = 200,
    ) -> list[str]:
        """Discover bounded project files via ``ProjectTreeTool``."""
        tool = self.require_tool(ProjectTreeTool.tool_name)
        assert isinstance(tool, ProjectTreeTool)
        return tool.get_tree(target_dir, max_depth=max_depth, max_entries=max_entries)

    def read_manifest(self, target_dir: Path) -> dict[str, Any]:
        """Parse workspace manifest via ``ManifestReaderTool``."""
        tool = self.require_tool(ManifestReaderTool.tool_name)
        assert isinstance(tool, ManifestReaderTool)
        return tool.read_manifest(target_dir)

    def write_files(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Block write attempts by Architect agents."""
        raise ToolPermissionError(
            role=self.ROLE,
            tool_name=FileWriterTool.tool_name,
            reason="Architect role is strictly read-only and cannot write files.",
        )

    def patch_file(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Block diff patch attempts by Architect agents."""
        raise ToolPermissionError(
            role=self.ROLE,
            tool_name=DiffPatcherTool.tool_name,
            reason="Architect role is strictly read-only and cannot patch files.",
        )

    def run_tests(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Block test execution attempts by Architect agents."""
        raise ToolPermissionError(
            role=self.ROLE,
            tool_name=PytestExecutionRunner.tool_name,
            reason="Architect role cannot execute tests or terminal runners.",
        )

    def run_command(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Block arbitrary command execution by Architect agents."""
        raise ToolPermissionError(
            role=self.ROLE,
            tool_name="run_command",
            reason="Architect role cannot execute shell commands.",
        )


class CoderToolbox(BaseRoleToolbox):
    """Read/Write sandboxed toolbox for Coder agents (no test or shell execution)."""

    ROLE: ClassVar[AgentRole] = ROLE_CODER
    ALLOWED_TOOL_TYPES: ClassVar[tuple[type[BaseScopedTool], ...]] = (
        FileReadTool,
        FileWriterTool,
        DiffPatcherTool,
    )

    def read_file(
        self,
        target_dir: Path,
        rel_path: str,
        *,
        max_chars: int = 32_000,
    ) -> str:
        """Read a contained file via ``FileReadTool``."""
        tool = self.require_tool(FileReadTool.tool_name)
        assert isinstance(tool, FileReadTool)
        return tool.read_file(target_dir, rel_path, max_chars=max_chars)

    def write_files(
        self,
        target_dir: Path,
        files: Mapping[str, str],
        *,
        allowed_files: Sequence[str] | None = None,
    ) -> list[str]:
        """Write files strictly contained to workspace root and ``allowed_files``."""
        tool = self.require_tool(FileWriterTool.tool_name)
        assert isinstance(tool, FileWriterTool)
        return tool.write_files(target_dir, files, allowed_files=allowed_files)

    def patch_file(
        self,
        target_dir: Path,
        rel_path: str,
        old_text: str,
        new_text: str,
        *,
        allowed_files: Sequence[str] | None = None,
    ) -> str:
        """Patch a contained file within ``allowed_files`` via ``DiffPatcherTool``."""
        tool = self.require_tool(DiffPatcherTool.tool_name)
        assert isinstance(tool, DiffPatcherTool)
        return tool.patch_file(
            target_dir,
            rel_path,
            old_text,
            new_text,
            allowed_files=allowed_files,
        )

    def run_tests(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Block test execution attempts by Coder agents."""
        raise ToolPermissionError(
            role=self.ROLE,
            tool_name=PytestExecutionRunner.tool_name,
            reason="Coder role is forbidden from running pytest; QA owns test execution.",
        )

    def run_command(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Block shell command execution by Coder agents."""
        raise ToolPermissionError(
            role=self.ROLE,
            tool_name="run_command",
            reason="Coder role is forbidden from general shell command execution.",
        )


class QAToolbox(BaseRoleToolbox):
    """Read & Execute toolbox for QA agents (no source file modifications)."""

    ROLE: ClassVar[AgentRole] = ROLE_QA
    ALLOWED_TOOL_TYPES: ClassVar[tuple[type[BaseScopedTool], ...]] = (
        FileReadTool,
        PytestExecutionRunner,
    )

    def read_file(
        self,
        target_dir: Path,
        rel_path: str,
        *,
        max_chars: int = 32_000,
    ) -> str:
        """Inspect a contained file read-only via ``FileReadTool``."""
        tool = self.require_tool(FileReadTool.tool_name)
        assert isinstance(tool, FileReadTool)
        return tool.read_file(target_dir, rel_path, max_chars=max_chars)

    def run_tests(self, target_dir: Path, *, timeout_s: float = 30.0) -> TestRunResult:
        """Execute automated pytest suite via ``PytestExecutionRunner``."""
        tool = self.require_tool(PytestExecutionRunner.tool_name)
        assert isinstance(tool, PytestExecutionRunner)
        return tool.run_tests(target_dir, timeout_s=timeout_s)

    def write_files(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Block file modification attempts by QA agents."""
        raise ToolPermissionError(
            role=self.ROLE,
            tool_name=FileWriterTool.tool_name,
            reason="QA role is read/execute only and cannot modify source files.",
        )

    def patch_file(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Block file patch attempts by QA agents."""
        raise ToolPermissionError(
            role=self.ROLE,
            tool_name=DiffPatcherTool.tool_name,
            reason="QA role is read/execute only and cannot patch source files.",
        )

    def run_command(self, *_args: Any, **_kwargs: Any) -> NoReturn:
        """Block arbitrary command execution outside scoped pytest runner."""
        raise ToolPermissionError(
            role=self.ROLE,
            tool_name="run_command",
            reason="QA role must execute verification strictly through PytestExecutionRunner.",
        )


class RoleToolFactory:
    """Factory building strictly scoped RBAC toolboxes from a workspace runner."""

    def __init__(
        self,
        workspace_runner: ICodeWorkspaceRunner | None = None,
        *,
        file_manager: WorkspaceFileManager | None = None,
    ) -> None:
        self._workspace_runner = workspace_runner
        if file_manager is not None:
            self._file_manager = file_manager
        elif isinstance(workspace_runner, LocalCodeWorkspaceRunner):
            self._file_manager = workspace_runner.file_manager
        else:
            self._file_manager = WorkspaceFileManager()

    def create_architect_toolbox(self) -> ArchitectToolbox:
        """Provision read-only discovery tools for the Architect phase."""
        return ArchitectToolbox(
            [
                FileReadTool(self._file_manager),
                ProjectTreeTool(self._file_manager),
                ManifestReaderTool(self._file_manager),
            ]
        )

    def create_coder_toolbox(self) -> CoderToolbox:
        """Provision read/write sandboxed tools for the Coder phase."""
        return CoderToolbox(
            [
                FileReadTool(self._file_manager),
                FileWriterTool(
                    workspace_runner=self._workspace_runner,
                    file_manager=self._file_manager,
                ),
                DiffPatcherTool(self._file_manager),
            ]
        )

    def create_qa_toolbox(self) -> QAToolbox:
        """Provision read/execute verification tools for the QA phase."""
        return QAToolbox(
            [
                FileReadTool(self._file_manager),
                PytestExecutionRunner(workspace_runner=self._workspace_runner),
            ]
        )


__all__ = [
    "ArchitectToolbox",
    "BaseRoleToolbox",
    "BaseScopedTool",
    "CoderToolbox",
    "DiffPatcherTool",
    "FileReadTool",
    "FileWriterTool",
    "ManifestReaderTool",
    "ProjectTreeTool",
    "PytestExecutionRunner",
    "QAToolbox",
    "RoleToolFactory",
]
