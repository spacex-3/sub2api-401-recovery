from __future__ import annotations

import urllib.parse

import httpx

from .config import Settings


class BarkNotificationError(RuntimeError):
    pass


class BarkNotifier:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.transport = transport

    def send(self, title: str, body: str) -> bool:
        base_url = self.settings.bark_url.strip()
        if not base_url:
            return False

        parsed = urllib.parse.urlsplit(base_url)
        path = "/".join(
            (
                parsed.path.rstrip("/"),
                urllib.parse.quote(title, safe=""),
                urllib.parse.quote(body, safe=""),
            )
        )
        url = urllib.parse.urlunsplit(
            (parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment)
        )
        try:
            with httpx.Client(
                timeout=10.0,
                trust_env=True,
                transport=self.transport,
            ) as client:
                response = client.get(url, params={"group": "Sub2API Recovery"})
                response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise BarkNotificationError(
                f"Bark returned HTTP {exc.response.status_code}"
            ) from exc
        except httpx.HTTPError as exc:
            raise BarkNotificationError(
                f"Bark request failed ({type(exc).__name__})"
            ) from exc

        try:
            payload = response.json()
        except ValueError:
            return True
        if isinstance(payload, dict) and payload.get("code") not in {None, 200}:
            raise BarkNotificationError(f"Bark returned code {payload.get('code')}")
        return True
