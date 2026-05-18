---
name: understand-docs
description: Analyze a directory of business documents (PDF, DOCX, XLSX, PPTX) and generate an interactive domain flow knowledge graph.
argument-hint: [docs-directory]
---

# /understand-docs

Analyzes a directory of business documents and produces an interactive knowledge graph showing business domains, processes, and steps — the same `domain → flow → step` model used by `/understand-domain`, but driven directly from document content rather than source code.

## Supported Formats

- **PDF** — process manuals, reports, contracts, policies (read natively by Claude)
- **DOCX / DOC** — Word documents (text extracted automatically)
- **XLSX / XLS** — Excel spreadsheets, process matrices, data dictionaries
- **PPTX / PPT** — Presentations with slide-based flow descriptions

## Instructions

### Phase 1: SCAN

1. Determine the target directory:
   - If the user provided a path argument, use that
   - Otherwise, use the current working directory

2. Run the scanner script bundled with this skill:
   ```
   python3 <SKILL_DIR>/scan-docs.py <TARGET_DIR>
   ```
   - If the script exits with an error (no documents found), tell the user and list the supported formats
   - If successful, proceed to read the manifest

3. Read `<TARGET_DIR>/.understand-anything/intermediate/docs-manifest.json` and announce:
   - "Found N documents: N PDF, N DOCX, N XLSX, N PPTX"
   - List each document name and size

### Phase 2: EXTRACT

Dispatch `doc-extractor` subagents to read and analyze documents.

1. Read `docs-manifest.json` to get the full document list

2. Prepare batches of **2-3 documents** each. For large PDFs (estimated > 50 pages), put each in its own batch.

3. For each batch, dispatch a `doc-extractor` subagent with:
   - The batch documents (id, name, filePath, format, extractedTextPath, sizeKB)
   - The docs directory absolute path (so agents can resolve file paths for the Read tool)
   - The full list of existing node IDs from any previously completed batches (starts empty; grows as batches complete)
   - The batch number for output file naming
   - The intermediate directory absolute path: `<TARGET_DIR>/.understand-anything/intermediate`

   The agent will write `doc-analysis-batch-{N}.json` to the intermediate directory.

4. Run up to 3 batches concurrently. Wait for all to complete before proceeding to Phase 3.

5. If any batch fails, log a warning but continue — partial analysis is better than none.

### Phase 3: MERGE

1. Run the merge script bundled with this skill:
   ```
   python3 <SKILL_DIR>/merge-doc-graph.py <TARGET_DIR>
   ```

2. The script:
   - Combines `docs-manifest.json` (document baseline nodes) + all `doc-analysis-batch-*.json` files
   - Deduplicates domains and flows by normalized name (same domain found in multiple docs → one node)
   - Builds layers from domain names (one layer per domain)
   - Builds a guided tour from domain → flow ordering
   - Sets `"kind": "domain"` on the graph (triggers domain flow layout in the dashboard)
   - Writes `assembled-graph.json` to the intermediate directory

3. Read the merge report from stderr and announce:
   - Total nodes, edges, domains, flows, steps
   - How many domains were deduplicated across documents

### Phase 4: SAVE

1. Read `<TARGET_DIR>/.understand-anything/intermediate/assembled-graph.json`

2. Run basic validation:
   - Every edge source/target must reference an existing node ID
   - Every node must have: id, type, name, summary, tags, complexity
   - Remove any edges with dangling references

3. Copy the validated graph to `<TARGET_DIR>/.understand-anything/knowledge-graph.json`

4. Write metadata to `<TARGET_DIR>/.understand-anything/meta.json`:
   ```json
   {
     "lastAnalyzedAt": "<ISO timestamp>",
     "gitCommitHash": "",
     "version": "1.0.0",
     "analyzedFiles": <number of documents>
   }
   ```

5. Clean up intermediate files:
   ```
   rm -rf <TARGET_DIR>/.understand-anything/intermediate
   ```

6. Report summary to the user:
   - "Business flow graph saved: N documents, N domains, N flows, N steps"
   - "N edges (N domain→flow, N flow→step, N cross-domain)"
   - "N layers, N tour steps"

### Phase 5: DASHBOARD

Auto-trigger the dashboard:
```
/understand-dashboard <TARGET_DIR>
```

## Notes

- The scan script extracts text from DOCX/XLSX/PPTX automatically. PDF files are read directly by agents using Claude's native PDF reading capability.
- If text extraction fails for a non-PDF file (e.g., password-protected), the document node is still created but the agent will have limited content to analyze — it will fall back to analyzing based on the filename and size.
- The dashboard renders this graph using the domain flow view (same as `/understand-domain`), with domains as top-level groups and flows/steps nested within.
- You can commit `.understand-anything/knowledge-graph.json` to share the graph with teammates — they can open the dashboard without re-running the pipeline.
