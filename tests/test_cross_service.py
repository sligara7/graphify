"""Cross-service edge synthesis (StoryFlow fork, Phase 1)."""
from __future__ import annotations

import json

import re

from graphify.cross_service import (
    add_cross_service_edges,
    extract_client_routes,
    load_contract_routes,
)


def _fastapi_opid(fn: str, path: str, verb: str) -> str:
    return re.sub(r"\W", "_", fn + path) + "_" + verb


def test_extract_client_routes_reconstructs_fstring(tmp_path):
    src = tmp_path / "client.py"
    src.write_text(
        "class FooClient:\n"
        "    async def do(self, tid):\n"
        "        return await self._client.post(f'{self._root_url}/things/{tid}', json={})\n"
        "    async def get_one(self, tid):\n"
        "        return await self._client.get(f'{self._root_url}/things/{tid}/detail')\n"
    )
    got = {(m, v, np) for _c, m, v, np, _r in extract_client_routes(str(src), {"FooClient"})}
    assert ("do", "post", "/api/v2/things/{}") in got
    assert ("get_one", "get", "/api/v2/things/{}/detail") in got


def test_contract_join_adds_edge_and_endpoint(tmp_path):
    src = tmp_path / "client.py"
    src.write_text(
        "class FooClient:\n"
        "    async def do(self, tid):\n"
        "        return await self._client.post(f'{self._root_url}/things/{tid}')\n"
    )
    contract = tmp_path / "openapi.json"
    contract.write_text(json.dumps({"paths": {
        "/api/v2/things/{thing_id}": {"post": {"operationId": "create_thing"}},
        "/api/v2/other": {"get": {"operationId": "other"}},
    }}))
    graph = {"nodes": [
        {"id": "svc_a::fooclient::do", "label": ".do()", "source_file": "services/svc_a/client.py"},
    ], "links": []}
    summary = add_cross_service_edges(graph, [{
        "client_source": str(src), "client_class": "FooClient",
        "source_marker": "svc_a/client.py", "contract": str(contract),
        "from_service": "svc_a", "to_service": "backend",
    }])
    assert summary["edges_added"] == 1
    assert summary["endpoint_nodes_added"] == 1
    eps = [n for n in graph["nodes"] if n.get("file_type") == "remote_endpoint"]
    assert len(eps) == 1 and eps[0]["operationId"] == "create_thing"
    edges = [e for e in graph["links"] if e.get("relation") == "calls_remote"]
    assert len(edges) == 1
    assert edges[0]["source"] == "svc_a::fooclient::do"
    assert edges[0]["target"] == eps[0]["id"]
    assert edges[0]["to_service"] == "backend" and edges[0]["confidence"] == "INFERRED"


def test_no_edge_when_path_absent_from_contract(tmp_path):
    src = tmp_path / "client.py"
    src.write_text(
        "class FooClient:\n"
        "    async def do(self):\n"
        "        return await self._client.post(f'{self._root_url}/nonexistent')\n"
    )
    contract = tmp_path / "openapi.json"
    contract.write_text(json.dumps({"paths": {"/api/v2/things": {"post": {"operationId": "x"}}}}))
    graph = {"nodes": [{"id": "a", "label": ".do()", "source_file": "services/svc_a/client.py"}],
             "links": []}
    summary = add_cross_service_edges(graph, [{
        "client_source": str(src), "client_class": "FooClient",
        "source_marker": "svc_a/client.py", "contract": str(contract),
        "from_service": "svc_a", "to_service": "backend"}])
    assert summary["edges_added"] == 0
    assert not [n for n in graph["nodes"] if n.get("file_type") == "remote_endpoint"]


def test_request_helper_call_shape(tmp_path):
    # discord_bot style: `self._request("GET", f"/api/v2/campaigns/{cid}")`
    src = tmp_path / "client.py"
    src.write_text(
        "class SvcClient:\n"
        "    async def get_campaign(self, cid):\n"
        "        return await self._request('GET', f'/api/v2/campaigns/{cid}')\n"
    )
    got = {(m, v, np) for _c, m, v, np, _r in
           extract_client_routes(str(src), {"SvcClient"}, request_helpers={"_request"})}
    assert ("get_campaign", "get", "/api/v2/campaigns/{}") in got


def test_base_url_prefix_in_path(tmp_path):
    # media_service style: `self._client.get(f"{self._base_url}/api/v2/media/panels/{pid}")`
    src = tmp_path / "client.py"
    src.write_text(
        "class DynoGraphClient:\n"
        "    async def panel(self, pid):\n"
        "        return await self._client.get(f'{self._base_url}/api/v2/media/panels/{pid}')\n"
    )
    got = {(m, v, np) for _c, m, v, np, _r in extract_client_routes(str(src), {"DynoGraphClient"})}
    assert ("panel", "get", "/api/v2/media/panels/{}") in got


def test_endpoint_links_to_python_handler(tmp_path):
    # client -> remote_endpoint -> handler(function node), when the handler is in the graph.
    src = tmp_path / "client.py"
    src.write_text(
        "class FooClient:\n"
        "    async def do(self, tid):\n"
        "        return await self._client.post(f'{self._root_url}/things/{tid}')\n"
    )
    opid = _fastapi_opid("create_thing", "/api/v2/things/{thing_id}", "post")
    contract = tmp_path / "openapi.json"
    contract.write_text(json.dumps({"paths": {
        "/api/v2/things/{thing_id}": {"post": {"operationId": opid}}}}))
    graph = {"nodes": [
        {"id": "svc_a::do", "label": ".do()", "source_file": "services/svc_a/client.py"},
        {"id": "backend::create_thing", "label": "create_thing()",
         "source_file": "services/backend/handlers.py"},
    ], "links": []}
    summary = add_cross_service_edges(graph, [{
        "client_source": str(src), "client_class": "FooClient",
        "source_marker": "svc_a/client.py", "contract": str(contract),
        "from_service": "svc_a", "to_service": "backend"}])
    assert summary["edges_added"] == 1 and summary["handler_links"] == 1
    ep = next(n for n in graph["nodes"] if n.get("file_type") == "remote_endpoint")
    rels = {(e["source"], e["target"], e["relation"]) for e in graph["links"]}
    assert ("svc_a::do", ep["id"], "calls_remote") in rels
    assert (ep["id"], "backend::create_thing", "handled_by") in rels


def test_verb_disambiguates(tmp_path):
    src = tmp_path / "client.py"
    src.write_text(
        "class FooClient:\n"
        "    async def create(self):\n"
        "        return await self._client.post(f'{self._root_url}/things')\n"
        "    async def list(self):\n"
        "        return await self._client.get(f'{self._root_url}/things')\n"
    )
    contract = tmp_path / "openapi.json"
    contract.write_text(json.dumps({"paths": {"/api/v2/things": {
        "post": {"operationId": "make"}, "get": {"operationId": "list_them"}}}}))
    graph = {"nodes": [
        {"id": "c", "label": ".create()", "source_file": "services/svc_a/client.py"},
        {"id": "l", "label": ".list()", "source_file": "services/svc_a/client.py"},
    ], "links": []}
    add_cross_service_edges(graph, [{
        "client_source": str(src), "client_class": "FooClient",
        "source_marker": "svc_a/client.py", "contract": str(contract),
        "from_service": "svc_a", "to_service": "backend"}])
    by_src = {e["source"]: n["operationId"] for e in graph["links"]
              for n in graph["nodes"] if n["id"] == e["target"]}
    assert by_src["c"] == "make" and by_src["l"] == "list_them"
