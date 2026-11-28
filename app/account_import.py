from __future__ import annotations

from dataclasses import dataclass


MAX_ACCOUNT_IMPORT_ENTRIES = 5_000
MAX_ACCOUNT_IMPORT_SOURCE_LENGTH = 2_000_000


@dataclass(frozen=True)
class AccountEnrollmentLine:
    line_number: int
    email: str
    openai_password: str
    totp_secret: str


@dataclass(frozen=True)
class AccountEnrollmentLineError:
    line_number: int
    reason: str


def parse_account_enrollment_text(
    source: str, *, max_accounts: int = MAX_ACCOUNT_IMPORT_ENTRIES
) -> tuple[list[AccountEnrollmentLine], list[AccountEnrollmentLineError]]:
    """Parse newline-delimited `email----password----2FA` account materials."""
    entries: list[AccountEnrollmentLine] = []
    errors: list[AccountEnrollmentLineError] = []
    for line_number, raw_line in enumerate(source.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split("----", 2)
        if len(parts) != 3:
            errors.append(
                AccountEnrollmentLineError(line_number, "格式应为：账号----密码----2FA")
            )
            continue
        email = parts[0].lstrip("\ufeff").strip().lower()
        openai_password = parts[1]
        totp_secret = parts[2].strip()
        if not email or "@" not in email or len(email) > 320:
            errors.append(AccountEnrollmentLineError(line_number, "账号邮箱格式无效"))
            continue
        if not openai_password.strip():
            errors.append(AccountEnrollmentLineError(line_number, "OpenAI 密码不能为空"))
            continue
        if len(openai_password) > 1000:
            errors.append(AccountEnrollmentLineError(line_number, "OpenAI 密码长度超过限制"))
            continue
        if len(totp_secret) > 500:
            errors.append(AccountEnrollmentLineError(line_number, "2FA 密钥长度超过限制"))
            continue
        if len(entries) >= max_accounts:
            errors.append(AccountEnrollmentLineError(line_number, f"单次最多导入 {max_accounts} 个账号"))
            continue
        entries.append(
            AccountEnrollmentLine(
                line_number=line_number,
                email=email,
                openai_password=openai_password,
                totp_secret=totp_secret,
            )
        )
    return entries, errors
