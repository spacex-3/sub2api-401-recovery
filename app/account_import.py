from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse


MAX_ACCOUNT_IMPORT_ENTRIES = 5_000
MAX_ACCOUNT_IMPORT_SOURCE_LENGTH = 2_000_000


@dataclass(frozen=True)
class AccountEnrollmentLine:
    line_number: int
    email: str
    openai_password: str
    totp_secret: str
    mailbox_url: str = ""
    mailbox_key: str = ""


@dataclass(frozen=True)
class AccountEnrollmentLineError:
    line_number: int
    reason: str


def parse_account_enrollment_text(
    source: str, *, max_accounts: int = MAX_ACCOUNT_IMPORT_ENTRIES
) -> tuple[list[AccountEnrollmentLine], list[AccountEnrollmentLineError]]:
    """Parse account materials with an optional linked mailbox pickup API."""
    entries: list[AccountEnrollmentLine] = []
    errors: list[AccountEnrollmentLineError] = []
    for line_number, raw_line in enumerate(source.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        account_part, separator, mailbox_part = line.partition("====")
        parts = account_part.split("----", 2)
        if len(parts) != 3:
            errors.append(
                AccountEnrollmentLineError(line_number, "格式应为：账号----密码----2FA")
            )
            continue
        email = parts[0].lstrip("\ufeff").strip().lower()
        openai_password = parts[1]
        totp_secret = parts[2].strip()
        mailbox_url = ""
        mailbox_key = ""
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
        if separator:
            mailbox_parts = mailbox_part.split("----", 2)
            if len(mailbox_parts) != 3:
                errors.append(
                    AccountEnrollmentLineError(
                        line_number,
                        "取件格式应为：账号----取件网址----取件密钥",
                    )
                )
                continue
            mailbox_email = mailbox_parts[0].strip().lower()
            mailbox_url = mailbox_parts[1].strip()
            mailbox_key = mailbox_parts[2].strip()
            parsed_url = urlparse(mailbox_url)
            if mailbox_email != email:
                errors.append(AccountEnrollmentLineError(line_number, "取件邮箱必须与账号邮箱一致"))
                continue
            if parsed_url.scheme != "https" or not parsed_url.netloc:
                errors.append(AccountEnrollmentLineError(line_number, "取件网址必须是完整的 HTTPS 地址"))
                continue
            if not mailbox_key:
                errors.append(AccountEnrollmentLineError(line_number, "取件密钥不能为空"))
                continue
            if len(mailbox_url) > 1000 or len(mailbox_key) > 2000:
                errors.append(AccountEnrollmentLineError(line_number, "取件网址或密钥长度超过限制"))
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
                mailbox_url=mailbox_url,
                mailbox_key=mailbox_key,
            )
        )
    return entries, errors
