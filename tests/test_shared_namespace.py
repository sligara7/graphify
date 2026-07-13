"""Tests for the opt-in shared-namespace resolver (profile collections).

The resolver links Bluesky/IPython *profile collection* startup scripts —
numbered files that execute into one shared IPython global namespace, so a device
built in one file is used, unqualified and un-imported, by a plan in another.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from graphify.extract import extract


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _labels(result: dict) -> dict:
    return {n["id"]: n.get("label") for n in result["nodes"]}


def _label_edges(result: dict, relation: str | None = None) -> set:
    lbl = _labels(result)
    out = set()
    for e in result["edges"]:
        if relation is not None and e.get("relation") != relation:
            continue
        out.add((lbl.get(e["source"], e["source"]), lbl.get(e["target"], e["target"]), e["relation"]))
    return out


def _has_label(result: dict, label: str) -> bool:
    return any(n.get("label") == label for n in result["nodes"])


@pytest.fixture
def profile_on(monkeypatch):
    monkeypatch.setenv("GRAPHIFY_PROFILE_COLLECTION", "1")


def _startup_fixture(root: Path) -> list[Path]:
    """A minimal three-file startup group mimicking a beamline profile."""
    motors = _write(
        root / "startup" / "03-motors.py",
        "from ophyd import EpicsMotor\n\n"
        "class Monochromator(EpicsMotor):\n"
        "    pass\n\n"
        "mono = Monochromator('XF:MONO', name='mono')\n"
        "sample_stage = EpicsMotor('XF:SMPL', name='sample_stage')\n\n"
        "def open_shutter():\n"
        "    return True\n",
    )
    plans = _write(
        root / "startup" / "85-plans.py",
        "from bluesky.plan_stubs import mv\n\n"
        "def align():\n"
        "    open_shutter()\n"
        "    yield from mv(mono, 5.0)\n"
        "    yield from mv(sample_stage, 1.0)\n",
    )
    startup = _write(
        root / "startup" / "00-startup.py",
        "import bluesky\n\nRE = bluesky.RunEngine({})\n",
    )
    return [motors, plans, startup]


def test_plan_uses_device_defined_in_another_startup_file(tmp_path, profile_on):
    paths = _startup_fixture(tmp_path)
    result = extract(paths, cache_root=tmp_path)

    # Instance nodes the base extractor omits are materialized.
    assert _has_label(result, "mono")
    assert _has_label(result, "sample_stage")

    uses = _label_edges(result, "uses")
    # The plan `align()` references the `mono` and `sample_stage` devices built in
    # the motors file, and the `open_shutter()` function — all cross-file.
    assert ("align()", "mono", "uses") in uses
    assert ("align()", "sample_stage", "uses") in uses
    assert ("align()", "open_shutter()", "uses") in uses


def test_instance_instantiates_group_class(tmp_path, profile_on):
    paths = _startup_fixture(tmp_path)
    result = extract(paths, cache_root=tmp_path)

    inst = _label_edges(result, "instantiates")
    # `mono = Monochromator(...)` where Monochromator is a class in the group.
    assert ("mono", "Monochromator", "instantiates") in inst


def test_shared_namespace_edges_carry_inferred_provenance(tmp_path, profile_on):
    paths = _startup_fixture(tmp_path)
    result = extract(paths, cache_root=tmp_path)
    sn = [e for e in result["edges"] if e.get("provenance") == "shared_namespace"]
    assert sn, "expected shared-namespace edges"
    assert all(e["confidence"] == "INFERRED" for e in sn)


def test_disabled_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv("GRAPHIFY_PROFILE_COLLECTION", raising=False)
    paths = _startup_fixture(tmp_path)
    result = extract(paths, cache_root=tmp_path)
    assert not any(e.get("provenance") == "shared_namespace" for e in result["edges"])
    # Instance nodes are not materialized when the pass is off.
    assert not _has_label(result, "mono")


def test_enum_member_lhs_is_not_a_reference(tmp_path, profile_on):
    """`Enum` member assignments (`edxd = "edxd"`) are binding targets, not
    references to a same-named device in another file."""
    _write(
        tmp_path / "startup" / "03-motors.py",
        "from ophyd import Device\n\nedxd = Device('XF:EDXD', name='edxd')\n",
    )
    _write(
        tmp_path / "startup" / "01-globals.py",
        "from enum import Enum\n\n"
        "class ScanType(Enum):\n"
        "    edxd = 'edxd'\n"
        "    other = 'other'\n",
    )
    # a second numbered file so the dir qualifies as a startup group
    _write(tmp_path / "startup" / "00-startup.py", "RE = object()\n")
    result = extract(
        [
            tmp_path / "startup" / "03-motors.py",
            tmp_path / "startup" / "01-globals.py",
            tmp_path / "startup" / "00-startup.py",
        ],
        cache_root=tmp_path,
    )
    lbl = _labels(result)
    bad = [
        e
        for e in result["edges"]
        if e.get("provenance") == "shared_namespace"
        and lbl.get(e["source"]) == "ScanType"
    ]
    assert not bad, f"enum members must not become references: {bad}"


def test_local_variable_shadows_group_device(tmp_path, profile_on):
    """A function-local variable named like a group device is a local, not a
    cross-file reference."""
    _write(
        tmp_path / "startup" / "03-motors.py",
        "from ophyd import Device\n\ndet = Device('XF:DET', name='det')\n",
    )
    _write(
        tmp_path / "startup" / "85-plans.py",
        "def scan():\n    det = 5\n    return det + 1\n",
    )
    _write(tmp_path / "startup" / "00-startup.py", "RE = object()\n")
    result = extract(
        [
            tmp_path / "startup" / "03-motors.py",
            tmp_path / "startup" / "85-plans.py",
            tmp_path / "startup" / "00-startup.py",
        ],
        cache_root=tmp_path,
    )
    uses = _label_edges(result, "uses")
    assert ("scan()", "det", "uses") not in uses


def test_ambiguous_name_defined_in_two_files_is_skipped(tmp_path, profile_on):
    """A name defined at module scope in two files can't be resolved to one
    definition, so it is not linked (precision over recall)."""
    _write(tmp_path / "startup" / "10-a.py", "shared = object()\n")
    _write(tmp_path / "startup" / "11-b.py", "shared = object()\n")
    _write(
        tmp_path / "startup" / "85-plans.py",
        "def scan():\n    return shared\n",
    )
    result = extract(
        [
            tmp_path / "startup" / "10-a.py",
            tmp_path / "startup" / "11-b.py",
            tmp_path / "startup" / "85-plans.py",
        ],
        cache_root=tmp_path,
    )
    uses = _label_edges(result, "uses")
    assert not any(t == "shared" for _, t, _ in uses)


def test_ordinary_package_is_not_grouped(tmp_path, profile_on):
    """A normal package (no numbered startup files) is never treated as a shared
    namespace, even with the flag on — references still require imports."""
    _write(
        tmp_path / "pkg" / "devices.py",
        "from ophyd import Device\n\nmono = Device('XF:MONO', name='mono')\n",
    )
    _write(
        tmp_path / "pkg" / "plans.py",
        "def align():\n    return mono\n",
    )
    result = extract(
        [tmp_path / "pkg" / "devices.py", tmp_path / "pkg" / "plans.py"],
        cache_root=tmp_path,
    )
    assert not any(e.get("provenance") == "shared_namespace" for e in result["edges"])
