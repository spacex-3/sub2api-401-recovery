from __future__ import annotations

import urllib.parse

import httpx
import pytest

from app.config import coerce_dashboard_setting
from app.notifications import BarkNotificationError, BarkNotifier


def test_bark_notifier_encodes_title_body_and_group(settings):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"code": 200})

    settings.bark_url = "https://api.day.app/device-key"
    notifier = BarkNotifier(settings, transport=httpx.MockTransport(handler))

    assert notifier.send("恢复成功", "账号：owner@example.com\n分组：team") is True
    assert len(requests) == 1
    path = urllib.parse.unquote(requests[0].url.path)
    assert path == "/device-key/恢复成功/账号：owner@example.com\n分组：team"
    assert requests[0].url.params["group"] == "Sub2API Recovery"


def test_bark_notifier_hides_push_url_from_errors(settings):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"code": 500})

    settings.bark_url = "https://api.day.app/private-device-key"
    notifier = BarkNotifier(settings, transport=httpx.MockTransport(handler))

    with pytest.raises(BarkNotificationError) as raised:
        notifier.send("title", "body")

    assert "private-device-key" not in str(raised.value)
    assert "HTTP 500" in str(raised.value)


def test_bark_url_requires_complete_http_url():
    assert coerce_dashboard_setting("bark_url", "https://api.day.app/device-key") == (
        "https://api.day.app/device-key"
    )
    with pytest.raises(ValueError):
        coerce_dashboard_setting("bark_url", "api.day.app/device-key")
