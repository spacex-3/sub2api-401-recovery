from __future__ import annotations

from fastapi.testclient import TestClient

from app.oauth import TokenSet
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


def test_account_group_policy_api_updates_only_known_group(settings):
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
