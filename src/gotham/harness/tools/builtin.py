"""Tools the agents share: artifact and memory lookups and loop exit (C8).

Moved from the old ``harness/orchestration/legacy_builtin_tools.py`` with the
same names, descriptions and replies the model sees. ``InMemoryArtifactService``
and ``InMemoryMemoryService`` are small synchronous stores those tools read.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from gotham.harness.tools.schema import tool as _as_tool

logger = logging.getLogger(__name__)


class InMemoryArtifactService:
    """ADK Artifact Service storing SEC filing artifacts (``_pre.xml``, ``R*.htm``, MD&A, bundles).

    A synchronous dictionary store that the ``load_artifacts`` tool reads.
    """

    def __init__(self) -> None:
        self._store: dict[str, dict[str, Any]] = {}

    def save_artifact(
        self,
        filename: str,
        content: Any,
        *,
        session_id: str = "default",
        mime_type: str = "text/plain",
    ) -> int:
        bucket = self._store.setdefault(session_id, {})
        version = len(bucket.get(filename, []))
        entry = {"version": version, "content": content, "mime_type": mime_type}
        bucket.setdefault(filename, []).append(entry)
        return version

    def load_artifact(
        self,
        filename: str,
        *,
        session_id: str = "default",
        version: Optional[int] = None,
    ) -> Optional[Any]:
        bucket = self._store.get(session_id, {})
        versions = bucket.get(filename)
        if not versions:
            # Fallback to default session bucket
            versions = self._store.get("default", {}).get(filename)
        if not versions:
            return None
        if version is not None and 0 <= version < len(versions):
            return versions[version]["content"]
        return versions[-1]["content"]

    def list_artifact_keys(self, *, session_id: str = "default") -> list[str]:
        keys = set(self._store.get("default", {}).keys())
        keys.update(self._store.get(session_id, {}).keys())
        return sorted(keys)


class InMemoryMemoryService:
    """ADK Memory Service storing cross-filing company knowledge (aliases, segments, periods)."""

    def __init__(self) -> None:
        self._memories: list[dict[str, Any]] = []

    def add_memory(
        self,
        *,
        cik: str,
        category: str,
        content: str,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        self._memories.append(
            {
                "cik": str(cik or ""),
                "category": category,
                "content": content,
                "metadata": dict(metadata or {}),
            }
        )

    def search_memory(
        self, query: str, *, cik: Optional[str] = None, limit: int = 10
    ) -> list[dict[str, Any]]:
        q_tokens = {w.lower() for w in str(query or "").split() if len(w) > 1}
        scored: list[tuple[int, dict[str, Any]]] = []
        for mem in self._memories:
            if cik and mem.get("cik") and mem.get("cik") != str(cik):
                continue
            text = f"{mem.get('category', '')} {mem.get('content', '')}".lower()
            score = sum(1 for tok in q_tokens if tok in text) if q_tokens else 1
            if score > 0:
                scored.append((score, mem))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [item[1] for item in scored[:limit]]


def build_adk_exit_loop_tool(actions_sink: Optional[dict[str, Any]] = None) -> Any:
    """Build ADK's built-in ``exit_loop`` tool (sets ``actions.escalate = True``)."""

    @_as_tool
    def exit_loop(reason: str = "verification passed") -> str:
        """ADK built-in tool: Call this to exit the current LoopAgent once verification passes with 0 errors."""
        if isinstance(actions_sink, dict):
            actions_sink["escalate"] = True
            actions_sink["exit_reason"] = reason
        return json.dumps({"status": "loop_exited", "escalate": True, "reason": reason})

    exit_loop.name = "exit_loop"
    return exit_loop


def build_adk_load_artifacts_tool(
    artifact_service: InMemoryArtifactService,
    *,
    session_id: str = "default",
) -> Any:
    """Build ADK's built-in ``load_artifacts`` tool to inspect SEC filing artifacts."""

    @_as_tool
    def load_artifacts(artifact_names: str = "") -> str:
        """ADK built-in tool: Load SEC filing artifacts by name (comma-separated, or empty to list all available artifacts such as 'sec_presentation', 'comparative_periods', 'mda_text', 'stored_hierarchy')."""
        available = artifact_service.list_artifact_keys(session_id=session_id)
        if not artifact_names or not str(artifact_names).strip():
            return f"Available ADK session artifacts: {available}"
        requested = [n.strip() for n in str(artifact_names).split(",") if n.strip()]
        out = []
        for name in requested:
            content = artifact_service.load_artifact(name, session_id=session_id)
            if content is None:
                out.append(
                    f"=== Artifact '{name}' NOT FOUND (available: {available}) ==="
                )
            elif isinstance(content, (dict, list)):
                out.append(
                    f"=== Artifact: {name} ===\n{json.dumps(content, indent=2, default=str)}"
                )
            else:
                out.append(f"=== Artifact: {name} ===\n{content}")
        return "\n\n".join(out)

    load_artifacts.name = "load_artifacts"
    return load_artifacts


def build_adk_load_memory_tool(
    memory_service: InMemoryMemoryService,
    *,
    cik: Optional[str] = None,
) -> Any:
    """Build ADK's built-in ``load_memory`` tool to query cross-filing company memory."""

    @_as_tool
    def load_memory(query: str) -> str:
        """ADK built-in tool: Search cross-filing company memory for concept aliases, historical segment structures, and prior validation decisions."""
        matches = memory_service.search_memory(query, cik=cik)
        if not matches:
            return f"No memory entries found for query={query!r} (cik={cik or 'any'})."
        lines = [f"Found {len(matches)} memory record(s):"]
        for m in matches:
            lines.append(f"- [{m.get('category')}] {m.get('content')}")
        return "\n".join(lines)

    load_memory.name = "load_memory"
    return load_memory


def wrap_custom_function_tool(
    func: Any,  # a LangChain tool, or a plain function to wrap
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
) -> Any:
    """Return *func* as an agent tool (``.invoke()``), optionally renamed."""
    if hasattr(func, "invoke") and callable(func.invoke):
        if name:
            func.name = name
        if description:
            func.description = description
        return func

    wrapped = _as_tool(func)
    if name:
        wrapped.name = name
    if description:
        wrapped.description = description
    return wrapped
