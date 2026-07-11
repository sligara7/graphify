"""Svelte SFC extraction (item 5): parse the <script> block + resolve SvelteKit `$lib`.

Before this, `.svelte` files were fed whole to the JS grammar → a top-level ERROR node swallowed the
script (~63% of files yielded ZERO symbols), and `$lib` imports stranded on phantom stub nodes so
blast-radius under-reported. Now the template is masked (script parsed as TS) and `$lib` resolves to
`<project>/src/lib`.
"""
from __future__ import annotations

import os
from pathlib import Path

from graphify.extract import extract


def _extract(tmp_path, files: dict[str, str]):
    for name, body in files.items():
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(body)
    old = os.getcwd()
    try:
        os.chdir(tmp_path)
        r = extract([Path(n) for n in files], cache_root=tmp_path / ".cache")
    finally:
        os.chdir(old)
    return r


def test_script_block_symbols_extracted(tmp_path):
    # A script-rich component (with TS type annotations + markup) must yield its functions —
    # not get swallowed by the HTML markup's ERROR node.
    r = _extract(tmp_path, {
        "src/routes/Page.svelte": (
            '<script lang="ts">\n'
            "  let count: number = 0;\n"
            "  function increment(): void { count += 1; }\n"
            "  function reset(): void { count = 0; }\n"
            "</script>\n"
            "<button on:click={increment}>{count}</button>\n"
            "<button on:click={reset}>reset</button>\n"
        ),
    })
    labels = {n["label"] for n in r["nodes"] if (n.get("source_file") or "").endswith("Page.svelte")}
    assert any("increment" in l for l in labels), "script-block functions must be extracted"
    assert any("reset" in l for l in labels)


def test_sveltekit_lib_import_resolves(tmp_path):
    # `$lib/util` must resolve to <project>/src/lib/util.ts, not a phantom `$lib` stub, so the
    # importer edge lands on the real file (blast-radius).
    r = _extract(tmp_path, {
        "src/lib/util.ts": "export function bar(): number { return 1; }\n",
        "src/routes/Page.svelte": (
            '<script lang="ts">\n'
            "  import { bar } from '$lib/util';\n"
            "  function foo(): number { return bar(); }\n"
            "</script>\n"
            "<div>{foo()}</div>\n"
        ),
    })
    nodes = {n["id"]: n for n in r["nodes"]}
    util = next((n for n in r["nodes"] if (n.get("source_file") or "").endswith("lib/util.ts")), None)
    assert util is not None
    page_ids = {n["id"] for n in r["nodes"] if (n.get("source_file") or "").endswith("Page.svelte")}
    imports_to_util = [e for e in r["edges"]
                       if e.get("relation") in ("imports", "imports_from")
                       and e["target"] == util["id"] and e["source"] in page_ids]
    assert imports_to_util, "$lib/util must resolve to the real src/lib/util.ts node (for blast-radius)"
