from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Literal

Security = Literal["ssl", "starttls", "none"]


@dataclass(frozen=True)
class ImapSmtpConfig:
    email: str
    username: str
    imap_host: str
    imap_port: int = 993
    imap_security: Security = "ssl"
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_security: Security = "ssl"
    append_sent: bool = True  # most IMAP servers do not save sent mail themselves
    timeout: float = 30.0

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> ImapSmtpConfig:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
