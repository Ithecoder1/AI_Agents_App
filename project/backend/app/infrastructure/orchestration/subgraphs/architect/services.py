"""Domain services for architecture requirements parsing, blueprint synthesis, and validation."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from app.domain.graph_state import INTENT_ARCHITECTURE_DESIGN, GraphState
from app.domain.ports import ICodeWorkspaceRunner
from app.infrastructure.orchestration.adapters.scoped_tools import ArchitectToolbox


class RequirementsParserService:
    """Parses raw user requirements into structured architectural specifications."""

    _MATH_KEYWORDS: tuple[str, ...] = ("1+1", "math", "calculator", "add", "arithmetic")

    def parse(self, requirement: str) -> dict[str, Any]:
        """Extract normalized architectural requirements metadata from ``requirement``."""
        clean = requirement.strip()
        is_math = any(keyword in clean.lower() for keyword in self._MATH_KEYWORDS)
        return {
            "raw_requirement": clean,
            "domain_type": "arithmetic_evaluator" if is_math else "business_engine",
            "pattern": "hexagonal_modular",
            "language": "python_3.10+",
            "testing_framework": "pytest",
            "requires_core_engine": True,
            "requires_test_harness": True,
        }


@dataclass(frozen=True, slots=True)
class WorkspaceDiscoveryResult:
    """Structured read-only discovery snapshot gathered by the Architect phase."""

    project_tree: tuple[str, ...]
    manifest: Mapping[str, Any]
    inspected_files: Mapping[str, str]
    target_files: tuple[str, ...]

    def to_summary_dict(self) -> dict[str, Any]:
        """Serialize discovery metadata cleanly into JSON-safe telemetry fields."""
        return {
            "project_tree": list(self.project_tree),
            "manifest": dict(self.manifest),
            "inspected_files": sorted(self.inspected_files.keys()),
            "target_files": list(self.target_files),
        }


class ProjectDiscoveryService:
    """Performs bounded read-only workspace discovery strictly through ``ArchitectToolbox``."""

    _DEFAULT_BLUEPRINT_TARGETS: ClassVar[tuple[str, ...]] = (
        "app/__init__.py",
        "app/engine.py",
        "tests/__init__.py",
        "tests/test_engine.py",
    )
    _READABLE_EXTENSIONS: ClassVar[tuple[str, ...]] = (
        ".py",
        ".yaml",
        ".yml",
        ".md",
        ".json",
        ".toml",
        ".txt",
    )
    _MAX_INSPECTED_FILES: ClassVar[int] = 8
    _MAX_TARGET_FILES: ClassVar[int] = 20

    def __init__(
        self,
        architect_toolbox: ArchitectToolbox,
        *,
        workspace_runner: ICodeWorkspaceRunner | None = None,
    ) -> None:
        self._toolbox = architect_toolbox
        self._workspace_runner = workspace_runner

    @staticmethod
    def _extract_query_tokens(requirement: str) -> set[str]:
        return {tok for tok in re.findall(r"[a-z0-9_]+", requirement.lower()) if len(tok) >= 3}

    @staticmethod
    def _extract_manifest_paths(manifest: Mapping[str, Any]) -> list[str]:
        candidates: list[str] = []
        for key in ("entrypoints", "entry_points", "target_files", "modules", "files"):
            raw = manifest.get(key)
            if isinstance(raw, list):
                candidates.extend(str(item) for item in raw if isinstance(item, str))
        single_entry = manifest.get("entrypoint")
        if isinstance(single_entry, str) and single_entry.strip():
            candidates.append(single_entry.strip())
        return candidates

    def _select_relevant_files(
        self,
        tree: tuple[str, ...],
        manifest: Mapping[str, Any],
        requirement: str,
    ) -> list[str]:
        if not tree:
            return []

        tokens = self._extract_query_tokens(requirement)
        manifest_hints = {
            hint.replace("\\", "/") for hint in self._extract_manifest_paths(manifest)
        }

        def _rank(rel_path: str) -> tuple[int, int, str]:
            norm = rel_path.replace("\\", "/")
            is_manifest_hint = 0 if norm in manifest_hints else 1
            path_parts = set(re.findall(r"[a-z0-9_]+", norm.lower()))
            overlap = -len(tokens & path_parts)
            return (is_manifest_hint, overlap, norm)

        candidates = [path for path in tree if path.lower().endswith(self._READABLE_EXTENSIONS)]
        ordered = sorted(candidates, key=_rank)
        return ordered[: self._MAX_TARGET_FILES]

    def discover(
        self,
        requirement: str,
        project_id: str,
        *,
        project_dir: Path | None = None,
    ) -> WorkspaceDiscoveryResult:
        """Inspect tree, manifest, and key files read-only; emit bounded ``target_files``."""
        resolved_dir = project_dir
        if resolved_dir is None and self._workspace_runner is not None:
            resolved_dir = self._workspace_runner.resolve_project_dir(project_id)

        tree: tuple[str, ...] = ()
        manifest: dict[str, Any] = {}
        inspected: dict[str, str] = {}

        if resolved_dir is not None and resolved_dir.is_dir():
            tree = tuple(self._toolbox.get_project_tree(resolved_dir))
            manifest = self._toolbox.read_manifest(resolved_dir)
            selected = self._select_relevant_files(tree, manifest, requirement)
            for rel_path in selected[: self._MAX_INSPECTED_FILES]:
                try:
                    inspected[rel_path] = self._toolbox.read_file(
                        resolved_dir,
                        rel_path,
                        max_chars=4_000,
                    )
                except (OSError, ValueError):
                    continue
        else:
            selected = []

        target_candidates = list(selected) + list(self._DEFAULT_BLUEPRINT_TARGETS)
        deduped_targets = tuple(dict.fromkeys(target_candidates))[: self._MAX_TARGET_FILES]
        return WorkspaceDiscoveryResult(
            project_tree=tree,
            manifest=manifest,
            inspected_files=inspected,
            target_files=deduped_targets,
        )


class BlueprintGeneratorService:
    """Synthesizes modular system architecture specifications and component layouts."""

    def generate(
        self,
        requirement: str,
        *,
        discovery: WorkspaceDiscoveryResult | None = None,
    ) -> str:
        """Render a structured modular architecture blueprint markdown specification."""
        spec = f"""# System Architecture Specification

## Project Overview
- **Requirement:** {requirement}
- **Pattern:** Modular Hexagonal Architecture with Pure Domain Models
- **Runtime:** Python 3.10+ Standard Library + Pytest Verification

## Directory Tree
```
├── app/
│   ├── __init__.py
│   ├── engine.py       # Core business logic & evaluator
│   └── models.py       # Domain data structures
├── tests/
│   ├── __init__.py
│   └── test_engine.py  # Automated unit test suite
├── requirements.txt    # Project dependencies
└── README.md           # Quickstart and execution guide
```

## Component Boundaries
1. **Engine Layer (`app.engine`)**: Pure evaluation logic with strict parameter validation.
2. **Domain Layer (`app.models`)**: Lightweight typed structures.
3. **Test Harness (`tests.test_engine`)**: Parameterized assertion suite.
"""
        if discovery is None:
            return spec

        target_lines = "\n".join(f"- `{path}`" for path in discovery.target_files)
        manifest_keys = sorted(discovery.manifest.keys())
        inspected_list = sorted(discovery.inspected_files.keys())
        discovery_section = f"""
## Discovered Workspace Context
- **Filtered Tree Entries:** {len(discovery.project_tree)}
- **Manifest Keys:** `{manifest_keys}`
- **Inspected Files:** `{inspected_list}`

## Scoped Target Files
{target_lines}
"""
        return spec + discovery_section


class BlueprintSchemaValidator:
    """Validates generated architecture blueprints and checks profile routing scope."""

    _REQUIRED_MARKERS: tuple[str, ...] = ("Component Boundaries", "Directory Tree", "Architecture")

    def validate(self, spec: str) -> bool:
        """Return ``True`` when the blueprint includes required structural sections."""
        return any(marker in spec for marker in self._REQUIRED_MARKERS)

    def is_architecture_only(self, state: GraphState) -> bool:
        """Return ``True`` when execution ends directly after architecture validation."""
        profile = state.get("execution_profile") or {}
        profile_subgraphs = profile.get("subgraphs")
        return bool(
            state.get("task_type") == "ARCHITECTURE"
            or state.get("intent") == INTENT_ARCHITECTURE_DESIGN
            or (
                isinstance(profile_subgraphs, (list, tuple))
                and "coder_qa_subgraph" not in profile_subgraphs
            )
        )


__all__ = [
    "BlueprintGeneratorService",
    "BlueprintSchemaValidator",
    "ProjectDiscoveryService",
    "RequirementsParserService",
    "WorkspaceDiscoveryResult",
]
