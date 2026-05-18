#!/usr/bin/env python3
"""
Document scanner for /understand-docs skill.

Discovers PDF, DOCX, XLSX, PPTX, CSV, TXT, and Markdown files in the target
directory and extracts text content where possible. PDFs are left for agents
to read natively via Claude's built-in Read tool.

Usage:
    python scan-docs.py <docs-directory>

Output:
    Writes docs-manifest.json to <docs-directory>/.understand-anything/intermediate/
    Writes extracted/<safe-filename>.txt for non-PDF files
"""

import csv
import json
import os
import re
import sys
import zipfile
from datetime import datetime, timezone
from pathlib import Path

SUPPORTED_EXTENSIONS = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".doc": "docx",
    ".xlsx": "xlsx",
    ".xls": "xlsx",
    ".pptx": "pptx",
    ".ppt": "pptx",
    ".csv": "csv",
    ".txt": "txt",
    ".md": "markdown",
    ".mdx": "markdown",
}

# Per-format file size limits in MB (prevent OOM on huge files)
MAX_SIZE_MB: dict[str, float] = {
    "docx": 200.0,
    "xlsx": 100.0,
    "pptx": 100.0,
    "csv": 50.0,
    "txt": 20.0,
    "markdown": 10.0,
}

# Max rows per sheet for XLSX extraction
XLSX_MAX_ROWS_PER_SHEET = 1000

# Max slides for PPTX extraction
PPTX_MAX_SLIDES = 100

SKIP_DIRS = {
    ".understand-anything", ".git", "node_modules", "__pycache__",
    ".venv", "venv", ".idea", ".vscode",
}


# ---------------------------------------------------------------------------
# Encoding helpers
# ---------------------------------------------------------------------------

def smart_decode(raw: bytes) -> str:
    """Decode bytes using encoding declared in XML header, or fall back to UTF-8."""
    enc_match = re.search(rb'encoding=["\']([^"\']+)["\']', raw[:200])
    enc = enc_match.group(1).decode("ascii") if enc_match else "utf-8"
    try:
        return raw.decode(enc)
    except (LookupError, UnicodeDecodeError):
        return raw.decode("utf-8", errors="replace")


def strip_xml_tags(xml_text: str) -> str:
    """Remove XML/HTML tags and unescape common entities."""
    text = re.sub(r"<[^>]+>", " ", xml_text)
    text = text.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
    text = text.replace("&nbsp;", " ").replace("&apos;", "'").replace("&quot;", '"')
    return re.sub(r"\s+", " ", text).strip()


# ---------------------------------------------------------------------------
# Format-specific text extractors
# ---------------------------------------------------------------------------

def extract_docx_text(path: Path) -> str:
    """Extract plain text from a DOCX file."""
    # Try python-docx first (best quality, handles encoding correctly)
    try:
        from docx import Document  # type: ignore
        doc = Document(str(path))
        parts: list[str] = []
        for para in doc.paragraphs:
            if para.text.strip():
                parts.append(para.text.strip())
        for table in doc.tables:
            for row in table.rows:
                row_parts = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                if row_parts:
                    parts.append(" | ".join(row_parts))
        return "\n\n".join(parts)
    except ImportError:
        pass
    except Exception as exc:
        print(f"[scan] python-docx failed for {path.name}: {exc}", file=sys.stderr)

    # Fallback: unzip and strip XML from word/document.xml
    try:
        with zipfile.ZipFile(str(path), "r") as zf:
            if "word/document.xml" in zf.namelist():
                raw = zf.read("word/document.xml")
                return strip_xml_tags(smart_decode(raw))
    except Exception as exc:
        print(f"[scan] ZIP fallback failed for {path.name}: {exc}", file=sys.stderr)

    return ""


def extract_xlsx_text(path: Path) -> str:
    """Extract plain text from an XLSX file (sheet names + cell values)."""
    # Try openpyxl first (best quality)
    try:
        import openpyxl  # type: ignore
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
        parts: list[str] = []
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            parts.append(f"== Sheet: {sheet_name} ==")
            row_count = 0
            for row in ws.iter_rows(values_only=True):
                cells = [str(c) for c in row if c is not None and str(c).strip()]
                if cells:
                    parts.append(" | ".join(cells))
                    row_count += 1
                    if row_count >= XLSX_MAX_ROWS_PER_SHEET:
                        parts.append(f"... (truncated at {XLSX_MAX_ROWS_PER_SHEET} rows)")
                        break
        wb.close()
        return "\n".join(parts)
    except ImportError:
        pass
    except Exception as exc:
        print(f"[scan] openpyxl failed for {path.name}: {exc}", file=sys.stderr)

    # Fallback: read sharedStrings.xml + sheet XMLs from ZIP
    try:
        with zipfile.ZipFile(str(path), "r") as zf:
            names = zf.namelist()
            parts: list[str] = []

            shared_strings: list[str] = []
            if "xl/sharedStrings.xml" in names:
                raw = zf.read("xl/sharedStrings.xml")
                shared_strings = re.findall(r"<t[^>]*>([^<]+)</t>", smart_decode(raw))

            sheet_names: list[str] = []
            if "xl/workbook.xml" in names:
                raw = zf.read("xl/workbook.xml")
                sheet_names = re.findall(r'<sheet[^>]+name="([^"]+)"', smart_decode(raw))

            sheet_files = sorted(
                n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml", n)
            )
            for i, sf in enumerate(sheet_files):
                label = sheet_names[i] if i < len(sheet_names) else f"Sheet{i + 1}"
                parts.append(f"== Sheet: {label} ==")
                xml = smart_decode(zf.read(sf))
                rows = re.findall(r"<row[^>]*>(.*?)</row>", xml, re.DOTALL)
                for row_xml in rows[:XLSX_MAX_ROWS_PER_SHEET]:
                    cells: list[str] = []
                    for c_xml in re.findall(r"<c[^>]*>(.*?)</c>", row_xml, re.DOTALL):
                        is_shared = bool(re.search(r'\bt="s"', c_xml))
                        v_match = re.search(r"<v>(\d+)</v>", c_xml)
                        if is_shared and v_match and shared_strings:
                            idx = int(v_match.group(1))
                            if idx < len(shared_strings):
                                cells.append(shared_strings[idx])
                        elif v_match:
                            cells.append(v_match.group(1))
                    if cells:
                        parts.append(" | ".join(cells))
            return "\n".join(parts)
    except Exception as exc:
        print(f"[scan] ZIP fallback failed for {path.name}: {exc}", file=sys.stderr)

    return ""


def extract_pptx_text(path: Path) -> str:
    """Extract plain text from a PPTX file (slide text content, capped at PPTX_MAX_SLIDES)."""
    try:
        with zipfile.ZipFile(str(path), "r") as zf:
            names = zf.namelist()
            slide_files = sorted(
                (n for n in names if re.match(r"ppt/slides/slide\d+\.xml", n)),
                key=lambda x: int(re.search(r"\d+", x).group()),  # type: ignore[union-attr]
            )
            if len(slide_files) > PPTX_MAX_SLIDES:
                print(
                    f"[scan]   → {len(slide_files)} slides found, extracting first {PPTX_MAX_SLIDES}",
                    file=sys.stderr,
                )
                slide_files = slide_files[:PPTX_MAX_SLIDES]

            parts: list[str] = []
            for i, sf in enumerate(slide_files, 1):
                xml = smart_decode(zf.read(sf))
                texts = re.findall(r"<a:t[^>]*>([^<]+)</a:t>", xml)
                slide_text = " ".join(t.strip() for t in texts if t.strip())
                if slide_text:
                    parts.append(f"--- Slide {i} ---\n{slide_text}")
            return "\n\n".join(parts)
    except Exception as exc:
        print(f"[scan] PPTX extraction failed for {path.name}: {exc}", file=sys.stderr)

    return ""


def extract_csv_text(path: Path) -> str:
    """Extract CSV content as pipe-separated rows."""
    try:
        with path.open(newline="", encoding="utf-8", errors="replace") as f:
            reader = csv.reader(f)
            parts: list[str] = [f"== File: {path.name} =="]
            for i, row in enumerate(reader):
                if i >= XLSX_MAX_ROWS_PER_SHEET:
                    parts.append(f"... (truncated at {XLSX_MAX_ROWS_PER_SHEET} rows)")
                    break
                cells = [c.strip() for c in row if c.strip()]
                if cells:
                    parts.append(" | ".join(cells))
        return "\n".join(parts)
    except Exception as exc:
        print(f"[scan] CSV extraction failed for {path.name}: {exc}", file=sys.stderr)
    return ""


def extract_txt_text(path: Path) -> str:
    """Read plain text / Markdown file directly."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        print(f"[scan] Text read failed for {path.name}: {exc}", file=sys.stderr)
    return ""


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------

def discover_documents(root: Path) -> list[Path]:
    """Walk root directory and return all supported document files, sorted."""
    docs: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = [
            d for d in dirnames
            if d not in SKIP_DIRS and not d.startswith(".")
        ]
        for fname in filenames:
            ext = Path(fname).suffix.lower()
            if ext in SUPPORTED_EXTENSIONS:
                docs.append(Path(dirpath) / fname)
    return sorted(docs)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_safe_name(rel: Path) -> str:
    """Convert a relative path to a safe filename for extracted text files."""
    safe = str(rel).replace("/", "_").replace("\\", "_")
    # Collapse repeated underscores
    return re.sub(r"_+", "_", safe).strip("_")


def estimate_page_count(size_bytes: int) -> int:
    """Rough PDF page estimate: average ~100 KB per page."""
    return max(1, round(size_bytes / 102_400))


def complexity_from_size(size_kb: float) -> str:
    if size_kb > 500:
        return "complex"
    if size_kb > 100:
        return "moderate"
    return "simple"


def title_from_stem(stem: str) -> str:
    """Convert a filename stem to a readable title."""
    return stem.replace("-", " ").replace("_", " ").title()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: scan-docs.py <docs-directory>", file=sys.stderr)
        sys.exit(1)

    root = Path(sys.argv[1]).resolve()
    if not root.is_dir():
        print(f"Error: {root} is not a directory", file=sys.stderr)
        sys.exit(1)

    out_dir = root / ".understand-anything" / "intermediate"
    extracted_dir = out_dir / "extracted"
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted_dir.mkdir(parents=True, exist_ok=True)

    # Remove stale batch and assembly files from any previous run
    for stale in out_dir.glob("doc-analysis-batch-*.json"):
        stale.unlink()
    for stale in out_dir.glob("assembled-graph.json"):
        stale.unlink()

    docs = discover_documents(root)
    if not docs:
        print(f"Error: No supported documents found in {root}", file=sys.stderr)
        print(
            "Supported formats: .pdf, .docx, .doc, .xlsx, .xls, .pptx, .ppt, .csv, .txt, .md, .mdx",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"[scan] Found {len(docs)} document(s) in {root}", file=sys.stderr)

    manifest_docs: list[dict] = []
    failed_docs: list[str] = []
    stats: dict[str, int] = {
        "pdf": 0, "docx": 0, "xlsx": 0, "pptx": 0,
        "csv": 0, "txt": 0, "markdown": 0, "extraction_failed": 0,
    }

    for doc_path in docs:
        ext = doc_path.suffix.lower()
        fmt = SUPPORTED_EXTENSIONS.get(ext, "unknown")
        rel = doc_path.relative_to(root)
        size_bytes = doc_path.stat().st_size
        size_kb = size_bytes / 1024
        size_mb = size_bytes / 1_048_576
        doc_id = f"document:{rel}"
        stats[fmt] = stats.get(fmt, 0) + 1

        if fmt == "pdf":
            page_count = estimate_page_count(size_bytes)
            manifest_docs.append({
                "id": doc_id,
                "type": "document",
                "name": title_from_stem(doc_path.stem),
                "filePath": str(rel),
                "format": "pdf",
                "sizeKB": round(size_kb, 1),
                "pageCount": page_count,
                "extractedTextPath": None,
                "summary": f"PDF document ({size_kb:.0f} KB, ~{page_count} pages)",
                "tags": ["pdf", "document"],
                "complexity": complexity_from_size(size_kb),
            })
            print(f"[scan] {rel} — PDF ({size_kb:.0f} KB, ~{page_count} pages)", file=sys.stderr)
            continue

        # Check file size limits before attempting extraction
        limit_mb = MAX_SIZE_MB.get(fmt, 200.0)
        if size_mb > limit_mb:
            print(
                f"[scan] {rel} is {size_mb:.0f} MB (limit {limit_mb:.0f} MB) — skipping extraction",
                file=sys.stderr,
            )
            stats["extraction_failed"] += 1
            failed_docs.append(str(rel))
            manifest_docs.append({
                "id": doc_id,
                "type": "document",
                "name": title_from_stem(doc_path.stem),
                "filePath": str(rel),
                "format": fmt,
                "sizeKB": round(size_kb, 1),
                "extractedTextPath": None,
                "summary": f"{fmt.upper()} document ({size_kb:.0f} KB) — too large to extract (limit {limit_mb:.0f} MB)",
                "tags": [fmt, "document", "large-file"],
                "complexity": "complex",
            })
            continue

        print(f"[scan] Extracting text from {rel} ...", file=sys.stderr)

        if fmt == "docx":
            text = extract_docx_text(doc_path)
        elif fmt == "xlsx":
            text = extract_xlsx_text(doc_path)
        elif fmt == "pptx":
            text = extract_pptx_text(doc_path)
        elif fmt == "csv":
            text = extract_csv_text(doc_path)
        elif fmt in ("txt", "markdown"):
            text = extract_txt_text(doc_path)
        else:
            text = ""

        extracted_text_path: str | None = None
        if text:
            safe_name = make_safe_name(rel)
            txt_file = extracted_dir / f"{safe_name}.txt"
            txt_file.write_text(text, encoding="utf-8")
            extracted_text_path = str(txt_file)
            word_count = len(text.split())
            summary = f"{fmt.upper()} document ({size_kb:.0f} KB, ~{word_count} words)"
            print(f"[scan]   → {word_count} words extracted to {txt_file.name}", file=sys.stderr)
        else:
            stats["extraction_failed"] += 1
            failed_docs.append(str(rel))
            summary = f"{fmt.upper()} document ({size_kb:.0f} KB) — text extraction failed"
            print(f"[scan]   → extraction failed (no text recovered)", file=sys.stderr)

        manifest_docs.append({
            "id": doc_id,
            "type": "document",
            "name": title_from_stem(doc_path.stem),
            "filePath": str(rel),
            "format": fmt,
            "sizeKB": round(size_kb, 1),
            "extractedTextPath": extracted_text_path,
            "summary": summary,
            "tags": [fmt, "document"] + (["extraction-failed"] if not extracted_text_path else []),
            "complexity": complexity_from_size(size_kb),
        })

    manifest = {
        "targetDir": str(root),
        "scannedAt": datetime.now(timezone.utc).isoformat(),
        "stats": stats,
        "failedDocuments": failed_docs,
        "documents": manifest_docs,
    }

    out_path = out_dir / "docs-manifest.json"
    out_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    fmt_counts = (
        f"{stats.get('pdf', 0)} PDF, {stats.get('docx', 0)} DOCX, "
        f"{stats.get('xlsx', 0)} XLSX, {stats.get('pptx', 0)} PPTX, "
        f"{stats.get('csv', 0)} CSV, {stats.get('txt', 0) + stats.get('markdown', 0)} TXT/MD"
    )
    print(
        f"[scan] {len(manifest_docs)} documents: {fmt_counts} "
        f"({stats.get('extraction_failed', 0)} extraction failure(s))",
        file=sys.stderr,
    )
    print(f"[scan] Output: {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
