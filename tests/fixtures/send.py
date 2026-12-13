"""Send helpers for tests: a user Send action (``SendIntent``) and the undo delay.

In the app only the Send request handlers make a ``SendIntent`` (``mailhub.web.send_intent``);
tests stand in for the user's click here.
"""

from __future__ import annotations

import secrets
from dataclasses import replace
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from mailhub.clock import Clock
from mailhub.domain.compose import Draft
from mailhub.domain.send_safety import ConfirmationRequired, SendIntent
from mailhub.services.compose import ComposeService, SendResult
from mailhub.services.mail_actions import MailActions
from mailhub.storage.repos import SettingsRepo


def user_click(clock: Clock, confirm: str | None = None) -> SendIntent:
    return SendIntent(
        token=secrets.token_urlsafe(24), origin="compose", issued_at=clock.now(), confirm=confirm
    )


def set_undo_seconds(sessions: sessionmaker[Session], seconds: int) -> None:
    with sessions() as s, s.begin():
        repo = SettingsRepo(s)
        repo.put_send_settings(replace(repo.send_settings(), undo_seconds=seconds))


def send_now(
    actions: MailActions,
    sessions: sessionmaker[Session],
    clock: Clock,
    account_id: int,
    draft: Draft,
) -> str:
    """Send as the user would, with the undo delay off (the row is due at once)."""
    set_undo_seconds(sessions, 0)
    return actions.send(account_id, draft, user_click(clock))


def send_confirmed(svc: ComposeService, draft_id: int) -> SendResult:
    """Press Send, and "Send anyway" if the draft has warnings."""
    clock = svc._clock
    try:
        return svc.send(draft_id, user_click(clock))
    except ConfirmationRequired as exc:
        return svc.send(draft_id, user_click(clock, exc.token))


def api_send(client: Any, draft_id: int, url: str | None = None) -> Any:
    """POST the API Send; on 428 (warnings to confirm) press "Send anyway" with its token."""
    url = url or f"/api/v1/drafts/{draft_id}/send"
    r = client.post(url)
    if r.status_code == 428:
        r = client.post(url, json={"confirm": r.json()["confirm"]})
    return r
