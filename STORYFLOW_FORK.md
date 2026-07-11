# StoryFlow fork of graphify — why we forked & what we're improving

This is the StoryFlow fork of [graphify](https://github.com/Graphify-Labs/graphify) (`sligara7/graphify`).
We adopted graphify as the **code-intelligence layer for the StoryFlow fleet's Boss sessions** — a live
"understand the codebase + how modules relate" instrument, queried via its MCP server, so a Boss asks
the graph instead of grepping `../storyflow`.

Owning the fork lets us fix graphify's gaps as we hit them and **PR the general ones back upstream**
(keeping only the StoryFlow-specific bits proprietary).

- **origin** → `https://github.com/sligara7/graphify.git` (this fork)
- **upstream** → `https://github.com/Graphify-Labs/graphify.git`

## Who uses it (target operators)

- **api-boss** — PROTOCOL.md functional lens: *backend architecture / efficiency / scalability across
  ALL services*. graphify over `services/` + `libs/` gives a live god-node / coupling / blast-radius
  view — a continuous version of the hand-built `SERVICES_REVIEW.md` / `REFACTOR_BACKLOG.md`. **Adopted.**
- **sb-boss** — the shared frontend chassis owner (PROTOCOL.md:285). A frontend health/coupling lens
  over `frontends/app` is the parallel duty — **blocked** until the Svelte gap below is fixed.

## Dev loop

```bash
# editable install into the trial venv (py3.14; pip is module-only there)
/home/ajs/graphify-trial/.venv/bin/python -m pip install -e /home/ajs/projects/graphify pytest
/home/ajs/graphify-trial/.venv/bin/graphify --version         # 0.9.13, editable
cd /home/ajs/projects/graphify && /home/ajs/graphify-trial/.venv/bin/python -m pytest -q   # 139 test files
```

Branch per fix; PR the upstream-able ones. Regression baselines (preserved trial indexes) below.

## Evidence base — trials on the StoryFlow codebase (2026-07-11)

| Surface | Target | Result |
|---|---|---|
| Python | `generation_plus` (161k LOC, 667 files) | ✅ 27s index, ~100% parsed, 10.3k nodes / 21.9k edges. Strong `affected`/god-nodes. **Gap: instance-method callers missed** (`explain integrate_fragment` found the def but 0 of 13 callers). |
| Rust | `embeddings-rs` (579 LOC) | ✅ first-class grammar+extractor, 7/7 structs, 17/17 fns, 0 errors. **Instance-method calls resolve** (unlike Python). Gaps: partial `use` graph, `path` polluted, single-file only. |
| Svelte | `frontends/app` (415 `.svelte` / 120k LOC) | ⛔ **not usable.** No Svelte grammar; 63% of `.svelte` files yield 0 symbols; `$lib` alias imports strand ~53% of edges → blast-radius lies. |

Compared against GitNexus (npm): more accurate method-level calls but **13.5 min index (vs 27s), crash-prone
parallelism, no true incremental** → wrong fit for a per-PR-changing codebase. graphify + fork wins.

## Improvement backlog (ranked)

### 1. Python instance-method receiver resolution  ·  upstream-able  ·  medium
**Problem:** calls through an instance — `self._dag.integrate_fragment(...)`, `dag_client.integrate_fragment(...)`
— aren't bound to the receiver's class, so method-level caller/callee is largely absent for Python.
**Evidence:** `explain integrate_fragment` on `generation_plus` returned the definition
(`src/clients/dag_client.py:2053`) but **none of the 13 real call sites** (`notes_orchestration.py`,
`fragment_pipeline.py`, `profiler.py:166`, …).
**Why it's tractable:** the **Rust** extractor already resolves receiver method calls correctly
(`state.embed()` → bound to `AppState`). Port the approach to the Python extractor: infer the receiver
type from local assignments / annotations / constructor calls, then bind `recv.method()` edges.
**Where:** the Python extractor + call-resolution pass. **Regression test:** the 13 `integrate_fragment`
callers must appear (baseline index at `/home/ajs/graphify-trial/`).

### 2. `--out` must not write cache into the indexed tree  ·  upstream-able  ·  small
**Problem:** even with `--out <dir>`, `extract`/`update` drop a `graphify-out/cache/` dir **inside the
indexed source tree**, so indexing a repo you must not touch requires copying it first.
**Fix:** honor `--out` fully — all generated state (incl. the SHA cache) under the out dir.
**Why it matters:** removes the copy-first dance and makes the git-hook / CI "re-index on merge to main"
flow non-invasive on the live repo.

### 3. `path` should ignore file-`contains` edges  ·  upstream-able  ·  small
**Problem:** `path A B` routes through a file node's "contains-everything" edges, returning trivial
2-hop detours instead of the real call chain (bad in single-file crates especially).
**Evidence:** `path handle_embed plan_subbatches` (embeddings-rs) returned
`handle_embed <-contains- main.rs -contains-> plan_subbatches` instead of the real
`handle_embed → .embed() → embed_prefixed → plan_subbatches`.
**Fix:** exclude (or down-weight) structural `contains` edges from shortest-path over call/data flow.

### 4. Cross-service HTTP/UDS edge inference  ·  STORYFLOW MOAT  ·  large
**Problem:** the defining structure of StoryFlow — 7 services + gateway talking over HTTP/UDS — is
**invisible** to every static tool (graphify AND GitNexus). `integrate_fragment`'s "callees" show
`set_token`/`_headers`, never the network hop to `dynograph`.
**Fix (ours):** teach the extractor to recognize the `DAGClient`/httpx call patterns + the per-service
OpenAPI contracts and synthesize `service → service` edges (client method → remote route → handler).
**Payoff:** gives api-boss the cross-service topology that currently lives only in CLAUDE.md by hand —
makes our graphify strictly better than any tool *for this codebase*. Likely too StoryFlow-specific to
upstream; keep it behind a plugin/flag.
**Design:** full plan in `STORYFLOW_CROSS_SERVICE_DESIGN.md` (contract-anchored join; additive
`--cross-service` pass; Phase 1 = `DAGClient → dynograph`).

### 5. Svelte support  ·  upstream-able  ·  large  ·  UNBLOCKS the sb-boss FE lens
**Problem:** no Svelte grammar. `.svelte` files are fed to the JS grammar → ERROR node; symbols survive
only by error-recovery accident (63% of files → 0 symbols, arbitrarily). Template layer (component
composition) is entirely invisible.
**Plus:** SvelteKit `$lib`/`$app` alias imports strand ~53% of import edges on phantom stub nodes, so
`affected` on real files under-reports (e.g. `auth.ts`: 2 importers shown vs 42 real).
**Fix:** (a) a real Svelte extractor — integrate `tree-sitter-svelte`, or reliably slice the
`<script lang="ts">` block and parse it with the TS grammar, and model components + template `<Foo/>`
usage as nodes/edges; (b) resolve `$lib`/`$app` aliases in the extraction pipeline (graphify's
standalone resolver already maps `$lib/... → file`, but the pipeline doesn't apply it).
**Both are load-bearing** before graphify can be a trustworthy frontend lens.

**5.x — TS object-literal method properties aren't indexed (logged 2026-07-11):** methods defined as
properties of an exported object literal (`export const api = { doThing: (…) => … }` — the dominant
API-layer idiom in the target codebase) are extracted neither as callable nodes nor as call-sites, so
`affected`/`explain` return "No unique node match" for exactly the "who calls this API method" query a
repoint lane needs — on plain `.ts` that parses fine. Fix: extractor emits object-literal properties
(incl. arrow-function values) as function nodes scoped to their exported object.
**5.y — same-name resolver collapse prefers test files (same log entry):** a bare method-name query
resolved onto the one node named after a `*.test.ts` file and missed every production caller. Fix: on
same-name collision, list candidates and rank non-test definitions above `*.test.*`/`*.spec.*`.
Concrete failing cases + ground truth: the private improvement log (dev_storyflow), entry 3.

### 6. Rust multi-file / macro validation + import completeness  ·  upstream-able  ·  medium
**Problem:** the Rust trial was a single 534-line file. Real backend crates (`dynograph` 53k LOC,
`gateway`) are multi-file, macro-heavy (axum handlers, serde/utoipa derives), cross-module. Unproven:
cross-file call/type resolution, `impl`/`mod`/`macro_rules!` nodes. Also the `use` import graph was
partial (3 of ~15 symbols as true import edges).
**Next step:** trial on `gateway` (2.7k LOC, multi-file) then `dynograph`; fix import completeness +
`impl`/macro handling as gaps surface.

## Regression baselines (preserved trial indexes — do not delete)

| Baseline | Path | Use |
|---|---|---|
| Python (`generation_plus`) | `/home/ajs/graphify-trial/graphify-out/graph.json` | verify item 1 (callers appear), general Python |
| Rust (`embeddings-rs`) | `/home/ajs/graphify-rust-trial/out/graphify-out/graph.json` | verify Rust items 3, 6 |
| Svelte (`frontends/app`) | `/home/ajs/graphify-fe-trial/out/graphify-out/graph.json` | verify item 5 (Svelte + `$lib`) |
