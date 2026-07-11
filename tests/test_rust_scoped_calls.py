"""Rust module-qualified call resolution (F6.1).

`module::fn()` / `crate::module::fn()` calls (the orchestrator idiom — main.rs wiring modules) must
resolve to the target function, scoped to the module's file. Before this they were dropped from
cross-file resolution (#908 excluded bare last-segment matches); we now bind only when the fn lives
in the named module's file, so `std::...::new` still never binds.
"""
from __future__ import annotations

import os
from pathlib import Path

from graphify.extract import extract


def _calls(tmp_path, files: dict[str, str]):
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
    calls = {(e["source"], e["target"]) for e in r["edges"] if e["relation"] == "calls"}
    return calls, r


def _find(r, label, id_contains):
    return next(n["id"] for n in r["nodes"]
               if n["label"] == label and id_contains in n["id"])


def test_module_qualified_call_resolves_cross_file(tmp_path):
    calls, r = _calls(tmp_path, {
        "src/rate_limit.rs": "pub fn check_rate_limit() -> bool { true }\n",
        "src/main.rs": (
            "mod rate_limit;\n"
            "fn request_filter() -> bool {\n"
            "    rate_limit::check_rate_limit()\n"
            "}\n"
        ),
    })
    caller = _find(r, "request_filter()", "main")
    target = _find(r, "check_rate_limit()", "rate_limit")
    assert (caller, target) in calls, "module::fn() must resolve to the fn in that module's file"


def test_crate_qualified_call_resolves(tmp_path):
    calls, r = _calls(tmp_path, {
        "src/config.rs": "pub fn rate_limit_for_prefix() -> u32 { 1 }\n",
        "src/rate_limit.rs": (
            "fn check() -> u32 {\n"
            "    crate::config::rate_limit_for_prefix()\n"
            "}\n"
        ),
    })
    caller = _find(r, "check()", "rate_limit")
    target = _find(r, "rate_limit_for_prefix()", "config")
    assert (caller, target) in calls, "crate::module::fn() must resolve"


def test_external_path_call_does_not_bind(tmp_path):
    # `helpers::new()` where no `new` lives in a `helpers` file -> no edge (no bare-name false match).
    calls, r = _calls(tmp_path, {
        "src/other.rs": "pub fn new() -> u32 { 0 }\n",   # `new` in `other`, not `helpers`
        "src/main.rs": (
            "fn go() -> u32 {\n"
            "    helpers::new()\n"
            "}\n"
        ),
    })
    caller = _find(r, "go()", "main")
    other_new = _find(r, "new()", "other")
    assert (caller, other_new) not in calls, "must not bind a scoped call to a fn in the wrong module"
