"""Cross-service edge synthesis (StoryFlow fork — backlog item 4, Phase 1: DAGClient -> dynograph).

graphify resolves calls WITHIN a service. StoryFlow's services talk over HTTP/UDS, so the
`gen_plus DAGClient.integrate_fragment() -> dynograph POST /api/v2/graph/integrate-fragment` hop is
invisible to static analysis. This is an ADDITIVE, opt-in post-pass that reads the graph + a client's
source + the target service's OpenAPI contract and synthesizes:

  * a `remote_endpoint` node per matched server operation (from the CONTRACT — no need to parse the
    Rust/other-lang handler), and
  * a `calls_remote` edge from the client method node to that endpoint (INFERRED, cross_service).

Contract-anchored join (see STORYFLOW_CROSS_SERVICE_DESIGN.md): the OpenAPI contract is the source of
truth for the server side; the client side is recovered from the `self._client.<verb>(f"{...}/path")`
call sites via `ast`. Match by (verb, normalized-path); a param like `{universe_id}` collapses to `{}`
so it matches the contract's `{param}`. Precision over recall — an unmatched or ambiguous route is
skipped, never guessed. Nothing existing is modified.

Run (Phase 1, against a built graph):
    python -m graphify.cross_service \
        --graph /home/ajs/graphify-backend/out/graphify-out/graph.json \
        --client-source .../services/generation_plus/src/clients/dag_client.py \
        --client-class DAGClient --from-service generation_plus \
        --contract .../services/dynograph/contract/openapi.json --to-service dynograph
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

HTTP_VERBS = {"get", "post", "put", "delete", "patch", "head", "options"}
# `self.<attr>` base-url attributes -> the URL prefix they carry. DAGClient's `_root_url`
# ends in `/api/v2` (the modern endpoints); `_base_url` is the legacy root.
DEFAULT_BASE_PREFIXES = {"_root_url": "/api/v2", "_base_url": ""}


def _norm_path(p: str) -> str:
    p = re.sub(r"\{[^}]*\}", "{}", p)   # collapse path params: {universe_id} -> {}
    p = re.sub(r"/{2,}", "/", p)
    return p.rstrip("/") or "/"


def _base_attr(expr: ast.AST) -> str | None:
    # `self._root_url` -> "_root_url"
    if (isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name)
            and expr.value.id == "self"):
        return expr.attr
    return None


def _url_template(node: ast.AST, base_prefixes: dict[str, str]) -> str | None:
    """Reconstruct a path template from a URL arg: a literal, or an f-string where
    `{self._root_url}` becomes its prefix and any other `{...}` becomes `{}`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            elif isinstance(v, ast.FormattedValue):
                base = _base_attr(v.value)
                parts.append(base_prefixes.get(base, "{}") if base else "{}")
        return "".join(parts)
    return None


def _http_call(node: ast.Call, base_prefixes: dict[str, str]) -> tuple[str, str] | None:
    """(verb, path_template) if `node` is a `self._client.<verb>(url, ...)` call, else None."""
    f = node.func
    if not (isinstance(f, ast.Attribute) and isinstance(f.value, ast.Attribute)
            and isinstance(f.value.value, ast.Name) and f.value.value.id == "self"
            and f.value.attr == "_client"):
        return None
    verb = f.attr.lower()
    if verb == "request":  # self._client.request("POST", url, ...)
        if len(node.args) >= 2 and isinstance(node.args[0], ast.Constant):
            path = _url_template(node.args[1], base_prefixes)
            if isinstance(node.args[0].value, str) and path:
                return node.args[0].value.lower(), path
        return None
    if verb in HTTP_VERBS and node.args:
        path = _url_template(node.args[0], base_prefixes)
        if path:
            return verb, path
    return None


def extract_client_routes(source_path: str, class_names: set[str],
                          base_prefixes: dict[str, str] = DEFAULT_BASE_PREFIXES):
    """Yield (class_name, method_name, verb, normalized_path, raw_path) for each HTTP call
    site in the named client classes."""
    tree = ast.parse(Path(source_path).read_text(encoding="utf-8"))
    out = []
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef) or cls.name not in class_names:
            continue
        for m in ast.walk(cls):
            if not isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(m):
                if isinstance(node, ast.Call):
                    hit = _http_call(node, base_prefixes)
                    if hit:
                        verb, path = hit
                        out.append((cls.name, m.name, verb, _norm_path(path), path))
    return out


def load_contract_routes(contract_path: str) -> dict[tuple[str, str], dict]:
    """(verb, normalized_path) -> {path, operationId} from an OpenAPI contract."""
    d = json.loads(Path(contract_path).read_text(encoding="utf-8"))
    out: dict[tuple[str, str], dict] = {}
    for path, ops in d.get("paths", {}).items():
        if not isinstance(ops, dict):
            continue
        for verb, op in ops.items():
            if verb.lower() in HTTP_VERBS and isinstance(op, dict):
                out[(verb.lower(), _norm_path(path))] = {
                    "path": path, "operationId": op.get("operationId")}
    return out


def add_cross_service_edges(graph: dict, specs: list[dict]) -> dict:
    """Mutate `graph` (nodes + links) with synthesized remote endpoint nodes and
    `calls_remote` edges. `specs` = list of dicts with keys: client_source, client_class,
    source_marker, contract, from_service, to_service. Returns a summary dict."""
    nodes = graph["nodes"]
    links = graph.setdefault("links", graph.get("edges", []))
    node_ids = {n.get("id") for n in nodes}
    existing = {(e.get("source"), e.get("target"), e.get("relation")) for e in links}
    new_nodes: dict[str, dict] = {}
    edges_added = matched = unmatched = 0

    for spec in specs:
        routes = extract_client_routes(spec["client_source"], {spec["client_class"]})
        contract = load_contract_routes(spec["contract"])
        to_svc, marker = spec["to_service"], spec["source_marker"]
        for _cls, method, verb, npath, raw in routes:
            op = contract.get((verb, npath))
            if not op:
                unmatched += 1
                continue
            matched += 1
            # the client method node, scoped to the client's own file (avoids the
            # other-service same-named client — e.g. discord_bot also has a DAGClient).
            label = f".{method}()"
            cands = [n for n in nodes if n.get("label") == label
                     and marker in (n.get("source_file") or "")]
            if len(cands) != 1:
                continue
            src = cands[0]["id"]
            ep_id = f"remote::{to_svc}::{verb}::{_norm_path(op['path'])}"
            if ep_id not in node_ids and ep_id not in new_nodes:
                new_nodes[ep_id] = {
                    "id": ep_id,
                    "label": f"{to_svc} {verb.upper()} {op['path']}",
                    "file_type": "remote_endpoint",
                    "source_file": f"{to_svc}:contract",
                    "service": to_svc,
                    "operationId": op.get("operationId"),
                    "_origin": "cross_service",
                }
            if (src, ep_id, "calls_remote") in existing:
                continue
            existing.add((src, ep_id, "calls_remote"))
            links.append({
                "source": src, "target": ep_id, "relation": "calls_remote",
                "context": "remote_call", "confidence": "INFERRED", "confidence_score": 0.8,
                "provenance": "cross_service", "verb": verb, "path": op["path"],
                "from_service": spec.get("from_service"), "to_service": to_svc, "weight": 1.0,
            })
            edges_added += 1

    nodes.extend(new_nodes.values())
    return {"edges_added": edges_added, "endpoint_nodes_added": len(new_nodes),
            "routes_matched": matched, "routes_unmatched": unmatched}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Synthesize cross-service calls_remote edges.")
    ap.add_argument("--graph", required=True, help="path to graph.json (augmented in place unless --out)")
    ap.add_argument("--out", help="write augmented graph here instead of in place")
    ap.add_argument("--client-source", required=True)
    ap.add_argument("--client-class", default="DAGClient")
    ap.add_argument("--source-marker", help="substring of the client node source_file to scope to "
                    "(default: derived from --client-source)")
    ap.add_argument("--from-service", default=None)
    ap.add_argument("--contract", required=True)
    ap.add_argument("--to-service", required=True)
    args = ap.parse_args(argv)

    marker = args.source_marker or "/".join(Path(args.client_source).parts[-3:])
    graph = json.loads(Path(args.graph).read_text(encoding="utf-8"))
    summary = add_cross_service_edges(graph, [{
        "client_source": args.client_source, "client_class": args.client_class,
        "source_marker": marker, "contract": args.contract,
        "from_service": args.from_service, "to_service": args.to_service,
    }])
    out = Path(args.out or args.graph)
    out.write_text(json.dumps(graph), encoding="utf-8")
    print(f"cross-service: +{summary['edges_added']} calls_remote edges, "
          f"+{summary['endpoint_nodes_added']} endpoint nodes "
          f"({summary['routes_matched']} matched / {summary['routes_unmatched']} unmatched routes) -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
