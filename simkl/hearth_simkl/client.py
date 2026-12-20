"""Minimal Simkl AUTH V2 client for device linking and history sync."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from app import __version__
from hearth_simkl.store import DeviceLink, SimklToken

logger = logging.getLogger("hearth.plugins.simkl.client")

DEVICE_SCOPE = "media:read media:write"
DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


class SimklError(Exception):
    """Base class for Simkl API failures."""


class SimklAuthError(SimklError):
    """Credentials are missing, expired or revoked."""


class SimklPending(SimklError):
    """Device approval has not happened yet."""

    def __init__(self, interval: int | None = None) -> None:
        super().__init__("Authorization pending")
        self.interval = interval


class SimklExpired(SimklError):
    """Device code expired before approval."""


@dataclass(frozen=True)
class SimklActivities:
    """The newest watch activity per Simkl list, on Simkl's clock."""

    all: str | None
    tv_shows: str | None
    anime: str | None
    movies: str | None

    @classmethod
    def from_response(cls, data: Any) -> SimklActivities:
        if not isinstance(data, dict):
            return cls(None, None, None, None)

        def latest(bucket: Any) -> str | None:
            if not isinstance(bucket, dict):
                return None
            values = [
                str(bucket[key])
                for key in ("watching", "hold", "completed", "dropped", "notinteresting")
                if isinstance(bucket.get(key), str)
            ]
            return max(values) if values else None

        return cls(
            all=data.get("all") if isinstance(data.get("all"), str) else None,
            tv_shows=latest(data.get("tv_shows")),
            anime=latest(data.get("anime")),
            movies=latest(data.get("movies")),
        )


@dataclass(frozen=True)
class SimklAllItems:
    """Raw watch-history buckets returned by ``/sync/all-items``."""

    movies: list[dict[str, Any]]
    shows: list[dict[str, Any]]
    anime: list[dict[str, Any]]

    @classmethod
    def from_response(cls, data: Any) -> SimklAllItems:
        if not isinstance(data, dict):
            return cls([], [], [])

        def entries(key: str) -> list[dict[str, Any]]:
            value = data.get(key)
            return (
                [item for item in value if isinstance(item, dict)]
                if isinstance(value, list)
                else []
            )

        return cls(entries("movies"), entries("shows"), entries("anime"))


class SimklClient:
    """Small async client covering only the endpoints this plugin needs."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str = "",
        base_url: str = "https://api.simkl.com",
        timeout_seconds: float = 10.0,
        client: httpx.AsyncClient | None = None,
        app_version: str = __version__,
    ) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self.app_version = app_version
        self._client = client
        self._owns_client = client is None

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _params(self) -> dict[str, str]:
        return {
            "client_id": self.client_id,
            "app-name": "Hearth",
            "app-version": self.app_version,
        }

    def _headers(self, token: str | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": f"HearthMediaServer/{self.app_version}",
            "Accept": "application/json",
            "simkl-api-key": self.client_id,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _credentials(self) -> dict[str, str]:
        return {
            "client_id": self.client_id,
            **({"client_secret": self.client_secret} if self.client_secret else {}),
        }

    async def _get_http_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient()
        return self._client

    async def _request(
        self,
        method: str,
        path: str,
        *,
        token: str | None = None,
        form: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
    ) -> httpx.Response:
        url = f"{self.base_url}{path}"
        query = {**self._params(), **(params or {})}
        client = await self._get_http_client()
        try:
            return await client.request(
                method,
                url,
                params=query,
                headers=self._headers(token),
                data=form,
                json=payload,
                timeout=self.timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise SimklError(f"Simkl request failed: {exc}") from exc

    @staticmethod
    def _parse_json(response: httpx.Response) -> Any:
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise SimklError(f"Simkl returned invalid JSON (HTTP {response.status_code})") from exc

    @staticmethod
    def _error_detail(response: httpx.Response) -> str:
        try:
            data = response.json()
        except ValueError:
            return f"HTTP {response.status_code}"
        error = data.get("error") if isinstance(data, dict) else None
        return f"HTTP {response.status_code} ({error})" if error else f"HTTP {response.status_code}"

    async def start_device_link(self) -> DeviceLink:
        """Begin the AUTH V2 device flow."""
        response = await self._request(
            "POST",
            "/oauth2/device",
            form={**self._credentials(), "scope": DEVICE_SCOPE},
        )
        if response.status_code >= 400:
            raise SimklError(f"Simkl device request failed: {self._error_detail(response)}")
        data = self._parse_json(response)
        if not isinstance(data, dict) or not data.get("device_code") or not data.get("user_code"):
            raise SimklError("Simkl device response missing device_code or user_code")
        expires_in = int(data.get("expires_in", 900))
        return DeviceLink(
            device_code=str(data["device_code"]),
            user_code=str(data["user_code"]),
            verification_uri=str(data.get("verification_uri") or "https://simkl.com/pin"),
            verification_uri_complete=(
                str(data["verification_uri_complete"])
                if data.get("verification_uri_complete")
                else None
            ),
            expires_at=datetime.now(UTC) + timedelta(seconds=expires_in),
            interval=max(1, int(data.get("interval", 5))),
        )

    async def exchange_device(self, device_code: str) -> SimklToken:
        """Poll the token endpoint once for a device authorization."""
        response = await self._request(
            "POST",
            "/oauth2/token",
            form={
                **self._credentials(),
                "grant_type": DEVICE_GRANT,
                "device_code": device_code,
            },
        )
        if response.status_code == 400:
            try:
                data = response.json()
            except ValueError:
                data = {}
            error = data.get("error") if isinstance(data, dict) else None
            if error == "authorization_pending":
                raise SimklPending
            if error == "slow_down":
                try:
                    interval = int(data.get("interval", 0))
                except (TypeError, ValueError):
                    interval = 0
                raise SimklPending(interval if interval > 0 else None)
            if error == "expired_token":
                raise SimklExpired
            raise SimklError(f"Simkl token request failed: {self._error_detail(response)}")
        if response.status_code >= 400:
            raise SimklError(f"Simkl token request failed: {self._error_detail(response)}")
        token = SimklToken.from_response(self._parse_json(response) or {})
        if token is None:
            raise SimklError("Simkl token response missing access_token")
        return token

    async def refresh(self, token: SimklToken) -> SimklToken:
        """Exchange a refresh token for a new access token."""
        if not token.refresh_token:
            raise SimklAuthError("Simkl refresh token unavailable")
        response = await self._request(
            "POST",
            "/oauth2/token",
            form={
                **self._credentials(),
                "grant_type": "refresh_token",
                "refresh_token": token.refresh_token,
            },
        )
        if response.status_code == 400:
            try:
                data = response.json()
            except ValueError:
                data = {}
            if isinstance(data, dict) and data.get("error") == "invalid_grant":
                raise SimklAuthError("Simkl rejected the refresh token; relink required")
        if response.status_code == 401:
            raise SimklAuthError("Simkl rejected the refresh token; relink required")
        if response.status_code >= 400:
            raise SimklError(f"Simkl token refresh failed: {self._error_detail(response)}")
        refreshed = SimklToken.from_response(self._parse_json(response) or {})
        if refreshed is None:
            raise SimklError("Simkl refresh response missing access_token")
        return refreshed

    async def revoke(self, token: SimklToken) -> None:
        """Best-effort revocation when a user unlinks Hearth."""
        response = await self._request(
            "POST",
            "/oauth2/revoke",
            form={
                **self._credentials(),
                "token": token.access_token,
                "token_type_hint": "access_token",
            },
        )
        if response.status_code >= 400:
            raise SimklError(f"Simkl revoke failed: {self._error_detail(response)}")

    async def _authorized(
        self,
        method: str,
        path: str,
        token: SimklToken,
        on_token_refreshed: Callable[[SimklToken], Awaitable[None]] | None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send one call, renewing a stale or rejected access token once."""
        current = token
        for attempt in range(2):
            if attempt == 0 and current.needs_refresh:
                current = await self.refresh(current)
                if on_token_refreshed is not None:
                    await on_token_refreshed(current)
            response = await self._request(method, path, token=current.access_token, **kwargs)
            if response.status_code == 401 and attempt == 0 and current.refresh_token:
                current = await self.refresh(current)
                if on_token_refreshed is not None:
                    await on_token_refreshed(current)
                continue
            if response.status_code == 401:
                raise SimklAuthError("Simkl rejected the access token; relink required")
            return response
        raise SimklAuthError("Simkl rejected the refreshed access token; relink required")

    async def sync_history(
        self,
        token: SimklToken,
        payload: dict[str, Any],
        *,
        remove: bool = False,
        on_token_refreshed: Callable[[SimklToken], Awaitable[None]] | None = None,
    ) -> None:
        """Post a history payload, refreshing an expired token at most once."""
        path = "/sync/history/remove" if remove else "/sync/history"
        response = await self._authorized("POST", path, token, on_token_refreshed, payload=payload)
        if response.status_code == 409:
            # Simkl already has this watch from the last hour; nothing to add.
            return
        if response.status_code >= 400:
            detail = self._error_detail(response)
            retry_after = response.headers.get("retry-after")
            if retry_after:
                detail = f"{detail}, retry after {retry_after}s"
            raise SimklError(f"Simkl history sync failed: {detail}")

        data = self._parse_json(response) or {}
        not_found = data.get("not_found") if isinstance(data, dict) else None
        if isinstance(not_found, dict) and any(
            not_found.get(key) for key in ("movies", "shows", "episodes")
        ):
            logger.warning("Simkl could not resolve some synced items")

    async def scrobble(
        self,
        token: SimklToken,
        payload: dict[str, Any],
        action: str,
        *,
        allow_rewatch: bool = False,
        on_token_refreshed: Callable[[SimklToken], Awaitable[None]] | None = None,
    ) -> tuple[int, dict[str, Any] | None, str | None]:
        """Send one live playback update to ``/scrobble/{action}``.

        Returns the HTTP status, Simkl's JSON body when present, and a parsed
        ``Retry-After`` value. Callers interpret the status; this method only
        speaks HTTP and renews a rejected token once.
        """
        path = f"/scrobble/{action}"
        extra_params = {"allow_rewatch": "yes"} if action == "stop" and allow_rewatch else None
        response = await self._authorized(
            "POST",
            path,
            token,
            on_token_refreshed,
            payload=payload,
            params=extra_params,
        )
        retry_after = response.headers.get("retry-after")
        try:
            cooldown = str(float(retry_after)) if retry_after else None
        except ValueError:
            cooldown = None
        data = self._parse_json(response)
        return response.status_code, data if isinstance(data, dict) else None, cooldown

    async def search_file(
        self,
        token: SimklToken,
        file_name: str,
        on_token_refreshed: Callable[[SimklToken], Awaitable[None]] | None = None,
    ) -> dict[str, Any] | None:
        """Ask Simkl to identify an unmatched item from its file name."""
        if not file_name:
            return None
        response = await self._authorized(
            "POST",
            "/search/file/",
            token,
            on_token_refreshed,
            payload={"file": file_name},
        )
        if response.status_code >= 400:
            raise SimklError(f"Simkl file search failed: {self._error_detail(response)}")
        data = self._parse_json(response)
        return data if isinstance(data, dict) else None

    async def get_user_settings(
        self,
        token: SimklToken,
        on_token_refreshed: Callable[[SimklToken], Awaitable[None]] | None = None,
    ) -> dict[str, Any] | None:
        """Read the linked Simkl account's public settings and plan."""
        response = await self._authorized("GET", "/users/settings", token, on_token_refreshed)
        if response.status_code >= 400:
            raise SimklError(f"Simkl account lookup failed: {self._error_detail(response)}")
        data = self._parse_json(response)
        return data if isinstance(data, dict) else None

    async def get_activities(
        self,
        token: SimklToken,
        on_token_refreshed: Callable[[SimklToken], Awaitable[None]] | None = None,
    ) -> SimklActivities:
        """Read when each Simkl list last changed."""
        response = await self._authorized("GET", "/sync/activities", token, on_token_refreshed)
        if response.status_code >= 400:
            raise SimklError(f"Simkl activities failed: {self._error_detail(response)}")
        return SimklActivities.from_response(self._parse_json(response))

    async def get_all_items(
        self,
        token: SimklToken,
        *,
        date_from: str | None = None,
        on_token_refreshed: Callable[[SimklToken], Awaitable[None]] | None = None,
    ) -> SimklAllItems:
        """Read the whole history, or everything changed since ``date_from``."""
        params = {
            "extended": "full_anime_seasons",
            "episode_watched_at": "yes",
            "episode_tvdb_id": "yes",
            "include_all_episodes": "yes",
        }
        if date_from:
            params["date_from"] = date_from
        response = await self._authorized(
            "GET", "/sync/all-items", token, on_token_refreshed, params=params
        )
        if response.status_code == 400:
            raise SimklError("Simkl refused the import: this history is too large for one request")
        if response.status_code >= 400:
            raise SimklError(f"Simkl history import failed: {self._error_detail(response)}")
        return SimklAllItems.from_response(self._parse_json(response))
