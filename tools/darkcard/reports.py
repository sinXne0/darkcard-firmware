#!/usr/bin/env python3
"""Human-readable reports for an active DarkCard case.

Markdown and HTML are plain text; PDF is rendered page by page with PIL and
saved as a real PDF (no external converters).  Reports are written under the
active case's reports directory unless an explicit destination is supplied.
"""

from __future__ import annotations

import html
import textwrap
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

try:
    import case
    import jobs
except ImportError:  # imported as tools.darkcard.reports
    from . import case
    from . import jobs

FORMATS = ("md", "html", "pdf")


def _content(manifest: dict) -> tuple[
    list[tuple[str, str]], list[str], list[list[str]], list[list[str]], list[str]
]:
    meta = [
        ("Case", str(manifest.get("name") or "")),
        ("Operator", str(manifest.get("operator") or "")),
        ("Started", str(manifest.get("started_at") or "-")),
        ("Stopped", str(manifest.get("stopped_at") or "-")),
    ]
    scope = manifest.get("scope") or {}
    scope_lines = []
    for kind in sorted(scope):
        values = [str(value) for value in (scope[kind] or [])]
        scope_lines.append(f"{kind}: {', '.join(values) if values else '-'}")

    evidence = []
    for entry in manifest.get("evidence") or []:
        evidence.append([
            str(entry.get("kind") or ""),
            str(entry.get("name") or Path(str(entry.get("path") or "")).name),
            str(entry.get("sha256") or ""),
            str(entry.get("size") or ""),
            str(entry.get("recorded_at") or ""),
        ])

    job_rows = []
    for job in jobs.all():
        command = " ".join(str(part) for part in (job.get("command") or []))
        snippet = " ".join(jobs.output(str(job.get("id", "")), tail=200).split())[:160]
        job_rows.append([
            str(job.get("label") or ""),
            str(job.get("status") or ""),
            command,
            str(job.get("created_at") or "-"),
            str(job.get("finished_at") or "-"),
            snippet,
        ])

    notes = [
        f"{str(note.get('at', ''))}  {str(note.get('text', ''))}"
        for note in (manifest.get("notes") or [])
    ]
    return meta, scope_lines, evidence, job_rows, notes


def _cell(value: str) -> str:
    return value.replace("|", "\\|").replace("\n", " ").replace("\r", " ")


def _markdown(meta: list[tuple[str, str]], scope: list[str],
              evidence: list[list[str]], job_rows: list[list[str]],
              notes: list[str]) -> str:
    parts = ["# DarkCard Case Report", ""]
    parts += [f"- **{label}:** {value}" for label, value in meta]
    parts += ["", "## Scope", ""]
    parts += [f"- {line}" for line in scope] or ["- (none)"]
    parts += [
        "", "## Evidence", "",
        "| Kind | File | SHA-256 | Size | Recorded |",
        "| --- | --- | --- | --- | --- |",
    ]
    if evidence:
        for row in evidence:
            parts.append("| " + " | ".join(_cell(value) for value in row) + " |")
    else:
        parts.append("| _none_ | | | | |")
    parts += [
        "", "## Jobs", "",
        "| Label | Status | Command | Created | Finished | Output |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    if job_rows:
        for row in job_rows:
            parts.append("| " + " | ".join(_cell(value) for value in row) + " |")
    else:
        parts.append("| _none_ | | | | | |")
    parts += ["", "## Notes", ""]
    parts += [f"- {note}" for note in notes] or ["- (none)"]
    return "\n".join(parts) + "\n"


def _html(meta: list[tuple[str, str]], scope: list[str],
          evidence: list[list[str]], job_rows: list[list[str]],
          notes: list[str]) -> str:
    def esc(value: object) -> str:
        return html.escape(str(value), quote=False)

    parts = [
        "<!doctype html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        "<title>DarkCard Case Report</title>",
        "<style>",
        "body{font:14px sans-serif;margin:2em;color:#222}",
        "h1{font-size:20px} h2{font-size:16px;margin-top:1.5em}",
        "table{border-collapse:collapse;width:100%}",
        "th,td{border:1px solid #aaa;padding:4px 6px;text-align:left;"
        "vertical-align:top}",
        "th{background:#eee} code{font-size:12px}",
        "</style>",
        "</head>",
        "<body>",
        "<h1>DarkCard Case Report</h1>",
        "<table>",
    ]
    for label, value in meta:
        parts.append(f"<tr><th>{esc(label)}</th><td>{esc(value)}</td></tr>")
    parts.append("</table>")

    parts += ["<h2>Scope</h2>", "<ul>"]
    parts += [f"<li>{esc(line)}</li>" for line in scope] or ["<li>(none)</li>"]
    parts.append("</ul>")

    parts += [
        "<h2>Evidence</h2>",
        "<table><tr><th>Kind</th><th>File</th><th>SHA-256</th>"
        "<th>Size</th><th>Recorded</th></tr>",
    ]
    if evidence:
        for row in evidence:
            cells = "".join(f"<td>{esc(value)}</td>" for value in row)
            parts.append(f"<tr>{cells}</tr>")
    else:
        parts.append('<tr><td colspan="5">(none)</td></tr>')
    parts.append("</table>")

    parts += [
        "<h2>Jobs</h2>",
        "<table><tr><th>Label</th><th>Status</th><th>Command</th>"
        "<th>Created</th><th>Finished</th><th>Output</th></tr>",
    ]
    if job_rows:
        for row in job_rows:
            cells = "".join(f"<td>{esc(value)}</td>" for value in row)
            parts.append(f"<tr>{cells}</tr>")
    else:
        parts.append('<tr><td colspan="6">(none)</td></tr>')
    parts.append("</table>")

    parts += ["<h2>Notes</h2>", "<ul>"]
    parts += [f"<li>{esc(note)}</li>" for note in notes] or ["<li>(none)</li>"]
    parts += ["</ul>", "</body>", "</html>", ""]
    return "\n".join(parts)


def _pdf_lines(meta: list[tuple[str, str]], scope: list[str],
               evidence: list[list[str]], job_rows: list[list[str]],
               notes: list[str]) -> list[str]:
    lines = ["DARKCARD CASE REPORT", "=" * 60]
    lines += [f"{label}: {value}" for label, value in meta]
    lines += ["", "SCOPE", "-" * 60]
    lines += scope or ["(none)"]
    lines += ["", "EVIDENCE", "-" * 60]
    if evidence:
        for index, (kind, name, checksum, size, recorded) in enumerate(evidence, 1):
            lines.append(f"[{index}] kind: {kind}  file: {name}  size: {size}")
            lines.append(f"    recorded: {recorded}")
            lines.append(f"    sha256: {checksum}")
    else:
        lines.append("(none)")
    lines += ["", "JOBS", "-" * 60]
    if job_rows:
        for index, (label, status, command, created, finished, snippet) in enumerate(
                job_rows, 1):
            lines.append(f"[{index}] {label}  status: {status}")
            lines.append(f"    command: {command}")
            lines.append(f"    created: {created}  finished: {finished}")
            if snippet:
                lines.append(f"    output: {snippet}")
    else:
        lines.append("(none)")
    lines += ["", "NOTES", "-" * 60]
    lines += notes or ["(none)"]
    return lines


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for name in ("DejaVuSansMono.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    try:
        return ImageFont.load_default(size=size)  # Pillow >= 10
    except TypeError:
        return ImageFont.load_default()


def _save_pdf(lines: list[str], target: Path) -> None:
    width, height, margin_x, margin_y, line_h = 827, 1170, 40, 40, 18
    font = _font(13)
    pages = []
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    y = margin_y
    for line in lines:
        for piece in textwrap.wrap(line, width=100, break_on_hyphens=False) or [""]:
            if y + line_h > height - margin_y:
                pages.append(image)
                image = Image.new("RGB", (width, height), "white")
                draw = ImageDraw.Draw(image)
                y = margin_y
            draw.text((margin_x, y), piece, font=font, fill=(0, 0, 0))
            y += line_h
    pages.append(image)
    pages[0].save(
        str(target), "PDF", resolution=100.0,
        save_all=True, append_images=pages[1:],
    )


def build(fmt: str = "md", destination: Path | None = None) -> Path:
    """Write a report for the active case and return its path."""
    if case.current() is None:
        raise RuntimeError("no active case")
    fmt = str(fmt).lower().lstrip(".")
    if fmt not in FORMATS:
        raise ValueError(f"unsupported report format: {fmt!r}")

    manifest = case.manifest()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    if destination is None:
        target = case.path("reports") / f"case-{stamp}.{fmt}"
    else:
        target = Path(destination)
        if not target.is_absolute():
            target = case.path("reports") / target
        if target.is_dir() or not target.suffix:
            target.mkdir(parents=True, exist_ok=True)
            target = target / f"case-{stamp}.{fmt}"
    target.parent.mkdir(parents=True, exist_ok=True)

    meta, scope, evidence, job_rows, notes = _content(manifest)
    if fmt == "md":
        target.write_text(
            _markdown(meta, scope, evidence, job_rows, notes), encoding="utf-8")
    elif fmt == "html":
        target.write_text(
            _html(meta, scope, evidence, job_rows, notes), encoding="utf-8")
    else:
        _save_pdf(_pdf_lines(meta, scope, evidence, job_rows, notes), target)
    return target
