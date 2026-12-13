from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import httpx

from .classifier import Classification, classify_account_snapshot, classify_failure
from .config import Settings
from .redaction import safe_error


@dataclass
class Sub2APIError(Exception):
    operation: str
    status_code: int | None
    reason: str
    retryable: bool = False
    classification: Classification | None = None

    def __str__(self) -> str:
        return f"{self.operation}: {self.reason}"


class Sub2APIClient:
    """Admin API client for the current Sub2API account contract."""

    def __init__(self, settings: Settings, *, transport: httpx.BaseTransport | None = None):
        # The Dashboard can configure Sub2API after the first boot.
        base_url = settings.sub2api_base_url.rstrip("/") or "http://127.0.0.1"
        self.settings = settings
        self.client = httpx.Client(
            base_url=base_url,
            timeout=settings.sub2api_timeout_seconds,
            trust_env=True,
            transport=transport,
        )
        self.test_timeout = settings.sub2api_test_timeout_seconds

    def close(self) -> None:
        self.client.close()

    def _headers(self) -> dict[str, str]:
        if self.settings.sub2api_admin_key.strip():
            return {"x-api-key": self.settings.sub2api_admin_key.strip()}
        if self.settings.sub2api_jwt.strip():
            return {"Authorization": f"Bearer {self.settings.sub2api_jwt.strip()}"}
        raise Sub2APIError("authentication", None, "Sub2API admin credentials are not configured")

    def _request(self, method: str, path: str, *, operation: str, **kwargs: Any) -> Any:
        if not self.settings.sub2api_base_url.strip():
            raise Sub2APIError(
                operation,
                None,
                "Sub2API Admin API address is not configured",
                classification=classify_failure(
                    message="Sub2API Admin API address is not configured"
                ),
            )
        headers = dict(kwargs.pop("headers", {}) or {})
        headers.update(self._headers())
        headers.setdefault("Accept", "application/json")
        try:
            response = self.client.request(method, path, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise Sub2APIError(
                operation,
                None,
                safe_error(exc),
                retryable=True,
                classification=classify_failure(message=str(exc)),
            ) from exc
        payload = _decode_response(response)
        if response.status_code >= 400:
            message = _payload_message(payload) or response.reason_phrase or "request failed"
            raise Sub2APIError(
                operation,
                response.status_code,
                safe_error(message),
                retryable=response.status_code >= 500 or response.status_code == 429,
                classification=classify_failure(http_status=response.status_code, message=message),
            )
        if isinstance(payload, dict) and payload.get("code") not in (None, 0, "0"):
            message = _payload_message(payload) or "Sub2API returned an application error"
            raise Sub2APIError(
                operation,
                response.status_code,
                safe_error(message),
                retryable=response.status_code >= 500,
                classification=classify_failure(http_status=response.status_code, message=message),
            )
        return _unwrap_data(payload)

    def list_groups(self) -> list[dict[str, Any]]:
        """Read the full OpenAI group catalog, including empty destination groups."""
        data = self._request("GET", "/api/v1/admin/groups/all", operation="list_groups")
        if not isinstance(data, list):
            raise Sub2APIError("list_groups", 200, "Sub2API group catalog returned an invalid response")
        groups = []
        for item in data:
            if not isinstance(item, dict):
                raise Sub2APIError("list_groups", 200, "Sub2API group catalog returned an invalid group")
            if item.get("platform") != "openai":
                continue
            group_id = item.get("id")
            name = item.get("name")
            if type(group_id) is not int or group_id <= 0 or not isinstance(name, str) or not name.strip():
                raise Sub2APIError("list_groups", 200, "Sub2API group catalog returned an invalid group")
            groups.append({"id": group_id, "name": name.strip()})
        return groups

    def list_accounts(self) -> list[dict[str, Any]]:
        accounts: list[dict[str, Any]] = []
        seen: set[int] = set()
        for account_type in ("oauth", "setup-token"):
            page = 1
            received = 0
            while True:
                data = self._request(
                    "GET",
                    "/api/v1/admin/accounts",
                    operation="list_accounts",
                    params={
                        "page": page,
                        "page_size": self.settings.scan_page_size,
                        "platform": "openai",
                        "type": account_type,
                        "lite": "false",
                    },
                )
                items, total = _items_and_total(data)
                received += len(items)
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    item_id = _account_id(item)
                    if item_id is None or item_id not in seen:
                        if item_id is not None:
                            seen.add(item_id)
                        accounts.append(item)
                if not items or received >= total or len(items) < self.settings.scan_page_size:
                    break
                page += 1
        return accounts

    def get_account(self, account_id: int) -> dict[str, Any]:
        data = self._request(
            "GET", f"/api/v1/admin/accounts/{account_id}", operation="get_account"
        )
        return data if isinstance(data, dict) else {}

    def list_account_models(self, account_id: int) -> list[dict[str, Any]]:
        data = self._request(
            "GET", f"/api/v1/admin/accounts/{account_id}/models", operation="list_account_models"
        )
        if not isinstance(data, list):
            return []
        return [item for item in data if isinstance(item, dict)]

    def query_account_usage_batch(
        self, account_ids: list[int], *, force: bool = True
    ) -> dict[str, dict[str, Any]]:
        """Run Sub2API's usage refresh used by the account table's '次数' action."""
        normalized_ids = list(dict.fromkeys(int(account_id) for account_id in account_ids))
        if not normalized_ids:
            return {"usage": {}, "errors": {}}
        data = self._request(
            "POST",
            "/api/v1/admin/accounts/usage/batch",
            operation="query_account_usage_batch",
            json={"account_ids": normalized_ids, "force": bool(force)},
            headers={"Content-Type": "application/json"},
        )
        if not isinstance(data, dict):
            raise Sub2APIError(
                "query_account_usage_batch",
                200,
                "Sub2API usage check returned an invalid response",
                classification=classify_failure(
                    message="Sub2API usage check returned an invalid response"
                ),
            )
        usage = data.get("usage")
        errors = data.get("errors")
        return {
            "usage": usage if isinstance(usage, dict) else {},
            "errors": errors if isinstance(errors, dict) else {},
        }

    def probe_account_with_model(self, account_id: int, model_id: str) -> "AccountTestResult":
        """Run Sub2API's SSE account probe with a model discovered at runtime.

        This is intentionally separate from ``inspect_account``: the latter only
        reads persisted account state, while this method performs the low-frequency
        upstream check needed to catch a stale active/error state.
        """
        try:
            response = self.client.post(
                f"/api/v1/admin/accounts/{account_id}/test",
                headers={**self._headers(), "Accept": "text/event-stream"},
                json={"model_id": model_id, "mode": "default"},
                timeout=self.test_timeout,
            )
        except httpx.HTTPError as exc:
            classification = classify_failure(message=str(exc))
            return AccountTestResult(False, None, safe_error(exc), classification)
        if response.status_code >= 400:
            # Account-level failures arrive inside SSE. An outer HTTP failure belongs
            # to the admin API and must never authorize an account OAuth recovery.
            message = "Sub2API account test API unavailable"
            classification = classify_failure(message=message)
            return AccountTestResult(False, response.status_code, message, classification,
                                     admin_error=True)

        events = _decode_sse_events(response.text)
        error_event = next((event for event in reversed(events) if event.get("type") == "error"), None)
        if error_event:
            message = str(error_event.get("error") or error_event.get("message") or "account probe failed")
            status_code = _extract_status_code(message)
            classification = classify_failure(http_status=status_code, message=message)
            return AccountTestResult(False, status_code, safe_error(message), classification)
        completed = next(
            (event for event in reversed(events) if event.get("type") == "test_complete"),
            None,
        )
        if completed and completed.get("success") is True:
            return AccountTestResult(True, 200, "Sub2API upstream account probe succeeded", None)
        return AccountTestResult(
            False,
            200,
            "Sub2API upstream account probe did not complete",
            classify_failure(message="Sub2API upstream account probe did not complete"),
        )

    def create_account(self, payload: dict[str, Any]) -> dict[str, Any]:
        data = self._request(
            "POST",
            "/api/v1/admin/accounts",
            operation="create_account",
            json=payload,
            headers={"Content-Type": "application/json"},
        )
        return data if isinstance(data, dict) else {}

    def delete_account(self, account_id: int) -> None:
        self._request(
            "DELETE",
            f"/api/v1/admin/accounts/{account_id}",
            operation="delete_account",
        )

    def move_account_between_groups(
        self,
        account_id: int,
        *,
        source_group_ids: set[int],
        target_group_ids: set[int],
        expected_group_ids: set[int] | None = None,
        expected_plan_type: str | None = None,
    ) -> dict[str, Any]:
        """Replace selected source memberships with targets while preserving all others."""
        account = self.get_account(account_id)
        current_group_ids = _account_group_ids(account)
        if expected_group_ids is not None and (
            current_group_ids != expected_group_ids
            or str((account.get("credentials") or {}).get("plan_type") or "").strip().lower() != expected_plan_type
        ):
            raise Sub2APIError("move_account_between_groups", None, "账号分组或套餐已变化，未执行移组")
        desired_group_ids = sorted(
            (current_group_ids - set(source_group_ids)) | set(target_group_ids)
        )
        if desired_group_ids == sorted(current_group_ids):
            return account
        result = self._request(
            "POST",
            "/api/v1/admin/accounts/bulk-update",
            operation="move_account_between_groups",
            json={"account_ids": [account_id], "group_ids": desired_group_ids},
            headers={"Content-Type": "application/json"},
        )
        if isinstance(result, dict) and int(result.get("failed") or 0) > 0:
            raise Sub2APIError(
                "move_account_between_groups",
                200,
                "Sub2API rejected the account group update",
            )
        updated = self.get_account(account_id)
        updated_group_ids = _account_group_ids(updated)
        if not set(target_group_ids).issubset(updated_group_ids) or (
            set(source_group_ids) & updated_group_ids
        ):
            raise Sub2APIError(
                "move_account_between_groups",
                200,
                "Sub2API did not apply the requested account group update",
            )
        return updated

    def export_account_credentials(self, account_id: int) -> dict[str, Any] | None:
        data = self._request(
            "GET",
            "/api/v1/admin/accounts/data",
            operation="export_account_credentials",
            params={"ids": str(account_id), "include_proxies": "false"},
        )
        items = data.get("accounts") if isinstance(data, dict) else data
        if not isinstance(items, list):
            return None
        for item in items:
            if isinstance(item, dict) and _account_id(item) == account_id:
                return item
        return items[0] if len(items) == 1 and isinstance(items[0], dict) else None

    def native_refresh(self, account_id: int) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/admin/accounts/{account_id}/refresh", operation="native_refresh"
        )

    def apply_oauth_credentials(
        self,
        account_id: int,
        credentials: dict[str, Any],
        extra: dict[str, Any] | None = None,
        *,
        credential_type: str = "oauth",
    ) -> dict[str, Any]:
        payload = {"type": credential_type, "credentials": credentials}
        if extra:
            payload["extra"] = extra
        return self._request(
            "POST",
            f"/api/v1/admin/accounts/{account_id}/apply-oauth-credentials",
            operation="apply_oauth_credentials",
            json=payload,
            headers={"Content-Type": "application/json"},
        )

    def inspect_account(self, account_id: int) -> "AccountTestResult":
        try:
            account = self.get_account(account_id)
        except Sub2APIError as exc:
            return AccountTestResult(False, exc.status_code, safe_error(exc), exc.classification)
        classification = classify_account_snapshot(account)
        status = str(account.get("status") or "").lower()
        if classification is not None:
            status_code = 401 if classification.category.value == "401_AUTH_FAILURE" else None
            return AccountTestResult(False, status_code, classification.reason, classification)
        if status in {"error", "inactive", "disabled"}:
            classification = classify_failure(message=str(account.get("error_message") or status))
            return AccountTestResult(False, None, classification.reason, classification)
        if status not in {"active", "healthy", "ready"}:
            classification = classify_failure(message=f"Sub2API account status is {status or 'unknown'}")
            return AccountTestResult(False, None, classification.reason, classification)
        return AccountTestResult(True, 200, "Sub2API account status is healthy", None)

    def recover_state(self, account_id: int) -> dict[str, Any]:
        return self._request(
            "POST", f"/api/v1/admin/accounts/{account_id}/recover-state", operation="recover_state"
        )

    def set_schedulable(self, account_id: int, schedulable: bool = True) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/v1/admin/accounts/{account_id}/schedulable",
            operation="set_schedulable",
            json={"schedulable": schedulable},
            headers={"Content-Type": "application/json"},
        )


@dataclass(frozen=True)
class AccountTestResult:
    success: bool
    status_code: int | None
    reason: str
    classification: Classification | None
    body: str = ""
    admin_error: bool = False


def _decode_response(response: httpx.Response) -> Any:
    try:
        return response.json()
    except (json.JSONDecodeError, ValueError):
        return response.text


def _decode_sse_events(body: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in body.splitlines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            event = json.loads(payload)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _extract_status_code(message: str) -> int | None:
    import re

    match = re.search(r"(?<!\d)(401|403|429|5\d\d)(?!\d)", str(message or ""))
    return int(match.group(1)) if match else None


def _account_group_ids(account: dict[str, Any]) -> set[int]:
    values: list[Any] = []
    if isinstance(account.get("group_ids"), list):
        values.extend(account["group_ids"])
    if isinstance(account.get("groups"), list):
        values.extend(
            group.get("id")
            for group in account["groups"]
            if isinstance(group, dict)
        )
    result: set[int] = set()
    for value in values:
        try:
            group_id = int(value)
        except (TypeError, ValueError):
            continue
        if group_id > 0:
            result.add(group_id)
    return result


def _unwrap_data(payload: Any) -> Any:
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


def _payload_message(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("message", "error", "reason", "detail"):
            value = payload.get(key)
            if isinstance(value, dict):
                nested = _payload_message(value)
                if nested:
                    return nested
            elif value:
                return str(value)
    elif isinstance(payload, str):
        return payload
    return ""


def _items_and_total(data: Any) -> tuple[list[Any], int]:
    if isinstance(data, list):
        return data, len(data)
    if not isinstance(data, dict):
        return [], 0
    items = data.get("items")
    if not isinstance(items, list):
        items = data.get("accounts") if isinstance(data.get("accounts"), list) else []
    total = int(data.get("total") or len(items))
    return items, total


def _account_id(item: dict[str, Any]) -> int | None:
    for key in ("id", "account_id", "sub2api_account_id"):
        try:
            if item.get(key) is not None:
                return int(item[key])
        except (TypeError, ValueError):
            continue
    return None
