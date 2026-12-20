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


def test_parse_account_enrollment_text_accepts_mailbox_pickup_api():
    entries, errors = parse_account_enrollment_text(
        "owner@example.com----openai-pass----TOTPSECRET"
        "====owner@example.com----https://icinbox.example----pickup-secret"
    )

    assert errors == []
    assert len(entries) == 1
    assert entries[0].mailbox_url == "https://icinbox.example"
    assert entries[0].mailbox_key == "pickup-secret"


def test_parse_account_enrollment_text_rejects_mismatched_pickup_email():
    entries, errors = parse_account_enrollment_text(
        "owner@example.com----openai-pass----TOTPSECRET"
        "====other@example.com----https://icinbox.example----pickup-secret"
    )

    assert entries == []
    assert errors[0].reason == "取件邮箱必须与账号邮箱一致"


def test_parse_account_enrollment_text_reports_bad_lines_without_echoing_them():
    entries, errors = parse_account_enrollment_text(
        "missing-fields\ninvalid@example.com--------\nvalid@example.com----password----totp"
    )

    assert [entry.email for entry in entries] == ["valid@example.com"]
    assert [(error.line_number, error.reason) for error in errors] == [
        (1, "格式应为：账号----密码----2FA"),
        (2, "OpenAI 密码不能为空"),
    ]


def test_parse_account_enrollment_text_accepts_more_than_one_hundred_accounts():
    source = "\n".join(
        f"account-{index}@example.com----password-{index}----JBSWY3DPEHPK3PXP"
        for index in range(1, 1_258)
    )

    entries, errors = parse_account_enrollment_text(source)

    assert len(entries) == 1_257
    assert errors == []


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
        assert body["deferred"] == []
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


def test_batch_enrollment_api_saves_mailbox_pickup_material(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "password"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime
        runtime.db.upsert_account_snapshot(
            {"sub2api_account_id": 49, "email": "pickup@example.com", "status": "auth_failed"}
        )

        response = client.post(
            "/api/v1/account-enrollments/batch",
            headers=headers,
            json={
                "source": (
                    "pickup@example.com----openai-secret----JBSWY3DPEHPK3PXP"
                    "====pickup@example.com----https://icinbox.example----pickup-secret"
                )
            },
        )

        assert response.status_code == 202
        credentials = runtime.db.load_credentials(49)
        assert credentials["mailbox_url"] == "https://icinbox.example"
        assert credentials["mailbox_key"] == "pickup-secret"
        assert "pickup-secret" not in response.text


def test_batch_enrollment_api_stores_unmatched_material_until_account_appears(settings):
    with TestClient(create_app(settings)) as client:
        login = client.post(
            "/api/v1/auth/login", json={"username": "admin", "password": "password"}
        )
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        runtime = client.app.state.runtime

        response = client.post(
            "/api/v1/account-enrollments/batch",
            headers=headers,
            json={"source": "future@example.com----future-secret----JBSWY3DPEHPK3PXP"},
        )

        assert response.status_code == 202
        assert response.json() == {
            "updated": [],
            "deferred": [{"line": 1}],
            "rejected": [],
        }
        assert "future-secret" not in response.text
        with runtime.db.connect() as connection:
            stored = connection.execute(
                "SELECT * FROM imported_account_materials WHERE email=?",
                ("future@example.com",),
            ).fetchone()
        assert stored is not None
        assert "future-secret" not in str(dict(stored))
        assert "JBSWY3DPEHPK3PXP" not in str(dict(stored))

        runtime.db.upsert_account_snapshot(
            {"sub2api_account_id": 48, "email": "future@example.com", "status": "active"}
        )

        credentials = runtime.db.load_credentials(48)
        assert credentials["openai_password"] == "future-secret"
        assert credentials["totp_secret"] == "JBSWY3DPEHPK3PXP"
        assert runtime.db.get_mapping(48)["materials_checked_at"] is not None
