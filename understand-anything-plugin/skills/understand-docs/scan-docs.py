#!/usr/bin/env python3
"""
Document scanner for /understand-docs skill.

Discovers PDF, DOCX, XLSX, PPTX files in the target directory and extracts
text content where possible. PDFs are left for agents to read natively via
Claude's built-in Read tool.

Usage:
    python scan-docs.py <docs-directory>

Output:
    Writes docs-manifest.json to <docs-directory>/.understand-anything/intermediate/
    Writes extracted/<safe-filename>.txt for DOCX, XLSX, PPTX files
"""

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
}

SKIP_DIRS = {
    ".understand-anything", ".git", "node_modules", "__pycache__",
    ".venv", "venv", ".idea", ".vscode",
}


# ---------------------------------------------------------------------------
# XML text extraction helpers
# ---------------------------------------------------------------------------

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
    # Try python-docx first (best quality)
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
                xml = zf.read("word/document.xml").decode("utf-8", errors="replace")
                return strip_xml_tags(xml)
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
                    if row_count >= 500:  # Cap per sheet
                        parts.append("... (truncated)")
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

            # Extract shared strings (the actual string pool)
            shared_strings: list[str] = []
            if "xl/sharedStrings.xml" in names:
                xml = zf.read("xl/sharedStrings.xml").decode("utf-8", errors="replace")
                shared_strings = re.findall(r"<t[^>]*>([^<]+)</t>", xml)

            # Get sheet display names from workbook.xml
            sheet_names: list[str] = []
            if "xl/workbook.xml" in names:
                wb_xml = zf.read("xl/workbook.xml").decode("utf-8", errors="replace")
                sheet_names = re.findall(r'<sheet[^>]+name="([^"]+)"', wb_xml)

            sheet_files = sorted(
                n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml", n)
            )
            for i, sf in enumerate(sheet_files):
                label = sheet_names[i] if i < len(sheet_names) else f"Sheet{i + 1}"
                parts.append(f"== Sheet: {label} ==")
                xml = zf.read(sf).decode("utf-8", errors="replace")
                rows = re.findall(r"<row[^>]*>(.*?)</row>", xml, re.DOTALL)
                for row_xml in rows[:300]:
                    cells: list[str] = []
                    for c_xml in re.findall(r"<c[^>]*>(.*?)</c>", row_xml, re.DOTALL):
                        # Detect shared-string type attribute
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
    """Extract plain text from a PPTX file (slide text content)."""
    try:
        with zipfile.ZipFile(str(path), "r") as zf:
            names = zf.namelist()
            slide_files = sorted(
                (n for n in names if re.match(r"ppt/slides/slide\d+\.xml", n)),
                key=lambda x: int(re.search(r"\d+", x).group()),
            )
            parts: list[str] = []
            for i, sf in enumerate(slide_files, 1):
                xml = zf.read(sf).decode("utf-8", errors="replace")
                # Extract text runs from <a:t> tags (PowerPoint text elements)
                texts = re.findall(r"<a:t[^>]*>([^<]+)</a:t>", xml)
                slide_text = " ".join(t.strip() for t in texts if t.strip())
                if slide_text:
                    parts.append(f"--- Slide {i} ---\n{slide_text}")
            return "\n\n".join(parts)
    except Exception as exc:
        print(f"[scan] PPTX extraction failed for {path.name}: {exc}", file=sys.stderr)

    return ""


# ---------------------------------------------------------------------------
# File discovery
# ---------------------------------------------------------------------------

def discover_documents(root: Path) -> list[Path]:
    """Walk root directory and return all supported document files, sorted."""
    docs: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(str(root)):
        # Prune skip directories in-place so os.walk doesn't descend into them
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
    return str(rel).replace("/", "_").replace("\\", "_")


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

    docs = discover_documents(root)
    if not docs:
        print(f"Error: No supported documents found in {root}", file=sys.stderr)
        print(
            "Supported formats: .pdf, .docx, .doc, .xlsx, .xls, .pptx, .ppt",
            file=sys.stderr,
        )
        sys.exit(1)

    print(f"[scan] Found {len(docs)} document(s) in {root}", file=sys.stderr)

    manifest_docs: list[dict] = []
    stats: dict[str, int] = {"pdf": 0, "docx": 0, "xlsx": 0, "pptx": 0, "extraction_failed": 0}

    for doc_path in docs:
        ext = doc_path.suffix.lower()
        fmt = SUPPORTED_EXTENSIONS.get(ext, "unknown")
        rel = doc_path.relative_to(root)
        size_bytes = doc_path.stat().st_size
        size_kb = size_bytes / 1024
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
        else:
            print(f"[scan] Extracting text from {rel} ...", file=sys.stderr)

            if fmt == "docx":
                text = extract_docx_text(doc_path)
            elif fmt == "xlsx":
                text = extract_xlsx_text(doc_path)
            elif fmt == "pptx":
                text = extract_pptx_text(doc_path)
            else:
                text = ""

            extracted_text_path: str | None = None
            if text:
                safe_name = make_safe_name(rel)
                txt_file = extracted_dir / f"{safe_name}.txt"
                txt_file.write_text(text, encoding="utf-8")
                # Store absolute path so agents can use it directly with the Read tool
                extracted_text_path = str(txt_file)
                word_count = len(text.split())
                summary = f"{fmt.upper()} document ({size_kb:.0f} KB, ~{word_count} words)"
                print(f"[scan]   → {word_count} words extracted to {txt_file.name}", file=sys.stderr)
            else:
                stats["extraction_failed"] += 1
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
                "tags": [fmt, "document"],
                "complexity": complexity_from_size(size_kb),
            })

    manifest = {
        "targetDir": str(root),
        "scannedAt": datetime.now(timezone.utc).isoformat(),
        "stats": stats,
        "documents": manifest_docs,
    }

    out_path = out_dir / "docs-manifest.json"
    out_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    print(
        f"[scan] {len(manifest_docs)} documents: "
        f"{stats.get('pdf', 0)} PDF, {stats.get('docx', 0)} DOCX, "
        f"{stats.get('xlsx', 0)} XLSX, {stats.get('pptx', 0)} PPTX "
        f"({stats.get('extraction_failed', 0)} extraction failure(s))",
        file=sys.stderr,
    )
    print(f"[scan] Output: {out_path}", file=sys.stderr)


if __name__ == "__main__":
    main()
