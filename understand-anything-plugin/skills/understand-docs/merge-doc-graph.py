#!/usr/bin/env python3
"""
Merge script for /understand-docs business flow knowledge graphs.

Combines docs-manifest.json (document baseline nodes) with LLM analysis batches
(doc-analysis-batch-*.json) into a final assembled knowledge graph.

Handles: domain/flow deduplication by name, layer building from domain names,
tour generation from domain → flow ordering, dangling edge removal.

Usage:
    python merge-doc-graph.py <docs-directory>

Output:
    Writes assembled-graph.json to <docs-directory>/.understand-anything/intermediate/
"""

import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

# ---------------------------------------------------------------------------
# Canonical type sets (must match core/src/types.ts)
# ---------------------------------------------------------------------------

VALID_NODE_TYPES = {
    "document", "domain", "flow", "step",
    "entity", "concept", "config",
    "file", "function", "class", "module",
    "service", "table", "endpoint", "pipeline", "schema", "resource",
    "article", "topic", "claim", "source",
}

VALID_EDGE_TYPES = {
    "documents", "contains_flow", "flow_step", "cross_domain",
    "related", "similar_to", "depends_on",
    "imports", "exports", "contains", "inherits", "implements",
    "calls", "subscribes", "publishes", "middleware",
    "reads_from", "writes_to", "transforms", "validates",
    "tested_by", "configures",
    "deploys", "serves", "provisions", "triggers",
    "migrates", "routes", "defines_schema",
    "cites", "contradicts", "builds_on", "exemplifies",
    "categorized_under", "authored_by",
}

NODE_TYPE_ALIASES: dict[str, str] = {
    "process": "flow",
    "workflow": "flow",
    "procedure": "flow",
    "subprocess": "flow",
    "task": "step",
    "action": "step",
    "activity": "step",
    "business_domain": "domain",
    "area": "domain",
    "file": "document",
}

EDGE_TYPE_ALIASES: dict[str, str] = {
    "has_flow": "contains_flow",
    "includes": "contains_flow",
    "next_step": "flow_step",
    "then": "flow_step",
    "followed_by": "flow_step",
    "interacts_with": "cross_domain",
    "depends_on_domain": "cross_domain",
    "covers": "documents",
    "describes": "documents",
    "relates_to": "related",
    "related_to": "related",
}


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

def normalize_node_type(t: str) -> str:
    t = t.lower().strip()
    return NODE_TYPE_ALIASES.get(t, t)


def normalize_edge_type(t: str) -> str:
    t = t.lower().strip()
    return EDGE_TYPE_ALIASES.get(t, t)


def normalize_name(name: str) -> str:
    """Case-insensitive, whitespace-collapsed name for deduplication."""
    return re.sub(r"\s+", " ", name.strip().lower())


# ---------------------------------------------------------------------------
# Merge pipeline
# ---------------------------------------------------------------------------

def merge(root: Path) -> dict:
    intermediate = root / ".understand-anything" / "intermediate"
    manifest_path = intermediate / "docs-manifest.json"

    if not manifest_path.is_file():
        print(
            f"Error: {manifest_path} not found. Run scan-docs.py first.",
            file=sys.stderr,
        )
        sys.exit(1)

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    # Baseline: document nodes from the scan manifest
    nodes: dict[str, dict] = {}
    for doc in manifest.get("documents", []):
        # Only keep graph-relevant fields
        nodes[doc["id"]] = {
            "id": doc["id"],
            "type": doc["type"],
            "name": doc["name"],
            "filePath": doc["filePath"],
            "summary": doc["summary"],
            "tags": doc["tags"],
            "complexity": doc["complexity"],
        }

    edges: list[dict] = []

    report: dict[str, int] = {
        "base_nodes": len(nodes),
        "batches": 0,
        "new_domains": 0,
        "new_flows": 0,
        "new_steps": 0,
        "new_edges": 0,
        "deduped": 0,
        "dropped_edges": 0,
    }

    # Deduplication maps: normalized name → canonical node ID
    domain_name_map: dict[str, str] = {}
    flow_name_map: dict[str, str] = {}
    dedup_remap: dict[str, str] = {}  # duplicate_id → canonical_id

    batch_files = sorted(intermediate.glob("doc-analysis-batch-*.json"))

    for bf in batch_files:
        report["batches"] += 1
        try:
            batch = json.loads(bf.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            print(f"[merge] Warning: Failed to load {bf.name}: {exc}", file=sys.stderr)
            continue

        # ----- Process nodes -----
        for node in batch.get("nodes", []):
            node_type = normalize_node_type(node.get("type", ""))
            if node_type not in VALID_NODE_TYPES:
                print(
                    f"[merge] Warning: Unknown node type '{node.get('type')}' — skipping",
                    file=sys.stderr,
                )
                continue

            node["type"] = node_type
            node_id: str = node.get("id", "")
            if not node_id:
                continue

            # Domain deduplication by normalized name
            if node_type == "domain":
                norm = normalize_name(node.get("name", ""))
                if norm in domain_name_map:
                    canonical = domain_name_map[norm]
                    if node_id != canonical:
                        dedup_remap[node_id] = canonical
                        report["deduped"] += 1
                        # Merge tags into the canonical node (which is already in `nodes`)
                        canonical_node = nodes.get(canonical)
                        if canonical_node is not None:
                            canonical_node["tags"] = sorted(
                                set(canonical_node.get("tags", []))
                                | set(node.get("tags", []))
                            )
                    continue  # skip adding duplicate — canonical already in nodes
                # First time we see this domain: register and fall through to add
                domain_name_map[norm] = node_id
                report["new_domains"] += 1

            # Flow deduplication by normalized name
            elif node_type == "flow":
                norm = normalize_name(node.get("name", ""))
                if norm in flow_name_map:
                    canonical = flow_name_map[norm]
                    if node_id != canonical:
                        dedup_remap[node_id] = canonical
                        report["deduped"] += 1
                    continue
                flow_name_map[norm] = node_id
                report["new_flows"] += 1

            elif node_type == "step":
                report["new_steps"] += 1

            # Ensure required fields
            node.setdefault("summary", node.get("name", ""))
            node.setdefault("tags", [])
            node.setdefault("complexity", "simple")

            # Document nodes from the manifest take precedence; skip re-adding them
            if node_id not in nodes:
                nodes[node_id] = node

        # ----- Process edges -----
        for edge in batch.get("edges", []):
            edge_type = normalize_edge_type(edge.get("type", ""))
            if edge_type not in VALID_EDGE_TYPES:
                print(
                    f"[merge] Warning: Unknown edge type '{edge.get('type')}' — mapped to 'related'",
                    file=sys.stderr,
                )
                edge_type = "related"

            edge["type"] = edge_type
            edge.setdefault("direction", "forward")
            edge.setdefault("weight", 0.5)

            # Remap deduplicated IDs before validating
            src = dedup_remap.get(edge.get("source", ""), edge.get("source", ""))
            tgt = dedup_remap.get(edge.get("target", ""), edge.get("target", ""))
            edge["source"] = src
            edge["target"] = tgt

            if src in nodes and tgt in nodes and src != tgt:
                edges.append(edge)
                report["new_edges"] += 1
            else:
                if src not in nodes:
                    print(f"[merge] Warning: Dropping edge — unknown source '{src}'", file=sys.stderr)
                if tgt not in nodes:
                    print(f"[merge] Warning: Dropping edge — unknown target '{tgt}'", file=sys.stderr)
                report["dropped_edges"] += 1

    # --- Deduplicate edges ---
    seen_edges: set[tuple[str, str, str]] = set()
    final_edges: list[dict] = []
    for edge in edges:
        key = (edge["source"], edge["target"], edge["type"])
        if key not in seen_edges:
            seen_edges.add(key)
            final_edges.append(edge)

    # --- Build domain → flow → step membership maps ---
    domain_flow_map: dict[str, list[str]] = {}
    flow_step_map: dict[str, list[str]] = {}

    for edge in final_edges:
        src_type = nodes.get(edge["source"], {}).get("type", "")
        tgt_type = nodes.get(edge["target"], {}).get("type", "")
        if edge["type"] == "contains_flow" and src_type == "domain" and tgt_type == "flow":
            domain_flow_map.setdefault(edge["source"], []).append(edge["target"])
        elif edge["type"] == "flow_step" and src_type == "flow" and tgt_type == "step":
            # Sort by weight so steps appear in correct order
            flow_step_map.setdefault(edge["source"], []).append(edge["target"])

    # Sort steps within each flow by their edge weight
    flow_edge_weights: dict[str, dict[str, float]] = {}
    for edge in final_edges:
        if edge["type"] == "flow_step":
            flow_edge_weights.setdefault(edge["source"], {})[edge["target"]] = edge.get("weight", 0.5)
    for flow_id in flow_step_map:
        weights = flow_edge_weights.get(flow_id, {})
        flow_step_map[flow_id].sort(key=lambda sid: weights.get(sid, 0.5))

    # --- Build layers (one per domain) ---
    domain_nodes = sorted(
        [n for n in nodes.values() if n.get("type") == "domain"],
        key=lambda n: n.get("name", ""),
    )
    layers: list[dict] = []
    categorized_ids: set[str] = set()

    for dn in domain_nodes:
        domain_id = dn["id"]
        member_ids: list[str] = [domain_id]
        for flow_id in domain_flow_map.get(domain_id, []):
            member_ids.append(flow_id)
            member_ids.extend(flow_step_map.get(flow_id, []))

        # Deduplicate while preserving order
        seen_members: set[str] = set()
        unique_members: list[str] = []
        for mid in member_ids:
            if mid not in seen_members:
                seen_members.add(mid)
                unique_members.append(mid)

        categorized_ids.update(unique_members)
        layer_slug = domain_id.removeprefix("domain:")
        layers.append({
            "id": f"layer:{layer_slug}",
            "name": dn.get("name", domain_id),
            "description": dn.get("summary", ""),
            "nodeIds": unique_members,
        })

    # Uncategorized nodes (document nodes and any orphans)
    uncategorized = [nid for nid in nodes if nid not in categorized_ids]
    if uncategorized:
        layers.append({
            "id": "layer:documents",
            "name": "Source Documents",
            "description": f"Input business documents ({len(uncategorized)} item(s))",
            "nodeIds": uncategorized,
        })

    # --- Build tour (one entry per domain, highlighting its flows) ---
    tour: list[dict] = []
    for i, dn in enumerate(domain_nodes, 1):
        domain_id = dn["id"]
        flow_ids = domain_flow_map.get(domain_id, [])[:3]
        node_ids = [domain_id] + flow_ids
        tour.append({
            "order": i,
            "title": dn.get("name", domain_id),
            "description": dn.get("summary", f"Explore the {dn.get('name', '')} domain"),
            "nodeIds": node_ids,
        })

    # --- Detect project name and formats ---
    project_name = root.name
    formats = list({doc.get("format", "").upper() for doc in manifest.get("documents", []) if doc.get("format")})

    # Try to get git commit hash
    git_hash = ""
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            capture_output=True, text=True, cwd=str(root), timeout=5,
        )
        if result.returncode == 0:
            git_hash = result.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass

    # --- Assemble final graph ---
    graph = {
        "version": "1.0.0",
        "kind": "domain",
        "project": {
            "name": project_name,
            "languages": ["document"],
            "frameworks": sorted(formats),
            "description": f"Business flow knowledge graph for {project_name}",
            "analyzedAt": datetime.now(timezone.utc).isoformat(),
            "gitCommitHash": git_hash,
            # Audit metadata for meta.json generation
            "_scanStats": {
                "totalDocuments": len(manifest.get("documents", [])),
                "extractionFailures": manifest.get("failedDocuments", []),
                "deduplicatedNodes": report["deduped"],
                "batchesRun": report["batches"],
                "droppedEdges": report["dropped_edges"],
            },
        },
        "nodes": list(nodes.values()),
        "edges": final_edges,
        "layers": layers,
        "tour": tour,
    }

    out_path = intermediate / "assembled-graph.json"
    out_path.write_text(json.dumps(graph, indent=2), encoding="utf-8")

    print(
        f"[merge] Input: {report['base_nodes']} document nodes, "
        f"{report['batches']} analysis batch(es)",
        file=sys.stderr,
    )
    print(
        f"[merge] Added: {report['new_domains']} domain(s), "
        f"{report['new_flows']} flow(s), {report['new_steps']} step(s) "
        f"({report['deduped']} deduped, {report['dropped_edges']} dropped dangling edges)",
        file=sys.stderr,
    )
    print(
        f"[merge] Output: {len(graph['nodes'])} nodes, {len(final_edges)} edges, "
        f"{len(layers)} layer(s), {len(tour)} tour step(s)",
        file=sys.stderr,
    )
    print(f"[merge] Written: {out_path}", file=sys.stderr)

    return graph


def main() -> None:
    if len(sys.argv) < 2:
        print("Usage: merge-doc-graph.py <docs-directory>", file=sys.stderr)
        sys.exit(1)

    root = Path(sys.argv[1]).resolve()
    if not root.is_dir():
        print(f"Error: {root} is not a directory", file=sys.stderr)
        sys.exit(1)

    merge(root)


if __name__ == "__main__":
    main()
