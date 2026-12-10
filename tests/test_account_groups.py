from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.oauth import TokenSet
from app.sub2api import Sub2APIClient
from app.main import create_app
from app.recovery import RecoveryCoordinator, RecoveryRuntime


class GroupedAuthFailureSub2API:
    accounts = [
        {
            "id": 44,
            "email": "grouped@example.com",
            "status": "active",
            "oauth_error": "invalid_grant",
            "groups": [{"id": 12, "name": "需定期重登"}],
        }
    ]

    def __init__(self):
        self.get_account_calls = 0

    def list_accounts(self):
        return self.accounts

    def get_account(self, account_id):
        self.get_account_calls += 1
        return {
            "id": account_id,
            "notes": "邮箱: grouped@example.com\nOpenAI密码: openai-password",
        }


class NoopOAuth:
    def refresh_token(self, *args, **kwargs):
        return TokenSet(access_token="", refresh_token="", id_token="", expires_at=0, expires_in=0)


def test_account_group_policy_is_disabled_by_default_and_exposed_on_accounts(database):
    database.upsert_account_snapshot({"sub2api_account_id": 41, "email": "group@example.com"})
    database.replace_account_groups(41, [{"id": 9, "name": "需要重登"}])

    group = database.list_account_groups()[0]
    assert group["name"] == "需要重登"
    assert group["account_count"] == 1
    assert group["auto_relogin_enabled"] == 0
    assert group["credential_check_enabled"] == 0
    assert group["credential_check_interval_seconds"] == 86400
    assert group["disabled_group_move_enabled"] == 0
    assert group["disabled_group_target_id"] is None
    assert database.account_groups_for(41)[0]["group_id"] == 9
    assert database.due_relogin_groups() == []
    assert database.due_credential_check_groups() == []


def test_enabled_account_group_policy_is_due_then_records_scan(database):
    database.upsert_account_snapshot({"sub2api_account_id": 42, "email": "due@example.com"})
    database.replace_account_groups(42, [{"id": 10, "name": "定期重登"}])

    updated = database.update_account_group_policy(
        10, auto_relogin_enabled=True, scan_interval_seconds=3600
    )
    assert updated["auto_relogin_enabled"] == 1
    assert [group["group_id"] for group in database.due_relogin_groups()] == [10]

    database.mark_relogin_groups_scanned({10})
    assert database.due_relogin_groups() == []


def test_enabled_credential_check_policy_is_due_then_records_check(database):
    database.upsert_account_snapshot({"sub2api_account_id": 142, "email": "check@example.com"})
    database.replace_account_groups(142, [{"id": 110, "name": "凭证检查"}])

    updated = database.update_account_group_policy(
        110,
        auto_relogin_enabled=False,
        scan_interval_seconds=86400,
        credential_check_enabled=True,
        credential_check_interval_seconds=3600,
    )

    assert updated["credential_check_enabled"] == 1
    assert updated["credential_check_interval_seconds"] == 3600
    assert [group["group_id"] for group in database.due_credential_check_groups()] == [110]
    assert database.accounts_for_groups({110})[0]["sub2api_account_id"] == 142

    database.mark_credential_check_groups_checked({110})
    assert database.due_credential_check_groups() == []


def test_account_group_policy_api_updates_only_known_group(settings, monkeypatch):
    monkeypatch.setattr(Sub2APIClient, "list_groups", lambda self: [])
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        database = client.app.state.runtime.db
        database.upsert_account_snapshot({"sub2api_account_id": 43, "email": "api@example.com"})
        database.replace_account_groups(43, [{"id": 11, "name": "API 分组"}])

        updated = client.put(
            "/api/v1/account-groups/11/policy",
            headers=headers,
            json={"auto_relogin_enabled": True, "scan_interval_seconds": 900},
        )

        assert updated.status_code == 200
        assert updated.json()["auto_relogin_enabled"] == 1
        assert updated.json()["scan_interval_seconds"] == 900
        assert updated.json()["credential_check_enabled"] == 0
        groups = client.get("/api/v1/account-groups", headers=headers)
        assert groups.json()["items"][0]["name"] == "API 分组"


def test_account_group_policy_api_updates_credential_check_fields(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        database = client.app.state.runtime.db
        database.upsert_account_snapshot({"sub2api_account_id": 143, "email": "api-check@example.com"})
        database.replace_account_groups(143, [{"id": 111, "name": "API 凭证检查"}])

        updated = client.put(
            "/api/v1/account-groups/111/policy",
            headers=headers,
            json={
                "auto_relogin_enabled": False,
                "scan_interval_seconds": 86400,
                "credential_check_enabled": True,
                "credential_check_interval_seconds": 21600,
            },
        )

        assert updated.status_code == 200
        assert updated.json()["credential_check_enabled"] == 1
        assert updated.json()["credential_check_interval_seconds"] == 21600


def test_account_group_policy_api_configures_disabled_account_target(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        database = client.app.state.runtime.db
        database.upsert_account_snapshot({"sub2api_account_id": 144, "email": "source@example.com"})
        database.replace_account_groups(144, [{"id": 112, "name": "来源"}])
        database.upsert_account_snapshot({"sub2api_account_id": 145, "email": "target@example.com"})
        database.replace_account_groups(145, [{"id": 113, "name": "封号归档"}])

        updated = client.put(
            "/api/v1/account-groups/112/policy",
            headers=headers,
            json={
                "auto_relogin_enabled": False,
                "scan_interval_seconds": 86400,
                "credential_check_enabled": False,
                "credential_check_interval_seconds": 86400,
                "disabled_group_move_enabled": True,
                "disabled_group_target_id": 113,
            },
        )

        assert updated.status_code == 200
        assert updated.json()["disabled_group_move_enabled"] == 1
        assert updated.json()["disabled_group_target_id"] == 113

        invalid = client.put(
            "/api/v1/account-groups/112/policy",
            headers=headers,
            json={
                "auto_relogin_enabled": False,
                "scan_interval_seconds": 86400,
                "disabled_group_move_enabled": True,
                "disabled_group_target_id": 112,
            },
        )
        assert invalid.status_code == 422


def test_group_policy_gates_automatic_relogin_queue(database, settings):
    settings.scan_probe_active_accounts = False
    sub2api = GroupedAuthFailureSub2API()
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, NoopOAuth(), settings)
    )

    disabled = coordinator.scan()
    assert disabled["queued"] == 0
    assert database.get_mapping(44)["status"] == "auth_failed"
    assert sub2api.get_account_calls == 0

    database.update_account_group_policy(
        12, auto_relogin_enabled=True, scan_interval_seconds=3600
    )
    enabled = coordinator.scan()
    assert enabled["queued"] == 1
    assert database.list_tasks(limit=10)[0]["trigger"] == "automatic-scan"


@pytest.mark.parametrize("failure", [
    httpx.Response(503, json={"message": "unavailable"}),
    httpx.Response(200, json={"data": {"unexpected": []}}),
    httpx.Response(200, json={"data": [{"id": "invalid", "name": "bad", "platform": "openai"}]}),
])
def test_group_catalog_exposes_empty_targets_and_preserves_policy_on_failure(settings, monkeypatch, failure):
    clock = [100.0]
    monkeypatch.setattr("app.main.monotonic", lambda: clock[0])
    calls = []
    response = [httpx.Response(200, json={"code": 0, "data": [
        {"id": 10, "name": "renamed source", "platform": "openai"},
        {"id": 21, "name": "free封号", "platform": "openai"},
        {"id": 22, "name": "team封号", "platform": "openai"},
        {"id": 23, "name": "other platform", "platform": "anthropic"},
    ]})]

    def handler(request):
        calls.append(request.url.path)
        assert request.method == "GET"
        assert request.url.path == "/api/v1/admin/groups/all"
        return response[0]

    with TestClient(create_app(settings)) as client:
        rt = client.app.state.runtime
        rt.sub2api.close()
        rt.sub2api = Sub2APIClient(settings, transport=httpx.MockTransport(handler))
        db = rt.db
        db.upsert_account_snapshot({"sub2api_account_id": 41, "email": "source@example.com"})
        db.replace_account_groups(41, [{"id": 10, "name": "source"}])
        db.update_account_group_policy(10, auto_relogin_enabled=True, scan_interval_seconds=900)
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        assert client.get("/api/v1/account-groups").status_code == 401
        assert calls == []
        result = client.get("/api/v1/account-groups", headers=headers)
        assert result.status_code == 200
        groups = {g["group_id"]: g for g in result.json()["items"]}
        assert set(groups) == {10, 21, 22}
        assert groups[10]["name"] == "renamed source"
        assert groups[10]["account_count"] == 1
        assert groups[10]["auto_relogin_enabled"] == 1
        assert groups[10]["scan_interval_seconds"] == 900
        assert groups[21]["account_count"] == groups[22]["account_count"] == 0
        assert groups[21]["auto_relogin_enabled"] == groups[22]["credential_check_enabled"] == 0
        assert db.account_groups_for(41)[0]["group_id"] == 10
        updated = client.put("/api/v1/account-groups/10/policy", headers=headers, json={
            "auto_relogin_enabled": True, "scan_interval_seconds": 900,
            "disabled_group_move_enabled": True, "disabled_group_target_id": 22,
        })
        assert updated.status_code == 200
        before = db.list_account_groups()
        # Polls reuse the catalog; later outages/malformed responses retain all policies.
        response[0] = failure
        client.get("/api/v1/account-groups", headers=headers)
        assert len(calls) == 1
        clock[0] += 31
        cached = client.get("/api/v1/account-groups", headers=headers)
        assert cached.status_code == 200
        assert cached.json()["items"] == before
        assert len(calls) == 2
        # A settings reload invalidates the cache for a changed upstream connection.
        rt.reload_settings()
        rt.sub2api.close()
        rt.sub2api = Sub2APIClient(settings, transport=httpx.MockTransport(handler))
        client.get("/api/v1/account-groups", headers=headers)
        assert len(calls) == 3


def test_monitor_origin_requires_https_auth_and_valid_identity(settings, monkeypatch):
    from app.degradation import ProvenanceError, account_origin
    settings.degradation_monitor_url = "https://monitor.test"
    settings.degradation_monitor_token = "synthetic-monitor-token"
    response = {"account_id": 41, "current_groups": [18], "original_groups": [19],
                "degraded_group": 18, "status": "ready", "plan": "plus"}
    paths = []
    real_client = httpx.Client

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/api/admin/login":
            assert request.headers["origin"] == "https://monitor.test"
            return httpx.Response(200, headers={"set-cookie": "session=synthetic; Secure; Path=/"}, json={"csrf_token": "test"})
        assert request.headers["cookie"] == "session=synthetic"
        return httpx.Response(200, json=response)

    monkeypatch.setattr("app.degradation.httpx.Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    assert account_origin(settings, 41)["original_groups"] == {19}
    response["account_id"] = 42
    with pytest.raises(ProvenanceError, match="账号不匹配"):
        account_origin(settings, 41)
    settings.degradation_monitor_url = "http://monitor.test"
    before = len(paths)
    with pytest.raises(ProvenanceError, match="HTTPS"):
        account_origin(settings, 41)
    assert len(paths) == before
