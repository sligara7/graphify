# Design: cross-service edge synthesis (StoryFlow fork — backlog item 4, the moat)

**Status:** DESIGN / scoping (2026-07-11). Not yet implemented. This is the plan for the highest-value
fork item: making service→service calls visible in the graph.

## Problem

graphify resolves calls *within* a service (static AST). But StoryFlow is 7 services + a gateway that
talk over **HTTP/UDS at runtime** — `gen_plus`'s `DAGClient.integrate_fragment()` does
`self._client.post("/api/v2/story/…")`, and the real handler lives in the `dynograph` process. No static
tool sees that hop, so the graph shows each service as an island. For api-boss's "architecture across ALL
services" lens, the cross-service topology is exactly the missing piece (today it lives only in CLAUDE.md
by hand). Both graphify and GitNexus have this blind spot; owning the fork lets us close it.

## Goal

In a **multi-service** graph (the backend index already indexes all 5 Python services + libs into one
graph), synthesize edges:

```
gen_plus:DAGClient.integrate_fragment()  --calls_remote-->  dynograph:<handler for POST /api/v2/story/.../fragments>
```

Non-goal: runtime tracing. This is a **static, contract-anchored join** — precision over recall, same
philosophy as the member-call resolvers.

## Why this won't break graphify

Purely additive, exactly like the instance-method fix:
- A **new post-extraction pass** (sibling of `_resolve_*_member_calls` in `extract.py`), run over the
  assembled multi-file graph after id-disambiguation.
- Emits **new** edges (`relation: "calls_remote"`, `confidence: "INFERRED"`, `provenance: "cross_service"`)
  between nodes that **already exist**. Touches no existing extraction, resolver, or edge.
- **Opt-in behind a flag** (`--cross-service` / config), off by default — so upstream/other users are
  unaffected and it can't regress intra-service graphs.
- **Proprietary:** it leans on StoryFlow's `*Client` pattern + per-service OpenAPI contracts, so it is
  too domain-specific to upstream. It stays a fork-only pass. That's the point — it's the differentiator.

## The join: OpenAPI contracts as the source of truth

Every service publishes `services/<svc>/contract/openapi.json`. That is the bridge between "client calls
path X" and "handler Y serves path X." Three parts:

### 1. Server side — build `(verb, normalized_path) → handler_node`
For each service contract:
- Walk `paths.<path>.<method>` → get `operationId` (FastAPI defaults it to the route function name, often
  `<name>_<path>_<verb>` or an explicit `operation_id`).
- Map the operation to a **graph node**: match the handler function by name + owning service `source_file`
  (the route function is already a node). Fallback: match the contract path to the `@router.<verb>(path)`
  decorator site in the source (a decorator-path index) when the operationId is ambiguous.
- Key by `(verb, normalized_path)`.

### 2. Client side — extract `(verb, path)` from client call sites
For each method of a client class (identify by name pattern `*Client` and/or by detecting `httpx`/
`requests`/`self._client.<verb>(...)` calls in the body):
- Find the HTTP call (`self._client.post(...)`, `await self._client.request("POST", ...)`).
- Recover the **path argument**: literal string, f-string (`f"/api/v2/story/{story_id}/fragments"`),
  or concatenation with a base-url/const. Extract the path template, dropping the interpolated vars.
- Yield `(client_method_node, verb, path_template)`.

### 3. Match + emit
- **Normalize** both sides before matching: strip the gateway prefix (`/svc/<name>/`) — though note the
  `DAGClient → dynograph` hop is **direct** (`DAG_SERVICE_URL`, not via gateway), so most spine calls need
  no prefix stripping; collapse path params to a placeholder so `{id}` ≡ `{story_id}` ≡ `{}`; drop trailing
  slashes; lowercase the verb.
- On a unique `(verb, normalized_path)` match, emit `client_method --calls_remote--> handler`, with
  metadata `{verb, path, from_service, to_service}`. Ambiguous match (path served by >1 handler after
  normalization) → skip (god-node guard analog: no guess).

## Design decisions (options)

| Question | Options | Lean |
|---|---|---|
| Server route source | **A)** OpenAPI contract · B) `@router` decorator scan of source | **A** (contract = truth; B as fallback for operationId→node) |
| Client path source | Call-site AST extraction of the path arg | required |
| Client identification | `*Client` class-name pattern · httpx-call detection | both (pattern first, detection as widener) |
| Edge relation | `calls_remote` (new) · reuse `calls` | **`calls_remote`** — keep intra/inter distinct for precise queries; affected/blast-radius includes both |
| Path templating | collapse `{...}` params to a single placeholder | required (client `{story_id}` vs contract `{id}`) |
| Gateway prefix | strip `/svc/<svc>/` when present | needed for gateway-routed clients; DAGClient→dynograph is direct |

## Phasing (ship value early, like the member-call fix)

- **Phase 1 — the spine:** `DAGClient → dynograph` only. Highest value (it's the dominant hub — 616-dep
  blast-radius). Proves the contract-join end-to-end on one client + one contract.
- **Phase 2 — the other clients:** `MediaServiceClient`, `session_live`, `discord_bot`, `auth` calls; and
  gateway `UPSTREAM_*` fan-out (Caddy → gateway → service is config, not code — may seed edges from
  gateway env/routing rather than a client).
- **Phase 3 — generalize** the client-detection + path-extraction; consider Rust (axum routes on the
  dynograph server side, once Rust call resolution lands — item 6).

## Risks / edge cases

- **Dynamic paths** — path built from variables/loops/dispatch tables. Extract the template when the
  literal skeleton is present; skip when fully dynamic (no guess).
- **operationId → node mapping** — FastAPI's default operationId munges the name; prefer matching the
  decorator-path site to the function node over string-munging the operationId.
- **Verb collisions** — same path, different verbs → key includes the verb.
- **UDS vs HTTP** — same routes over a different transport; the contract path is identical, so the join is
  transport-agnostic (good).
- **Multiple services expose the same path** — normalized collision → skip (precision).
- **Contract staleness** — a contract lagging the code yields a miss, not a wrong edge (fail-safe).

## Testing

Fixture: two mini-service dirs (`client_svc/` with a `FooClient.do()` calling `post("/api/v2/things/{id}")`,
`server_svc/` with a handler `handle_things()` + a tiny `contract/openapi.json` mapping
`POST /api/v2/things/{id} → handle_things`). Index both into one graph with `--cross-service`; assert the
`FooClient.do --calls_remote--> handle_things` edge exists, and a negative (a decoy path → no edge).

## Prerequisite (already satisfied)

Cross-service edges only appear when multiple services are indexed into **one** graph. The api-boss backend
index (`/home/ajs/graphify-backend/`) already does this — so the nodes are present; this pass only adds the
edges. See `STORYFLOW_FORK.md` item 4 and the runbook `dev_storyflow/docs/graphify_code_intelligence.md`.
