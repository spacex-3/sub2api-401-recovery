from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from app.mailbox import MailboxError
from app.main import create_app
from app.version import APP_VERSION


def test_required_evidence_mount_must_not_share_database_filesystem(settings, tmp_path):
    settings.evidence_mount_required = True
    (tmp_path / "evidence").mkdir()

    with pytest.raises(ValueError, match="separate data filesystem"):
        settings.validate_runtime(require_sub2api=False)


def test_health_login_and_dashboard(settings):
    with TestClient(create_app(settings)) as client:
        assert client.get("/api/v1/healthz").status_code == 200
        homepage_response = client.get("/")
        homepage = homepage_response.text
        assert f"v{APP_VERSION}" in homepage
        assert "__APP_VERSION__" not in homepage
        assert homepage_response.headers["cache-control"] == "no-store"
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        assert login.status_code == 200
        token = login.json()["access_token"]
        dashboard = client.get("/api/v1/dashboard", headers={"Authorization": f"Bearer {token}"})
        assert dashboard.status_code == 200
        assert dashboard.json()["summary"]["accounts"] == 0
        assert dashboard.json()["sync"]["status"] == "never"


def test_accounts_endpoint_includes_accounts_beyond_default_database_page(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        for account_id in range(1, 202):
            runtime.db.upsert_account_snapshot(
                {"sub2api_account_id": account_id, "status": "healthy"}
            )
        runtime.db.replace_account_groups(201, [{"id": 15, "name": "team"}])

        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        all_accounts = client.get(
            "/api/v1/accounts",
            headers={"Authorization": f"Bearer {login.json()['access_token']}"},
        )
        response = client.get(
            "/api/v1/accounts?group_id=15",
            headers={"Authorization": f"Bearer {login.json()['access_token']}"},
        )

        assert all_accounts.status_code == 200
        assert all_accounts.json()["total"] == 201
        assert len(all_accounts.json()["items"]) == 201
        assert response.status_code == 200
        assert response.json()["total"] == 1
        last_account = next(item for item in response.json()["items"] if item["sub2api_account_id"] == 201)
        assert last_account["groups"] == [
            {
                "group_id": 15,
                "name": "team",
                "auto_relogin_enabled": 0,
                "scan_interval_seconds": 86400,
                "last_relogin_scan_at": None,
                    "credential_check_enabled": 0,
                    "credential_check_interval_seconds": 86400,
                    "last_credential_check_at": None,
                    "disabled_group_move_enabled": 0,
                    "disabled_group_target_id": None,
            }
        ]


def test_accounts_endpoint_filters_by_sub2api_group(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        runtime.db.upsert_account_snapshot({"sub2api_account_id": 501, "email": "team@example.com"})
        runtime.db.upsert_account_snapshot({"sub2api_account_id": 502, "email": "other@example.com"})
        runtime.db.replace_account_groups(501, [{"id": 15, "name": "team"}])

        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        response = client.get(
            "/api/v1/accounts?group_id=15",
            headers={"Authorization": f"Bearer {login.json()['access_token']}"},
        )

        assert response.status_code == 200
        assert response.json()["total"] == 1
        assert [item["sub2api_account_id"] for item in response.json()["items"]] == [501]


def test_task_list_and_detail_include_current_account_groups(settings):
    with TestClient(create_app(settings)) as client:
        runtime = client.app.state.runtime
        runtime.db.upsert_account_snapshot(
            {"sub2api_account_id": 503, "email": "logs@example.com", "status": "auth_failed"}
        )
        runtime.db.replace_account_groups(
            503,
            [{"id": 6, "name": "free"}, {"id": 15, "name": "team"}],
        )
        runtime.db.save_credentials(503, {"plan_type": "business"})
        runtime.db.upsert_account_snapshot(
            {"sub2api_account_id": 504, "email": "plain@example.com", "status": "healthy"}
        )
        task_id, _ = runtime.db.create_task(503, trigger="test")
        runtime.db.append_log(
            task_id,
            level="INFO",
            stage="email_code",
            message="Email verification code received and submitted",
        )
        runtime.db.finish_task(task_id, status="succeeded", stage="succeeded")
        task_without_email_code, _ = runtime.db.create_task(504, trigger="test")
        login = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "password"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        task_list = client.get("/api/v1/tasks", headers=headers)
        task_detail = client.get(f"/api/v1/tasks/{task_id}", headers=headers)

        expected = [
            {"group_id": 6, "name": "free"},
            {"group_id": 15, "name": "team"},
        ]
        listed = next(item for item in task_list.json()["items"] if item["id"] == task_id)
        assert listed["groups"] == expected
        assert listed["plan_type"] == "business"
        assert listed["used_email_verification"] == 1
        assert task_detail.json()["groups"] == expected
        assert task_detail.json()["plan_type"] == "business"
        assert task_detail.json()["used_email_verification"] == 1
        without_email_code = next(
            item for item in task_list.json()["items"] if item["id"] == task_without_email_code
        )
        assert without_email_code["used_email_verification"] == 0


def test_mailbox_pool_hides_password_until_explicit_secret_request(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        created = client.post(
            "/api/v1/mailboxes",
            headers=headers,
            json={"email": "pool@example.com", "password": "pool-secret"},
        )
        assert created.status_code == 201
        mailbox_id = created.json()["id"]

        listed = client.get("/api/v1/mailboxes", headers=headers)
        assert listed.status_code == 200
        assert "pool-secret" not in listed.text
        assert listed.json()["items"][0]["has_password"] == 1

        assert client.get(f"/api/v1/mailboxes/{mailbox_id}/secret").status_code == 401
        secret = client.get(f"/api/v1/mailboxes/{mailbox_id}/secret", headers=headers)
        assert secret.status_code == 200
        assert secret.json() == {"email": "pool@example.com", "password": "pool-secret"}
        assert secret.headers["cache-control"] == "private, no-store"


def test_task_evidence_requires_auth_and_is_scoped_to_its_task(settings):
    image = b"\x89PNG\r\n\x1a\naccount-disabled-page"
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime
        runtime.db.upsert_account_snapshot({"sub2api_account_id": 301, "status": "auth_failed"})
        task_id, _ = runtime.db.create_task(301, trigger="test")
        evidence_id = runtime.db.save_task_evidence(task_id, image)
        evidence_file = settings.evidence_dir + "/" + evidence_id + ".png.enc"
        with open(evidence_file, "rb") as encrypted_image:
            assert image not in encrypted_image.read()
        assert evidence_file.startswith(settings.evidence_dir)

        endpoint = f"/api/v1/tasks/{task_id}/evidence/{evidence_id}"
        assert client.get(endpoint).status_code == 401
        assert client.get(f"/api/v1/tasks/missing/evidence/{evidence_id}", headers=headers).status_code == 404
        response = client.get(endpoint, headers=headers)

        assert response.status_code == 200
        assert response.content == image
        assert response.headers["content-type"] == "image/png"
        assert response.headers["cache-control"] == "private, no-store"


def test_disabled_account_delete_preserves_logs_and_evidence_and_clears_materials(settings):
    image = b"\x89PNG\r\n\x1a\naccount-disabled-page"
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime
        runtime.db.upsert_account_snapshot(
            {"sub2api_account_id": 302, "email": "disabled@example.com", "status": "account_disabled"}
        )
        runtime.db.save_credentials(302, {"refresh_token": "encrypted-refresh", "openai_password": "encrypted-password"})
        task_id, _ = runtime.db.create_task(302, trigger="test")
        runtime.db.finish_task(task_id, status="failed", stage="account_disabled", error_reason="account_deactivated")
        evidence_id = runtime.db.save_task_evidence(task_id, image)
        runtime.db.append_log(
            task_id,
            level="ERROR",
            stage="account_disabled",
            message="account_deactivated",
            detail={"evidence_id": evidence_id, "screenshot_saved": True},
        )
        deleted_remote_ids = []
        runtime.sub2api.get_account = lambda account_id: {"id": account_id, "email": "disabled@example.com"}
        runtime.sub2api.delete_account = deleted_remote_ids.append

        response = client.request(
            "DELETE",
            "/api/v1/accounts/disabled",
            headers=headers,
            json={"account_ids": [302], "confirmation": "DELETE"},
        )

        assert response.status_code == 200
        assert response.json()["deleted"] == [{"account_id": 302, "email": "disabled@example.com"}]
        assert deleted_remote_ids == [302]
        assert runtime.db.get_mapping(302)["status"] == "account_deleted"
        assert runtime.db.get_mapping(302)["remote_present"] == 0
        assert runtime.db.load_credentials(302) == {}
        assert runtime.db.get_task_evidence(task_id, evidence_id)["image"] == image
        assert [log["stage"] for log in runtime.db.list_logs(task_id)][-1] == "account_deleted"

        task_response = client.get(f"/api/v1/tasks/{task_id}", headers=headers)
        assert task_response.status_code == 200
        assert task_response.json()["sub2api_account_id"] == 302
        assert task_response.json()["logs"][-1]["stage"] == "account_deleted"

        retry_response = client.post(f"/api/v1/tasks/{task_id}/retry", headers=headers)
        assert retry_response.status_code == 409


def test_disabled_account_delete_refuses_non_disabled_accounts(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime
        runtime.db.upsert_account_snapshot({"sub2api_account_id": 303, "status": "auth_failed"})
        task_id, _ = runtime.db.create_task(303, trigger="test")
        runtime.db.finish_task(task_id, status="failed", stage="failed", error_reason="401")
        runtime.db.upsert_account_snapshot(
            {"sub2api_account_id": 304, "email": "disabled@example.com", "status": "account_disabled"}
        )
        disabled_task_id, _ = runtime.db.create_task(304, trigger="test")
        runtime.db.finish_task(
            disabled_task_id,
            status="failed",
            stage="account_disabled",
            error_reason="account_deactivated",
        )
        deleted_remote_ids = []
        runtime.sub2api.delete_account = deleted_remote_ids.append
        runtime.sub2api.get_account = lambda account_id: {"id": account_id, "email": "disabled@example.com"}

        response = client.request(
            "DELETE",
            "/api/v1/accounts/disabled",
            headers=headers,
            json={"account_ids": [304, 303], "confirmation": "DELETE"},
        )

        assert response.status_code == 409
        assert deleted_remote_ids == []


def test_missing_account_task_is_not_retryable_and_is_marked_deleted(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime
        runtime.db.upsert_account_snapshot(
            {"sub2api_account_id": 279, "email": "missing@example.com", "status": "failed"}
        )
        task_id, _ = runtime.db.create_task(279, trigger="automatic-scan")
        runtime.db.finish_task(
            task_id,
            status="failed",
            stage="failed",
            failure_class="UNKNOWN",
            error_reason="get_account: account not found",
        )

        tasks = client.get("/api/v1/tasks", headers=headers)
        task = next(item for item in tasks.json()["items"] if item["id"] == task_id)
        assert task["account_status"] == "account_deleted"

        retry = client.post(f"/api/v1/tasks/{task_id}/retry", headers=headers)
        assert retry.status_code == 409
        assert runtime.db.get_mapping(279)["status"] == "account_deleted"


def test_dashboard_settings_are_encrypted_and_reloadable(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        token = login.json()["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        current = client.get("/api/v1/settings", headers=headers)
        assert current.status_code == 200
        assert "admin-key" not in current.text
        sub2api = next(
            field
            for group in current.json()["groups"]
            for field in group["fields"]
            if field["key"] == "sub2api_admin_key"
        )
        assert sub2api["value"] == ""
        assert sub2api["configured"] is True

        updated = client.put(
            "/api/v1/settings",
            headers=headers,
            json={
                "values": {
                    "sub2api_base_url": "http://sub2api.changed",
                    "sub2api_admin_key": "replacement-key",
                    "scan_interval_seconds": 30,
                    "outlook_security_email": "recovery@163.com",
                    "bark_url": "https://api.day.app/private-device-key",
                }
            },
        )
        assert updated.status_code == 200
        assert settings.sub2api_base_url == "http://sub2api.changed"
        assert settings.sub2api_admin_key == "replacement-key"
        assert settings.scan_interval_seconds == 30
        assert settings.outlook_security_email == "recovery@163.com"
        assert settings.bark_url == "https://api.day.app/private-device-key"
        assert b"replacement-key" not in open(settings.database_path, "rb").read()
        assert b"private-device-key" not in open(settings.database_path, "rb").read()
        assert "private-device-key" not in updated.text

        reset = client.delete("/api/v1/settings", headers=headers)
        assert reset.status_code == 200
        assert settings.sub2api_base_url == "http://sub2api.test"
        assert settings.sub2api_admin_key == "admin-key"


def test_outlook_security_email_setting_accepts_supported_mailboxes_and_rejects_others(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        accepted = client.put(
            "/api/v1/settings",
            headers=headers,
            json={"values": {"outlook_security_email": "recovery@outlook.com"}},
        )
        rejected = client.put(
            "/api/v1/settings",
            headers=headers,
            json={"values": {"outlook_security_email": "recovery@example.com"}},
        )

        assert accepted.status_code == 200
        assert settings.outlook_security_email == "recovery@outlook.com"
        assert rejected.status_code == 422
        assert "163 or Outlook" in rejected.json()["detail"]


def test_pending_mailbox_verification_requires_dashboard_auth_and_163_setup(settings):
    with TestClient(create_app(settings)) as client:
        assert client.post("/api/v1/mailboxes/verify-pending").status_code == 401
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        response = client.post("/api/v1/mailboxes/verify-pending", headers=headers)

        assert response.status_code == 409
        assert "备用验证邮箱" in response.json()["detail"]


def test_pending_mailbox_verification_runs_as_a_confirmed_background_batch(settings):
    settings.outlook_security_email = "recovery@163.com"
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime
        runtime.db.upsert_mailbox("recovery@163.com", "163-web-password")
        target_id = runtime.db.upsert_mailbox("pending@outlook.com", "outlook-password")
        other_id = runtime.db.upsert_mailbox("other@outlook.com", "other-password")
        runtime.db.mark_mailbox_status("pending@outlook.com", "webmail_verification_required")
        runtime.db.mark_mailbox_status("other@outlook.com", "webmail_verification_required")
        runtime.coordinator.verification_code_reader.validate_access = lambda email, password: None

        class WorkingVerifier:
            def find_account_disabled_message(self, email, password, *, since):
                assert email == "pending@outlook.com"
                assert password == "outlook-password"
                return None

        runtime.coordinator.webmail_verifier = WorkingVerifier()
        response = client.post(
            "/api/v1/mailboxes/verify-pending",
            headers=headers,
            json={"mailbox_ids": [target_id]},
        )

        assert response.status_code == 202
        assert response.json() == {"accepted": True, "count": 1}
        assert runtime.db.get_mailbox(target_id)["status"] == "available"
        assert runtime.db.get_mailbox(other_id)["status"] == "webmail_verification_required"


def test_pending_mailbox_batch_marks_163_web_login_failure_without_changing_outlook_status(settings):
    settings.outlook_security_email = "recovery@163.com"
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime
        runtime.db.upsert_mailbox("recovery@163.com", "163-web-password")
        target_id = runtime.db.upsert_mailbox("pending@outlook.com", "outlook-password")
        runtime.db.mark_mailbox_status("pending@outlook.com", "webmail_verification_required")

        def reject_access(email, password):
            raise MailboxError(
                "IMAP rejected the mailbox login",
                retryable=False,
                code="163_login_rejected",
            )

        runtime.coordinator.verification_code_reader.validate_access = reject_access
        response = client.post("/api/v1/mailboxes/verify-pending", headers=headers)

        assert response.status_code == 202
        assert response.json() == {"accepted": True, "count": 1}
        source_mailbox = next(item for item in runtime.db.list_mailboxes() if item["email"] == "recovery@163.com")
        assert source_mailbox["status"] == "webmail_rejected"
        assert runtime.db.get_mailbox(target_id)["status"] == "webmail_verification_required"


def test_account_materials_can_be_saved_partially_without_exposing_secrets(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime
        runtime.db.upsert_account_snapshot(
            {"sub2api_account_id": 77, "email": "old@example.com", "status": "auth_failed"}
        )

        response = client.put(
            "/api/v1/accounts/77/materials",
            headers=headers,
            json={
                "email": "owner@example.com",
                "email_password": "mail-pass",
                "openai_password": "gpt-pass",
                "totp_secret": "",
            },
        )

        assert response.status_code == 200
        body = response.json()
        assert body["automation_ready"] is True
        assert body["automation_complete"] is False
        assert body["automation_configured_count"] == 3
        assert body["automation_materials_checked"] is True
        assert body["automation_missing"] == ["2FA 密钥"]
        assert "mail-pass" not in response.text
        assert "gpt-pass" not in response.text
        assert b"mail-pass" not in open(settings.database_path, "rb").read()
        assert b"gpt-pass" not in open(settings.database_path, "rb").read()


def test_new_account_enrollment_keeps_login_materials_private(settings):
    settings.playwright_enabled = True
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        response = client.post(
            "/api/v1/account-enrollments",
            headers=headers,
            json={
                "email": "owner@example.com",
                "email_password": "mail-secret",
                "openai_password": "openai-secret",
                "totp_secret": "totp-secret",
            },
        )

        assert response.status_code == 202
        enrollment_id = response.json()["id"]
        assert response.json()["status"] == "queued"
        assert "mail-secret" not in response.text
        assert "openai-secret" not in response.text
        assert "totp-secret" not in response.text

        status = client.get(f"/api/v1/account-enrollments/{enrollment_id}", headers=headers)
        assert status.status_code == 200
        assert "materials" not in status.json()
        assert "auth_url" not in status.json()
        raw_database = open(settings.database_path, "rb").read()
        assert b"mail-secret" not in raw_database
        assert b"openai-secret" not in raw_database
        assert b"totp-secret" not in raw_database


def test_new_account_enrollment_requires_browser_automation_to_be_enabled(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        response = client.post(
            "/api/v1/account-enrollments",
            headers={"Authorization": f"Bearer {login.json()['access_token']}"},
            json={"email": "owner@example.com", "openai_password": "openai-secret"},
        )

        assert response.status_code == 409
        assert "启用浏览器自动授权" in response.json()["detail"]


def test_unchecked_account_materials_are_not_reported_as_missing(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime
        runtime.db.upsert_account_snapshot(
            {"sub2api_account_id": 78, "email": "untested@example.com", "status": "healthy"}
        )

        response = client.get("/api/v1/accounts/78", headers=headers)

        assert response.status_code == 200
        body = response.json()
        assert body["automation_materials_checked"] is False
        assert body["automation_configured_count"] == 1


def test_dashboard_setting_profiles_can_switch_complete_configs(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"})
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        created = client.post(
            "/api/v1/settings/profiles",
            headers=headers,
            json={"name": "default-profile"},
        )
        assert created.status_code == 200
        profile = created.json()["profiles"][0]
        assert profile["name"] == "default-profile"
        assert profile["active"] is False
        assert b"admin-key" not in open(settings.database_path, "rb").read()

        changed = client.put(
            "/api/v1/settings",
            headers=headers,
            json={"values": {"scan_interval_seconds": 45}},
        )
        assert changed.status_code == 200
        assert settings.scan_interval_seconds == 45
        assert changed.json()["active_profile_id"] is None

        activated = client.post(
            f"/api/v1/settings/profiles/{profile['id']}/activate",
            headers=headers,
        )
        assert activated.status_code == 200
        assert settings.scan_interval_seconds == 10
        assert activated.json()["active_profile_id"] == profile["id"]

        deleted = client.delete(
            f"/api/v1/settings/profiles/{profile['id']}",
            headers=headers,
        )
        assert deleted.status_code == 200
        assert deleted.json()["profiles"] == []


def test_probe_credential_check_requires_bearer_and_valid_scope(settings, monkeypatch):
    with TestClient(create_app(settings)) as client:
        called = []
        def check(account_id, evidence, groups):
            called.append((account_id, evidence, groups))
            return {"account_id": account_id, "status": "healthy"}
        monkeypatch.setattr(client.app.state.runtime.coordinator, "check_probe_credentials", check)
        path = "/api/v1/accounts/71/credential-check"
        body = {"evidence_id": "round_cafe", "expected_group_ids": [15]}
        assert client.post(path, json=body).status_code == 401
        token = client.post("/api/v1/auth/login", json={"username": "admin", "password": "password"}).json()["access_token"]
        client.cookies.set("recovery_session", token)
        assert client.post(path, json=body).status_code == 403
        assert client.post(path, json=body, headers={"Authorization": "Bearer invalid"}).status_code == 401
        headers = {"Authorization": f"Bearer {token}"}
        for invalid in [
            {**body, "evidence_id": "arbitrary-secret"},
            {**body, "expected_group_ids": []},
            {**body, "expected_group_ids": [-1]},
        ]:
            assert client.post(path, json=invalid, headers=headers).status_code == 422
        assert called == []
        response = client.post(path, json=body, headers=headers)
        assert response.status_code == 200
        assert response.json() == {"account_id": 71, "status": "healthy"}
        assert called == [(71, "round_cafe", {15})]
