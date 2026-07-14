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


def _handler_name_from_operation(operation_id: str | None, path: str, verb: str) -> str | None:
    """Recover the handler function name from a FastAPI-default operationId.

    FastAPI builds `operationId = re.sub(r"\\W", "_", f"{func_name}{path}") + "_" + method`. Since
    `func_name` + `path` are concatenated and the path's leading `/` becomes `_`, the suffix after the
    function name is `re.sub(\\W,_,path) + "_" + verb`. Strip it to get `func_name`. Returns None if the
    operationId isn't the default shape (no guess)."""
    if not operation_id:
        return None
    suffix = re.sub(r"\W", "_", path) + "_" + verb.lower()
    return operation_id[: -len(suffix)] if operation_id.endswith(suffix) else None


def link_endpoints_to_handlers(graph: dict, service_markers: dict[str, str] | None = None) -> int:
    """Link each `remote_endpoint` node to its real handler FUNCTION node, when that handler is in the
    graph (Python server targets — gen_plus/session_live/auth). Completes the chain client ->
    remote_endpoint -> handler. dynograph endpoints (Rust, not indexed) stay leaves. Returns count.

    `service_markers` maps a service name to the source-file substring identifying that service's
    handler files (default `services/<svc>/`), so repos that don't use the `services/` layout can
    still resolve handlers."""
    service_markers = service_markers or {}
    nodes = graph["nodes"]
    links = graph.setdefault("links", graph.get("edges", []))
    existing = {(e.get("source"), e.get("target"), e.get("relation")) for e in links}
    added = 0
    for ep in [n for n in nodes if n.get("file_type") == "remote_endpoint"]:
        svc, opid = ep.get("service"), ep.get("operationId")
        verb, path = ep.get("verb"), ep.get("path")
        if not (verb and path):  # older endpoint node without fields -> parse the label
            parts = (ep.get("label") or "").split()
            if len(parts) >= 3:
                verb, path = parts[1].lower(), parts[2]
        if not (svc and opid and verb and path):
            continue
        fn = _handler_name_from_operation(opid, path, verb)
        if not fn:
            continue
        marker = service_markers.get(svc, f"services/{svc}/")
        cands = [n for n in nodes if n.get("label") == f"{fn}()"
                 and marker in (n.get("source_file") or "")]
        if len(cands) != 1:  # absent (Rust/not indexed) or ambiguous -> skip
            continue
        h = cands[0]["id"]
        if (ep["id"], h, "handled_by") in existing:
            continue
        existing.add((ep["id"], h, "handled_by"))
        links.append({
            "source": ep["id"], "target": h, "relation": "handled_by",
            "context": "remote_handler", "confidence": "INFERRED", "confidence_score": 0.9,
            "provenance": "cross_service", "service": svc, "weight": 1.0,
        })
        added += 1
    return added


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


def _verb_path_from_args(args, base_prefixes) -> tuple[str, str] | None:
    """`(verb_literal, url)(...)` -> (verb, path) — the `("POST", url, ...)` arg shape shared by
    `self._client.request(...)` and `self._request(...)` helpers."""
    if len(args) >= 2 and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
        path = _url_template(args[1], base_prefixes)
        if path:
            return args[0].value.lower(), path
    return None


def _verb_or_request(attr: str, args, base_prefixes: dict[str, str]) -> tuple[str, str] | None:
    """(verb, path) for a call on an httpx client handle: `.<verb>(url)` or
    `.request("POST", url)`."""
    verb = attr.lower()
    if verb == "request":
        return _verb_path_from_args(args, base_prefixes)
    if verb in HTTP_VERBS and args:
        path = _url_template(args[0], base_prefixes)
        if path:
            return verb, path
    return None


def _http_call(node: ast.Call, base_prefixes: dict[str, str],
               request_helpers: set[str],
               local_client_vars: frozenset[str] = frozenset()) -> tuple[str, str] | None:
    """(verb, path_template) for the HTTP call shapes StoryFlow clients use:
      * `self._client.<verb>(url, ...)`         (httpx client, verb in the method name)
      * `self._client.request("POST", url)`     (httpx generic)
      * `self._request("POST", url, ...)`       (a request-helper on self — discord_bot)
      * `client.<verb>(url, ...)`               (httpx handle bound to a local var from a
                                                 factory, e.g. `client = await self._get_client()`)
    else None."""
    f = node.func
    if not isinstance(f, ast.Attribute):
        return None
    # self.<helper>("POST", url, ...)
    if isinstance(f.value, ast.Name) and f.value.id == "self" and f.attr in request_helpers:
        return _verb_path_from_args(node.args, base_prefixes)
    # self._client.<verb>(url, ...)  /  self._client.request("POST", url, ...)
    if (isinstance(f.value, ast.Attribute) and isinstance(f.value.value, ast.Name)
            and f.value.value.id == "self" and f.value.attr == "_client"):
        return _verb_or_request(f.attr, node.args, base_prefixes)
    # <local_client_var>.<verb>(url, ...) — receiver bound to a client-factory return.
    if isinstance(f.value, ast.Name) and f.value.id in local_client_vars:
        return _verb_or_request(f.attr, node.args, base_prefixes)
    return None


def _factory_bound_locals(method: ast.AST, client_factories: frozenset[str]) -> frozenset[str]:
    """Local variable names in `method` bound to a `self.<factory>()` call — e.g.
    `client = await self._get_client()`. Those names are httpx client handles, so calls on
    them (`client.get(url)`) are HTTP calls too."""
    names: set[str] = set()

    def _is_factory_call(value: ast.AST) -> bool:
        call = value.value if isinstance(value, ast.Await) else value
        return (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                and isinstance(call.func.value, ast.Name) and call.func.value.id == "self"
                and call.func.attr in client_factories)

    for node in ast.walk(method):
        if isinstance(node, ast.Assign) and _is_factory_call(node.value):
            names.update(t.id for t in node.targets if isinstance(t, ast.Name))
        elif (isinstance(node, ast.AnnAssign) and node.value is not None
              and _is_factory_call(node.value) and isinstance(node.target, ast.Name)):
            names.add(node.target.id)
    return frozenset(names)


def extract_client_routes(source_path: str, class_names: set[str],
                          base_prefixes: dict[str, str] = DEFAULT_BASE_PREFIXES,
                          request_helpers: set[str] = frozenset({"_request"}),
                          client_factories: frozenset[str] = frozenset({"_get_client"})):
    """Yield (class_name, method_name, verb, normalized_path, raw_path) for each HTTP call
    site in the named client classes.

    `client_factories` names self-methods that return the httpx client, so calls through a
    local handle (`client = await self._get_client(); await client.get(url)`) are resolved
    like `self._client.<verb>` calls."""
    tree = ast.parse(Path(source_path).read_text(encoding="utf-8"))
    out = []
    for cls in ast.walk(tree):
        if not isinstance(cls, ast.ClassDef) or cls.name not in class_names:
            continue
        for m in ast.walk(cls):
            if not isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            local_client_vars = _factory_bound_locals(m, frozenset(client_factories))
            for node in ast.walk(m):
                if isinstance(node, ast.Call):
                    hit = _http_call(node, base_prefixes, set(request_helpers), local_client_vars)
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
    source_marker, contract, from_service, to_service, [base_prefixes], [request_helpers],
    [client_factories], [to_service_marker]. Returns a summary dict."""
    nodes = graph["nodes"]
    links = graph.setdefault("links", graph.get("edges", []))
    node_ids = {n.get("id") for n in nodes}
    existing = {(e.get("source"), e.get("target"), e.get("relation")) for e in links}
    new_nodes: dict[str, dict] = {}
    edges_added = matched = unmatched = 0

    for spec in specs:
        if not Path(spec["contract"]).exists():
            continue  # target service publishes no contract -> nothing to join against
        routes = extract_client_routes(
            spec["client_source"], {spec["client_class"]},
            spec.get("base_prefixes", DEFAULT_BASE_PREFIXES),
            spec.get("request_helpers", frozenset({"_request"})),
            spec.get("client_factories", frozenset({"_get_client"})))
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
                    "verb": verb,
                    "path": op["path"],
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
    service_markers = {s["to_service"]: s["to_service_marker"]
                       for s in specs if s.get("to_service_marker")}
    handler_links = link_endpoints_to_handlers(graph, service_markers)
    return {"edges_added": edges_added, "endpoint_nodes_added": len(new_nodes),
            "routes_matched": matched, "routes_unmatched": unmatched,
            "handler_links": handler_links}


def _specs_from_manifest(manifest_path: str, root: str) -> list[dict]:
    """Resolve a manifest of client->service entries against a repo `root`. Each entry:
    {client_class, client_rel, to_service, [from_service], [source_marker], [base_prefixes],
     [request_helpers], [client_factories], [contract_rel], [to_service_marker]}. The contract
    defaults to `root/services/<to_service>/contract/openapi.json`; set `contract_rel` to point
    at a different layout (e.g. `shared-schema/<svc>.openapi.json`). `to_service_marker` sets the
    source-file substring used to find the target service's handler files."""
    rootp = Path(root)
    specs = []
    for s in json.loads(Path(manifest_path).read_text(encoding="utf-8")):
        contract = (str(rootp / s["contract_rel"]) if s.get("contract_rel")
                    else str(rootp / "services" / s["to_service"] / "contract" / "openapi.json"))
        specs.append({
            "client_source": str(rootp / s["client_rel"]),
            "client_class": s["client_class"],
            "source_marker": s.get("source_marker", s["client_rel"]),
            "contract": contract,
            "from_service": s.get("from_service"),
            "to_service": s["to_service"],
            "base_prefixes": s.get("base_prefixes", DEFAULT_BASE_PREFIXES),
            "request_helpers": set(s.get("request_helpers", ["_request"])),
            "client_factories": frozenset(s.get("client_factories", ["_get_client"])),
            "to_service_marker": s.get("to_service_marker"),
        })
    return specs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Synthesize cross-service calls_remote edges.")
    ap.add_argument("--graph", required=True, help="path to graph.json (augmented in place unless --out)")
    ap.add_argument("--out", help="write augmented graph here instead of in place")
    ap.add_argument("--manifest", help="JSON manifest of client->service specs (multi-client)")
    ap.add_argument("--root", help="repo root to resolve --manifest client_rel + contracts against")
    ap.add_argument("--client-source", help="single-client mode: the client source file")
    ap.add_argument("--client-class", default="DAGClient")
    ap.add_argument("--source-marker", help="substring of the client node source_file to scope to")
    ap.add_argument("--from-service", default=None)
    ap.add_argument("--contract", help="single-client mode: target service OpenAPI contract")
    ap.add_argument("--to-service", help="single-client mode: target service name")
    args = ap.parse_args(argv)

    if args.manifest:
        if not args.root:
            ap.error("--manifest requires --root")
        specs = _specs_from_manifest(args.manifest, args.root)
    else:
        if not (args.client_source and args.contract and args.to_service):
            ap.error("single-client mode needs --client-source, --contract, --to-service")
        specs = [{
            "client_source": args.client_source, "client_class": args.client_class,
            "source_marker": args.source_marker or "/".join(Path(args.client_source).parts[-3:]),
            "contract": args.contract, "from_service": args.from_service,
            "to_service": args.to_service,
        }]

    graph = json.loads(Path(args.graph).read_text(encoding="utf-8"))
    summary = add_cross_service_edges(graph, specs)
    out = Path(args.out or args.graph)
    out.write_text(json.dumps(graph), encoding="utf-8")
    print(f"cross-service: +{summary['edges_added']} calls_remote edges, "
          f"+{summary['endpoint_nodes_added']} endpoint nodes, "
          f"+{summary['handler_links']} handled_by (endpoint->handler) links "
          f"({summary['routes_matched']} matched / {summary['routes_unmatched']} unmatched routes) -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
