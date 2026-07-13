"""Shared-namespace resolution for Bluesky/IPython *profile collections*.

Opt-in post-extraction pass (sibling of the cross-service pass and the
per-language member-call resolvers). Off by default; enabled with the
``--profile-collection`` CLI flag or ``GRAPHIFY_PROFILE_COLLECTION=1``.

## Problem

A Bluesky beamline *profile collection* (NSLS-II PDF/XPD/HEX, and the wider
bluesky ecosystem) is a directory of **numbered startup scripts** —
``00-startup.py``, ``03-motors.py``, ``09-panda.py``, ``85-fly-plans.py`` — that
IPython executes *in order into one shared global namespace*. A device singleton
built in ``03-motors.py``::

    mono = HEXMonochromator("XF:27IDA-OP:1{Mono:DCLM-Ax:", name="mono")

is used, unqualified and **without any import**, by a plan in ``85-fly-plans.py``::

    yield from bps.mv(mono.energy, target)

Static per-file AST sees no edge here: the reference is a bare free name resolved
only at runtime by the shared IPython namespace. So every startup file comes out
of the base extractor as an island, and the graph that matters — *plan → device →
device-class*, across the numbered files — is missing.

## What this pass does

Purely additive, exactly like the cross-service pass — it emits **new** edges
between nodes that (mostly) already exist, and materializes the one node class the
base extractor omits (module-level *instances*). It touches no existing extraction
or resolver.

1. **Group** the ``.py`` files by directory, keeping only directories that look
   like a profile-collection startup dir (>= 2 files matching the numbered
   ``NN-name.py`` convention, or a ``startup``/``profile_*`` directory). Files in
   one group share a namespace; files in different groups do not.

2. **Materialize instance nodes.** A module-level assignment ``name = Klass(...)``
   is a device/config *object* the base extractor never records (it records the
   class ``Klass``, not the instance ``name``). We add an ``instance`` node for it
   and, when ``Klass`` is a class defined in the group, an ``instantiates`` edge
   ``name --instantiates--> Klass``.

3. **Link free references.** For every bare name used in one file but defined at
   module scope in *another* file of the same group, emit
   ``referencing_symbol --uses--> definition`` (``INFERRED``,
   ``provenance="shared_namespace"``). The referencing symbol is the enclosing
   top-level plan/function/class; module-scope references anchor on the file node.

Precision over recall (same philosophy as the member-call resolvers): a name
defined in two files of the group is ambiguous and skipped (no guess), and only
directories that clearly follow the numbered-startup convention are grouped, so
ordinary Python packages are never touched.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from graphify.extractors.base import _make_id, _LANGUAGE_BUILTIN_GLOBALS
from graphify.extractors.engine import (
    _python_local_bound_names,
    _python_module_bound_names,
    _python_param_names,
    _read_text,
)

# Numbered-startup filename convention: ``00-startup.py``, ``85-fly-plans.py``,
# ``970-load.py`` (also tolerate an underscore separator: ``81_xpd_map.py``).
_NUMBERED_STARTUP = re.compile(r"^\d{2,}[-_]")

# Directory names that are shared-namespace startup dirs by convention even
# when few files are numbered.
_STARTUP_DIR_NAMES = {"startup"}


def _looks_like_startup_dir(directory: Path, py_files: list[Path]) -> bool:
    """A directory is a shared-namespace group if it is a ``startup`` dir or has
    at least two numbered startup scripts (the IPython profile convention)."""
    if directory.name in _STARTUP_DIR_NAMES:
        return len(py_files) >= 2
    if directory.name.startswith("profile_"):
        return len(py_files) >= 2
    numbered = sum(1 for p in py_files if _NUMBERED_STARTUP.match(p.name))
    return numbered >= 2


def _parse(path: Path):
    try:
        import tree_sitter_python as tspython
        from tree_sitter import Language, Parser

        source = path.read_bytes()
        parser = Parser(Language(tspython.language()))
        return source, parser.parse(source).root_node
    except Exception:
        return None


def _source_location(node) -> str:
    return f"L{node.start_point[0] + 1}"


def _unwrap_definition(node):
    """A ``decorated_definition`` wraps the real function/class def."""
    if node.type == "decorated_definition":
        inner = node.child_by_field_name("definition")
        if inner is not None:
            return inner
        for c in node.children:
            if c.type in ("function_definition", "class_definition"):
                return c
    return node


def _callee_base_name(call_node, source: bytes) -> str | None:
    """Rightmost identifier of a call's function expression: ``Klass`` for
    ``Klass(...)`` and ``mod.sub.Klass`` -> ``Klass`` for ``mod.sub.Klass(...)``."""
    fn = call_node.child_by_field_name("function")
    if fn is None:
        return None
    if fn.type == "identifier":
        return _read_text(fn, source)
    if fn.type == "attribute":
        attr = fn.child_by_field_name("attribute")
        if attr is not None:
            return _read_text(attr, source)
    return None


def _imported_names(root, source: bytes) -> set[str]:
    """Names bound by ``import``/``from ... import`` statements in this module."""
    names: set[str] = set()

    def walk(n):
        for child in n.children:
            t = child.type
            if t in ("function_definition", "class_definition", "lambda"):
                continue  # imports inside a scope don't bind module names here
            if t == "import_statement":
                for c in child.children:
                    if c.type == "dotted_name":
                        # `import a.b` binds top-level `a`
                        first = next(
                            (g for g in c.children if g.type == "identifier"), None
                        )
                        if first is not None:
                            names.add(_read_text(first, source))
                    elif c.type == "aliased_import":
                        alias = c.child_by_field_name("alias")
                        if alias is not None:
                            names.add(_read_text(alias, source))
                        else:
                            dn = c.child_by_field_name("name")
                            if dn is not None and dn.type == "dotted_name":
                                first = next(
                                    (g for g in dn.children if g.type == "identifier"),
                                    None,
                                )
                                if first is not None:
                                    names.add(_read_text(first, source))
            elif t == "import_from_statement":
                past_import = False
                for c in child.children:
                    if c.type == "import":
                        past_import = True
                        continue
                    if not past_import:
                        continue
                    if c.type == "wildcard_import":
                        continue
                    if c.type == "dotted_name":
                        last = [g for g in c.children if g.type == "identifier"]
                        if last:
                            names.add(_read_text(last[-1], source))
                    elif c.type == "aliased_import":
                        alias = c.child_by_field_name("alias")
                        if alias is not None:
                            names.add(_read_text(alias, source))
                        else:
                            nm = c.child_by_field_name("name")
                            if nm is not None:
                                last = [
                                    g for g in nm.children if g.type == "identifier"
                                ]
                                if last:
                                    names.add(_read_text(last[-1], source))
            walk(child)

    walk(root)
    return names


def _module_defs(root, source: bytes):
    """Module-scope definitions: top-level functions, classes, and simple
    ``name = ...`` assignments. Returns three structures:

    - ``funcs``:   name -> None (a top-level function)
    - ``classes``: name -> None (a top-level class)
    - ``insts``:   name -> value_node (a module-level assignment RHS)

    Compound statements (``if``/``try``/``with``/``for``/``while``) at module
    scope are descended into so conditionally-created devices are found; function
    and class *bodies* are not (those bindings are local).
    """
    funcs: dict[str, None] = {}
    classes: dict[str, None] = {}
    insts: dict[str, object] = {}

    def record_assignment(assign):
        left = assign.child_by_field_name("left")
        right = assign.child_by_field_name("right")
        if left is None:
            return
        targets: list[str] = []
        if left.type == "identifier":
            targets.append(_read_text(left, source))
        elif left.type in ("pattern_list", "tuple_pattern"):
            for c in left.children:
                if c.type == "identifier":
                    targets.append(_read_text(c, source))
        for name in targets:
            if name.startswith("_"):
                continue
            insts.setdefault(name, right)

    def walk(n):
        for child in n.children:
            t = child.type
            real = _unwrap_definition(child)
            rt = real.type
            if rt == "function_definition":
                nm = real.child_by_field_name("name")
                if nm is not None:
                    funcs.setdefault(_read_text(nm, source), None)
                continue
            if rt == "class_definition":
                nm = real.child_by_field_name("name")
                if nm is not None:
                    classes.setdefault(_read_text(nm, source), None)
                continue
            if t == "expression_statement":
                for c in child.children:
                    if c.type == "assignment":
                        record_assignment(c)
                continue
            if t in (
                "if_statement",
                "try_statement",
                "with_statement",
                "for_statement",
                "while_statement",
                "else_clause",
                "elif_clause",
                "except_clause",
                "finally_clause",
                "block",
            ):
                walk(child)

    walk(root)
    return funcs, classes, insts


def _is_load_identifier(node) -> bool:
    """True if ``node`` is an identifier used as a value (a load), not the
    attribute-name / keyword-arg-name / definition-name / import part / an
    assignment or loop *target* (which binds the name rather than reading it)."""
    p = node.parent
    if p is None:
        return False
    pt = p.type
    if pt == "attribute" and node == p.child_by_field_name("attribute"):
        return False
    if pt == "keyword_argument" and node == p.child_by_field_name("name"):
        return False
    if pt in ("function_definition", "class_definition") and node == p.child_by_field_name("name"):
        return False
    if pt in (
        "import_statement",
        "import_from_statement",
        "aliased_import",
        "dotted_name",
        "wildcard_import",
        "global_statement",
        "nonlocal_statement",
        "keyword_pattern",
    ):
        return False
    if _is_binding_target(node):
        return False
    return True


def _is_binding_target(node) -> bool:
    """True if ``node`` is the *target* of an assignment or loop — the LHS of
    ``x = ...`` / ``x: T = ...`` / ``x += ...``, a ``for x in`` target, or a name
    inside a destructuring pattern on those. Such an identifier binds a name (a
    module- or class-level attribute) rather than referencing one, so it must not
    be read as a free reference (e.g. ``Enum`` members ``edxd = "edxd"``)."""
    cur = node
    p = cur.parent
    while p is not None and p.type in ("pattern_list", "tuple_pattern", "list_pattern"):
        cur = p
        p = cur.parent
    if p is None:
        return False
    if p.type in ("assignment", "augmented_assignment", "for_statement", "for_in_clause"):
        return cur == p.child_by_field_name("left")
    return False


def _collect_refs(root, source, local_defs, group_names, out_refs):
    """Append ``(enclosing_symbol_name | None, referenced_name)`` for every free
    reference in this module to a name that is *not* defined/imported in this file
    but *is* defined at module scope somewhere in the group. ``None`` for the
    enclosing name means the reference is at module scope (anchor on the file
    node). Enclosing name is the *top-level* plan/function/class the reference sits
    inside — the caller maps it to the real node id."""

    def visit(node, toplevel_name, locals_set):
        t = node.type
        if t == "function_definition":
            name_node = node.child_by_field_name("name")
            fname = _read_text(name_node, source) if name_node is not None else None
            new_top = toplevel_name if toplevel_name is not None else fname
            new_locals = (
                locals_set
                | _python_param_names(node.child_by_field_name("parameters"), source)
                | _python_local_bound_names(node, source)
            )
            for c in node.children:
                if name_node is not None and c == name_node:
                    continue
                visit(c, new_top, new_locals)
            return
        if t == "class_definition":
            name_node = node.child_by_field_name("name")
            cname = _read_text(name_node, source) if name_node is not None else None
            new_top = toplevel_name if toplevel_name is not None else cname
            for c in node.children:
                if name_node is not None and c == name_node:
                    continue
                visit(c, new_top, locals_set)
            return
        if t == "lambda":
            new_locals = locals_set | _python_param_names(
                node.child_by_field_name("parameters"), source
            )
            body = node.child_by_field_name("body")
            if body is not None:
                visit(body, toplevel_name, new_locals)
            return
        if t in ("import_statement", "import_from_statement"):
            return
        if t == "identifier":
            name = _read_text(node, source)
            if (
                name in group_names
                and name not in locals_set
                and name not in local_defs
                and name not in _LANGUAGE_BUILTIN_GLOBALS
                and _is_load_identifier(node)
            ):
                out_refs.append((toplevel_name, name))
            return
        for c in node.children:
            visit(c, toplevel_name, locals_set)

    for c in root.children:
        visit(c, None, frozenset())


def _build_symbol_index(all_nodes, files):
    """From the assembled node list, map each startup file to the real node ids of
    its file node and its top-level function/class symbols. Robust to whatever id
    form the extractor produced (absolute or repo-relative), because it reads ids
    off the nodes rather than recomputing them.

    Returns ``(file_node_id, sym_id, id_prefix)``:
      - ``file_node_id[str(p)]`` -> file node id
      - ``sym_id[(str(p), name)]`` -> top-level function/class node id
      - ``id_prefix[str(p)]`` -> the shared id prefix for that file's symbols
        (used to mint instance-node ids in the same form)
    """
    import re

    file_paths = {str(p) for p in files}
    by_file: dict[str, list[dict]] = {}
    for n in all_nodes:
        sf = n.get("source_file")
        if sf in file_paths:
            by_file.setdefault(sf, []).append(n)

    file_node_id: dict[str, str] = {}
    sym_id: dict[tuple[str, str], str] = {}
    id_prefix: dict[str, str] = {}
    ident = re.compile(r"^[A-Za-z_]\w*$")

    for p in files:
        sfp = str(p)
        base = p.name
        for n in by_file.get(sfp, []):
            label = n.get("label") or ""
            nid = n.get("id")
            if not nid:
                continue
            if label == base:
                file_node_id[sfp] = nid
                # Symbol prefix: file ids carry a trailing "_py"; drop it.
                id_prefix[sfp] = nid[:-3] if nid.endswith("_py") else nid
                continue
            # Top-level function label is "name()"; class label is a bare
            # identifier. Methods ("​.name()") and rationale/other nodes are
            # excluded by these patterns.
            if label.endswith("()") and not label.startswith("."):
                inner = label[:-2]
                if ident.match(inner):
                    sym_id.setdefault((sfp, inner), nid)
            elif ident.match(label):
                sym_id.setdefault((sfp, label), nid)
    return file_node_id, sym_id, id_prefix


def resolve_shared_namespace(paths, all_nodes, all_edges) -> int:
    """Add instance nodes and cross-file ``uses``/``instantiates`` edges for
    profile-collection startup groups. Mutates ``all_nodes`` and ``all_edges`` in
    place; returns the number of edges added. No-op when no directory looks like a
    startup group."""
    py_paths = [Path(p) for p in paths if str(p).endswith(".py")]
    if not py_paths:
        return 0

    # Group by parent directory, keep only startup-looking groups.
    by_dir: dict[Path, list[Path]] = {}
    for p in py_paths:
        by_dir.setdefault(p.parent, []).append(p)
    groups = [
        files for d, files in by_dir.items() if _looks_like_startup_dir(d, files)
    ]
    if not groups:
        return 0

    existing_ids = {n.get("id") for n in all_nodes}
    existing_edge_keys = {
        (e.get("source"), e.get("target"), e.get("relation")) for e in all_edges
    }
    added_edges = 0

    for files in groups:
        # Parse each file once.
        parsed: dict[Path, tuple[bytes, object]] = {}
        for p in files:
            res = _parse(p)
            if res is not None:
                parsed[p] = res
        if len(parsed) < 2:
            continue

        # --- Definition tables across the whole group ---------------------------
        # name -> list of (path, kind, value_node) ; kind in func/class/instance
        defs: dict[str, list[tuple[Path, str, object]]] = {}
        per_file_local_defs: dict[Path, set[str]] = {}
        for p, (source, root) in parsed.items():
            funcs, classes, insts = _module_defs(root, source)
            imported = _imported_names(root, source)
            module_bound = _python_module_bound_names(root, source)
            per_file_local_defs[p] = (
                set(funcs) | set(classes) | set(insts) | imported | module_bound
            )
            for nm in funcs:
                defs.setdefault(nm, []).append((p, "function", None))
            for nm in classes:
                defs.setdefault(nm, []).append((p, "class", None))
            for nm, val in insts.items():
                defs.setdefault(nm, []).append((p, "instance", val))

        # A name is resolvable only if defined in exactly one file with one kind.
        resolvable: dict[str, tuple[Path, str, object]] = {}
        for nm, entries in defs.items():
            files_for = {e[0] for e in entries}
            kinds_for = {e[1] for e in entries}
            if len(files_for) == 1 and len(kinds_for) == 1:
                resolvable[nm] = entries[0]
        group_names = set(resolvable)
        group_class_names = {
            nm for nm, (_, kind, _) in resolvable.items() if kind == "class"
        }

        # Real node ids for this group's files/symbols (robust to id form).
        file_node_id, sym_id, id_prefix = _build_symbol_index(all_nodes, list(parsed))

        # --- Collect cross-file free references --------------------------------
        # (enclosing_symbol_name | None, name, referencing_path)
        raw_refs: list[tuple[str | None, str, Path]] = []
        for p, (source, root) in parsed.items():
            local_defs = per_file_local_defs[p]
            # Only names defined in *another* file are candidates for linking.
            candidates = {nm for nm in group_names if resolvable[nm][0] != p}
            if not candidates:
                continue
            file_refs: list[tuple[str | None, str]] = []
            _collect_refs(root, source, local_defs, candidates, file_refs)
            for top_name, nm in file_refs:
                raw_refs.append((top_name, nm, p))

        cross_referenced = {nm for _, nm, _ in raw_refs}

        # --- Materialize instance nodes ----------------------------------------
        # An instance node is created when the name is referenced cross-file, or
        # when its RHS constructs a class defined in the group (device-from-class).
        instance_id: dict[str, str] = {}
        for nm, (p, kind, val) in resolvable.items():
            if kind != "instance":
                continue
            constructs_group_class = False
            callee = None
            if val is not None and val.type == "call":
                source = parsed[p][0]
                callee = _callee_base_name(val, source)
                constructs_group_class = callee in group_class_names
            if nm not in cross_referenced and not constructs_group_class:
                continue
            prefix = id_prefix.get(str(p))
            if not prefix:
                continue  # no file node found — can't mint a matching id
            nid = _make_id(prefix, nm)
            if nid in existing_ids:
                # Collides with a same-named class/func in this file (e.g. the
                # class `EDXD` vs its instance `edxd`): keep the instance distinct.
                nid = _make_id(prefix, nm, "obj")
            if nid in existing_ids:
                instance_id[nm] = nid
                continue
            loc = _source_location(val) if val is not None else "L1"
            all_nodes.append(
                {
                    "id": nid,
                    "label": nm,
                    "file_type": "code",
                    "source_file": str(p),
                    "source_location": loc,
                    "symbol_kind": "instance",
                    "provenance": "shared_namespace",
                    "_origin": "ast",
                }
            )
            existing_ids.add(nid)
            instance_id[nm] = nid

            # instance --instantiates--> class (when the class is in the group)
            if constructs_group_class:
                cls_path = resolvable[callee][0]
                cls_id = sym_id.get((str(cls_path), callee))
                key = (nid, cls_id, "instantiates")
                if cls_id and key not in existing_edge_keys:
                    all_edges.append(
                        {
                            "source": nid,
                            "target": cls_id,
                            "relation": "instantiates",
                            "context": "instantiation",
                            "confidence": "INFERRED",
                            "provenance": "shared_namespace",
                            "source_file": str(p),
                            "source_location": loc,
                            "weight": 1.0,
                        }
                    )
                    existing_edge_keys.add(key)
                    added_edges += 1

        # --- Emit uses edges ----------------------------------------------------
        for top_name, nm, p in raw_refs:
            entry = resolvable.get(nm)
            if entry is None:
                continue
            def_path, kind, _ = entry
            # Resolve the referencing (source) node: the enclosing top-level
            # symbol, or the file node for a module-scope reference.
            if top_name is None:
                src_id = file_node_id.get(str(p))
            else:
                src_id = sym_id.get((str(p), top_name)) or file_node_id.get(str(p))
            # Resolve the target definition node.
            if kind == "instance":
                tgt_id = instance_id.get(nm)
            else:
                tgt_id = sym_id.get((str(def_path), nm))
            if not src_id or not tgt_id or tgt_id not in existing_ids:
                continue
            if src_id == tgt_id:
                continue
            key = (src_id, tgt_id, "uses")
            if key in existing_edge_keys:
                continue
            all_edges.append(
                {
                    "source": src_id,
                    "target": tgt_id,
                    "relation": "uses",
                    "context": "shared_namespace",
                    "confidence": "INFERRED",
                    "provenance": "shared_namespace",
                    "source_file": str(p),
                    "weight": 1.0,
                }
            )
            existing_edge_keys.add(key)
            added_edges += 1

    return added_edges


def is_enabled() -> bool:
    val = os.environ.get("GRAPHIFY_PROFILE_COLLECTION", "")
    return val.strip().lower() not in ("", "0", "false", "no")
