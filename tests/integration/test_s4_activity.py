"""Activity log (weekly, human readable) and the send safety web surface (T-ACT-*, T-SAFE-*)."""

from __future__ import annotations

import re
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session, sessionmaker
from starlette.testclient import TestClient

from mailhub.clock import FakeClock
from mailhub.domain.activity import WeekId
from mailhub.domain.errors import NotFound, ValidationError
from mailhub.services.activity import ActivityLog
from mailhub.storage.models import SendAudit
from tests.conftest import TOKEN
from tests.integration.test_s2_compose import mh, ops, seed  # noqa: F401  (fixtures)
from tests.integration.test_s4_send_safety import label_of

pytestmark = pytest.mark.integration
SUNDAY = datetime(2026, 12, 13, 10, 42, tzinfo=UTC)
BEARER = {"Authorization": f"Bearer {TOKEN}"}


def event_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if re.match(r"\d{4}-\d\d-\d\d ", ln)]


@pytest.fixture
def log(sessions: sessionmaker[Session], tmp_path: Path) -> tuple[ActivityLog, FakeClock]:
    clock = FakeClock(SUNDAY)
    return ActivityLog(sessions, clock, tmp_path / "activity", tz=UTC), clock


def test_t_act_02_weekly_files_day_headers_and_rotation(log: Any) -> None:
    activity, clock = log
    activity.record("search", '"grant"  → 2 results', account="Concordia")
    clock.advance(timedelta(hours=1))
    activity.record("read", '"Grant report due" from Alice <a@x.org>', account="Concordia")
    clock.advance(timedelta(days=1))  # Monday: a new ISO week, a new file
    activity.record("flag", '"Budget"', account="Gmail")
    names = [w.name for w in activity.weeks()]
    assert names == ["2026-W51", "2026-W50"]
    w50 = activity.read_week("2026-W50")
    assert w50.startswith("mailhub activity log: week 50 of 2026")
    assert w50.count("── Sunday 13 December 2026 ──") == 1
    assert len(event_lines(w50)) == 2
    w51 = activity.read_week("2026-W51.log")
    assert "── Monday 14 December 2026 ──" in w51 and "Flagged" in w51

    # After a restart the same day gets no second header; the next day does.
    again = ActivityLog(activity._sessions, clock, activity.directory, tz=UTC)
    again.record("read", '"x"', account="Gmail")
    clock.advance(timedelta(days=1))
    again.record("read", '"y"', account="Gmail")
    w51 = again.read_week("2026-W51")
    assert w51.count("── Monday") == 1 and w51.count("── Tuesday 15 December 2026 ──") == 1
    with pytest.raises(NotFound):
        again.read_week("../../etc/passwd")
    with pytest.raises(NotFound):
        again.read_week("2020-W01")


def test_t_act_03_off_and_keep_n_weeks(log: Any) -> None:
    activity, clock = log
    for _ in range(4):
        activity.record("read", '"weekly"')
        clock.advance(timedelta(weeks=1))
    assert len(activity.weeks()) == 4
    activity.configure(True, 2)  # now in 2027-W01: keep it and 2026-W53 (2026 has 53 weeks)
    assert [w.name for w in activity.weeks()] == ["2026-W53"]
    activity.record("read", '"new week"')
    assert [w.name for w in activity.weeks()] == ["2027-W01", "2026-W53"]
    clock.advance(timedelta(weeks=1))
    activity.record("read", '"next week"')  # a new week starts: the oldest kept goes
    assert [w.name for w in activity.weeks()] == ["2027-W02", "2027-W01"]
    activity.configure(False, None)
    before = activity.read_week("2027-W02")
    activity.record("read", '"hidden"')
    assert activity.read_week("2027-W02") == before
    assert "Activity log turned off" in before
    activity.configure(True, None)
    assert "Activity log turned on" in activity.read_week("2027-W02")
    with pytest.raises(ValidationError):
        activity.configure(True, 0)


def test_t_act_05_thread_safe_appends(log: Any) -> None:
    activity, _ = log
    n_threads, per = 16, 60

    def work(i: int) -> None:
        for j in range(per):
            activity.record("read", f'"t{i}-{j}" from w{i}@x.org', account=f"acct{i}")

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    lines = event_lines(activity.read_week("2026-W50"))
    assert len(lines) == n_threads * per
    assert all(re.search(r'"t(\d+)-\d+" from w\1@x\.org$', ln) for ln in lines)
    assert activity.read_week("2026-W50").count("── Sunday") == 1


def test_t_act_05_write_errors_never_break_the_app(
    sessions: sessionmaker[Session], tmp_path: Path
) -> None:
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    activity = ActivityLog(sessions, FakeClock(SUNDAY), blocker, tz=UTC)
    activity.record("read", "x")  # logged as a warning, not raised
    assert activity.weeks() == []


# -- through the app ---------------------------------------------------------------------------


def week_text(browser: TestClient) -> str:
    weeks = browser.get("/api/v1/settings/activity").json()["weeks"]
    assert weeks
    return str(browser.get(f"/api/v1/activity/{weeks[0]['name']}").text)


def test_t_act_04_app_use_is_logged_in_plain_words(
    browser: TestClient,
    mh: Any,  # noqa: F811
    seed: Any,  # noqa: F811
) -> None:
    hx = {"HX-Request": "true"}
    msg = seed["msg"]
    browser.get(f"/ui/reader/{msg}", headers=hx)  # open: Read (+ marked read, not twice)
    browser.patch(f"/api/v1/messages/{msg}", json={"flagged": True})
    browser.patch(f"/api/v1/messages/{msg}", json={"read": False})
    browser.get("/ui/search?q=Plan&unread=1", headers=hx)
    tag = browser.post("/api/v1/tags", json={"name": "Grants"}).json()
    browser.put(f"/api/v1/messages/{msg}/tags/{tag['id']}")
    browser.delete(f"/api/v1/messages/{msg}/tags/{tag['id']}")
    html = browser.get(f"/ui/compose/{msg}?mode=reply", headers=hx).text
    draft_id = int(html.split('data-draft-id="')[1].split('"')[0])
    browser.patch(f"/api/v1/drafts/{draft_id}", json={"version": 1, "body_text": "SECRET BODY"})
    r = browser.post(f"/api/v1/drafts/{draft_id}/send")
    assert r.status_code == 428  # carol@ext.test is outside the user's domains
    r = browser.post(f"/api/v1/drafts/{draft_id}/send", json={"confirm": r.json()["confirm"]})
    assert r.status_code == 200 and r.json()["undo_seconds"] == 10
    assert browser.post(f"/api/v1/drafts/{draft_id}/undo").json()["sent"] is False
    browser.put("/api/v1/settings/sending", json={"disabled": True})
    browser.post("/api/v1/messages/bulk", json={"ids": [msg], "action": "archive"})

    text = week_text(browser)
    lines = event_lines(text)
    actions = [label_of(ln) for ln in lines]
    assert actions == [
        "Read",
        "Flagged",
        "Marked unread",
        "Searched",
        "Tagged",
        "Untagged",
        "Reply",
        "Sending",
        "Undo send",
        "Setting",
    ], text
    assert "[me.too@b.test]" in lines[0] and '"Plan" from Carol <carol@ext.test>' in lines[0]
    assert re.search(r'"Plan"  filters: unread  → \d+ results?$', lines[3])
    assert "tag “Grants”" in lines[4]
    assert '"Re: Plan"  to carol@ext.test' in lines[7] and "goes out in 10 s" in lines[7]
    assert "Sending turned OFF for all accounts" in lines[9]
    assert "SECRET BODY" not in text and "pw" not in text
    # The archive failed for want of an Archive folder: nothing is logged for it.
    page = browser.get("/ui/settings/activity").text
    assert "Searched" in page and "&#34;Plan&#34;" in page
    assert str(mh.settings.activity_dir) in page


def test_t_safe_02_api_confirm_undo_and_state(
    browser: TestClient,
    mh: Any,  # noqa: F811
    seed: Any,  # noqa: F811
) -> None:
    d = browser.post(
        "/api/v1/drafts", json={"account_id": seed["a"], "to": ["x@ext.test"], "subject": ""}
    ).json()
    assert [w["code"] for w in browser.get(f"/api/v1/drafts/{d['id']}/warnings").json()] == [
        "external",
        "empty_subject",
    ]
    r = browser.post(f"/api/v1/drafts/{d['id']}/send")
    assert r.status_code == 428 and r.json()["code"] == "confirm_required"
    assert {w["code"] for w in r.json()["warnings"]} == {"external", "empty_subject"}
    bad = browser.post(f"/api/v1/drafts/{d['id']}/send", json={"confirm": "nope"})
    assert bad.status_code == 428
    ok = browser.post(f"/api/v1/drafts/{d['id']}/send", json={"confirm": r.json()["confirm"]})
    assert ok.status_code == 200
    state = browser.get(f"/api/v1/drafts/{d['id']}/send-state").json()
    assert state["status"] == "queued" and state["undo_seconds"] == 10
    mh.clock.advance(timedelta(seconds=4))
    assert browser.get(f"/api/v1/drafts/{d['id']}/send-state").json()["undo_seconds"] == 6
    back = browser.post(f"/api/v1/drafts/{d['id']}/undo")
    assert back.status_code == 200 and back.json()["sent"] is False
    assert browser.get(f"/api/v1/drafts/{d['id']}/send-state").json()["status"] == "draft"
    audit = browser.get("/api/v1/send-audit").json()
    assert audit[0]["status"] == "undone" and audit[0]["trigger"] == "user click"
    assert audit[0]["counts"] == {"to": 1, "cc": 0, "bcc": 0}


def test_t_safe_03_send_needs_session_and_csrf(
    browser: TestClient,
    anon_client: TestClient,
    mh: Any,  # noqa: F811
    seed: Any,  # noqa: F811
) -> None:
    d = browser.post(
        "/api/v1/drafts", json={"account_id": seed["b"], "to": ["me@a.test"], "subject": "s"}
    ).json()
    no_csrf = browser.post(f"/api/v1/drafts/{d['id']}/send", headers={"X-CSRF-Token": "wrong"})
    assert no_csrf.status_code == 403
    assert anon_client.post(f"/api/v1/drafts/{d['id']}/send").status_code == 401
    assert ops(mh.sessions) == []
    bearer = anon_client.post(f"/api/v1/drafts/{d['id']}/send", headers=BEARER)
    assert bearer.status_code == 200  # an API client with the session token is the user


def test_send_intent_unit_checks(mh: Any) -> None:  # noqa: F811
    from starlette.requests import Request

    from mailhub.domain.send_safety import SendNotAuthorized
    from mailhub.web.send_intent import user_send_intent

    class App:
        class state:
            pass

    App.state.mh = mh  # type: ignore[attr-defined]

    def req(method: str, headers: dict[str, str]) -> Request:
        raw = [(k.lower().encode(), v.encode()) for k, v in headers.items()]
        return Request({"type": "http", "method": method, "headers": raw, "app": App})

    with pytest.raises(SendNotAuthorized):
        user_send_intent(req("GET", {"Authorization": f"Bearer {mh.session_token}"}), "api")
    with pytest.raises(SendNotAuthorized):
        user_send_intent(req("POST", {}), "api")
    with pytest.raises(SendNotAuthorized):  # a session cookie without the CSRF header
        user_send_intent(req("POST", {"Cookie": f"mh_session={mh.session_token}"}), "compose")
    ok = user_send_intent(
        req(
            "POST",
            {"Cookie": f"mh_session={mh.session_token}; mh_csrf=abc", "X-CSRF-Token": "abc"},
        ),
        "compose",
        "tok",
    )
    assert ok.origin == "compose" and ok.confirm == "tok" and len(ok.token) >= 16


def test_t_safe_03_only_the_send_handlers_make_a_send_intent() -> None:
    """Architecture: no automation, rule or scheduled task can make a user Send action."""
    src = Path(__file__).resolve().parents[2] / "src" / "mailhub"
    makers, users, senders = [], [], []
    for p in src.rglob("*.py"):
        text = p.read_text(encoding="utf-8")
        rel = p.relative_to(src).as_posix()
        if re.search(r"\bSendIntent\(", text):
            makers.append(rel)
        if re.search(r"\buser_send_intent\(", text):
            users.append(rel)
        if re.search(r"_actions\.send\(|actions\.send\(", text):
            senders.append(rel)
    assert sorted(makers) == ["web/send_intent.py"]
    assert sorted(users) == ["web/api/drafts.py", "web/pages/compose.py", "web/send_intent.py"]
    assert sorted(senders) == ["services/compose.py"]


def test_t_safe_04_sending_disabled_in_the_ui_and_api(
    browser: TestClient,
    mh: Any,  # noqa: F811
    seed: Any,  # noqa: F811
) -> None:
    hx = {"HX-Request": "true"}
    r = browser.post(f"/ui/accounts/{seed['a']}/sending", data={"disabled": "1"}, headers=hx)
    assert r.status_code == 200 and "Sending disabled" in r.text and "Turn sending on" in r.text
    assert "data-sending-off" in browser.get("/ui/accounts").text
    html = browser.get(f"/ui/compose/new?account_id={seed['a']}", headers=hx).text
    assert re.search(r'id="compose-send"[^>]*\sdisabled[\s>]', html)
    assert "Sending is turned off for this account" in html
    html_b = browser.get(f"/ui/compose/new?account_id={seed['b']}", headers=hx).text
    assert not re.search(r'id="compose-send"[^>]*\sdisabled[\s>]', html_b)

    d = browser.post(
        "/api/v1/drafts", json={"account_id": seed["a"], "to": ["me.too@b.test"], "subject": "s"}
    ).json()
    r = browser.post(f"/api/v1/drafts/{d['id']}/send")
    assert r.status_code == 409 and r.json()["code"] == "sending_disabled"
    form = {"version": "1", "to": "me.too@b.test", "subject": "s", "body_text": "x"}
    page = browser.post(f"/ui/compose/{d['id']}/send", data=form, headers=hx)
    assert page.headers["HX-Retarget"] == "#compose-send-blocked"
    assert ops(mh.sessions) == []
    with mh.sessions() as s:
        assert [a.status.value for a in s.query(SendAudit).all()] == ["refused", "refused"]

    r = browser.post(f"/ui/accounts/{seed['a']}/sending", data={"disabled": "0"}, headers=hx)
    assert "Disable sending" in r.text
    assert browser.put("/api/v1/settings/sending", json={"undo_seconds": 7}).status_code == 400


def test_settings_pages(browser: TestClient, mh: Any, seed: Any) -> None:  # noqa: F811
    hx = {"HX-Request": "true"}
    page = browser.get("/ui/settings/sending").text
    assert 'name="undo_seconds"' in page and "Disable sending for all accounts" in page
    assert 'href="/ui/settings/sent-audit"' in page
    form = {
        "undo_seconds": "20",
        "check_external": "1",
        "many_threshold": "5",
        "disabled_account": str(seed["b"]),
    }
    r = browser.post("/ui/settings/sending", data=form, headers=hx)
    assert "Saved." in r.text
    s = browser.get("/api/v1/settings/sending").json()
    assert s["undo_seconds"] == 20 and s["many_threshold"] == 5
    assert s["check_subject"] is False and s["disabled_accounts"] == [seed["b"]]
    bad = browser.post("/ui/settings/sending", data={"undo_seconds": "x"}, headers=hx)
    assert "Invalid value" in bad.text
    bad = browser.post("/ui/settings/sending", data={"undo_seconds": "7"}, headers=hx)
    assert "undo delay must be" in bad.text

    r = browser.post("/ui/settings/activity", data={"keep": "n", "keep_weeks": "4"}, headers=hx)
    assert "Saved." in r.text
    got = browser.get("/api/v1/settings/activity").json()
    assert got["enabled"] is False and got["keep_weeks"] == 4
    r = browser.post("/ui/settings/activity", data={"keep": "n", "keep_weeks": "x"}, headers=hx)
    assert "Enter a number of weeks" in r.text
    assert browser.put("/api/v1/settings/activity", json={"enabled": True}).json()["enabled"]
    act = browser.get("/ui/settings/activity").text
    assert "Open folder" in act and "Sending" in act
    week = WeekId.of(mh.clock.now().astimezone().date()).name
    assert browser.get(f"/ui/settings/activity?week={week}").status_code == 200
    assert "no activity recorded" in browser.get("/ui/settings/activity?week=2020-W01").text

    d = browser.post(
        "/api/v1/drafts", json={"account_id": seed["a"], "to": ["me.too@b.test"], "subject": "A"}
    ).json()
    browser.post(f"/api/v1/drafts/{d['id']}/send")
    audit = browser.get("/ui/settings/sent-audit").text
    assert "me.too@b.test" in audit and "user click" in audit and "queued" in audit
    filtered = browser.get("/ui/settings/sent-audit?status=sent&q=zzz").text
    assert "No send attempts match" in filtered
    by_acct = browser.get(
        f"/ui/settings/sent-audit?account={seed['a']}&since=2026-01-01&until=2030-01-01"
    ).text
    assert 'data-status="queued"' in by_acct
    assert "dates look like" in browser.get("/ui/settings/sent-audit?since=13/12").text
    assert "unknown status" in browser.get("/ui/settings/sent-audit?status=bogus").text
    assert "Invalid filter" in browser.get("/ui/settings/sent-audit?account=x").text
    api = browser.get(f"/api/v1/send-audit?accounts={seed['a']}&q=me.too").json()
    assert len(api) == 1 and api[0]["subject"] == "A"
