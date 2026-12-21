"""Post-recovery group handoff. Never update credentials or delete accounts."""

from __future__ import annotations

import sqlite3
from typing import Any

from .db import Database
from .sub2api import Sub2APIClient, Sub2APIError, _account_group_ids


_ROUTES = {"team", "0刀team", "free", "plus", "降智"}
_PLANS = {"free", "plus", "team", "business"}


def _plan(account: dict) -> str:
    return str((account.get("credentials") or {}).get("plan_type") or "").lower().strip()


def _identity(account: dict) -> tuple[str, str]:
    credentials = account.get("credentials") or {}
    return (
        str(credentials.get("email") or "").strip().lower(),
        str(credentials.get("chatgpt_account_id") or "").strip(),
    )


def route_replacement(
    api: Sub2APIClient, db: Database, old_id: int, new_id: int, *,
    old_identity: str, new_identity: str, email: str, new_plan: str,
) -> dict[str, Any]:
    """Use only verified live memberships. Never move an unrelated or conflicting account."""
    result = {
        "old_id": old_id, "new_id": new_id, "routed": False,
        "old_plan": "unknown", "new_plan": "unknown",
        "source": "未知", "target": "未确认", "reason": "账号状态待核对",
    }
    if old_id == new_id or not old_identity or not new_identity or old_identity == new_identity or not email:
        return result
    try:
        old = api.get_account(old_id)
        new = api.get_account(new_id)
        for row, expected, identity in [(old, old_id, old_identity), (new, new_id, new_identity)]:
            if (row.get("id") != expected or row.get("type") != "oauth" or row.get("platform") != "openai"
                    or row.get("parent_account_id") is not None or not isinstance(row.get("credentials"), dict)
                    or _identity(row) != (email.strip().lower(), identity)):
                return result
        before, after = _plan(old), _plan(new)
        if before in _PLANS:
            result["old_plan"] = before
        if after in _PLANS:
            result["new_plan"] = after
        if old.get("schedulable") is not False or new.get("schedulable") is not True or new.get("status") != "active":
            return result
        if after not in _PLANS or after != new_plan.strip().lower():
            result["reason"] = "新套餐未知或不一致"
            return result
        catalog = {g["id"]: g["name"] for g in api.list_groups()}
        routes = {k: v.replace(" ", "").lower() for k, v in catalog.items()}
        routes = {k: v for k, v in routes.items() if v in _ROUTES}
        old_groups, new_groups = _account_group_ids(old), _account_group_ids(new)
        sources = old_groups & routes.keys()
        if len(sources) != 1 or not old_groups.issubset(catalog):
            result["reason"] = "原业务分组不唯一或未知"
            return result
        source = next(iter(sources))
        result["source"] = routes[source]
        target_name = {"free": "free", "plus": "team"}.get(after, routes[source])
        targets = {k for k, v in routes.items() if v == target_name}
        if len(targets) != 1 or (new_groups and new_groups != targets):
            result["reason"] = "目标组不唯一或新账号已有其他分组"
            return result
        # A failed or uncertain first write must never detach the old account.
        result["reason"] = "新账号入组未确认"
        if not new_groups:
            api.move_account_between_groups(
                new_id, source_group_ids=set(), target_group_ids=targets,
                expected_group_ids=new_groups, expected_plan_type=after,
            )
        current = api.get_account(new_id)
        if (current.get("id") != new_id or _identity(current) != _identity(new)
                or _plan(current) != after or _account_group_ids(current) != targets
                or current.get("status") != "active" or current.get("schedulable") is not True):
            return result
        result["target"] = target_name
        result["reason"] = "旧账号退组未确认"
        db.replace_account_groups(new_id, [{"id": k, "name": catalog[k]} for k in targets])
        current = api.get_account(old_id)
        if (current.get("id") != old_id or _identity(current) != _identity(old)
                or current.get("schedulable") is not False or _account_group_ids(current) != old_groups):
            return result
        updated = api.move_account_between_groups(
            old_id, source_group_ids=sources, target_group_ids=set(),
            expected_group_ids=old_groups, expected_plan_type=before,
        )
        remaining = old_groups - sources
        if (updated.get("id") != old_id or updated.get("schedulable") is not False
                or _identity(updated) != _identity(old) or _plan(updated) != before
                or _account_group_ids(updated) != remaining):
            return result
        db.replace_account_groups(old_id, [{"id": k, "name": catalog[k]} for k in remaining])
        result.update(routed=True, reason="")
    except (Sub2APIError, KeyError, ValueError, TypeError, AttributeError, sqlite3.Error):
        # Never forward raw API errors to Bark or turn a completed replacement
        # into a retry of the original recovery operation.
        return result
    return result


def replacement_message(account: str, detail: dict) -> tuple[str, str]:
    title = "🔄 Sub2API 账号已替换" if detail["routed"] else "⚠️ Sub2API 账号已替换，分组待核对"
    lines = [
        account,
        f"原账号 #{detail['old_id']} · {detail['old_plan']} · {detail['source']}",
        f"新账号 #{detail['new_id']} · {detail['new_plan']} · {detail['target']}",
        f"套餐变化 {detail['old_plan']} → {detail['new_plan']}",
        "旧账号已关闭调度并退出原业务组" if detail["routed"] else detail["reason"],
    ]
    return title, "\n".join(lines)
