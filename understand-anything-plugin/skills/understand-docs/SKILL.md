---
name: understand-docs
description: Analyze a directory of business documents (PDF, DOCX, XLSX, PPTX, CSV, TXT, Markdown) and generate an interactive domain flow knowledge graph.
argument-hint: [docs-directory]
---

# /understand-docs

Analyzes a directory of business documents and produces an interactive knowledge graph showing business domains, processes, and steps — the same `domain → flow → step` model used by `/understand-domain`, but driven directly from document content rather than source code.

## Supported Formats

- **PDF** — process manuals, reports, contracts, policies (read natively by Claude)
- **DOCX / DOC** — Word documents (text extracted automatically)
- **XLSX / XLS** — Excel spreadsheets, process matrices, data dictionaries
- **PPTX / PPT** — Presentations with slide-based flow descriptions
- **CSV** — Approval matrices, process tables, decision trees
- **TXT / MD / MDX** — Plain-text SOPs, Markdown procedures, README-style docs

## Instructions

### Phase 1: SCAN

1. Determine the target directory:
   - If the user provided a path argument, use that
   - Otherwise, use the current working directory

2. Run the scanner script bundled with this skill:
   ```
   python3 <SKILL_DIR>/scan-docs.py <TARGET_DIR>
   ```
   (`<SKILL_DIR>` is the directory containing this SKILL.md file — the `skills/understand-docs/` folder in the plugin.)
   The script automatically clears any stale batch files from previous runs before scanning.

3. **If the script exits non-zero: STOP immediately.** Do not proceed to Phase 2.
   Tell the user: "No supported documents found in [path]. Supported formats: PDF, DOCX, XLSX, PPTX, CSV, TXT, MD"

4. Read `<TARGET_DIR>/.understand-anything/intermediate/docs-manifest.json` and announce:
   - "Found N documents: N PDF, N DOCX, N XLSX, N PPTX, N CSV, N TXT/MD"
   - List each document name, format, and size
   - If any documents had extraction failures or were skipped (large-file tag), mention them

### Phase 2: EXTRACT

Dispatch `doc-extractor` subagents (agent definition: `agents/doc-extractor.md`) to **read and analyze** documents.

> **IMPORTANT — do not skip this step or substitute your own output:**
> You MUST NOT write `doc-analysis-batch-*.json` files yourself, generate Python or JSON directly, or invent domain/flow/step content from filenames or metadata. Every batch file must be produced by a `doc-extractor` subagent that actually opens and reads the documents using the Read tool. If you find yourself writing JSON content without dispatching subagents, STOP — you are not following these instructions.

1. Read `docs-manifest.json` to get the full document list.

2. Prepare batches of **2-3 documents** each. For large PDFs (estimated > 50 pages), put each in its own batch.

3. For each batch, dispatch a `doc-extractor` subagent using the agent definition at `agents/doc-extractor.md`. Fill in the batch-specific values below and use this as the dispatch prompt:

   > Analyze the following business documents and extract a domain → flow → step knowledge graph.
   >
   > Docs directory (absolute path): `<DOCS_DIR_ABSOLUTE>`
   > Intermediate directory: `<TARGET_DIR>/.understand-anything/intermediate`
   > Batch number: `<N>`
   > Write output to: `<TARGET_DIR>/.understand-anything/intermediate/doc-analysis-batch-<N>.json`
   >
   > Existing node IDs from previous batches (reuse domain IDs if the same domain already exists):
   > ```
   > <list each collected ID on its own line, or "none" if this is batch 1>
   > ```
   >
   > Documents in this batch (you MUST read each one using the Read tool before producing any output — do not invent content):
   > 1. id: `<id>` | name: `<name>` | filePath: `<filePath>` | format: `<format>` | extractedTextPath: `<absolute path or "none">` | sizeKB: `<sizeKB>` | tags: `<tags>`
   > 2. ...

4. Run up to 3 batches concurrently. Wait for all to complete before proceeding to Phase 3.

5. After all batches complete: count how many `doc-analysis-batch-*.json` files exist in intermediate/. Report: "Completed N of M batches." If any batches failed (no output file), log a warning and continue — partial analysis is better than none.

### Phase 3: MERGE

1. Run the merge script bundled with this skill:
   ```
   python3 <SKILL_DIR>/merge-doc-graph.py <TARGET_DIR>
   ```

2. The script:
   - Combines `docs-manifest.json` (document baseline nodes) + all `doc-analysis-batch-*.json` files
   - Deduplicates domains and flows by normalized name (same domain found in multiple docs → one node)
   - Emits warnings for any dropped dangling edges (visible in stderr)
   - Builds layers from domain names (one layer per domain)
   - Builds a guided tour from domain → flow ordering
   - Sets `"kind": "domain"` on the graph (triggers domain flow layout in the dashboard)
   - Writes `assembled-graph.json` to the intermediate directory

3. Read the merge report from stderr and announce:
   - Total nodes, edges, domains, flows, steps
   - How many nodes were deduplicated across documents
   - How many edges were dropped as dangling (should be 0 if agents followed ID conventions)

### Phase 3.5: REVIEW

Dispatch the `doc-graph-reviewer` subagent with:
- The path to `<TARGET_DIR>/.understand-anything/intermediate/assembled-graph.json`
- The intermediate directory path
- The list of document files analyzed (from the manifest)

The agent will:
- Detect orphaned flows/steps (no parent domain/flow edge)
- Detect isolated document nodes (no `documents` edge)
- Detect domains with 0 flows (likely a dedup side-effect)
- Suggest missing `cross_domain` edges when two domains share a source document
- Apply fixes directly to `assembled-graph.json` and write a review summary

Wait for the reviewer to complete, then read its summary and announce any nodes recovered or edges added.

### Phase 4: SAVE

1. Read `<TARGET_DIR>/.understand-anything/intermediate/assembled-graph.json`
   (The merge script and reviewer have already validated and cleaned the graph — no manual edge validation needed.)

2. Copy the graph to `<TARGET_DIR>/.understand-anything/knowledge-graph.json`

3. Write metadata to `<TARGET_DIR>/.understand-anything/meta.json`.
   Use the `_scanStats` field from the graph's `project` object to populate failure details:
   ```json
   {
     "lastAnalyzedAt": "<ISO timestamp>",
     "gitCommitHash": "<from graph.project.gitCommitHash>",
     "version": "1.0.0",
     "analyzedFiles": <graph.project._scanStats.totalDocuments>,
     "extractionFailures": <graph.project._scanStats.extractionFailures>,
     "deduplicatedNodes": <graph.project._scanStats.deduplicatedNodes>,
     "batchesRun": <graph.project._scanStats.batchesRun>
   }
   ```

4. Clean up intermediate files:
   ```
   rm -rf <TARGET_DIR>/.understand-anything/intermediate
   ```

5. Report summary to the user:
   - "Business flow graph saved: N documents, N domains, N flows, N steps"
   - "N edges (N domain→flow, N flow→step, N cross-domain)"
   - "N layers, N tour steps"
   - If extraction failures: "Note: N document(s) could not be extracted: [list]"

### Phase 5: DASHBOARD

Auto-trigger the dashboard:
```
/understand-dashboard <TARGET_DIR>
```

## Notes

- The scan script extracts text from DOCX/XLSX/PPTX/CSV/TXT automatically. PDF files are read directly by agents using Claude's native PDF reading capability (multi-pass strategy: TOC first, then targeted sections).
- If text extraction fails for a non-PDF file (e.g., password-protected, corrupted, or too large), the document node is still created with an `extraction-failed` or `large-file` tag — the extractor agent will produce a minimal domain node from the filename.
- The dashboard renders this graph using the domain flow view (same as `/understand-domain`), with domains as top-level groups and flows/steps nested within.
- You can commit `.understand-anything/knowledge-graph.json` to share the graph with teammates — they can open the dashboard without re-running the pipeline.
- Running `/understand-docs` again on the same directory is safe — the scan script removes stale batch files before starting.
