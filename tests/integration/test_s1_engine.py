"""Engine lifecycle, account settings and live updates."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from mailhub.domain.errors import NotFound
from tests.fixtures.mail import make_raw
from tests.greenmail import GreenMail
from tests.integration.conftest import Hub
from tests.integration.test_s1_accounts import add

pytestmark = pytest.mark.integration


async def test_background_worker_syncs_and_reacts_to_new_mail(
    hub: Hub, greenmail: GreenMail
) -> None:
    box = greenmail.new_mailbox()
    greenmail.append(box, make_raw("first"), when=hub.clock.now() - timedelta(minutes=5))
    a = await add(hub, box)
    q, unsubscribe = hub.bus.queue()
    hub.engine.start_all()
    hub.engine.start(a)  # second start is a no-op
    assert len(hub.engine.tasks) == 1

    async def wait_for(n: int) -> None:
        while len(hub.messages(a)) < n:
            await asyncio.sleep(0.05)

    await asyncio.wait_for(wait_for(1), 15)
    await asyncio.sleep(0.5)  # IDLE is now open on the inbox
    greenmail.deliver(box.email, make_raw("pushed", to=box.email))
    await asyncio.wait_for(wait_for(2), 15)  # arrives through IDLE, not the 5-minute poll
    kinds = []
    while not q.empty():
        kinds.append(q.get_nowait().kind)
    assert "mail.changed" in kinds and "sync.status" in kinds
    unsubscribe()
    await hub.engine.stop_all()
    assert hub.engine.tasks == {}


async def test_account_settings_and_errors(hub: Hub, greenmail: GreenMail) -> None:
    box = greenmail.new_mailbox()
    a = await add(hub, box)
    hub.accounts.update(
        a, display_name="  ", color="#ff0000", signature_html="<p>Dr. H</p>", notifications=False
    )
    acct = hub.account(a)
    assert acct is not None
    assert (acct.display_name, acct.color, acct.signature_html, acct.notifications) == (
        box.email,
        "#ff0000",
        "<p>Dr. H</p>",
        False,
    )
    await hub.accounts.resume(a, start_sync=False)  # not paused: state unchanged
    assert hub.accounts.status(a).state == "syncing"
    with pytest.raises(NotFound):
        hub.accounts.status(999)
    with pytest.raises(NotFound):
        await hub.accounts.remove(999)
    await hub.accounts.remove(a)
    assert await hub.engine.sync_all_once() == {}
