"""Sprint 1 account tests: T-ACC-02, T-ACC-04, T-ACC-05, T-ACC-06, T-ACC-07."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from mailhub.domain.compose import Draft
from mailhub.domain.errors import AuthExpired, ValidationError
from mailhub.storage.models import AccountState
from tests.fixtures.mail import make_raw
from tests.fixtures.send import send_now
from tests.greenmail import GreenMail, Mailbox
from tests.integration.conftest import Hub

pytestmark = pytest.mark.integration


class Spy:
    """Wraps a provider and counts every call that reaches the network."""

    calls: list[str]

    def __init__(self, inner: Any) -> None:
        self.inner = inner
        self.calls = []

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self.inner, name)
        if callable(attr):

            def wrapped(*a: Any, **k: Any) -> Any:
                self.calls.append(name)
                return attr(*a, **k)

            return wrapped
        return attr


async def add(hub: Hub, box: Mailbox, **cfg: Any) -> int:
    return await hub.accounts.add_imap_account(box.config(**cfg), box.password, start_sync=False)


def secret_count(hub: Hub) -> int:
    return len(hub.secrets._load())


async def test_t_acc_02_bad_password_persists_nothing(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    with pytest.raises(ValidationError, match="sign-in failed"):
        await hub.accounts.add_imap_account(box.config(), "wrong", start_sync=False)
    assert hub.count("SELECT count(*) FROM account") == 0
    assert secret_count(hub) == 0


async def test_t_acc_02_unreachable_host_persists_nothing(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    with pytest.raises(ValidationError, match="Cannot reach the IMAP server"):
        await hub.accounts.add_imap_account(
            box.config(imap_port=1, timeout=2.0), box.password, start_sync=False
        )
    with pytest.raises(ValidationError, match="Cannot reach the SMTP server"):
        await hub.accounts.add_imap_account(
            box.config(smtp_port=1, timeout=2.0), box.password, start_sync=False
        )
    assert hub.count("SELECT count(*) FROM account") == 0
    assert secret_count(hub) == 0


async def test_t_acc_04_pause_and_resume(hub: Hub, greenmail: GreenMail) -> None:
    a_box, b_box = greenmail.new_mailbox(), greenmail.new_mailbox()
    greenmail.append(a_box, make_raw("first"), when=hub.clock.now() - timedelta(days=1))
    greenmail.append(b_box, make_raw("b-first"), when=hub.clock.now() - timedelta(days=1))
    a, b = await add(hub, a_box), await add(hub, b_box)
    hub.wrap[a] = Spy
    await hub.sync(a)
    spy = hub.providers[a][-1]
    assert len(hub.messages(a)) == 1

    await hub.accounts.pause(a)
    assert hub.account(a).state is AccountState.PAUSED  # type: ignore[union-attr]
    greenmail.append(a_box, make_raw("second"), when=hub.clock.now())
    greenmail.append(b_box, make_raw("b-second"), when=hub.clock.now())
    calls_before = len(spy.calls)  # type: ignore[attr-defined]
    assert await hub.sync(a) is False
    assert len(spy.calls) == calls_before  # type: ignore[attr-defined]
    assert len(hub.providers[a]) == 1  # no new connection made while paused
    await hub.sync(b)  # other accounts unaffected
    assert len(hub.messages(b)) == 2
    assert len(hub.messages(a)) == 1

    await hub.accounts.resume(a, start_sync=False)
    await hub.sync(a)
    provider = hub.providers[a][-1].inner  # type: ignore[attr-defined]
    assert [m.subject for m in hub.messages(a)] == ["second", "first"]
    assert provider.header_fetches == 1  # continued from the stored cursor


async def test_t_acc_05_reauth_after_auth_expired(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("one"), when=hub.clock.now() - timedelta(hours=2))
    a = await add(hub, box)
    await hub.sync(a)

    # The stored credential is revoked (password changed elsewhere).
    acct = hub.account(a)
    assert acct is not None
    hub.secrets.set(acct.secret_ref, "revoked")
    await hub.worker(a).close()
    send_now(
        hub.actions,
        hub.sessions,
        hub.clock,
        a,
        Draft(from_addr=box.email, to=[box.email], subject="held", text="x"),
    )

    with pytest.raises(AuthExpired):
        await hub.sync(a)
    status = hub.accounts.status(a)
    assert status.state == "needs_reauth" and status.last_error
    assert status.pending_operations == 1  # outbox held, not failed
    assert "account.needs_reauth" in hub.bus.kinds()
    assert hub.count("SELECT count(*) FROM notification WHERE kind='account.needs_reauth'") == 1

    with pytest.raises(ValidationError):
        await hub.accounts.reauthenticate(a, "still-wrong", start_sync=False)
    await hub.accounts.reauthenticate(a, box.password, start_sync=False)
    await hub.sync(a)
    provider = hub.providers[a][-1]
    assert provider.header_fetches == 0  # type: ignore[attr-defined]  # no full resync
    assert hub.accounts.status(a).state == "idle"
    assert hub.accounts.status(a).pending_operations == 0
    assert any(b"held" in raw for raw in greenmail.fetch_all(box))


async def test_t_acc_06_remove_deletes_everything(hub: Hub, greenmail: GreenMail) -> None:
    keep_box, gone_box = greenmail.new_mailbox(), greenmail.new_mailbox()
    for i in range(3):
        greenmail.append(keep_box, make_raw(f"k{i}"), when=hub.clock.now())
        greenmail.append(gone_box, make_raw(f"g{i}"), when=hub.clock.now())
    keep, gone = await add(hub, keep_box), await add(hub, gone_box)
    await hub.sync(keep)
    await hub.sync(gone)
    hub.actions.set_state([hub.messages(gone)[0].id], "flag")  # queued op
    ref = hub.account(gone).secret_ref  # type: ignore[union-attr]
    assert hub.fts_rows() == 6

    await hub.accounts.remove(gone)

    for table in ("message", "folder", "pending_operation", "notification"):
        assert hub.count(f"SELECT count(*) FROM {table} WHERE account_id = :a", a=gone) == 0  # noqa: S608
    assert hub.fts_rows() == 3
    assert hub.secrets.get(ref) is None
    assert len(hub.messages(keep)) == 3
    assert hub.secrets.get(hub.account(keep).secret_ref)  # type: ignore[union-attr]


async def test_t_acc_07_remove_mid_sync(hub: Hub, greenmail: GreenMail, stop_engine: None) -> None:
    box = greenmail.new_mailbox()
    for i in range(20):
        greenmail.append(box, make_raw(f"m{i}"), when=hub.clock.now() - timedelta(minutes=i))
    hub.page_size = 5
    a = await add(hub, box)
    entered = asyncio.Event()
    release = asyncio.Event()

    class Blocking(Spy):
        async def fetch_changes(self, *args: Any) -> Any:
            cs = await self.inner.fetch_changes(*args)
            if cs.cursor.get("low") and not entered.is_set() and hub.message_count() >= 5:
                entered.set()
                await release.wait()  # a page is fetched and about to be written
            return cs

    hub.wrap[a] = Blocking
    hub.engine.start(a)
    await asyncio.wait_for(entered.wait(), 20)
    task = hub.engine.tasks[a]
    await hub.accounts.remove(a)
    release.set()
    assert task.done()
    assert hub.count("SELECT count(*) FROM account") == 0
    assert hub.message_count() == 0
    assert hub.count("SELECT count(*) FROM folder") == 0
    assert hub.fts_rows() == 0


async def test_t_acc_02_rejected_sign_in_shows_the_server_reason(
    hub: Hub, greenmail: GreenMail
) -> None:
    box = greenmail.new_mailbox()
    with pytest.raises(ValidationError) as info:
        await hub.accounts.add_imap_account(box.config(), "wrong", start_sync=False)
    msg = str(info.value)
    assert msg.startswith("IMAP sign-in failed (server said: ")
    assert "b'" not in msg
    assert msg.endswith("Check the user name and password.")
