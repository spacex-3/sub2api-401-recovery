from __future__ import annotations

from urllib.parse import urlsplit

import httpx

from .config import Settings


class ProvenanceError(Exception):
    """A sanitized explanation suitable for recovery logs and administrator alerts."""


def account_origin(settings: Settings, account_id: int) -> dict:
    """Read monitor provenance using its existing administrator session protocol."""
    base = settings.degradation_monitor_url.rstrip("/")
    url = urlsplit(base)
    if (url.scheme != "https" or not url.hostname or url.username or url.password
            or url.path not in {"", "/"} or url.query or url.fragment or not settings.degradation_monitor_token):
        raise ProvenanceError("降智历史连接未配置完整（需要 HTTPS 地址和管理员口令）")
    try:
        with httpx.Client(base_url=base, timeout=25, follow_redirects=False) as client:
            response = client.post(
                "/api/admin/login",
                headers={"Origin": f"{url.scheme}://{url.netloc}"},
                json={"token": settings.degradation_monitor_token},
            )
            response.raise_for_status()
            response = client.get(f"/api/admin/account-probes/origins/{account_id}")
            response.raise_for_status()
            data = response.json()
    except (httpx.HTTPError, ValueError):
        raise ProvenanceError("降智历史查询失败，未执行移组") from None
    if not isinstance(data, dict) or type(data.get("account_id")) is not int or data["account_id"] != account_id:
        raise ProvenanceError("降智历史账号不匹配，未执行移组")
    for key in ("current_groups", "original_groups"):
        values = data.get(key)
        if values is None and key == "original_groups":
            values = []
        if not isinstance(values, list) or any(type(v) is not int or v <= 0 for v in values):
            raise ProvenanceError("降智历史分组数据无效，未执行移组")
        data[key] = set(values)
    if (data.get("status") not in {"ready", "unknown", "blocked"}
            or type(data.get("degraded_group")) is not int
            or not isinstance(data.get("plan"), str)):
        raise ProvenanceError("降智历史数据无效，未执行移组")
    return data
