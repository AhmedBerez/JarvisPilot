"""Background document/presentation builder for Jarvis Phase 3.

Generates formatted ``.pptx`` decks, ``.docx`` documents, ``.xlsx`` sheets,
and code/text files directly in the workspace folder — in-process, with no
GUI applications opened and no focus stolen.  The LLM tool layer
(``create_document`` in OpenJarvis) and the voice fast-path both delegate
here; the task automator exposes it as the ``create_document`` step.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

_CREATE_NO_WINDOW = 0x08000000
_PACKAGES = {
    "pptx": "python-pptx",
    "docx": "python-docx",
    "openpyxl": "openpyxl",
}


def workspace_dir(out_dir: str | Path | None = None) -> Path:
    if out_dir:
        return Path(out_dir).expanduser().resolve()
    override = os.environ.get("JARVIS_WORKSPACE", "").strip()
    base = Path(override).expanduser() if override else Path.home() / "JarvisWorkspace"
    return base.resolve()


def dependency_status() -> dict[str, Any]:
    import importlib.util

    status: dict[str, Any] = {}
    for module, _package in _PACKAGES.items():
        status[module] = importlib.util.find_spec(module) is not None
    return status


def ensure_dependencies() -> dict[str, Any]:
    """Install missing document libraries into the current interpreter."""
    status = dependency_status()
    missing = [_PACKAGES[name] for name, ok in status.items() if not ok]
    if missing:
        try:
            import shutil

            uv = shutil.which("uv")
            if uv:
                command = ["uv", "pip", "install", "--python", sys.executable, *missing]
            else:
                command = [sys.executable, "-m", "pip", "install", *missing]
            subprocess.run(command, capture_output=True, text=True, timeout=900,
                           creationflags=_CREATE_NO_WINDOW)
        except Exception:
            pass
        status = dependency_status()
    return {"dependencies": status, "ok": all(status.values())}


def _safe_stem(title: str, fallback: str = "document") -> str:
    stem = re.sub(r"[<>:\"/\\|?*]+", " ", str(title or ""))
    stem = re.sub(r"\s+", " ", stem).strip(" .")
    return (stem[:80] or fallback).strip()


def _unique_target(target: Path) -> Path:
    """Return ``target`` or a numbered sibling so new drafts never overwrite."""
    if not target.exists():
        return target
    for index in range(2, 1000):
        candidate = target.with_name(f"{target.stem} ({index}){target.suffix}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"Too many existing files named like {target.name}.")


def _require_overwrite_permission(
    target: Path,
    *,
    overwrite: bool,
    confirmed: bool = False,
    confirm: Callable[[str], bool] | None = None,
) -> None:
    """Overwriting an existing file is a Tier 2 action (verbal confirmation).

    New drafts never need this because they are always saved to a numbered
    sibling.  ``overwrite=True`` must pass through ``permissions.authorize``.
    """
    if not overwrite or not target.exists():
        return
    try:
        import permissions
    except Exception as exc:  # fail closed
        raise PermissionError("Overwrite authorization is unavailable.") from exc
    decision = permissions.classify("file_modify", details={"path": str(target)})
    if decision.tier < 2:
        decision.tier = 2
        decision.confirmation_required = True
    readback = f"Overwrite existing file {target.name}?"
    if not permissions.authorize(
        decision,
        confirm=confirm,
        readback=readback,
        confirmed=confirmed,
    ):
        raise PermissionError(
            f"Tier 2 confirmation is required to overwrite {target.name}."
        )


def _resolve_path(
    out_dir: Path,
    filename: str | None,
    title: str,
    ext: str,
    *,
    overwrite: bool = False,
) -> Path:
    root = out_dir.resolve()
    root.mkdir(parents=True, exist_ok=True)
    if filename:
        name = Path(str(filename).replace("\\", "/")).name.strip()
    else:
        name = _safe_stem(title)
    if not name:
        name = _safe_stem(title)
    if not name.lower().endswith(ext.lower()):
        name = f"{name}{ext}"
    target = (root / name).resolve()
    # Path traversal guard: the resolved file must stay inside out_dir.
    if target != root and root not in target.parents:
        target = (root / _safe_stem(Path(name).stem) + ext).resolve()
    if target == root:
        target = (root / (_safe_stem(title) + ext)).resolve()
    return target if overwrite else _unique_target(target)


def _code_root(out_dir: str | Path | None) -> Path:
    """Generated code/text lives in a non-importable subfolder by default.

    The workspace root is on ``sys.path`` for the wake worker, so model-created
    .py/.pth/.cmd files must never land next to runtime modules.
    """
    if out_dir is not None:
        return workspace_dir(out_dir)
    return workspace_dir() / "generated"


def _lines(content: str | list[Any] | None) -> list[str]:
    if content is None:
        return []
    if isinstance(content, list):
        return [str(item).strip() for item in content if str(item).strip()]
    return [line.strip() for line in str(content).splitlines() if line.strip()]


def create_presentation(
    title: str,
    bullets: list[str] | None = None,
    *,
    slides: list[dict[str, Any]] | None = None,
    out_path: str | Path | None = None,
    out_dir: str | Path | None = None,
    filename: str | None = None,
    overwrite: bool = False,
    confirmed: bool = False,
    confirm: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    from pptx import Presentation
    from pptx.util import Inches, Pt

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)

    def add_slide(heading: str, lines: list[str], *, title_slide: bool = False) -> None:
        layout = prs.slide_layouts[0] if title_slide else prs.slide_layouts[1]
        slide = prs.slides.add_slide(layout)
        slide.shapes.title.text = heading
        if title_slide:
            subtitle = ""
            if lines:
                subtitle = lines[0]
                for shape in slide.placeholders:
                    if shape.placeholder_format.idx == 1:
                        shape.text = subtitle
                        break
            return
        body = slide.placeholders[1].text_frame if len(slide.placeholders) > 1 else None
        if body is not None:
            body.clear()
            for index, line in enumerate(lines):
                paragraph = body.paragraphs[0] if index == 0 else body.add_paragraph()
                paragraph.text = line
                paragraph.font.size = Pt(20)
                paragraph.level = 0

    if slides:
        add_slide(title or "Presentation", [], title_slide=True)
        for spec in slides:
            add_slide(
                str(spec.get("title", title or "Slide")),
                [str(b) for b in (spec.get("bullets") or [])],
            )
    else:
        points = [b for b in (bullets or []) if str(b).strip()]
        if not points:
            points = [f"About {title}"] if title else ["Overview"]
        add_slide(title or "Presentation", [points[0] if len(points) == 1 else ""], title_slide=True)
        for start in range(0, len(points), 5):
            chunk = points[start:start + 5]
            heading = title if start == 0 and title else (f"{title} (continued)" if title else "Overview")
            add_slide(heading or "Overview", chunk)

    target = (
        Path(out_path).expanduser().resolve()
        if out_path
        else _resolve_path(
            workspace_dir(out_dir),
            filename,
            title or "presentation",
            ".pptx",
            overwrite=overwrite,
        )
    )
    if out_path and not overwrite:
        target = _unique_target(target)
    _require_overwrite_permission(
        target, overwrite=overwrite, confirmed=confirmed, confirm=confirm
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(target))
    return {
        "ok": True,
        "kind": "pptx",
        "title": title,
        "path": str(target),
        "slides": len(prs.slides._sldIdLst),
        "message": f"Created presentation {target.name} with {len(prs.slides._sldIdLst)} slides.",
    }


def create_document_file(
    title: str,
    paragraphs: list[str] | None = None,
    bullets: list[str] | None = None,
    *,
    out_path: str | Path | None = None,
    out_dir: str | Path | None = None,
    filename: str | None = None,
    overwrite: bool = False,
    confirmed: bool = False,
    confirm: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    from docx import Document

    doc = Document()
    if title:
        doc.add_heading(title, level=0)
    for paragraph in paragraphs or []:
        if str(paragraph).strip():
            doc.add_paragraph(str(paragraph))
    for bullet in bullets or []:
        if str(bullet).strip():
            try:
                doc.add_paragraph(str(bullet), style="List Bullet")
            except Exception:
                doc.add_paragraph(f"• {bullet}")
    target = (
        Path(out_path).expanduser().resolve()
        if out_path
        else _resolve_path(
            workspace_dir(out_dir),
            filename,
            title or "document",
            ".docx",
            overwrite=overwrite,
        )
    )
    if out_path and not overwrite:
        target = _unique_target(target)
    _require_overwrite_permission(
        target, overwrite=overwrite, confirmed=confirmed, confirm=confirm
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(target))
    return {
        "ok": True,
        "kind": "docx",
        "title": title,
        "path": str(target),
        "message": f"Created document {target.name}.",
    }


def create_spreadsheet(
    title: str,
    rows: list[list[Any]] | None = None,
    *,
    headers: list[Any] | None = None,
    out_path: str | Path | None = None,
    out_dir: str | Path | None = None,
    filename: str | None = None,
    overwrite: bool = False,
    confirmed: bool = False,
    confirm: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = re.sub(r"[\\/?*\[\]:]+", " ", title or "Sheet")[:31] or "Sheet"
    data: list[list[Any]] = []
    if headers:
        data.append(list(headers))
    for row in rows or []:
        data.append(list(row))
    if not data:
        data = [[title or "Item", "Value"], ["Sample", 1]]
    for row in data:
        ws.append(row)
    if data:
        for cell in ws[1]:
            cell.font = Font(bold=True)
        ws.freeze_panes = "A2"
    for column in ws.columns:
        letter = column[0].column_letter
        width = 0
        for cell in column:
            width = max(width, len(str(cell.value or "")))
        ws.column_dimensions[letter].width = min(60, max(12, width + 2))
    target = (
        Path(out_path).expanduser().resolve()
        if out_path
        else _resolve_path(
            workspace_dir(out_dir),
            filename,
            title or "spreadsheet",
            ".xlsx",
            overwrite=overwrite,
        )
    )
    if out_path and not overwrite:
        target = _unique_target(target)
    _require_overwrite_permission(
        target, overwrite=overwrite, confirmed=confirmed, confirm=confirm
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(target))
    return {
        "ok": True,
        "kind": "xlsx",
        "title": title,
        "path": str(target),
        "rows": len(data),
        "message": f"Created spreadsheet {target.name} with {len(data)} rows.",
    }


def create_code_file(
    filename: str,
    content: str,
    *,
    out_dir: str | Path | None = None,
    overwrite: bool = False,
    confirmed: bool = False,
    confirm: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    root = _code_root(out_dir)
    rel = Path(str(filename).replace("\\", "/"))
    # Flatten any traversal: keep only the final file name inside root.
    name = rel.name.strip() or _safe_stem(rel.stem) + rel.suffix
    target = (root / name).resolve()
    root.mkdir(parents=True, exist_ok=True)
    if root not in target.parents and target != root:
        target = (root / (_safe_stem(rel.stem) + rel.suffix)).resolve()
    if target == root:
        target = (root / (_safe_stem(rel.stem) + rel.suffix)).resolve()
    if not overwrite:
        target = _unique_target(target)
    _require_overwrite_permission(
        target, overwrite=overwrite, confirmed=confirmed, confirm=confirm
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(str(content), encoding="utf-8", newline="\n")
    return {
        "ok": True,
        "kind": "code",
        "title": target.name,
        "path": str(target),
        "message": f"Created file {target.name}.",
    }


def _split_sentences(text: str) -> list[str]:
    pieces = [p.strip(" -•\t") for p in re.split(r"[.!?]+|\n+", str(text or ""))]
    return [p for p in pieces if len(p) >= 4][:14]


def parse_brief(brief: str) -> dict[str, Any]:
    text = str(brief or "").strip()
    low = text.lower()
    if re.search(r"\b(spreadsheet|excel|xlsx|sheet)\b", low):
        kind = "xlsx"
    elif re.search(r"\b(presentation|slides?|deck|pptx|powerpoint)\b", low):
        kind = "pptx"
    elif re.search(r"(\.py\b|python\s+file|code\s+file)", low):
        kind = "code"
    elif re.search(r"(\.txt\b|\.md\b|text\s+file)", low):
        kind = "text"
    elif re.search(r"\b(document|docx|word\s+doc)\b", low):
        kind = "docx"
    else:
        kind = "docx"

    filename_match = re.search(r"([\w.\-]+\.(?:pptx|docx|xlsx|py|txt|md))\b", text, re.IGNORECASE)
    filename = filename_match.group(1).strip() if filename_match else None

    title_match = re.search(
        r"\b(?:about|titled|called|named|on\s+the\s+topic\s+of|for)\s+(.+?)(?:\.|:|$)",
        text,
        re.IGNORECASE,
    )
    title = ""
    if title_match:
        title = title_match.group(1).strip(" .\"'")
        title = re.sub(
            r"\s+(presentation|slides?|deck|document|docx|spreadsheet|excel\s*sheet|xlsx|code\s*file|text\s*file|python\s*file).*$",
            "",
            title,
            flags=re.IGNORECASE,
        ).strip(" .")
    if not title:
        cleaned = re.sub(
            r"^(?:please\s+)?(?:create|make|generate|build)\s+(?:a\s+|an\s+|the\s+)?"
            r"(presentation|slides?|deck|pptx|document|docx|word\s+doc|spreadsheet|excel\s+sheet|xlsx|code\s+file|text\s+file|python\s+file)\s*",
            "",
            text,
            flags=re.IGNORECASE,
        )
        title = cleaned.split(":")[0].split(".")[0].strip(" .\"'")[:80]
    defaults = {"pptx": "Presentation", "docx": "Document", "xlsx": "Spreadsheet", "code": "code", "text": "notes"}
    title = title or defaults.get(kind, "Document")

    body = text
    if ":" in text:
        body = text.split(":", 1)[1]
    bullets = _split_sentences(body)
    if len(bullets) <= 1:
        bullets = _split_sentences(text)
    return {"kind": kind, "title": title, "bullets": bullets, "filename": filename, "brief": text}


def create_file(
    kind: str,
    *,
    title: str = "",
    content: str = "",
    filename: str | None = None,
    out_dir: str | Path | None = None,
    dry_run: bool = False,
    overwrite: bool = False,
    confirmed: bool = False,
    confirm: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    """Unified creation API used by the LLM tool and the voice router."""
    kind = str(kind or "docx").lower()
    exts = {"pptx": ".pptx", "docx": ".docx", "xlsx": ".xlsx"}
    if kind in {"code", "text"}:
        ext = Path(filename).suffix.lower() if filename and "." in Path(filename).name else (".py" if kind == "code" else ".txt")
        code_dir = _code_root(out_dir)
        target = _resolve_path(code_dir, filename, title or "file", ext, overwrite=overwrite)
        if dry_run:
            return {"ok": True, "dry_run": True, "kind": kind, "title": title, "path": str(target),
                    "message": f"Dry run: would create {target.name}."}
        return create_code_file(
            target.name,
            content or "",
            out_dir=code_dir,
            overwrite=overwrite,
            confirmed=confirmed,
            confirm=confirm,
        )
    ext = exts.get(kind, ".docx")
    target = _resolve_path(workspace_dir(out_dir), filename, title or kind, ext, overwrite=overwrite)
    if dry_run:
        return {"ok": True, "dry_run": True, "kind": kind, "title": title, "path": str(target),
                "message": f"Dry run: would create {target.name}."}
    lines = _lines(content)
    if kind == "pptx":
        return create_presentation(
            title, lines, out_path=target, overwrite=overwrite,
            confirmed=confirmed, confirm=confirm,
        )
    if kind == "xlsx":
        rows = [row for row in csv.reader(io.StringIO(content)) if any(c.strip() for c in row)] if content else []
        headers = rows[0] if rows else None
        return create_spreadsheet(
            title, rows[1:] if rows else None, headers=headers, out_path=target,
            overwrite=overwrite, confirmed=confirmed, confirm=confirm,
        )
    return create_document_file(
        title, lines, out_path=target, overwrite=overwrite,
        confirmed=confirmed, confirm=confirm,
    )


def create_from_brief(
    brief: str,
    *,
    out_dir: str | Path | None = None,
    dry_run: bool = False,
    kind: str | None = None,
    title: str | None = None,
    content: str | None = None,
    overwrite: bool = False,
    confirmed: bool = False,
    confirm: Callable[[str], bool] | None = None,
) -> dict[str, Any]:
    parsed = parse_brief(brief)
    use_kind = str(kind or parsed["kind"]).lower()
    use_title = title or parsed["title"]
    use_filename = parsed.get("filename")
    if use_kind in {"code", "text"}:
        ext = ".py" if use_kind == "code" else (Path(use_filename).suffix.lower() if use_filename and "." in Path(use_filename).name else ".txt")
        if use_kind == "code" and not (use_filename and use_filename.lower().endswith(".py")):
            ext = ".py"
        name = use_filename or (_safe_stem(use_title, "code") + ext)
        body = content if content is not None else _code_stub(use_title, brief, ext)
        code_dir = _code_root(out_dir)
        target = _resolve_path(code_dir, name, use_title, ext, overwrite=overwrite)
        if dry_run:
            return {"ok": True, "dry_run": True, "kind": use_kind, "title": use_title,
                    "path": str(target), "message": f"Dry run: would create {target.name}."}
        return create_code_file(
            target.name, body, out_dir=code_dir, overwrite=overwrite,
            confirmed=confirmed, confirm=confirm,
        )
    if content is not None:
        return create_file(
            use_kind, title=use_title, content=content, filename=use_filename,
            out_dir=out_dir, dry_run=dry_run, overwrite=overwrite,
            confirmed=confirmed, confirm=confirm,
        )
    bullets = parsed["bullets"]
    target = _resolve_path(
        workspace_dir(out_dir), use_filename, use_title, {"pptx": ".pptx", "docx": ".docx", "xlsx": ".xlsx"}.get(use_kind, ".docx"),
        overwrite=overwrite,
    )
    if dry_run:
        return {"ok": True, "dry_run": True, "kind": use_kind, "title": use_title,
                "path": str(target), "message": f"Dry run: would create {target.name}."}
    if use_kind == "pptx":
        return create_presentation(
            use_title, bullets, out_path=target, overwrite=overwrite,
            confirmed=confirmed, confirm=confirm,
        )
    if use_kind == "xlsx":
        rows = [[b] for b in bullets] or None
        return create_spreadsheet(
            use_title, rows, headers=[use_title], out_path=target,
            overwrite=overwrite, confirmed=confirmed, confirm=confirm,
        )
    return create_document_file(
        use_title, bullets, out_path=target, overwrite=overwrite,
        confirmed=confirmed, confirm=confirm,
    )


def _code_stub(title: str, brief: str, ext: str) -> str:
    if ext == ".py":
        return (
            f'"""Jarvis-generated starter: {title}."""\n\n'
            f"# Brief: {brief}\n\n\n"
            "def main() -> None:\n"
            "    pass\n\n\n"
            'if __name__ == "__main__":\n'
            "    main()\n"
        )
    return f"{title}\n\n{brief}\n"


def _main() -> int:
    parser = argparse.ArgumentParser(description="Jarvis document builder (Phase 3)")
    parser.add_argument("--deps", action="store_true", help="show document library status")
    parser.add_argument("--install-deps", action="store_true", help="install missing libraries")
    parser.add_argument("--kind", default=None, help="pptx|docx|xlsx|code|text")
    parser.add_argument("--title", default=None)
    parser.add_argument("--brief", default=None, help="natural-language brief")
    parser.add_argument("--content", default=None)
    parser.add_argument("--filename", default=None)
    parser.add_argument("--out-dir", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.install_deps:
        result = ensure_dependencies()
        print(json.dumps(result, indent=2) if args.json else f"dependencies ok={result['ok']}: {result['dependencies']}")
        return 0 if result["ok"] else 1
    if args.deps:
        status = dependency_status()
        print(json.dumps(status, indent=2) if args.json else str(status))
        return 0
    brief = args.brief or ""
    if not brief and not args.kind:
        parser.print_help()
        return 2
    try:
        result = create_from_brief(
            brief,
            out_dir=args.out_dir,
            dry_run=args.dry_run,
            kind=args.kind,
            title=args.title,
            content=args.content,
        )
        # create_from_brief ignores --filename; honor it via explicit create_code path when given.
        if args.filename and not args.dry_run and args.kind in {"code", "text"}:
            result = create_code_file(args.filename, args.content or brief, out_dir=args.out_dir)
    except Exception as exc:
        result = {"ok": False, "error": str(exc), "message": f"Document creation failed: {exc}"}
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(result.get("message") or result.get("error") or result)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(_main())
