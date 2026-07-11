"""Python receiver-typed instance-method call resolution.

`obj.method()` / `self.field.method()` where the receiver is a typed field / local /
parameter must resolve to the receiver TYPE's method across files — not be dropped
(the old behaviour: `self._dag.integrate_fragment()` produced NO caller edge, so
`explain integrate_fragment` missed every real caller) and not mis-bind to a bare
same-named method on another class. Resolution is by receiver type via the file's
type table, with the single-definition god-node guard.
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


# Two classes with the same method name in one file (the mis-bind trap) + a caller
# in ANOTHER file that holds one of them as an instance field.
_SVC = (
    "class DAGClient:\n"
    "    def integrate_fragment(self):\n"
    "        return True\n"
    "\n"
    "class Other:\n"
    "    def integrate_fragment(self):\n"
    "        return False\n"
)


def test_self_field_constructor_resolves_cross_file(tmp_path):
    calls, r = _calls(tmp_path, {
        "svc.py": _SVC,
        "pipeline.py": (
            "from svc import DAGClient\n"
            "class Pipeline:\n"
            "    def __init__(self):\n"
            "        self._dag = DAGClient()\n"
            "    def run(self):\n"
            "        return self._dag.integrate_fragment()\n"
        ),
    })
    run = _find(r, ".run()", "pipeline")
    dag_m = _find(r, ".integrate_fragment()", "dagclient")
    other_m = _find(r, ".integrate_fragment()", "other")
    assert (run, dag_m) in calls, "self._dag.method() must resolve to the field's class method"
    assert (run, other_m) not in calls, "must NOT mis-bind to a same-named method on another class"


def test_self_field_annotation_resolves(tmp_path):
    calls, r = _calls(tmp_path, {
        "svc.py": _SVC,
        "pipeline.py": (
            "from svc import DAGClient\n"
            "class Pipeline:\n"
            "    def __init__(self, dag):\n"
            "        self._dag: DAGClient = dag\n"
            "    def run(self):\n"
            "        return self._dag.integrate_fragment()\n"
        ),
    })
    run = _find(r, ".run()", "pipeline")
    dag_m = _find(r, ".integrate_fragment()", "dagclient")
    assert (run, dag_m) in calls, "annotated self._dag: DAGClient must type the receiver"


def test_local_variable_receiver_resolves(tmp_path):
    calls, r = _calls(tmp_path, {
        "svc.py": _SVC,
        "runner.py": (
            "from svc import DAGClient\n"
            "def run_local():\n"
            "    client = DAGClient()\n"
            "    return client.integrate_fragment()\n"
        ),
    })
    run = _find(r, "run_local()", "runner")
    dag_m = _find(r, ".integrate_fragment()", "dagclient")
    other_m = _find(r, ".integrate_fragment()", "other")
    assert (run, dag_m) in calls
    assert (run, other_m) not in calls


def test_parameter_receiver_resolves(tmp_path):
    calls, r = _calls(tmp_path, {
        "svc.py": _SVC,
        "handler.py": (
            "from svc import DAGClient\n"
            "def handle(client: DAGClient):\n"
            "    return client.integrate_fragment()\n"
        ),
    })
    run = _find(r, "handle()", "handler")
    dag_m = _find(r, ".integrate_fragment()", "dagclient")
    other_m = _find(r, ".integrate_fragment()", "other")
    assert (run, dag_m) in calls
    assert (run, other_m) not in calls


def test_self_field_aliased_from_typed_param_resolves(tmp_path):
    # The common DI pattern: `self._dag = dag_client` where `dag_client: DAGClient`
    # is a typed __init__ param. The field inherits the param's type (one-level alias).
    calls, r = _calls(tmp_path, {
        "svc.py": _SVC,
        "pipeline.py": (
            "from svc import DAGClient\n"
            "class Pipeline:\n"
            "    def __init__(self, dag_client: DAGClient):\n"
            "        self._dag = dag_client\n"
            "    def run(self):\n"
            "        return self._dag.integrate_fragment()\n"
        ),
    })
    run = _find(r, ".run()", "pipeline")
    dag_m = _find(r, ".integrate_fragment()", "dagclient")
    other_m = _find(r, ".integrate_fragment()", "other")
    assert (run, dag_m) in calls, "self._dag = dag_client must inherit the typed param's type"
    assert (run, other_m) not in calls


def test_collision_resolves_to_callers_own_service(tmp_path):
    # DAGClient defined in TWO services; a caller in service A must bind to A's DAGClient,
    # not bail on the cross-service name collision (multi-service index reality).
    calls, r = _calls(tmp_path, {
        "services/svc_a/client.py": (
            "class DAGClient:\n    def integrate_fragment(self):\n        return 'a'\n"
        ),
        "services/svc_b/client.py": (
            "class DAGClient:\n    def integrate_fragment(self):\n        return 'b'\n"
        ),
        "services/svc_a/pipeline.py": (
            "from client import DAGClient\n"
            "class Pipeline:\n"
            "    def __init__(self, dag: DAGClient):\n"
            "        self._dag = dag\n"
            "    def run(self):\n"
            "        return self._dag.integrate_fragment()\n"
        ),
    })
    run = _find(r, ".run()", "pipeline")
    a_m = _find(r, ".integrate_fragment()", "svc_a")
    b_m = _find(r, ".integrate_fragment()", "svc_b")
    assert (run, a_m) in calls, "must bind to the caller's own service's DAGClient"
    assert (run, b_m) not in calls, "must NOT bind to another service's same-named class"


_FACTORY = (
    "from svc import DAGClient\n"
    "def get_dag_client() -> DAGClient:\n"
    "    return DAGClient()\n"
)


def test_factory_returned_local_resolves(tmp_path):
    # The DI singleton pattern: `dag = get_dag_client()` where `def get_dag_client() -> DAGClient`.
    calls, r = _calls(tmp_path, {
        "svc.py": _SVC,
        "factory.py": _FACTORY,
        "handler.py": (
            "from factory import get_dag_client\n"
            "def handle():\n"
            "    dag = get_dag_client()\n"
            "    return dag.integrate_fragment()\n"
        ),
    })
    run = _find(r, "handle()", "handler")
    dag_m = _find(r, ".integrate_fragment()", "dagclient")
    other_m = _find(r, ".integrate_fragment()", "other")
    assert (run, dag_m) in calls, "x = factory() types x from the factory's return annotation"
    assert (run, other_m) not in calls


def test_factory_assigned_to_self_field_resolves(tmp_path):
    calls, r = _calls(tmp_path, {
        "svc.py": _SVC,
        "factory.py": _FACTORY,
        "pipeline.py": (
            "from factory import get_dag_client\n"
            "class Pipeline:\n"
            "    def __init__(self):\n"
            "        self._dag = get_dag_client()\n"
            "    def run(self):\n"
            "        return self._dag.integrate_fragment()\n"
        ),
    })
    run = _find(r, ".run()", "pipeline")
    dag_m = _find(r, ".integrate_fragment()", "dagclient")
    assert (run, dag_m) in calls, "self._dag = factory() types the field from the factory return"


def test_mixin_field_typed_via_subclass(tmp_path):
    # A mixin method uses `self._dag`; the concrete subclass that composes it sets the field's type.
    calls, r = _calls(tmp_path, {
        "svc.py": _SVC,
        "mixin.py": (
            "class RunMixin:\n"
            "    def run(self):\n"
            "        return self._dag.integrate_fragment()\n"
        ),
        "host.py": (
            "from svc import DAGClient\n"
            "from mixin import RunMixin\n"
            "class Host(RunMixin):\n"
            "    def __init__(self, dag: DAGClient):\n"
            "        self._dag = dag\n"
        ),
    })
    run = _find(r, ".run()", "runmixin")
    dag_m = _find(r, ".integrate_fragment()", "dagclient")
    assert (run, dag_m) in calls, "mixin self._dag typed via the composing subclass's field"


def test_untypable_receiver_produces_no_edge(tmp_path):
    # `thing` has no type binding -> no guess, no edge (precision over recall).
    calls, r = _calls(tmp_path, {
        "svc.py": _SVC,
        "mystery.py": (
            "def run(thing):\n"
            "    return thing.integrate_fragment()\n"
        ),
    })
    run = _find(r, "run()", "mystery")
    dag_m = _find(r, ".integrate_fragment()", "dagclient")
    other_m = _find(r, ".integrate_fragment()", "other")
    assert (run, dag_m) not in calls
    assert (run, other_m) not in calls
