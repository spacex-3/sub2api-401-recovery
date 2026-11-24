from __future__ import annotations

from fastapi.testclient import TestClient

from app.account_import import parse_account_enrollment_text
from app.main import create_app


def test_parse_account_enrollment_text_accepts_multiple_lines_without_exposing_secrets():
    entries, errors = parse_account_enrollment_text(
        "\ufeffowner@example.com----secret-one----JBSWY3DPEHPK3PXP\n\nother@example.com----secret-two----"
    )

    assert errors == []
    assert [(entry.line_number, entry.email, entry.totp_secret) for entry in entries] == [
        (1, "owner@example.com", "JBSWY3DPEHPK3PXP"),
        (3, "other@example.com", ""),
    ]
    assert entries[0].openai_password == "secret-one"


def test_parse_account_enrollment_text_reports_bad_lines_without_echoing_them():
    entries, errors = parse_account_enrollment_text(
        "missing-fields\ninvalid@example.com--------\nvalid@example.com----password----totp"
    )

    assert [entry.email for entry in entries] == ["valid@example.com"]
    assert [(error.line_number, error.reason) for error in errors] == [
        (1, "格式应为：账号----密码----2FA"),
        (2, "OpenAI 密码不能为空"),
    ]


def test_batch_enrollment_api_updates_matching_accounts_and_reports_invalid_lines(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "password"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime
        runtime.db.upsert_account_snapshot(
            {"sub2api_account_id": 45, "email": "owner@example.com", "status": "auth_failed"}
        )

        response = client.post(
            "/api/v1/account-enrollments/batch",
            headers=headers,
            json={
                "source": "owner@example.com----openai-secret----JBSWY3DPEHPK3PXP\nbad-line"
            },
        )

        assert response.status_code == 202
        body = response.json()
        assert body["updated"] == [{"line": 1, "account_id": 45}]
        assert body["rejected"] == [{"line": 2, "reason": "格式应为：账号----密码----2FA"}]
        assert "openai-secret" not in response.text
        credentials = runtime.db.load_credentials(45)
        assert credentials["openai_password"] == "openai-secret"
        assert credentials["totp_secret"] == "JBSWY3DPEHPK3PXP"


def test_batch_enrollment_api_updates_all_matching_account_ids(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "password"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime
        for account_id in (46, 47):
            runtime.db.upsert_account_snapshot(
                {"sub2api_account_id": account_id, "email": "duplicate@example.com", "status": "auth_failed"}
            )

        response = client.post(
            "/api/v1/account-enrollments/batch",
            headers=headers,
            json={"source": "duplicate@example.com----openai-secret----JBSWY3DPEHPK3PXP"},
        )

        assert response.status_code == 202
        assert response.json()["updated"] == [
            {"line": 1, "account_id": 46},
            {"line": 1, "account_id": 47},
        ]
        assert response.json()["rejected"] == []
        for account_id in (46, 47):
            credentials = runtime.db.load_credentials(account_id)
            assert credentials["openai_password"] == "openai-secret"
            assert credentials["totp_secret"] == "JBSWY3DPEHPK3PXP"
