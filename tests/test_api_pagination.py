"""Tests for fetching every page of the RainMaker node list."""

from __future__ import annotations

import pytest
from custom_components.zehnder_multicontroller.api import RainmakerAPI
from custom_components.zehnder_multicontroller.api import RainmakerConnectionError


def _nodes(start: int, count: int) -> list[dict]:
    return [{"id": f"n{i}"} for i in range(start, start + count)]


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def raise_for_status(self) -> None:
        return None

    async def json(self) -> dict:
        return self._payload


class FakeSession:
    """Serves follow-up pages keyed by the start_id query parameter."""

    def __init__(self, pages: dict[str, dict]) -> None:
        self.pages = pages
        self.calls: list[dict] = []

    async def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "params": params})
        return FakeResponse(self.pages[params["start_id"]])


class FakeClient:
    """Mimics rainmaker-http 0.0.3: first page only, plus its private state."""

    def __init__(self, first_page: dict, pages: dict[str, dict]) -> None:
        self._first_page = first_page
        self._session = FakeSession(pages)
        self._base_url = "https://api.example/v1/"
        self._headers = {"Authorization": "token"}
        self._timeout = 10
        self.first_page_calls = 0

    async def async_get_nodes(self, node_details=True):
        self.first_page_calls += 1
        return self._first_page


def _api_with(client) -> RainmakerAPI:
    api = RainmakerAPI(None, "https://api.example/v1/", "u", "p")
    api._client = client
    api._connected = True
    return api


@pytest.mark.asyncio
async def test_get_nodes_merges_all_pages():
    first = {
        "nodes": [f"n{i}" for i in range(10)],
        "node_details": _nodes(0, 10),
        "next_id": "n10",
        "total": 14,
    }
    second = {"nodes": ["n10", "n11", "n12", "n13"], "node_details": _nodes(10, 4)}
    client = FakeClient(first, {"n10": second})

    data = await _api_with(client).async_get_nodes()

    assert [nd["id"] for nd in data["node_details"]] == [f"n{i}" for i in range(14)]
    assert data["nodes"] == [f"n{i}" for i in range(14)]
    assert "next_id" not in data
    assert data["total"] == 14
    assert client._session.calls == [
        {
            "url": "https://api.example/v1/user/nodes",
            "headers": {"Authorization": "token"},
            "params": {"node_details": "true", "start_id": "n10"},
        }
    ]


@pytest.mark.asyncio
async def test_get_nodes_follows_several_pages():
    first = {"node_details": _nodes(0, 10), "next_id": "n10"}
    pages = {
        "n10": {"node_details": _nodes(10, 10), "next_id": "n20"},
        "n20": {"node_details": _nodes(20, 3)},
    }
    client = FakeClient(first, pages)

    data = await _api_with(client).async_get_nodes()

    assert len(data["node_details"]) == 23
    assert [c["params"]["start_id"] for c in client._session.calls] == ["n10", "n20"]


@pytest.mark.asyncio
async def test_get_nodes_single_page_makes_no_extra_request():
    first = {"node_details": _nodes(0, 3)}
    client = FakeClient(first, {})

    data = await _api_with(client).async_get_nodes()

    assert len(data["node_details"]) == 3
    assert client._session.calls == []


@pytest.mark.asyncio
async def test_get_nodes_stops_on_repeated_next_id():
    first = {"node_details": _nodes(0, 10), "next_id": "n10"}
    pages = {"n10": {"node_details": _nodes(10, 1), "next_id": "n10"}}
    client = FakeClient(first, pages)

    data = await _api_with(client).async_get_nodes()

    assert len(data["node_details"]) == 11
    assert len(client._session.calls) == 1


@pytest.mark.asyncio
async def test_get_nodes_retries_from_first_page_when_a_page_fails(monkeypatch):
    first = {"node_details": _nodes(0, 10), "next_id": "n10"}
    broken = FakeClient(first, {"n10": {"unexpected": True}})
    good = FakeClient(first, {"n10": {"node_details": _nodes(10, 4)}})
    api = _api_with(broken)

    async def fake_reconnect():
        api._client = good
        api._connected = True

    monkeypatch.setattr(api, "_reconnect", fake_reconnect)

    data = await api.async_get_nodes()

    assert len(data["node_details"]) == 14
    assert good.first_page_calls == 1


@pytest.mark.asyncio
async def test_get_nodes_raises_when_pages_keep_failing(monkeypatch):
    first = {"node_details": _nodes(0, 10), "next_id": "n10"}
    api = _api_with(FakeClient(first, {"n10": {"unexpected": True}}))

    async def fake_reconnect():
        api._client = FakeClient(first, {"n10": {"unexpected": True}})
        api._connected = True

    monkeypatch.setattr(api, "_reconnect", fake_reconnect)

    with pytest.raises(RainmakerConnectionError):
        await api.async_get_nodes()
