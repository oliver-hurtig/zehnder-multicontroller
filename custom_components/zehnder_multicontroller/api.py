"""API adapter for Rainmaker cloud API."""

from __future__ import annotations

import logging
from typing import Any
from typing import cast

from aiohttp import ClientError
from rainmaker_http.client import RainmakerClient
from yarl import URL

_LOGGER = logging.getLogger(__name__)

# Safety net against a cloud response that keeps returning a next_id:
# 100 pages of 10 nodes is far beyond any real installation.
MAX_NODE_PAGES = 100


class RainmakerError(Exception):
    """Base exception for Rainmaker adapter."""


class RainmakerAuthError(RainmakerError):
    """Raised for authentication related failures."""


class RainmakerConnectionError(RainmakerError, RuntimeError):
    """Raised for network/connectivity failures.

    Subclasses RuntimeError so callers that catch RuntimeError (legacy
    code paths in the config flow) will correctly treat connection
    failures as connectivity errors.
    """


class RainmakerAPI:
    """HTTP adapter for Rainmaker cloud API using `rainmaker-http`.

    This adapter implements the minimal operations used by the
    integration: login, nodes listing, params/config retrieval and batch set.
    """

    def __init__(
        self, hass: Any | None, host: Any, username: Any, password: Any
    ) -> None:
        """Initialize adapter with Home Assistant `hass`, host and creds."""
        self._hass = hass
        self.host = str(host).rstrip("/") + "/" if host is not None else ""
        self.username = str(username) if username is not None else ""
        self.password = str(password) if password is not None else ""
        self._client: RainmakerClient | None = None
        self._connected = False
        # currently, we only support the multicontrol service
        self._service_name: str = "multicontrol"

    async def async_close(self) -> None:
        """Close any resources held by the adapter."""
        if self._client is not None:
            try:
                await self._client.async_close()
            except (
                ClientError,
                RuntimeError,
            ) as err:  # pragma: no cover - defensive cleanup
                _LOGGER.debug("Error closing rainmaker_http client: %s", err)

        self._client = None
        self._connected = False

    async def async_connect(self) -> None:
        """Authenticate against Rainmaker using the PyPI client."""
        try:
            _LOGGER.debug("Initializing RainmakerClient with host: %s", self.host)
            client = RainmakerClient(self.host)
            self._client = client
            _LOGGER.debug("Attempting login with username: %s", self.username)
            await client.async_login(self.username, self.password)
        except ClientError as err:
            _LOGGER.error("Network error during rainmaker login: %s", err)
            raise RainmakerConnectionError("Network error") from err
        except Exception as err:
            _LOGGER.error(
                "Authentication/login failed: %s (type: %s)", err, type(err).__name__
            )
            raise RainmakerAuthError("Authentication failed") from err

        self._connected = True
        _LOGGER.info("Rainmaker HTTP client login successful (host=%s)", self.host)

    async def _ensure_connection(self) -> None:
        if self._client is None or not self._connected:
            _LOGGER.debug("Rainmaker client not connected; reconnecting")
            await self._reconnect()

    async def _reconnect(self) -> None:
        self._connected = False
        await self.async_close()
        await self.async_connect()

    async def async_get_nodes(self) -> dict[str, Any]:
        """Return a list of normalized nodes with params and params_meta."""
        await self._ensure_connection()

        data: dict[str, Any] | None = None
        for attempt in (1, 2):
            try:
                assert self._client is not None
                _LOGGER.debug(
                    "Fetching nodes from Rainmaker API (attempt %d)...", attempt
                )
                data = await self._async_get_all_node_pages()
                _LOGGER.debug("Successfully fetched nodes data")
                break
            except Exception as err:  # pragma: no cover - network resilience
                _LOGGER.warning(
                    "Failed to fetch nodes on attempt %d: %s (type: %s)",
                    attempt,
                    err,
                    type(err).__name__,
                )
                if attempt == 1:
                    await self._reconnect()
                    continue
                _LOGGER.error("Exhausted retries fetching nodes after reconnect")
                raise RainmakerConnectionError(f"Failed to fetch nodes: {err}") from err

        if data is None:  # pragma: no cover - defensive safety
            raise RainmakerConnectionError("Failed to fetch nodes: no data returned")
        if "node_details" not in data:
            _LOGGER.error(
                "API response missing node_details. Keys present: %s",
                list(data.keys()) if isinstance(data, dict) else type(data),
            )
            raise RainmakerError(f"Wrong data format for nodes: {data}")

        _LOGGER.debug("Found %d node(s) in response", len(data.get("node_details", [])))
        return data

    async def _async_get_all_node_pages(self) -> dict[str, Any]:
        """Fetch every page of GET user/nodes and merge their node_details.

        The RainMaker API returns at most 10 nodes per page and includes a
        ``next_id`` when more are available; the next page is requested with
        ``start_id=<next_id>``. rainmaker-http 0.0.3 only fetches the first
        page, so the following ones are requested here.
        """
        assert self._client is not None
        data = cast(
            dict[str, Any], await self._client.async_get_nodes(node_details=True)
        )
        if not isinstance(data, dict) or not isinstance(data.get("node_details"), list):
            return data

        node_details: list[Any] = list(data["node_details"])
        seen_ids: set[str] = set()
        next_id = data.get("next_id")
        pages = 1
        while next_id:
            if next_id in seen_ids or pages >= MAX_NODE_PAGES:
                _LOGGER.warning(
                    "Stopping node pagination after %d page(s) (next_id=%s)",
                    pages,
                    next_id,
                )
                break
            seen_ids.add(next_id)
            page = await self._async_get_nodes_page(next_id)
            pages += 1
            page_details = page.get("node_details")
            if not isinstance(page_details, list):
                raise RainmakerError(f"Wrong data format for nodes page: {page}")
            node_details.extend(page_details)
            next_id = page.get("next_id")

        if pages > 1:
            _LOGGER.debug(
                "Fetched %d node(s) across %d page(s)", len(node_details), pages
            )
        merged = {k: v for k, v in data.items() if k != "next_id"}
        merged["node_details"] = node_details
        if isinstance(merged.get("nodes"), list):
            merged["nodes"] = [
                nd.get("id") for nd in node_details if isinstance(nd, dict)
            ]
        return merged

    async def _async_get_nodes_page(self, start_id: str) -> dict[str, Any]:
        """Fetch one following page of GET user/nodes starting at start_id.

        rainmaker-http 0.0.3 has no start_id argument, so this reuses the
        logged-in client's session, auth headers and base URL to send the
        same request it does, plus start_id.
        """
        client = self._client
        assert client is not None
        session = getattr(client, "_session", None)
        if session is None:
            raise RainmakerConnectionError("Rainmaker client has no open session")
        url = URL(getattr(client, "_base_url", self.host)) / "user/nodes"
        resp = await session.get(
            str(url),
            headers=getattr(client, "_headers", None),
            params={"node_details": "true", "start_id": str(start_id)},
            timeout=getattr(client, "_timeout", 10),
        )
        if hasattr(resp, "raise_for_status"):
            resp.raise_for_status()
        return cast(dict[str, Any], await resp.json())

    async def async_set_param(self, node_id: str, param: str, value: Any) -> None:
        try:
            await self._ensure_connection()
        except RainmakerError:
            raise
        except Exception as err:  # pragma: no cover - defensive
            raise RainmakerConnectionError("Not connected") from err

        payload = {self._service_name: {param: value}}

        batch = [{"node_id": node_id, "payload": payload}]
        result: Any = None
        for attempt in (1, 2):
            try:
                assert self._client is not None
                result = await self._client.async_set_params(batch)
                break
            except Exception as err:
                _LOGGER.debug(
                    "Failed to set param via rainmaker client (attempt %d): %s",
                    attempt,
                    err,
                )
                if attempt == 1:
                    # Most likely an expired session token: log in again and
                    # retry once, mirroring async_get_nodes.
                    try:
                        await self._reconnect()
                    except RainmakerError as reconnect_err:
                        raise RainmakerError(
                            "Failed to set param: reconnect failed"
                        ) from reconnect_err
                    continue
                raise RainmakerError("Failed to set param") from err

        if isinstance(result, list):
            for res in result:
                if res.get("node_id") == node_id and res.get("status") != "success":
                    raise RainmakerError(f"Failed to set param: {res}")

    @property
    def is_connected(self) -> bool:
        return bool(self._connected)
