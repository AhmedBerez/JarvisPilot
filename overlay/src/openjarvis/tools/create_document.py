# Added for Jarvis Pilot (2026) from OpenJarvis
# https://github.com/open-jarvis/OpenJarvis (Apache-2.0).
# Changes: new create_document tool for background pptx/docx/xlsx generation.
"""Create document tool — Phase 3 bridge to doc_builder.py.

Generates .pptx/.docx/.xlsx/code files in the Jarvis workspace in the
background (no GUI app opens).  Delegates to
``~/JarvisWorkspace/doc_builder.py`` loaded by file path.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from typing import Any

from openjarvis.core.registry import ToolRegistry
from openjarvis.core.types import ToolResult
from openjarvis.tools._stubs import BaseTool, ToolSpec

_MODULE: Any = None
_ALLOWED_KINDS = frozenset({"pptx", "docx", "xlsx", "code", "text"})
_KIND_EXTS = {
    "pptx": {".pptx"},
    "docx": {".docx"},
    "xlsx": {".xlsx"},
    "code": {".py"},
    "text": {".txt", ".md"},
}


def _doc_builder() -> Any:
    global _MODULE
    if _MODULE is not None:
        return _MODULE
    workspace = os.environ.get("JARVIS_WORKSPACE", "").strip()
    candidates = []
    if workspace:
        candidates.append(Path(workspace).expanduser() / "doc_builder.py")
    candidates.append(Path.home() / "JarvisWorkspace" / "doc_builder.py")
    for candidate in candidates:
        if candidate.is_file():
            spec = importlib.util.spec_from_file_location("jarvis_workspace_doc_builder", candidate)
            if spec is None or spec.loader is None:
                continue
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _MODULE = module
            return module
    raise FileNotFoundError("doc_builder.py not found in JarvisWorkspace")


@ToolRegistry.register("create_document")
class CreateDocumentTool(BaseTool):
    """Create a formatted document/presentation/sheet/code file in the workspace."""

    tool_id = "create_document"

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            name="create_document",
            description=(
                "Create a formatted .pptx presentation, .docx document, .xlsx "
                "spreadsheet, or code/text file inside the Jarvis workspace, in "
                "the background without opening any GUI app. Provide the kind, a "
                "title, and content (bullets for slides, paragraphs for documents, "
                "CSV lines for spreadsheets, source code for code files). Report "
                "the created file path from the result; never claim a file was "
                "created without a successful result."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "description": "One of: pptx, docx, xlsx, code, text.",
                    },
                    "title": {"type": "string", "description": "Document/presentation title."},
                    "content": {
                        "type": "string",
                        "description": (
                            "Body content: newline-separated bullets (pptx), "
                            "paragraphs (docx), CSV lines (xlsx), or source code."
                        ),
                    },
                    "filename": {
                        "type": "string",
                        "description": "Optional explicit file name (kept inside the workspace).",
                    },
                },
                "required": ["kind", "title"],
            },
            category="system",
            cost_estimate=0.0,
            latency_estimate=0.5,
            requires_confirmation=False,
            timeout_seconds=120.0,
        )

    def execute(self, **params: Any) -> ToolResult:
        kind = str(params.get("kind") or "docx").strip().lower()
        title = str(params.get("title") or "").strip()
        content = str(params.get("content") or "")
        filename = params.get("filename")
        if kind not in _ALLOWED_KINDS:
            return ToolResult(
                tool_name="create_document",
                content=(
                    "Unsupported document kind. Use one of: "
                    "pptx, docx, xlsx, code, text."
                ),
                success=False,
            )
        clean_filename: str | None = None
        if filename:
            # Keep only the base name and enforce safe per-kind extensions so
            # model-controlled names can never create scripts or import hooks.
            candidate = Path(str(filename).replace("\\", "/")).name.strip().strip(".")
            if candidate:
                suffix = Path(candidate).suffix.lower()
                if suffix and suffix not in _KIND_EXTS[kind]:
                    return ToolResult(
                        tool_name="create_document",
                        content=(
                            f"Unsupported file extension for kind {kind}: {suffix}. "
                            f"Allowed: {', '.join(sorted(_KIND_EXTS[kind]))}."
                        ),
                        success=False,
                    )
                clean_filename = candidate
        try:
            builder = _doc_builder()
            outcome = builder.create_file(
                kind,
                title=title,
                content=content,
                filename=clean_filename,
            )
        except Exception as exc:
            return ToolResult(
                tool_name="create_document",
                content=f"Document creation failed: {exc}",
                success=False,
            )
        return ToolResult(
            tool_name="create_document",
            content=str(outcome.get("message") or outcome.get("path") or "Created."),
            success=bool(outcome.get("ok")),
        )


__all__ = ["CreateDocumentTool"]
