from __future__ import annotations

import pytest

from app.classifier import Classification, FailureClass
from app.oauth import TokenSet
from app.oauth import OAuthError
from app.automatic_browser import AutomaticBrowserError
from app.mailbox import MailboxError, MailboxEvidence
from app.note_credentials import NoteCredentials
from app.recovery import (
    RecoveryCoordinator,
    RecoveryFailure,
    RecoveryRuntime,
    _select_upstream_probe_model,
)
from app.sub2api import AccountTestResult, Sub2APIError
from app.replacement import route_replacement


class FakeSub2API:
    def __init__(self):
        self.applied = []
        self.recovered = []

    def native_refresh(self, account_id):
        raise Sub2APIError("native_refresh", 400, "native refresh unavailable")

    def export_account_credentials(self, account_id):
        return None

    def apply_oauth_credentials(self, account_id, credentials, extra=None, **kwargs):
        self.applied.append((account_id, credentials.copy(), extra or {}))
        return {"id": account_id}

    def inspect_account(self, account_id):
        return AccountTestResult(True, 200, "connection test passed", None)

    def list_account_models(self, account_id):
        return [{"id": "gpt-6-luna", "type": "model"}]

    def probe_account_with_model(self, account_id, model_id):
        return AccountTestResult(True, 200, "upstream probe passed", None)

    def recover_state(self, account_id):
        self.recovered.append(account_id)
        return {}

    def set_schedulable(self, account_id, schedulable=True):
        return {}


class ReplacementSub2API(FakeSub2API):
    def __init__(self):
        super().__init__()
        self.created = []
        self.disabled = []
        self.moves = []
        self.rows = {
            7: {"id": 7, "platform": "openai", "type": "oauth", "status": "error", "schedulable": False,
                "credentials": {"email": "demo@example.com", "chatgpt_account_id": "acct-old", "plan_type": "team"},
                "group_ids": [3, 9]},
            42: {"id": 42, "platform": "openai", "type": "oauth", "status": "active", "schedulable": True,
                 "credentials": {"email": "demo@example.com", "chatgpt_account_id": "acct-new", "plan_type": "free"},
                 "group_ids": []},
        }

    def list_groups(self):
        return [{"id": i, "name": n} for i, n in [(1, "free"), (2, "team"), (3, "0刀team"), (9, "other")]]

    def get_account(self, account_id):
        return self.rows[account_id]

    def move_account_between_groups(self, account_id, *, source_group_ids, target_group_ids,
                                    expected_group_ids, expected_plan_type):
        item = self.rows[account_id]
        assert set(item["group_ids"]) == expected_group_ids
        assert item["credentials"]["plan_type"] == expected_plan_type
        self.moves.append(account_id)
        item["group_ids"] = sorted((expected_group_ids - source_group_ids) | target_group_ids)
        return item

    def list_accounts(self):
        return []

    def create_account(self, payload):
        self.created.append(payload)
        return {"id": 42, "name": payload["name"], "email": payload["credentials"]["email"], "type": "oauth"}

    def set_schedulable(self, account_id, schedulable=True):
        self.disabled.append((account_id, schedulable))
        return {}


class ScanSub2API(FakeSub2API):
    def __init__(self):
        super().__init__()
        self.accounts = [{"id": 7, "email": "present@example.com", "status": "active"}]

    def list_accounts(self):
        return self.accounts


class MaterialSyncSub2API(ScanSub2API):
    def get_account(self, account_id):
        return {
            "id": account_id,
            "notes": "邮箱: owner@example.com\nOpenAI密码: gpt-pass",
        }


class NewlyDiscoveredMaterialSub2API(ScanSub2API):
    def __init__(self):
        super().__init__()
        self.get_account_calls = 0

    def get_account(self, account_id):
        self.get_account_calls += 1
        return {
            "id": account_id,
            "notes": "邮箱: owner@example.com\nOpenAI密码: gpt-pass",
        }


class AuthFailureScanSub2API(ScanSub2API):
    def __init__(self, notes: str):
        super().__init__()
        self.accounts = [
            {
                "id": 7,
                "email": "present@example.com",
                "status": "active",
                "oauth_error": "invalid_grant",
            }
        ]
        self.notes = notes

    def get_account(self, account_id):
        return {"id": account_id, "notes": self.notes}


class ErrorScanSub2API(ScanSub2API):
    def __init__(self):
        super().__init__()
        self.accounts = [
            {
                "id": 292,
                "email": "workspace@example.com",
                "status": "error",
                "error_message": '{"code":"deactivated_workspace"}',
            }
        ]


class RateLimitScanSub2API(ScanSub2API):
    def __init__(self):
        super().__init__()
        self.accounts = [
            {
                "id": 316,
                "email": "limited@example.com",
                "status": "active",
                "error_message": 'API returned 429: {"error":{"type":"usage_limit_reached","message":"The usage limit has been reached"}}',
            }
        ]


class FreshRemoteCredentialsSub2API(ScanSub2API):
    def __init__(self):
        super().__init__()
        self.accounts = [
            {
                "id": 7,
                "email": "present@example.com",
                "status": "active",
                "credentials": {"expires_at": "2099-01-01T00:00:00Z"},
            }
        ]

class FakeOAuth:
    def refresh_token(self, refresh_token, previous=None):
        return TokenSet(
            access_token="new-access",
            refresh_token="new-refresh",
            id_token="",
            expires_at=1890000000,
            expires_in=3600,
            client_id="client",
            email="demo@example.com",
            chatgpt_account_id="acct-1",
            plan_type="free",
        )


class ReauthOAuth:
    def refresh_token(self, refresh_token, previous=None):
        raise OAuthError("invalid_grant", error_code="invalid_grant", reauth_required=True)


class CapturingNotifier:
    def __init__(self):
        self.messages = []

    def send(self, title, body):
        self.messages.append((title, body))
        return True


class UsageCheckSub2API(FakeSub2API):
    def __init__(self, response):
        super().__init__()
        self.response = response
        self.usage_calls = []

    def query_account_usage_batch(self, account_ids, *, force=True):
        self.usage_calls.append((list(account_ids), force))
        return self.response


def test_confirmed_401_skips_both_refresh_paths_and_starts_oauth(database, settings):
    settings.playwright_enabled = True

    class CountingSub2API(FakeSub2API):
        native_refresh_calls = 0

        def native_refresh(self, account_id):
            self.native_refresh_calls += 1
            return super().native_refresh(account_id)

    class CountingOAuth(ReauthOAuth):
        refresh_calls = 0

        def refresh_token(self, refresh_token, previous=None):
            self.refresh_calls += 1
            return super().refresh_token(refresh_token, previous)

    database.upsert_account_snapshot(
        {"sub2api_account_id": 80, "email": "confirmed-401@example.com", "status": "auth_failed"}
    )
    database.save_credentials(
        80,
        {
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "email": "confirmed-401@example.com",
            "openai_password": "openai-password",
        },
    )
    database.update_account_state(
        80,
        status="auth_failed",
        failure_class=FailureClass.AUTH_FAILURE.value,
        failure_reason="Authentication failed (401): token_revoked",
        mark_401=True,
    )
    sub2api = CountingSub2API()
    oauth = CountingOAuth()
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, oauth, settings))
    browser_calls = []

    def stop_browser_for_test(auth_url, material, **kwargs):
        browser_calls.append(auth_url)
        raise AutomaticBrowserError("test stops before external browser interaction", stage="totp", retryable=False)

    coordinator.automatic_browser.run = stop_browser_for_test
    task_id, _ = coordinator.enqueue_recovery(80, trigger="manual-recover")
    task = database.claim_next_task("test-worker")

    coordinator.execute_task(task)

    final_task = database.get_task(task_id)
    assert final_task["status"] == "failed"
    assert final_task["stage"] == "totp"
    assert final_task["auth_session_id"]
    assert len(browser_calls) == 1
    assert "/oauth/authorize" in browser_calls[0]
    assert sub2api.native_refresh_calls == 0
    assert oauth.refresh_calls == 0
    assert not any(log["stage"] in {"native_refresh", "refresh_token"} for log in database.list_logs(task_id))
    direct_oauth_logs = [
        log["message"]
        for log in database.list_logs(task_id)
        if log["stage"] == "automatic_reauthorization"
    ]
    assert "Sub2API confirmed OAuth 401; starting OAuth reauthorization" in direct_oauth_logs
    assert not any("native" in message or "refresh-token" in message for message in direct_oauth_logs)


class ReplacementOAuth:
    def __init__(self, *, organization_id="", chatgpt_account_id="acct-new"):
        self.organization_id = organization_id
        self.chatgpt_account_id = chatgpt_account_id

    def exchange_code(self, *, code, code_verifier, redirect_uri):
        assert code == "authorization-code"
        assert code_verifier
        assert redirect_uri
        return TokenSet(
            access_token="replacement-access",
            refresh_token="replacement-refresh",
            id_token="",
            expires_at=1890000000,
            expires_in=3600,
            client_id="client",
            email="demo@example.com",
            plan_type="free",
            chatgpt_account_id=self.chatgpt_account_id,
            organization_id=self.organization_id,
        )


def test_scan_reconciles_local_accounts_with_remote_accounts(database, settings):
    database.upsert_account_snapshot({"sub2api_account_id": 7, "email": "present@example.com", "status": "active"})
    database.upsert_account_snapshot({"sub2api_account_id": 8, "email": "removed@example.com", "status": "active"})
    settings.scan_probe_active_accounts = False
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, ScanSub2API(), FakeOAuth(), settings))

    result = coordinator.scan()

    assert result["found"] == 1
    assert result["removed"] == 1
    assert [row["sub2api_account_id"] for row in database.list_accounts()] == [7]


def test_scan_marks_deactivated_workspace_as_account_error(database, settings):
    database.upsert_account_snapshot(
        {"sub2api_account_id": 292, "email": "workspace@example.com", "status": "healthy"}
    )
    settings.scan_probe_active_accounts = False
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, ErrorScanSub2API(), FakeOAuth(), settings)
    )

    result = coordinator.scan()

    assert result["found"] == 1
    mapping = database.get_mapping(292)
    assert mapping["status"] == "account_error"
    assert mapping["failure_class"] == "ACCOUNT_ERROR"
    assert mapping["failure_reason"] == "Sub2API workspace is deactivated"


def test_scan_marks_429_as_rate_limited_without_creating_recovery_task(database, settings):
    settings.scan_probe_active_accounts = False
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, RateLimitScanSub2API(), FakeOAuth(), settings)
    )

    result = coordinator.scan()

    assert result["queued"] == 0
    assert database.list_tasks(limit=10) == []
    mapping = database.get_mapping(316)
    assert mapping["status"] == "rate_limited"
    assert mapping["failure_class"] == FailureClass.RATE_LIMIT.value


def test_scan_clears_stale_material_block_when_remote_credentials_are_current(database, settings):
    settings.scan_probe_active_accounts = False
    database.upsert_account_snapshot(
        {"sub2api_account_id": 7, "email": "present@example.com", "status": "active"}
    )
    database.save_credentials(
        7,
        {"email": "present@example.com", "expires_at": "2000-01-01T00:00:00Z"},
    )
    database.mark_materials_checked(7)
    database.update_account_state(
        7,
        status="automation_blocked",
        failure_class=FailureClass.AUTH_FAILURE.value,
        failure_reason="Automatic authorization requires: OpenAI 密码",
    )

    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, FreshRemoteCredentialsSub2API(), FakeOAuth(), settings)
    )

    result = coordinator.scan()

    assert result["auth_failures"] == 0
    assert result["queued"] == 0
    mapping = database.get_mapping(7)
    assert mapping["status"] == "healthy"
    assert mapping["failure_class"] is None
    assert mapping["failure_reason"] is None


def test_manual_recovery_rejects_a_rate_limited_account(database, settings):
    database.upsert_account_snapshot(
        {
            "sub2api_account_id": 316,
            "email": "limited@example.com",
            "status": "active",
            "error_message": "HTTP 429 usage_limit_reached",
        }
    )
    database.update_account_state(
        316,
        status="rate_limited",
        failure_class=FailureClass.RATE_LIMIT.value,
        failure_reason="HTTP 429 usage limit reached",
    )
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), FakeOAuth(), settings))

    try:
        coordinator.enqueue_recovery(316, trigger="manual-recover", force=True)
    except ValueError as exc:
        assert "429" in str(exc)
    else:
        raise AssertionError("rate-limited accounts must not enter recovery")


def test_scan_queues_current_sub2api_401_error_shape(database, settings):
    settings.scan_probe_active_accounts = False
    settings.automation_require_complete_notes = False

    class Modern401Sub2API(ScanSub2API):
        def __init__(self):
            super().__init__()
            self.accounts = [
                {
                    "id": 222,
                    "email": "logan@example.com",
                    "status": "limited",
                    "credentials_status": {"upstream_status_code": 401},
                    "extra": {"error_code": "token_revoked"},
                }
            ]

    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, Modern401Sub2API(), FakeOAuth(), settings)
    )

    result = coordinator.scan()

    assert result["auth_failures"] == 1
    assert result["queued"] == 1
    task = database.list_tasks(limit=1)[0]
    assert task["failure_class"] is None
    assert database.get_mapping(222)["failure_class"] == FailureClass.AUTH_FAILURE.value


def test_scan_uses_dynamic_upstream_probe_for_hidden_401(database, settings):
    settings.scan_probe_active_accounts = False
    settings.upstream_probe_enabled = True
    settings.automation_require_complete_notes = False

    class Hidden401Sub2API(ScanSub2API):
        def list_account_models(self, account_id):
            return [{"id": "gpt-6-luna", "type": "model"}]

        def probe_account_with_model(self, account_id, model_id):
            return AccountTestResult(
                False,
                401,
                "API returned 401: token_revoked",
                Classification(
                    FailureClass.AUTH_FAILURE,
                    "API returned 401: token_revoked",
                    True,
                ),
            )

    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, Hidden401Sub2API(), FakeOAuth(), settings)
    )

    result = coordinator.scan()

    assert result["auth_failures"] == 1
    assert result["queued"] == 1
    assert database.get_mapping(7)["failure_class"] == FailureClass.AUTH_FAILURE.value


def test_scan_does_not_repeat_terminal_automation_failure_without_material_changes(database, settings):
    settings.scan_probe_active_accounts = False
    database.upsert_account_snapshot(
        {"sub2api_account_id": 7, "email": "present@example.com", "status": "active"}
    )
    database.save_credentials(
        7,
        {
            "email": "present@example.com",
            "email_password": "mail-pass",
            "openai_password": "gpt-pass",
            "totp_secret": "JBSWY3DPEHPK3PXP",
        },
    )
    database.update_account_state(7, status="automation_blocked", failure_reason="MFA denied")
    sub2api = AuthFailureScanSub2API(
        "邮箱: present@example.com\n邮箱密码: mail-pass\nOpenAI密码: gpt-pass\n2FA密钥: JBSWY3DPEHPK3PXP"
    )
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, FakeOAuth(), settings))

    result = coordinator.scan()

    assert result["queued"] == 0
    assert database.list_tasks(limit=10) == []
    assert database.get_mapping(7)["status"] == "automation_blocked"


def test_scan_retries_terminal_failure_when_notes_material_changes(database, settings):
    settings.scan_probe_active_accounts = False
    database.upsert_account_snapshot(
        {"sub2api_account_id": 7, "email": "present@example.com", "status": "active"}
    )
    database.save_credentials(
        7,
        {
            "email": "present@example.com",
            "email_password": "mail-pass",
            "openai_password": "old-pass",
            "totp_secret": "JBSWY3DPEHPK3PXP",
        },
    )
    database.update_account_state(7, status="automation_blocked", failure_reason="MFA denied")
    sub2api = AuthFailureScanSub2API(
        "邮箱: present@example.com\n邮箱密码: mail-pass\nOpenAI密码: new-pass\n2FA密钥: JBSWY3DPEHPK3PXP"
    )
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, FakeOAuth(), settings))

    result = coordinator.scan()

    assert result["queued"] == 1
    assert len(database.list_tasks(limit=10)) == 1
    assert database.get_mapping(7)["status"] == "recovering"


def test_scan_preserves_confirmed_openai_disabled_status(database, settings):
    settings.scan_probe_active_accounts = False
    database.upsert_account_snapshot(
        {"sub2api_account_id": 7, "email": "present@example.com", "status": "active"}
    )
    database.update_account_state(
        7,
        status="account_disabled",
        failure_class="ACCOUNT_ERROR",
        failure_reason="OpenAI account is disabled or deleted (account_deactivated)",
    )
    sub2api = AuthFailureScanSub2API(
        "邮箱: present@example.com\n邮箱密码: mail-pass\nOpenAI密码: gpt-pass\n2FA密钥: JBSWY3DPEHPK3PXP"
    )
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, FakeOAuth(), settings))

    result = coordinator.scan()

    assert result["queued"] == 0
    assert database.list_tasks(limit=10) == []
    mapping = database.get_mapping(7)
    assert mapping["status"] == "account_disabled"
    assert mapping["failure_class"] == "ACCOUNT_ERROR"


def test_material_sync_reads_notes_without_creating_recovery_tasks(database, settings):
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, MaterialSyncSub2API(), FakeOAuth(), settings))

    result = coordinator.sync_materials()

    assert result == {"found": 1, "checked": 1, "failed": 0, "removed": 0}
    mapping = database.get_mapping(7)
    assert mapping["materials_checked_at"]
    credentials = database.load_credentials(7)
    assert credentials["email"] == "owner@example.com"
    assert credentials["openai_password"] == "gpt-pass"
    assert database.list_tasks(limit=10) == []


def test_scan_checks_materials_immediately_for_newly_discovered_accounts(database, settings):
    settings.scan_probe_active_accounts = False
    sub2api = NewlyDiscoveredMaterialSub2API()
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, FakeOAuth(), settings))

    result = coordinator.scan()

    assert result["found"] == 1
    assert sub2api.get_account_calls == 1
    mapping = database.get_mapping(7)
    assert mapping["materials_checked_at"]
    credentials = database.load_credentials(7)
    assert credentials["email"] == "owner@example.com"
    assert credentials["openai_password"] == "gpt-pass"

    coordinator.scan()
    assert sub2api.get_account_calls == 1


def test_automatic_security_failure_is_requeued_with_backoff(database, settings):
    settings.playwright_enabled = True
    database.upsert_account_snapshot({"sub2api_account_id": 10, "email": "auto@example.com", "status": "auth_failed"})
    database.save_credentials(
        10,
        {
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "email_password": "mail-secret",
            "openai_password": "gpt-secret",
            "totp_secret": "totp-secret",
        },
    )
    task_id, _ = database.create_task(10, trigger="test")
    task = database.claim_next_task("test-worker")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))

    def fail_automatically(*args, **kwargs):
        raise AutomaticBrowserError("Cloudflare challenge is still active", stage="security_challenge")

    coordinator.automatic_browser.run = fail_automatically
    coordinator.execute_task(task)

    final_task = database.get_task(task_id)
    assert final_task["status"] == "queued"
    assert final_task["stage"] == "retry_wait"
    assert database.get_mapping(10)["status"] == "recovering"


def test_repeated_security_failures_use_long_cooldown(database, settings):
    settings.automation_retry_backoff_seconds = 900
    settings.automation_challenge_cooldown_failures = 3
    settings.automation_challenge_cooldown_seconds = 10800
    database.upsert_account_snapshot(
        {"sub2api_account_id": 11, "email": "cooldown@example.com", "status": "auth_failed"}
    )
    task_id, _ = database.create_task(11, trigger="test")
    classification = Classification(FailureClass.AUTH_FAILURE, "token revoked", True)
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings)
    )
    reason = "OAuth security challenge did not clear before timeout"

    coordinator._schedule_automatic_retry(
        task_id, 11, reason, classification, failure_stage="security_challenge"
    )
    database.force_retry_task(task_id)
    coordinator._schedule_automatic_retry(
        task_id, 11, reason, classification, failure_stage="security_challenge"
    )
    database.force_retry_task(task_id)
    coordinator._schedule_automatic_retry(
        task_id, 11, reason, classification, failure_stage="security_challenge"
    )

    task = database.get_task(task_id)
    logs = database.list_logs(task_id)
    cooldown_log = logs[-1]
    assert task["status"] == "queued"
    assert cooldown_log["message"] == (
        "Automatic reauthorization is cooling down after repeated security challenges"
    )
    assert cooldown_log["detail"]["consecutive_failures"] == 3
    assert cooldown_log["detail"]["backoff_seconds"] == 10800
    assert cooldown_log["detail"]["cooldown_applied"] is True


def test_account_disabled_browser_result_sets_explicit_terminal_status(database, settings):
    settings.playwright_enabled = True
    database.upsert_account_snapshot(
        {"sub2api_account_id": 13, "email": "disabled@example.com", "status": "auth_failed"}
    )
    database.save_credentials(
        13,
        {
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "email": "disabled@example.com",
            "email_password": "mail-secret",
            "openai_password": "gpt-secret",
            "totp_secret": "totp-secret",
        },
    )
    task_id, _ = database.create_task(13, trigger="test")
    task = database.claim_next_task("test-worker")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))

    def fail_as_disabled(*args, **kwargs):
        raise AutomaticBrowserError(
            "OpenAI account is disabled or deleted (account_deactivated)",
            stage="account_disabled",
            retryable=False,
            evidence=b"\x89PNG\r\n\x1a\naccount-disabled-page",
        )

    coordinator.automatic_browser.run = fail_as_disabled
    coordinator.execute_task(task)

    final_task = database.get_task(task_id)
    mapping = database.get_mapping(13)
    assert final_task["status"] == "failed"
    assert final_task["stage"] == "account_disabled"
    assert final_task["failure_class"] == "ACCOUNT_ERROR"
    assert mapping["status"] == "account_disabled"
    assert mapping["failure_class"] == "ACCOUNT_ERROR"
    assert "account_deactivated" in mapping["failure_reason"]
    evidence_log = next(
        log
        for log in database.list_logs(task_id)
        if log["stage"] == "account_disabled" and log.get("detail", {}).get("evidence_id")
    )
    evidence = database.get_task_evidence(task_id, evidence_log["detail"]["evidence_id"])
    assert evidence["content_type"] == "image/png"
    assert evidence["image"] == b"\x89PNG\r\n\x1a\naccount-disabled-page"


def test_account_disabled_detection_verifies_mailbox_and_saves_mail_evidence(database, settings, monkeypatch):
    settings.playwright_enabled = True
    database.upsert_account_snapshot(
        {"sub2api_account_id": 14, "email": "disabled@outlook.com", "status": "auth_failed"}
    )
    database.save_credentials(
        14,
        {
            "email": "disabled@outlook.com",
            "email_password": "mail-secret",
            "openai_password": "gpt-secret",
        },
    )
    task_id, _ = database.create_task(14, trigger="test")
    task = database.claim_next_task("test-worker")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))

    class FakeMailboxVerifier:
        def find_account_disabled_message(self, email, password, *, since):
            assert email == "disabled@outlook.com"
            assert password == "mail-secret"
            return MailboxEvidence(
                provider="outlook.office365.com",
                subject="Your OpenAI account has been deactivated",
                received_at=None,
                excerpt="Your account has been deactivated.",
            )

    coordinator.mailbox_verifier = FakeMailboxVerifier()
    monkeypatch.setattr(
        "app.recovery.render_mailbox_evidence_screenshot",
        lambda evidence, settings: b"\x89PNG\r\n\x1a\nmailbox-evidence",
    )

    coordinator.automatic_browser.run = lambda *args, **kwargs: (_ for _ in ()).throw(
        AutomaticBrowserError(
            "OpenAI account is disabled or deleted (account_deactivated)",
            stage="account_disabled",
            retryable=False,
            evidence=b"\x89PNG\r\n\x1a\naccount-disabled-page",
        )
    )
    coordinator.execute_task(task)

    mailbox_log = next(
        log
        for log in database.list_logs(task_id)
        if log["stage"] == "mailbox_verification" and log.get("detail", {}).get("message_found")
    )
    assert mailbox_log["detail"]["message_found"] is True
    assert mailbox_log["detail"]["screenshot_kind"] == "mailbox_message"
    assert database.get_task_evidence(task_id, mailbox_log["detail"]["evidence_id"])["image"] == b"\x89PNG\r\n\x1a\nmailbox-evidence"
    assert database.task_has_disabled_page_evidence(task_id)


def test_mailbox_login_failure_is_saved_without_changing_disabled_classification(database, settings):
    settings.outlook_webmail_enabled = False
    database.upsert_account_snapshot(
        {"sub2api_account_id": 15, "email": "unavailable@outlook.com", "status": "auth_failed"}
    )
    database.save_credentials(
        15,
        {"email": "unavailable@outlook.com", "email_password": "mail-secret"},
    )
    task_id, _ = database.create_task(15, trigger="test")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))

    class RejectingMailboxVerifier:
        def find_account_disabled_message(self, email, password, *, since):
            raise MailboxError(
                "IMAP rejected the mailbox login; this does not confirm that webmail credentials are invalid",
                retryable=False,
                code="imap_login_rejected",
            )

    coordinator.mailbox_verifier = RejectingMailboxVerifier()
    coordinator._verify_disabled_account_mailbox(
        task_id,
        NoteCredentials(email="unavailable@outlook.com", email_password="mail-secret"),
    )

    mailbox = database.list_mailboxes()[0]
    assert mailbox["status"] == "imap_rejected"
    assert "does not confirm" in mailbox["last_error"]
    assert database.get_mapping(15)["status"] == "auth_failed"
    log = database.list_logs(task_id)[-1]
    assert log["detail"]["access_method"] == "IMAP"
    assert log["detail"]["webmail_login_confirmed"] is False
    assert "IMAP 邮件读取" in log["message"]


def test_mailbox_imap_rejection_falls_back_to_outlook_web(database, settings):
    database.upsert_account_snapshot(
        {"sub2api_account_id": 16, "email": "fallback@outlook.com", "status": "auth_failed"}
    )
    database.save_credentials(
        16,
        {"email": "fallback@outlook.com", "email_password": "mail-secret"},
    )
    task_id, _ = database.create_task(16, trigger="test")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))

    class RejectingImapVerifier:
        def find_account_disabled_message(self, email, password, *, since):
            raise MailboxError(
                "IMAP rejected the mailbox login",
                retryable=False,
                code="imap_login_rejected",
            )

    class WorkingOutlookVerifier:
        def find_account_disabled_message(self, email, password, *, since):
            return None

    coordinator.mailbox_verifier = RejectingImapVerifier()
    coordinator.webmail_verifier = WorkingOutlookVerifier()
    coordinator._verify_disabled_account_mailbox(
        task_id,
        NoteCredentials(email="fallback@outlook.com", email_password="mail-secret"),
    )

    mailbox = database.list_mailboxes()[0]
    assert mailbox["status"] == "available"
    log = database.list_logs(task_id)[-1]
    assert log["detail"]["access_method"] == "Outlook Web"
    assert log["detail"]["webmail_login_confirmed"] is True


def test_pending_outlook_mailbox_verification_uses_configured_163_mailbox(database, settings):
    settings.outlook_security_email = "recovery@163.com"
    database.upsert_mailbox("recovery@163.com", "163-web-password")
    mailbox_id = database.upsert_mailbox("pending@outlook.com", "outlook-password")
    database.mark_mailbox_status("pending@outlook.com", "webmail_verification_required")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))

    class WorkingVerifier:
        def find_account_disabled_message(self, email, password, *, since):
            assert email == "pending@outlook.com"
            assert password == "outlook-password"
            return None

    coordinator.verification_code_reader.validate_access = lambda email, password: None
    coordinator.webmail_verifier = WorkingVerifier()
    pending = coordinator.reserve_pending_mailbox_verifications()
    assert pending == [mailbox_id]
    coordinator.process_mailbox_verification_batch(pending)

    mailbox = database.get_mailbox(mailbox_id)
    assert mailbox["status"] == "available"
    assert mailbox["last_error"] is None


def test_pending_mailbox_batch_saves_disabled_email_evidence_to_source_account_task(database, settings):
    settings.outlook_security_email = "recovery@163.com"
    database.upsert_mailbox("recovery@163.com", "163-web-password")
    database.upsert_account_snapshot(
        {"sub2api_account_id": 81, "email": "deleted@outlook.com", "status": "account_disabled"}
    )
    task_id, _ = database.create_task(81, trigger="test")
    database.finish_task(
        task_id,
        status="failed",
        failure_class="ACCOUNT_ERROR",
        error_reason="account_deactivated",
        stage="account_disabled",
    )
    mailbox_id = database.upsert_mailbox(
        "deleted@outlook.com",
        "outlook-password",
        source_account_id=81,
    )
    database.mark_mailbox_status("deleted@outlook.com", "webmail_verification_required")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))
    coordinator.verification_code_reader.validate_access = lambda email, password: None

    class MailFoundVerifier:
        def find_account_disabled_message(self, email, password, *, since):
            assert email == "deleted@outlook.com"
            assert password == "outlook-password"
            return MailboxEvidence(
                provider="outlook.office365.com",
                subject="Your OpenAI account has been deactivated",
                received_at=None,
                excerpt="Your OpenAI account has been deactivated.",
                screenshot=b"\x89PNG\r\n\x1a\nmailbox-notice",
            )

    coordinator.webmail_verifier = MailFoundVerifier()

    pending = coordinator.reserve_pending_mailbox_verifications()
    assert pending == [mailbox_id]
    coordinator.process_mailbox_verification_batch(pending)

    mailbox_log = next(
        log
        for log in database.list_logs(task_id)
        if log["stage"] == "mailbox_verification" and log.get("detail", {}).get("message_found")
    )
    evidence_id = mailbox_log["detail"]["evidence_id"]
    assert mailbox_log["detail"]["screenshot_saved"] is True
    assert database.get_task_evidence(task_id, evidence_id)["image"] == b"\x89PNG\r\n\x1a\nmailbox-notice"
    assert database.get_task(task_id)["stage"] == "account_disabled"
    assert database.get_task(task_id)["status"] == "failed"
    assert database.get_mapping(81)["status"] == "account_disabled"
    assert database.get_mailbox(mailbox_id)["status"] == "available"


def test_targeted_mailbox_verification_can_use_alternate_pool_receiver(database, settings, monkeypatch):
    settings.outlook_security_email = "recovery@163.com"
    database.upsert_mailbox("recovery@163.com", "163-web-password")
    database.upsert_mailbox("alternate@outlook.com", "alternate-password")
    database.mark_mailbox_status("alternate@outlook.com", "available")
    database.upsert_account_snapshot(
        {"sub2api_account_id": 82, "email": "target@outlook.com", "status": "account_disabled"}
    )
    task_id, _ = database.create_task(82, trigger="test")
    database.finish_task(
        task_id,
        status="failed",
        failure_class="ACCOUNT_ERROR",
        error_reason="account_deactivated",
        stage="account_disabled",
    )
    mailbox_id = database.upsert_mailbox("target@outlook.com", "target-password", source_account_id=82)
    database.mark_mailbox_status("target@outlook.com", "webmail_verification_required")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))
    searched = []

    class FakeCodeReader:
        def close_session(self):
            return None

    class FakeVerifier:
        def find_account_disabled_message(self, email, password, *, since):
            searched.append(email)
            if email == "target@outlook.com":
                return MailboxEvidence(
                    provider="outlook.live.com",
                    subject="OpenAI account deactivated",
                    received_at=None,
                    excerpt="OpenAI account deactivated",
                    screenshot=b"\x89PNG\r\n\x1a\nmail-notice",
                )
            return None

    monkeypatch.setattr("app.recovery._verification_code_reader", lambda settings: FakeCodeReader())
    monkeypatch.setattr(
        "app.recovery.OutlookWebAccountDisabledReader",
        lambda settings, *, mailbox_lookup, code_reader: FakeVerifier(),
    )

    pending = coordinator.reserve_pending_mailbox_verifications(
        [mailbox_id],
        verification_email="alternate@outlook.com",
    )
    coordinator.process_mailbox_verification_batch(pending, "alternate@outlook.com")

    assert searched == ["alternate@outlook.com", "target@outlook.com"]
    assert settings.outlook_security_email == "recovery@163.com"
    assert database.get_mailbox(mailbox_id)["status"] == "available"
    log = next(
        item
        for item in database.list_logs(task_id)
        if item["stage"] == "mailbox_verification" and item.get("detail", {}).get("message_found")
    )
    assert database.get_task_evidence(task_id, log["detail"]["evidence_id"])["image"] == b"\x89PNG\r\n\x1a\nmail-notice"


def test_pending_mailbox_batch_attaches_to_latest_task_when_no_disabled_stage(database, settings):
    settings.outlook_security_email = "recovery@163.com"
    database.upsert_mailbox("recovery@163.com", "163-web-password")
    database.upsert_account_snapshot(
        {"sub2api_account_id": 83, "email": "totp-failed@outlook.com", "status": "automation_blocked"}
    )
    task_id, _ = database.create_task(83, trigger="test")
    database.finish_task(
        task_id,
        status="failed",
        failure_class="401_AUTH_FAILURE",
        error_reason="MFA request denied",
        stage="totp",
    )
    database.upsert_mailbox("totp-failed@outlook.com", "outlook-password", source_account_id=83)
    database.mark_mailbox_status("totp-failed@outlook.com", "webmail_verification_required")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))
    coordinator.verification_code_reader.validate_access = lambda email, password: None

    class WorkingVerifier:
        def find_account_disabled_message(self, email, password, *, since):
            return MailboxEvidence(
                provider="outlook.live.com",
                subject="OpenAI account deactivated",
                received_at=None,
                excerpt="OpenAI account deactivated",
                screenshot=b"\x89PNG\r\n\x1a\nmail-notice",
            )

    coordinator.webmail_verifier = WorkingVerifier()
    pending = coordinator.reserve_pending_mailbox_verifications()
    coordinator.process_mailbox_verification_batch(pending)

    log = next(log for log in database.list_logs(task_id) if log["stage"] == "mailbox_verification")
    assert log["detail"]["screenshot_saved"] is True


def test_pending_outlook_mailbox_verification_keeps_human_challenges_pending(database, settings):
    settings.outlook_security_email = "recovery@163.com"
    database.upsert_mailbox("recovery@163.com", "163-web-password")
    database.upsert_account_snapshot(
        {"sub2api_account_id": 17, "email": "pending@outlook.com", "status": "account_disabled"}
    )
    task_id, _ = database.create_task(17, trigger="test")
    database.finish_task(task_id, status="failed", stage="account_disabled", error_reason="account_deactivated")
    mailbox_id = database.upsert_mailbox(
        "pending@outlook.com",
        "outlook-password",
        source_account_id=17,
    )
    database.mark_mailbox_status("pending@outlook.com", "webmail_verification_required")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))

    class ChallengedVerifier:
        def find_account_disabled_message(self, email, password, *, since):
            raise MailboxError(
                "Microsoft requires an interactive human verification",
                retryable=False,
                code="webmail_human_verification_required",
                evidence=b"\x89PNG\r\n\x1a\nmailbox-security-page",
            )

    coordinator.verification_code_reader.validate_access = lambda email, password: None
    coordinator.webmail_verifier = ChallengedVerifier()
    pending = coordinator.reserve_pending_mailbox_verifications()
    coordinator.process_mailbox_verification_batch(pending)

    mailbox = database.get_mailbox(mailbox_id)
    assert mailbox["status"] == "webmail_verification_required"
    assert "interactive human verification" in mailbox["last_error"]
    log = next(log for log in database.list_logs(task_id) if log["stage"] == "mailbox_verification")
    assert log["detail"]["screenshot_kind"] == "mailbox_security"
    assert database.get_task_evidence(task_id, log["detail"]["evidence_id"])["image"].endswith(
        b"mailbox-security-page"
    )


def test_disabled_browser_automation_uses_manual_authorization(database, settings):
    database.upsert_account_snapshot({"sub2api_account_id": 12, "email": "manual@example.com", "status": "auth_failed"})
    database.save_credentials(
        12,
        {
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "email": "manual@example.com",
            "openai_password": "gpt-secret",
        },
    )
    task_id, _ = database.create_task(12, trigger="test")
    task = database.claim_next_task("test-worker")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))
    coordinator.automatic_browser.run = lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("browser must be disabled"))

    coordinator.execute_task(task)

    final_task = database.get_task(task_id)
    assert final_task["status"] == "manual_required"
    assert final_task["auth_session_id"]


def test_recovery_refreshes_applies_and_restores_original_account(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    database.upsert_account_snapshot({"sub2api_account_id": 7, "email": "demo@example.com", "status": "auth_failed"})
    database.replace_account_groups(7, [{"id": 15, "name": "team"}])
    database.save_credentials(
        7,
        {
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "chatgpt_account_id": "acct-1",
            "email_password": "mail-secret",
            "totp_secret": "totp-secret",
        },
    )
    task_id, _ = database.create_task(7, trigger="test")
    task = database.claim_next_task("test-worker")
    fake_sub2api = FakeSub2API()
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, fake_sub2api, FakeOAuth(), settings))
    notifier = CapturingNotifier()
    coordinator.notifier = notifier
    coordinator.execute_task(task)

    final_task = database.get_task(task_id)
    assert final_task["status"] == "succeeded"
    assert fake_sub2api.applied[0][0] == 7
    assert fake_sub2api.applied[0][1]["refresh_token"] == "new-refresh"
    assert "email_password" not in fake_sub2api.applied[0][1]
    assert "totp_secret" not in fake_sub2api.applied[0][1]
    assert fake_sub2api.recovered == [7]
    assert database.get_mapping(7)["status"] == "healthy"
    assert len(notifier.messages) == 1
    assert notifier.messages[0][0] == "Sub2API 账号恢复成功"
    assert "账号：demo@example.com" in notifier.messages[0][1]
    assert "分组：team" in notifier.messages[0][1]
    assert "套餐：free" in notifier.messages[0][1]


def test_worker_scan_does_not_notify_when_all_accounts_are_normal(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, ScanSub2API(), FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    result = coordinator.scan(source="worker")

    assert result["found"] == 1
    assert notifier.messages == []


def test_scheduled_usage_check_deduplicates_accounts_without_normal_notification(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    database.upsert_account_snapshot(
        {"sub2api_account_id": 701, "email": "shared@example.com", "status": "active"}
    )
    database.replace_account_groups(
        701,
        [{"id": 61, "name": "free"}, {"id": 62, "name": "team"}],
    )
    for group_id in (61, 62):
        database.update_account_group_policy(
            group_id,
            auto_relogin_enabled=False,
            scan_interval_seconds=86400,
            credential_check_enabled=True,
            credential_check_interval_seconds=3600,
        )
    sub2api = UsageCheckSub2API(
        {"usage": {"701": {"source": "active"}}, "errors": {}}
    )
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    result = coordinator.check_due_group_credentials()

    assert result["groups_checked"] == 2
    assert result["accounts_total"] == 1
    assert result["healthy"] == 1
    assert sub2api.usage_calls == [([701], True)]
    assert database.due_credential_check_groups() == []
    assert notifier.messages == []


def test_scheduled_usage_check_uses_small_batches_and_continues_after_timeout(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    for account_id in range(800, 845):
        database.upsert_account_snapshot(
            {
                "sub2api_account_id": account_id,
                "email": f"batch-{account_id}@example.com",
                "status": "active",
            }
        )
        database.replace_account_groups(account_id, [{"id": 69, "name": "large"}])
    database.update_account_group_policy(
        69,
        auto_relogin_enabled=False,
        scan_interval_seconds=86400,
        credential_check_enabled=True,
        credential_check_interval_seconds=3600,
    )

    class PartiallyFailingUsageSub2API(UsageCheckSub2API):
        def query_account_usage_batch(self, account_ids, *, force=True):
            self.usage_calls.append((list(account_ids), force))
            if len(self.usage_calls) == 1:
                raise Sub2APIError(
                    "query_account_usage_batch",
                    None,
                    "timed out",
                    retryable=True,
                )
            return {
                "usage": {str(account_id): {"source": "active"} for account_id in account_ids},
                "errors": {},
            }

    sub2api = PartiallyFailingUsageSub2API({})
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    result = coordinator.check_due_group_credentials()

    assert [len(call[0]) for call in sub2api.usage_calls] == [20, 20, 5]
    assert result["accounts_checked"] == 45
    assert result["accounts_unresolved"] == 20
    assert result["healthy"] == 25
    assert result["request_failures"] == 1
    assert "未取得结果：20" in notifier.messages[0][1]


def test_upstream_probe_prefers_gpt_6_luna():
    models = [
        {"id": "gpt-5.6-sol", "type": "model"},
        {"id": "gpt-5.6-luna", "type": "model"},
        {"id": "gpt-6-luna", "type": "model"},
    ]

    assert _select_upstream_probe_model(models) == "gpt-6-luna"


def test_scheduled_usage_check_queues_only_oauth_401_and_reports_other_errors(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    for account_id, email in ((711, "expired@example.com"), (712, "forbidden@example.com")):
        database.upsert_account_snapshot(
            {"sub2api_account_id": account_id, "email": email, "status": "active"}
        )
        database.replace_account_groups(account_id, [{"id": 63, "name": "free"}])
    database.save_credentials(
        711,
        {"email": "expired@example.com", "openai_password": "login-password"},
    )
    database.update_account_group_policy(
        63,
        auto_relogin_enabled=False,
        scan_interval_seconds=86400,
        credential_check_enabled=True,
        credential_check_interval_seconds=3600,
    )
    sub2api = UsageCheckSub2API(
        {
            "usage": {
                "711": {"source": "active"},
                "712": {"source": "active"},
            },
            "errors": {
                "711": {"status": 401, "message": "token_revoked"},
                "712": "API returned 403: permission denied",
            },
        }
    )
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    result = coordinator.check_due_group_credentials()

    assert result["errors"] == 2
    assert result["auth_failures"] == 1
    assert result["queued"] == 1
    tasks = database.list_tasks(limit=10)
    assert len(tasks) == 1
    assert tasks[0]["sub2api_account_id"] == 711
    assert tasks[0]["trigger"] == "automatic-usage-check"
    assert database.get_mapping(712)["failure_class"] == FailureClass.PERMISSION.value
    assert notifier.messages[0][0] == "Sub2API 凭证检查发现异常"
    assert "free：expired@example.com（ID 711）" in notifier.messages[0][1]
    assert "free：forbidden@example.com（ID 712）" in notifier.messages[0][1]
    assert "OAuth 401：1" in notifier.messages[0][1]


def test_scheduled_usage_check_reports_missing_material_that_blocks_recovery(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    database.upsert_account_snapshot(
        {"sub2api_account_id": 717, "email": "missing@example.com", "status": "active"}
    )
    database.replace_account_groups(717, [{"id": 68, "name": "team"}])
    database.update_account_group_policy(
        68,
        auto_relogin_enabled=False,
        scan_interval_seconds=86400,
        credential_check_enabled=True,
        credential_check_interval_seconds=3600,
    )
    sub2api = UsageCheckSub2API(
        {
            "usage": {},
            "errors": {"717": {"status": 401, "message": "token_revoked"}},
        }
    )
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    result = coordinator.check_due_group_credentials()

    assert result["auth_failures"] == 1
    assert result["queued"] == 0
    assert result["material_blocked"] == 1
    tasks = database.list_tasks(limit=10)
    assert len(tasks) == 1
    assert tasks[0]["status"] == "skipped"
    assert tasks[0]["stage"] == "automation_blocked"
    assert tasks[0]["groups"] == [{"group_id": 68, "name": "team"}]
    logs = database.list_logs(tasks[0]["id"])
    assert logs[-1]["message"] == "Automatic authorization requires: OpenAI 密码"
    assert database.get_mapping(717)["status"] == "automation_blocked"
    assert "缺材料阻止恢复：1" in notifier.messages[0][1]
    assert "恢复处理：缺少OpenAI 密码" in notifier.messages[0][1]


def test_scheduled_usage_check_inspects_passive_refresh_failure_for_real_401(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    database.upsert_account_snapshot(
        {
            "sub2api_account_id": 714,
            "email": "disabled@example.com",
            "status": "account_disabled",
        }
    )
    database.replace_account_groups(714, [{"id": 65, "name": "0刀team"}])
    database.update_account_group_policy(
        65,
        auto_relogin_enabled=False,
        scan_interval_seconds=86400,
        credential_check_enabled=True,
        credential_check_interval_seconds=3600,
    )
    sub2api = UsageCheckSub2API(
        {
            "usage": {
                "714": {
                    "source": "passive",
                    "error_code": "quota_refresh_failed",
                    "error": "Unable to refresh quota; displayed values may be stale",
                }
            },
            "errors": {},
        }
    )
    sub2api.inspect_account = lambda account_id: AccountTestResult(
        False,
        401,
        "Token revoked (401): Encountered invalidated oauth token",
        Classification(
            FailureClass.AUTH_FAILURE,
            "Token revoked (401): Encountered invalidated oauth token",
            True,
        ),
    )
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    result = coordinator.check_due_group_credentials()

    assert result["healthy"] == 0
    assert result["errors"] == 1
    assert result["auth_failures"] == 1
    assert result["queued"] == 0
    assert database.list_tasks(limit=10) == []
    assert database.get_mapping(714)["status"] == "account_disabled"
    assert notifier.messages[0][0] == "Sub2API 凭证检查发现异常"
    assert "0刀team：disabled@example.com（ID 714）" in notifier.messages[0][1]
    assert "OAuth 401：1" in notifier.messages[0][1]


def test_scheduled_usage_check_moves_confirmed_disabled_account_to_target_group(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    database.upsert_account_snapshot(
        {
            "sub2api_account_id": 718,
            "email": "archive@example.com",
            "status": "account_disabled",
        }
    )
    database.replace_account_groups(
        718,
        [{"id": 70, "name": "0刀team"}, {"id": 72, "name": "保留分组"}],
    )
    database.upsert_account_snapshot(
        {"sub2api_account_id": 719, "email": "target@example.com", "status": "active"}
    )
    database.replace_account_groups(719, [{"id": 71, "name": "0刀已封号"}])
    database.update_account_group_policy(
        70,
        auto_relogin_enabled=False,
        scan_interval_seconds=86400,
        credential_check_enabled=True,
        credential_check_interval_seconds=3600,
        disabled_group_move_enabled=True,
        disabled_group_target_id=71,
    )

    class MovingUsageSub2API(UsageCheckSub2API):
        def __init__(self):
            super().__init__(
                {
                    "usage": {},
                    "errors": {"718": {"status": 401, "message": "token_revoked"}},
                }
            )
            self.moves = []

        def move_account_between_groups(
            self, account_id, *, source_group_ids, target_group_ids
        ):
            self.moves.append((account_id, source_group_ids, target_group_ids))
            return {
                "id": account_id,
                "group_ids": [71, 72],
                "groups": [
                    {"id": 71, "name": "0刀已封号"},
                    {"id": 72, "name": "保留分组"},
                ],
            }

    sub2api = MovingUsageSub2API()
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    result = coordinator.check_due_group_credentials()

    assert result["auth_failures"] == 1
    assert result["queued"] == 0
    assert sub2api.moves == [(718, {70}, {71})]
    assert {group["group_id"] for group in database.account_groups_for(718)} == {71, 72}
    assert "恢复处理：已从0刀team移动到0刀已封号" in notifier.messages[0][1]


def test_scheduled_usage_check_uses_model_to_clear_error_without_normal_notification(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    database.upsert_account_snapshot(
        {"sub2api_account_id": 715, "email": "probe-ok@example.com", "status": "active"}
    )
    database.replace_account_groups(715, [{"id": 66, "name": "0刀team"}])
    database.update_account_group_policy(
        66,
        auto_relogin_enabled=False,
        scan_interval_seconds=86400,
        credential_check_enabled=True,
        credential_check_interval_seconds=3600,
    )
    sub2api = UsageCheckSub2API(
        {
            "usage": {
                "715": {
                    "source": "passive",
                    "error_code": "quota_refresh_failed",
                }
            },
            "errors": {},
        }
    )
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    result = coordinator.check_due_group_credentials()

    assert result["healthy"] == 1
    assert result["errors"] == 0
    assert result["model_checks"] == 1
    assert result["model_check_successes"] == 1
    assert database.get_mapping(715)["last_upstream_probe_at"]
    assert notifier.messages == []


def test_scheduled_usage_check_uses_model_to_confirm_hidden_401(database, settings):
    settings.automation_require_complete_notes = False
    database.upsert_account_snapshot(
        {"sub2api_account_id": 716, "email": "probe-401@example.com", "status": "active"}
    )
    database.replace_account_groups(716, [{"id": 67, "name": "0刀team"}])
    database.update_account_group_policy(
        67,
        auto_relogin_enabled=False,
        scan_interval_seconds=86400,
        credential_check_enabled=True,
        credential_check_interval_seconds=3600,
    )
    sub2api = UsageCheckSub2API(
        {
            "usage": {
                "716": {
                    "source": "passive",
                    "error_code": "quota_refresh_failed",
                }
            },
            "errors": {},
        }
    )
    sub2api.probe_account_with_model = lambda account_id, model_id: AccountTestResult(
        False,
        401,
        "API returned 401: token_revoked",
        Classification(
            FailureClass.AUTH_FAILURE,
            "API returned 401: token_revoked",
            True,
        ),
    )
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )

    result = coordinator.check_due_group_credentials(source="test")

    assert result["healthy"] == 0
    assert result["errors"] == 1
    assert result["model_checks"] == 1
    assert result["model_check_successes"] == 0
    assert result["auth_failures"] == 1
    assert result["queued"] == 1
    assert database.list_tasks(limit=1)[0]["trigger"] == "automatic-usage-check"


def test_scheduled_usage_check_does_not_retry_unchanged_automation_block(database, settings):
    database.upsert_account_snapshot(
        {
            "sub2api_account_id": 713,
            "email": "blocked@example.com",
            "status": "automation_blocked",
        }
    )
    database.replace_account_groups(713, [{"id": 64, "name": "free"}])
    database.save_credentials(
        713,
        {"email": "blocked@example.com", "openai_password": "wrong-password"},
    )
    database.update_account_group_policy(
        64,
        auto_relogin_enabled=False,
        scan_interval_seconds=86400,
        credential_check_enabled=True,
        credential_check_interval_seconds=3600,
    )
    sub2api = UsageCheckSub2API(
        {
            "usage": {},
            "errors": {"713": {"status": 401, "message": "token_revoked"}},
        }
    )
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )

    result = coordinator.check_due_group_credentials(source="test")

    assert result["auth_failures"] == 1
    assert result["queued"] == 0
    assert database.list_tasks(limit=10) == []
    assert database.get_mapping(713)["status"] == "automation_blocked"


def test_worker_scan_notifies_for_monitored_auth_failure(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    database.upsert_account_snapshot(
        {"sub2api_account_id": 7, "email": "present@example.com", "status": "active"}
    )
    database.replace_account_groups(7, [{"id": 15, "name": "team"}])
    database.update_account_group_policy(
        15, auto_relogin_enabled=True, scan_interval_seconds=900
    )
    database.upsert_account_snapshot(
        {"sub2api_account_id": 8, "email": "free@example.com", "status": "active"}
    )
    database.replace_account_groups(8, [{"id": 6, "name": "free"}])
    database.update_account_group_policy(
        6, auto_relogin_enabled=True, scan_interval_seconds=900
    )
    sub2api = AuthFailureScanSub2API(
        "邮箱: present@example.com\nOpenAI密码: gpt-pass"
    )
    sub2api.accounts[0]["groups"] = [{"id": 15, "name": "team"}]
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    result = coordinator.scan(source="worker")

    assert result["auth_failures"] == 1
    assert len(notifier.messages) == 1
    assert notifier.messages[0][0] == "Sub2API 监控发现异常"
    assert "异常分组：team（1）" in notifier.messages[0][1]
    assert "free" not in notifier.messages[0][1]
    assert "OAuth 异常：1" in notifier.messages[0][1]
    assert "team：present@example.com（ID 7）" in notifier.messages[0][1]


def test_worker_scan_notifies_once_when_missing_material_blocks_recovery(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    database.upsert_account_snapshot(
        {"sub2api_account_id": 7, "email": "present@example.com", "status": "active"}
    )
    database.replace_account_groups(7, [{"id": 15, "name": "team"}])
    database.update_account_group_policy(
        15, auto_relogin_enabled=True, scan_interval_seconds=900
    )
    sub2api = AuthFailureScanSub2API("邮箱: present@example.com")
    sub2api.accounts[0]["groups"] = [{"id": 15, "name": "team"}]
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    first = coordinator.scan(source="worker")
    second = coordinator.scan(source="worker")

    assert first["auth_failures"] == 1
    assert first["queued"] == 0
    assert second["queued"] == 0
    tasks = database.list_tasks(limit=10)
    assert len(tasks) == 1
    assert tasks[0]["status"] == "skipped"
    assert tasks[0]["stage"] == "automation_blocked"
    assert database.get_mapping(7)["status"] == "automation_blocked"
    assert len(notifier.messages) == 1
    assert "缺材料阻止恢复：1" in notifier.messages[0][1]
    assert "未加入恢复：缺少OpenAI 密码" in notifier.messages[0][1]


def test_worker_scan_does_not_repeat_notification_for_existing_recovery_task(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    database.upsert_account_snapshot(
        {"sub2api_account_id": 7, "email": "present@example.com", "status": "auth_failed"}
    )
    database.replace_account_groups(7, [{"id": 15, "name": "team"}])
    database.update_account_group_policy(
        15, auto_relogin_enabled=True, scan_interval_seconds=900
    )
    database.create_task(7, trigger="automatic-scan")
    sub2api = AuthFailureScanSub2API(
        "邮箱: present@example.com\nOpenAI密码: gpt-pass"
    )
    sub2api.accounts[0]["groups"] = [{"id": 15, "name": "team"}]
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    result = coordinator.scan(source="worker")

    assert result["auth_failures"] == 1
    assert result["queued"] == 0
    assert notifier.messages == []


def test_worker_scan_does_not_notify_for_unmonitored_group_failure(database, settings):
    settings.bark_url = "https://api.day.app/device-key"
    database.upsert_account_snapshot(
        {"sub2api_account_id": 7, "email": "present@example.com", "status": "active"}
    )
    database.replace_account_groups(7, [{"id": 6, "name": "free"}])
    sub2api = AuthFailureScanSub2API(
        "邮箱: present@example.com\nOpenAI密码: gpt-pass"
    )
    sub2api.accounts[0]["groups"] = [{"id": 6, "name": "free"}]
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    result = coordinator.scan(source="worker")

    assert result["auth_failures"] == 1
    assert notifier.messages == []


def test_worker_scan_failure_sends_bark_error(database, settings):
    class FailingScanSub2API(FakeSub2API):
        def list_accounts(self):
            raise Sub2APIError("list_accounts", 503, "temporarily unavailable")

    settings.bark_url = "https://api.day.app/device-key"
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, FailingScanSub2API(), FakeOAuth(), settings)
    )
    notifier = CapturingNotifier()
    coordinator.notifier = notifier

    with pytest.raises(Sub2APIError):
        coordinator.scan(source="worker")

    assert len(notifier.messages) == 1
    assert notifier.messages[0][0] == "Sub2API 定期监控失败"
    assert "temporarily unavailable" in notifier.messages[0][1]


def test_invalid_grant_creates_manual_authorization_session(database, settings):
    database.upsert_account_snapshot({"sub2api_account_id": 9, "email": "reauth@example.com", "status": "auth_failed"})
    database.save_credentials(9, {"access_token": "old-access", "refresh_token": "old-refresh"})
    task_id, _ = database.create_task(9, trigger="test")
    task = database.claim_next_task("test-worker")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))
    coordinator.execute_task(task)

    final_task = database.get_task(task_id)
    assert final_task["status"] == "manual_required"
    assert final_task["auth_session_id"]
    session = database.get_oauth_session(final_task["auth_session_id"])
    assert session["status"] == "pending"
    assert "old-refresh" not in str(database.list_logs(task_id))
    assert database.get_mapping(9)["status"] == "reauth_required"
    error_log = next(log for log in database.list_logs(task_id) if log["level"] == "ERROR")
    assert error_log["detail"]["error_code"] == "invalid_grant"
    assert error_log["detail"]["reauthorization_required"] is True


def test_oauth_identity_change_creates_replacement_account(database, settings):
    database.upsert_account_snapshot(
        {"sub2api_account_id": 7, "email": "demo@example.com", "username": "team", "status": "auth_failed"}
    )
    database.save_credentials(
        7,
        {
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "chatgpt_account_id": "acct-old",
            "email": "demo@example.com",
            "email_password": "mail-secret",
            "openai_password": "gpt-secret",
            "totp_secret": "totp-secret",
        },
    )
    task_id, _ = database.create_task(7, trigger="test")
    sub2api = ReplacementSub2API()
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, ReplacementOAuth(), settings))
    session = coordinator.start_reauthorization(7, task_id=task_id)
    callback_state = database.get_oauth_session(session["id"])["state"]

    result = coordinator.complete_authorization(
        session_id=session["id"],
        callback_url=f"http://localhost:1455/auth/callback?code=authorization-code&state={callback_state}",
    )

    assert result["status"] == "replaced"
    assert result["replacement_account_id"] == 42
    assert sub2api.disabled == [(7, False)]
    assert len(sub2api.created) == 1
    assert sub2api.created[0]["credentials"]["refresh_token"] == "replacement-refresh"
    assert database.get_task(task_id)["status"] == "succeeded"
    assert database.get_task(task_id)["stage"] == "account_replaced"
    assert database.get_mapping(7)["status"] == "account_replaced"
    assert database.get_mapping(42)["status"] == "unknown"
    replacement_credentials = database.load_credentials(42)
    assert replacement_credentials["refresh_token"] == "replacement-refresh"
    assert replacement_credentials["email_password"] == "mail-secret"
    assert database.get_oauth_session(session["id"])["status"] == "completed"
    assert sub2api.moves == [42, 7]
    assert [g["group_id"] for g in database.account_groups_for(7)] == [9]
    assert [g["group_id"] for g in database.account_groups_for(42)] == [1]
    settings.bark_url = "https://example.invalid/bark"
    coordinator.notifier = CapturingNotifier()
    coordinator._notify_recovery_outcome(task_id)
    [(title, body)] = coordinator.notifier.messages
    assert "已替换" in title and "恢复成功" not in title
    assert "原账号 #7 · team · 0刀team" in body
    assert "新账号 #42 · free · free" in body
    assert "team → free" in body
    assert "replacement-refresh" not in body
    assert "acct-new" not in str(database.list_logs(task_id))


@pytest.mark.parametrize("plan, target", [("free", 1), ("plus", 2), ("team", 3), ("business", 3)])
def test_route_replacement_preserves_original_business_group(database, plan, target):
    api = ReplacementSub2API()
    for aid in (7, 42):
        database.upsert_account_snapshot({"sub2api_account_id": aid, "status": "observed"})
    api.rows[42]["credentials"]["plan_type"] = plan
    api.rows[7]["group_ids"] = [3]
    result = route_replacement(api, database, 7, 42, old_identity="acct-old", new_identity="acct-new",
                               email="demo@example.com", new_plan=plan)
    assert result["routed"]
    assert api.moves == [42, 7]
    assert api.rows[42]["group_ids"] == [target]
    assert api.rows[7]["group_ids"] == []
    assert api.rows[7]["schedulable"] is False


@pytest.mark.parametrize("case", ["conflict", "identity", "ambiguous", "unknown", "old_enabled", "unconfirmed"])
def test_route_replacement_no_detach_without_verification(database, case):
    api = ReplacementSub2API()
    if case == "conflict":
        api.rows[42]["group_ids"] = [2]
    elif case == "identity":
        api.rows[42]["credentials"]["chatgpt_account_id"] = "wrong"
    elif case == "ambiguous":
        api.rows[7]["group_ids"] = [2, 3]
    elif case == "unknown":
        api.rows[42]["credentials"]["plan_type"] = ""
    elif case == "old_enabled":
        api.rows[7]["schedulable"] = True
    elif case == "unconfirmed":
        api.move_account_between_groups = lambda *a, **kw: {}
    result = route_replacement(api, database, 7, 42, old_identity="acct-old", new_identity="acct-new",
                               email="demo@example.com", new_plan="free")
    assert not result["routed"]
    assert 3 in api.rows[7]["group_ids"]
    assert not api.moves


def test_replacement_partial_write_is_reported_and_safe_to_resume(database):
    api = ReplacementSub2API()
    for aid in (7, 42):
        database.upsert_account_snapshot({"sub2api_account_id": aid, "status": "observed"})
    move = api.move_account_between_groups

    def fail_second(account_id, **kwargs):
        if account_id == 7:
            raise Sub2APIError("group", 500, "sensitive response")
        return move(account_id, **kwargs)

    api.move_account_between_groups = fail_second
    args = dict(old_identity="acct-old", new_identity="acct-new", email="demo@example.com", new_plan="free")
    detail = route_replacement(api, database, 7, 42, **args)
    assert not detail["routed"]
    assert "旧账号退组未确认" == detail["reason"]
    assert "sensitive response" not in str(detail)
    assert api.rows[42]["group_ids"] == [1]
    assert api.rows[7]["group_ids"] == [3, 9]
    api.move_account_between_groups = move
    assert route_replacement(api, database, 7, 42, **args)["routed"]
    assert api.moves == [42, 7]


def test_oauth_workspace_mismatch_preserves_original_credentials(database, settings):
    database.upsert_account_snapshot(
        {"sub2api_account_id": 7, "email": "demo@example.com", "username": "team", "status": "auth_failed"}
    )
    original_credentials = {
        "access_token": "old-access",
        "refresh_token": "old-refresh",
        "chatgpt_account_id": "acct-old",
        "organization_id": "org-team",
        "email": "demo@example.com",
    }
    database.save_credentials(7, original_credentials)
    task_id, _ = database.create_task(7, trigger="test")
    sub2api = ReplacementSub2API()
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, sub2api, ReplacementOAuth(organization_id="org-personal"), settings)
    )
    session = coordinator.start_reauthorization(7, task_id=task_id)
    callback_state = database.get_oauth_session(session["id"])["state"]

    try:
        coordinator.complete_authorization(
            session_id=session["id"],
            callback_url=f"http://localhost:1455/auth/callback?code=authorization-code&state={callback_state}",
        )
        raise AssertionError("expected workspace mismatch to fail")
    except RecoveryFailure as exc:
        assert exc.reason == "OAuth returned a different workspace; original credentials were not changed"

    assert database.load_credentials(7) == original_credentials
    assert sub2api.created == []
    assert sub2api.disabled == []
    assert database.get_oauth_session(session["id"])["status"] == "failed"
    assert database.get_task(task_id)["status"] == "manual_required"
    assert database.get_task(task_id)["stage"] == "workspace_mismatch"


def test_oauth_default_workspace_is_saved_when_original_has_none(database, settings):
    database.upsert_account_snapshot(
        {"sub2api_account_id": 8, "email": "demo@example.com", "status": "auth_failed"}
    )
    database.save_credentials(8, {"access_token": "old-access", "refresh_token": "old-refresh"})
    task_id, _ = database.create_task(8, trigger="test")
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, FakeSub2API(), ReplacementOAuth(organization_id="org-default"), settings)
    )
    session = coordinator.start_reauthorization(8, task_id=task_id)
    callback_state = database.get_oauth_session(session["id"])["state"]

    result = coordinator.complete_authorization(
        session_id=session["id"],
        callback_url=f"http://localhost:1455/auth/callback?code=authorization-code&state={callback_state}",
    )

    assert result["status"] == "completed"
    assert database.load_credentials(8)["organization_id"] == "org-default"


def test_oauth_matching_workspace_completes_authorization(database, settings):
    database.upsert_account_snapshot(
        {"sub2api_account_id": 9, "email": "demo@example.com", "status": "auth_failed"}
    )
    database.save_credentials(
        9,
        {
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "organization_id": "org-team",
        },
    )
    task_id, _ = database.create_task(9, trigger="test")
    coordinator = RecoveryCoordinator(
        RecoveryRuntime(database, FakeSub2API(), ReplacementOAuth(organization_id="org-team"), settings)
    )
    session = coordinator.start_reauthorization(9, task_id=task_id)
    callback_state = database.get_oauth_session(session["id"])["state"]

    result = coordinator.complete_authorization(
        session_id=session["id"],
        callback_url=f"http://localhost:1455/auth/callback?code=authorization-code&state={callback_state}",
    )

    assert result["status"] == "completed"
    assert database.load_credentials(9)["organization_id"] == "org-team"


def test_scan_does_not_retry_replaced_account(database, settings):
    settings.scan_probe_active_accounts = False
    database.upsert_account_snapshot(
        {"sub2api_account_id": 7, "email": "present@example.com", "status": "active"}
    )
    database.update_account_state(
        7,
        status="account_replaced",
        failure_class="ACCOUNT_ERROR",
        failure_reason="replacement account created",
    )
    sub2api = AuthFailureScanSub2API(
        "邮箱: present@example.com\n邮箱密码: mail-pass\nOpenAI密码: gpt-pass\n2FA密钥: JBSWY3DPEHPK3PXP"
    )
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, FakeOAuth(), settings))

    result = coordinator.scan()

    assert result["queued"] == 0
    assert database.list_tasks(limit=10) == []
    assert database.get_mapping(7)["status"] == "account_replaced"


def test_completed_oauth_session_applies_credentials_before_status_check(database, settings):
    database.upsert_account_snapshot({"sub2api_account_id": 11, "email": "oauth@example.com", "status": "auth_failed"})
    database.save_credentials(11, {"access_token": "old-access", "refresh_token": "old-refresh"})
    task_id, _ = database.create_task(11, trigger="test")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, FakeSub2API(), ReauthOAuth(), settings))
    session = coordinator.start_reauthorization(11, task_id=task_id)
    database.complete_oauth_session(
        session["id"],
        status="completed",
        token_payload={"access_token": "new-access", "refresh_token": "new-refresh"},
    )
    database.save_credentials(11, {"access_token": "new-access", "refresh_token": "new-refresh"})
    task = database.claim_next_task("test-worker")

    coordinator.execute_task(task)

    final_task = database.get_task(task_id)
    assert final_task["status"] == "succeeded"
    assert coordinator.sub2api.applied[0][1]["access_token"] == "new-access"
    assert database.get_mapping(11)["status"] == "healthy"


@pytest.mark.parametrize("plan,original,status,expected", [
    ("business", {19}, "ready", {20}),
    ("business", {15}, "ready", {22}),
    ("plus", {19}, "ready", {22}),
    ("plus", set(), "unknown", {22}),
    ("business", set(), "unknown", None),
    ("plus", {19}, "blocked", None),
    ("business", {99}, "ready", None),
])
def test_disabled_quarantine_routes_by_origin_with_plus_override(database, settings, monkeypatch, plan, original, status, expected):
    settings.degradation_group_ids = [18]
    settings.disabled_plus_target_group_id = 22
    database.upsert_account_snapshot({"sub2api_account_id": 718, "status": "account_disabled"})
    database.replace_account_groups(718, [{"id": 18, "name": "quarantine"}, {"id": 72, "name": "keep"}])
    database.upsert_group_catalog([
        {"id": 15, "name": "team"}, {"id": 19, "name": "listed team"},
        {"id": 20, "name": "listed disabled"}, {"id": 22, "name": "team disabled"},
    ])
    for source, target in [(15, 22), (19, 20)]:
        database.update_account_group_policy(source, auto_relogin_enabled=False, scan_interval_seconds=900,
                                             disabled_group_move_enabled=True, disabled_group_target_id=target)
    monkeypatch.setattr("app.recovery.account_origin", lambda *_: {
        "account_id": 718, "current_groups": {18, 72}, "original_groups": original,
        "degraded_group": 18, "status": status, "plan": plan,
    })

    class Sub:
        moves = []

        def get_account(self, account_id):
            return {"id": account_id, "group_ids": [18, 72], "credentials": {"plan_type": plan}}

        def move_account_between_groups(self, account_id, **kwargs):
            self.moves.append(kwargs)
            return {"id": account_id, "group_ids": [*kwargs["target_group_ids"], 72]}

    sub = Sub()
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub, FakeOAuth(), settings))
    result = coordinator._move_confirmed_disabled_account(718)
    if expected is None:
        assert result["status"] == "failed"
        assert sub.moves == []
    else:
        assert result["status"] == "moved"
        assert sub.moves == [{"source_group_ids": {18}, "target_group_ids": expected,
                              "expected_group_ids": {18, 72}, "expected_plan_type": plan}]
        assert {g["group_id"] for g in database.account_groups_for(718)} == expected | {72}
    # Ordinary 401 accounts must never enter this terminal-account path.
    database.update_account_state(718, status="auth_failed")
    before = len(sub.moves)
    assert coordinator._move_confirmed_disabled_account(718)["status"] == "disabled"
    assert len(sub.moves) == before


class ProbeUsageSub2API(UsageCheckSub2API):
    def __init__(self, response):
        super().__init__(response)
        self.groups = [{"id": 15, "name": "team"}]
        self.after_check = None
        self.account_error = ""
        self.read_error_after_check = False

    def get_account(self, account_id):
        if self.read_error_after_check and self.usage_calls:
            raise Sub2APIError("get_account", 401, "private-admin-token")
        return {"id": account_id, "platform": "openai", "type": "oauth",
                "status": "active", "error_message": self.account_error,
                "groups": self.groups, "notes": ""}

    def query_account_usage_batch(self, account_ids, *, force=True):
        result = super().query_account_usage_batch(account_ids, force=force)
        if self.after_check:
            self.after_check()
        if isinstance(result, Exception):
            raise result
        return result


@pytest.mark.parametrize("response,expected,classification", [
    ({"usage": {"71": {"source": "active"}}}, "healthy", None),
    ({"errors": {"71": {"status": 401, "message": "token_revoked"}}}, "queued", "401_AUTH_FAILURE"),
    ({"errors": {"71": {"status": 429, "message": "usage limit"}}}, "non_auth_error", "429_RATE_LIMIT"),
    ({"errors": {"71": "API returned 500"}}, "healthy", None),
    ({"errors": {"71": "network timeout"}}, "healthy", None),
    ({"errors": {"71": "API returned 403: permission denied"}}, "healthy", None),
    ({"usage": {"71": {"source": "passive", "error": "refresh failed"}}}, "healthy", None),
    ({"usage": {"71": []}}, "healthy", None),
    ({"usage": [71]}, "unconfirmed", None),
    ({}, "healthy", None),
    (Sub2APIError("usage_batch", 401, "private-admin-credential"), "check_failed", None),
])
def test_probe_credential_check_confirms_account_auth_once(database, settings, response, expected, classification):
    database.upsert_account_snapshot({"sub2api_account_id": 71, "status": "healthy"})
    database.save_credentials(71, {"email": "probe@example.invalid", "openai_password": "test-only"})
    database.replace_account_groups(71, [{"id": 15, "name": "team"}])
    database.update_account_group_policy(15, auto_relogin_enabled=True, scan_interval_seconds=86400,
                                         credential_check_enabled=False)
    sub2api = ProbeUsageSub2API(response)
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, FakeOAuth(), settings))
    result = coordinator.check_probe_credentials(71, "round_aa", {15})
    assert result == {"account_id": 71, "status": expected, **({"classification": classification} if classification else {})}
    assert coordinator.check_probe_credentials(71, "round_aa", {15}) == result
    assert sub2api.usage_calls == [([71], True)]
    tasks = database.list_tasks(limit=10)
    assert len(tasks) == (1 if expected == "queued" else 0)
    if tasks:
        assert tasks[0]["trigger"] == "degradation-credential-check"
    assert database.get_mapping(71)["status"] != "account_disabled"
    assert [g["group_id"] for g in database.account_groups_for(71)] == [15]
    assert database.probe_credential_check_result(71, "round_aa") == result
    assert "private-admin-credential" not in str(result)


@pytest.mark.parametrize("guard,expected", [
    ("task", "busy"), ("lock", "busy"), ("recovering", "busy"),
    ("account_disabled", "terminal_account"), ("account_replaced", "terminal_account"),
    ("policy", "policy_disabled"), ("groups", "account_changed"),
    ("unknown", "unknown_account"),
])
def test_probe_credential_check_skips_unsafe_accounts(database, settings, guard, expected):
    if guard != "unknown":
        database.upsert_account_snapshot({"sub2api_account_id": 71, "status": "healthy"})
    if guard != "unknown":
        database.replace_account_groups(71, [{"id": 15, "name": "team"}])
        database.update_account_group_policy(15, auto_relogin_enabled=guard != "policy", scan_interval_seconds=86400)
    if guard == "task":
        database.create_task(71, trigger="existing")
    if guard == "lock":
        database.acquire_account_lock(71, ttl_seconds=600)
    if guard in {"recovering", "account_disabled", "account_replaced"}:
        database.update_account_state(71, status=guard)
    sub2api = ProbeUsageSub2API({"errors": {"71": "401 token_revoked"}})
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, FakeOAuth(), settings))
    result = coordinator.check_probe_credentials(71, "round_ab", {19} if guard == "groups" else {15})
    assert result["status"] == expected
    assert sub2api.usage_calls == []
    assert len(database.list_tasks(limit=10)) == (1 if guard == "task" else 0)


@pytest.mark.parametrize("scenario,expected", [
    ("rate_limit_then_401", "queued"), ("missing_material", "material_blocked"),
    ("group_changed", "account_changed"), ("queued_during_check", "busy"),
])
def test_probe_credential_check_revalidates_state_and_material(database, settings, scenario, expected):
    database.upsert_account_snapshot({"sub2api_account_id": 71, "status": "auth_failed"})
    database.replace_account_groups(71, [{"id": 15, "name": "team"}])
    database.update_account_group_policy(15, auto_relogin_enabled=True, scan_interval_seconds=86400)
    if scenario != "missing_material":
        database.save_credentials(71, {"email": "probe@example.invalid", "openai_password": "test-only"})
    if scenario == "rate_limit_then_401":
        database.update_account_state(71, status="rate_limited", failure_class="429_RATE_LIMIT")
    sub2api = ProbeUsageSub2API({"errors": {"71": "401 token_revoked"}})
    if scenario == "group_changed":
        sub2api.after_check = lambda: setattr(sub2api, "groups", [{"id": 20, "name": "other"}])
    if scenario == "queued_during_check":
        sub2api.after_check = lambda: database.create_task(71, trigger="existing")
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, FakeOAuth(), settings))
    assert coordinator.check_probe_credentials(71, "round_ac", {15})["status"] == expected
    tasks = database.list_tasks(limit=10)
    assert len(tasks) == (
        1 if scenario in {"rate_limit_then_401", "missing_material", "queued_during_check"} else 0
    )
    if scenario == "missing_material":
        assert tasks[0]["status"] == "skipped"
        assert tasks[0]["stage"] == "automation_blocked"
    assert database.acquire_account_lock(71, ttl_seconds=60)  # released on every return path


@pytest.mark.parametrize("admin_failure", [False, True])
def test_probe_credential_check_handles_masked_refresh_401_without_model(database, settings, admin_failure):
    database.upsert_account_snapshot({"sub2api_account_id": 71, "status": "auth_failed"})
    database.replace_account_groups(71, [{"id": 15, "name": "team"}])
    database.update_account_group_policy(15, auto_relogin_enabled=True, scan_interval_seconds=86400)
    database.save_credentials(71, {"email": "probe@example.invalid", "openai_password": "test-only"})
    sub2api = ProbeUsageSub2API({"usage": {"71": {"source": "passive", "error_code": "quota_refresh_failed"}}})
    sub2api.account_error = "401 token_revoked"
    sub2api.read_error_after_check = admin_failure
    def no_model(*args):
        pytest.fail("Credential review must not send another model request")
    sub2api.probe_account_with_model = no_model
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, FakeOAuth(), settings))
    expected = "check_failed" if admin_failure else "queued"
    assert coordinator.check_probe_credentials(71, "round_ad", {15})["status"] == expected
    assert len(database.list_tasks(limit=10)) == (0 if admin_failure else 1)


@pytest.mark.parametrize("scenario,expected", [
    ("sse_401", "queued"), ("sse_success", "healthy"),
    ("sse_429", "non_auth_error"), ("sse_503", "non_auth_error"),
    ("network", "non_auth_error"), ("incomplete", "non_auth_error"),
    ("admin_401", "check_failed"), ("admin_403", "check_failed"),
    ("models_admin_401", "check_failed"), ("no_models", "unconfirmed"),
    ("missing_quota", "queued"), ("active_quota_error", "queued"),
    ("groups_changed", "account_changed"), ("queued_during_test", "busy"),
    ("policy_disabled", "policy_disabled"), ("terminal_during_test", "busy"),
])
def test_probe_quota_fallback_uses_real_connection_contract(database, settings, scenario, expected):
    import httpx
    from app.sub2api import Sub2APIClient

    database.upsert_account_snapshot({"sub2api_account_id": 71, "status": "healthy"})
    database.save_credentials(71, {"email": "probe@example.invalid", "openai_password": "test-only"})
    database.replace_account_groups(71, [{"id": 15, "name": "team"}])
    database.update_account_group_policy(15, auto_relogin_enabled=True, scan_interval_seconds=86400)
    calls = []
    tested = False

    def handler(request):
        nonlocal tested
        path = request.url.path
        calls.append(path)
        if path.endswith("/usage/batch"):
            source = "active" if scenario == "active_quota_error" else "passive"
            data = {} if scenario == "missing_quota" else {
                "usage": {"71": {"source": source, "error_code": "quota_refresh_failed"}},
            }
        elif path.endswith("/models"):
            if scenario == "models_admin_401":
                return httpx.Response(401, json={"message": "private-admin-credential"})
            data = [] if scenario == "no_models" else [{"id": "gpt-text-test"}]
        elif path.endswith("/test"):
            tested = True
            if scenario in {"admin_401", "admin_403"}:
                return httpx.Response(int(scenario[-3:]), json={"message": "private-admin-credential"})
            if scenario == "network":
                raise httpx.ReadTimeout("upstream test timeout", request=request)
            if scenario == "queued_during_test":
                database.create_task(71, trigger="other-process")
            if scenario == "policy_disabled":
                database.update_account_group_policy(15, auto_relogin_enabled=False, scan_interval_seconds=86400)
            if scenario == "terminal_during_test":
                database.update_account_state(71, status="account_disabled")
            body = 'data: {"type":"error","error":"API returned 401: token_revoked"}\n\n'
            if scenario == "sse_success":
                body = 'data: {"type":"test_complete","success":true}\n\n'
            elif scenario == "sse_429":
                body = 'data: {"type":"error","error":"API returned 429: usage limit"}\n\n'
            elif scenario == "sse_503":
                body = 'data: {"type":"error","error":"API returned 503: overloaded"}\n\n'
            elif scenario == "incomplete":
                body = 'data: {"type":"test_start"}\n\n'
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        else:
            assert path.endswith("/accounts/71")
            groups = [{"id": 19}] if tested and scenario == "groups_changed" else [{"id": 15}]
            data = {"id": 71, "platform": "openai", "type": "oauth", "status": "active", "groups": groups}
        return httpx.Response(200, json={"code": 0, "data": data})

    sub2api = Sub2APIClient(settings, transport=httpx.MockTransport(handler))
    coordinator = RecoveryCoordinator(RecoveryRuntime(database, sub2api, FakeOAuth(), settings))
    try:
        result = coordinator.check_probe_credentials(71, "round_ae", {15})
        assert result["status"] == expected
        assert coordinator.check_probe_credentials(71, "round_ae", {15}) == result
    finally:
        sub2api.close()
    assert sum(p.endswith("/usage/batch") for p in calls) == 1
    assert sum(p.endswith("/test") for p in calls) == (0 if scenario in {"models_admin_401", "no_models"} else 1)
    tasks = database.list_tasks(limit=10)
    assert len(tasks) == (1 if expected == "queued" or scenario == "queued_during_test" else 0)
    if expected == "queued":
        assert tasks[0]["trigger"] == "degradation-credential-check"
        assert result["classification"] == "401_AUTH_FAILURE"
    assert database.get_mapping(71)["status"] != "account_disabled" or scenario == "terminal_during_test"
    assert database.acquire_account_lock(71, ttl_seconds=60)
    assert "private-admin-credential" not in str(result)
    assert "token_revoked" not in str(result)
