"""Antigravity (`agy`) model catalog, executable resolution, and live discovery."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import subprocess
import sys
from pathlib import Path

# Built-in fallback catalog of all models currently offered by `agy models`,
# prefixed with "default" so callers can defer to the user's configured CLI default.
ANTIGRAVITY_MODEL_CATALOG: tuple[tuple[str, str], ...] = (
    ("default", "Antigravity CLI Default"),
    ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
    ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
    ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
    ("gemini-4-neon-low", "Gemini 4 Neon (Low)"),
    ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
    ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
    ("gemini-4-carbon-low", "Gemini 4 Carbon (Low)"),
    ("gemini-4-argon-medium", "Gemini 4 Argon (Medium)"),
    ("gemini-4-argon-high", "Gemini 4 Argon (High)"),
    ("gemini-4-argon-low", "Gemini 4 Argon (Low)"),
    ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
    ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
    ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
    ("gemini-4-hydrogen-low", "Gemini 4 Hydrogen (Low)"),
    ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
    ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
    ("gemini-pro-orchestrator-argon", "Orchestrator (Argon)"),
    ("gemini-3.8-flash-high", "Gemini 3.8 Flash (High)"),
    ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
    ("gemini-3.8-flash-low", "Gemini 3.8 Flash (Low)"),
    ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
    ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
    ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
    ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
    ("gpt-oss-120b-medium", "GPT-OSS 120B (Medium)"),
)

DEFAULT_ANTIGRAVITY_MODELS: tuple[str, ...] = tuple(slug for slug, _ in ANTIGRAVITY_MODEL_CATALOG)


def normalize_model_name(model: object) -> str | None:
    """Return a clean model slug, or ``None`` when unset or ``'default'``."""
    if not isinstance(model, str):
        return None
    cleaned = model.strip()
    if not cleaned or cleaned.lower() == "default":
        return None
    return cleaned


def resolve_agy_executable(target: str = "agy") -> str:
    """Resolve absolute path to the native ``agy`` binary, prioritizing ``.exe`` over scripts."""
    target_path = Path(target)
    target_is_agy = target_path.stem.lower() == "agy"

    if sys.platform == "win32":
        if target_path.is_file():
            resolved_target = target_path.resolve()
            suffix = resolved_target.suffix.lower()
            if suffix == ".ps1":
                for ext in (".exe", ".cmd", ".bat"):
                    sibling = resolved_target.with_suffix(ext)
                    if sibling.is_file():
                        return str(sibling)
                if target_is_agy:
                    exe_cand = shutil.which("agy.exe")
                    if exe_cand:
                        return str(Path(exe_cand).resolve())
            elif suffix in (".cmd", ".bat") and target_is_agy:
                exe_cand = shutil.which("agy.exe")
                if exe_cand:
                    return str(Path(exe_cand).resolve())
            return str(resolved_target)

        candidates = [
            f"{target}.exe" if not target.lower().endswith(".exe") else target,
            target,
        ]
        if target_is_agy:
            candidates.extend(["agy.exe", "agy"])
    else:
        if target_path.is_file():
            return str(target_path.resolve())
        candidates = [target, "agy"] if target_is_agy else [target]

    seen: set[str] = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        resolved = shutil.which(cand)
        if not resolved:
            continue
        res_path = Path(resolved).resolve()
        if sys.platform == "win32":
            suffix = res_path.suffix.lower()
            if suffix == ".ps1":
                for ext in (".exe", ".cmd", ".bat"):
                    sibling = res_path.with_suffix(ext)
                    if sibling.is_file():
                        return str(sibling)
                if target_is_agy:
                    exe_cand = shutil.which("agy.exe")
                    if exe_cand:
                        return str(Path(exe_cand).resolve())
                continue
            if suffix in (".cmd", ".bat"):
                exe_cand = shutil.which(f"{res_path.stem}.exe") or (
                    shutil.which("agy.exe") if target_is_agy else None
                )
                if exe_cand:
                    return str(Path(exe_cand).resolve())
        return str(res_path)

    return target


def parse_agy_models_with_labels(output: str) -> tuple[tuple[str, str], ...]:
    """Parse tab-separated ``<slug>\\t<display_name>`` lines from ``agy models``."""
    seen: set[str] = set()
    entries: list[tuple[str, str]] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or "\t" not in line:
            continue
        slug_part, _, label_part = line.partition("\t")
        slug = slug_part.strip()
        label = label_part.strip() or slug
        if not slug or " " in slug or slug in seen:
            continue
        seen.add(slug)
        entries.append((slug, label))
    return tuple(entries)


def parse_agy_models_output(output: str) -> tuple[str, ...]:
    """Parse model slugs from ``agy models`` stdout."""
    return tuple(slug for slug, _ in parse_agy_models_with_labels(output))


async def _run_agy_models_command(executable: str, *, timeout_s: float = 5.0) -> str:
    """Invoke ``<executable> models`` and return stdout text, or ``''`` on failure."""
    cmd = (
        ["cmd.exe", "/c", executable, "models"]
        if sys.platform == "win32" and executable.lower().endswith((".cmd", ".bat"))
        else [executable, "models"]
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_s)
        except TimeoutError:
            with contextlib.suppress(OSError):
                proc.kill()
            with contextlib.suppress(Exception):
                await proc.wait()
            return ""
        if proc.returncode != 0:
            return ""
        return stdout_bytes.decode("utf-8", errors="replace")
    except NotImplementedError:
        return await asyncio.to_thread(_run_agy_models_sync, cmd, timeout_s)
    except OSError:
        return ""


def _run_agy_models_sync(cmd: list[str], timeout_s: float) -> str:
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return completed.stdout if completed.returncode == 0 else ""


async def discover_agy_models_with_labels(
    executable: str,
    *,
    timeout_s: float = 5.0,
) -> tuple[tuple[str, str], ...]:
    """Run ``agy models`` and return ``((slug, display_name), ...)``."""
    raw = await _run_agy_models_command(executable, timeout_s=timeout_s)
    return parse_agy_models_with_labels(raw)


async def discover_agy_models(executable: str, *, timeout_s: float = 5.0) -> tuple[str, ...]:
    """Run ``agy models`` and return discovered model slugs (empty tuple on failure)."""
    return tuple(
        slug for slug, _ in await discover_agy_models_with_labels(executable, timeout_s=timeout_s)
    )
