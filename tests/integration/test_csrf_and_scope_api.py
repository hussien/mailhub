"""T-SEC-03 (API level; the browser version runs as E2E in Sprint 2) and T-FLT-02 at the API."""

from __future__ import annotations

from sqlalchemy import text

from tests.fixtures.factories import AccountFactory, bind


def _seed(app) -> list[int]:  # type: ignore[no-untyped-def]
    with app.state.mh.sessions() as s, s.begin():
        bind(s)
        return [AccountFactory().id for _ in range(3)]


def _group_count(app) -> int:  # type: ignore[no-untyped-def]
    with app.state.mh.sessions() as s:
        return len(s.execute(text("SELECT id FROM account_group")).all())


def test_t_sec_03_post_without_csrf_header_rejected(app, browser) -> None:  # type: ignore[no-untyped-def]
    ids = _seed(app)
    del browser.headers["X-CSRF-Token"]
    r = browser.post("/api/v1/account-groups", json={"name": "Work", "account_ids": ids[:2]})
    assert r.status_code == 403 and r.json()["code"] == "csrf"
    assert _group_count(app) == 0


def test_t_sec_03_wrong_csrf_token_rejected(app, browser) -> None:  # type: ignore[no-untyped-def]
    ids = _seed(app)
    r = browser.post(
        "/api/v1/account-groups",
        json={"name": "Work", "account_ids": ids[:2]},
        headers={"X-CSRF-Token": "forged"},
    )
    assert r.status_code == 403
    assert _group_count(app) == 0


def test_t_sec_03_cross_origin_rejected(app, browser) -> None:  # type: ignore[no-untyped-def]
    ids = _seed(app)
    for method, path, body in [
        ("post", "/api/v1/account-groups", {"name": "Work", "account_ids": ids[:2]}),
        ("put", "/api/v1/scope", {"account_ids": ids[:1]}),
    ]:
        r = getattr(browser, method)(path, json=body, headers={"Origin": "https://evil.example"})
        assert r.status_code == 403
    assert _group_count(app) == 0
    assert browser.get("/api/v1/scope").json()["accounts"] == "all"


def test_t_sec_03_same_origin_with_token_accepted(app, browser) -> None:  # type: ignore[no-untyped-def]
    ids = _seed(app)
    r = browser.post(
        "/api/v1/account-groups",
        json={"name": "Work", "account_ids": ids[:2]},
        headers={"Origin": "http://127.0.0.1:8765"},
    )
    assert r.status_code == 201, r.text
    assert r.json()["account_ids"] == ids[:2]
    assert _group_count(app) == 1


def test_t_flt_02_api_rejects_empty_scope(app, browser) -> None:  # type: ignore[no-untyped-def]
    _seed(app)
    r = browser.put("/api/v1/scope", json={"account_ids": []})
    assert r.status_code == 400 and r.json()["code"] == "empty_scope"
    r = browser.get("/api/v1/accounts?accounts=")
    assert r.status_code == 400 and r.json()["code"] == "empty_scope"
    r = browser.post("/api/v1/account-groups", json={"name": "Empty", "account_ids": []})
    assert r.status_code == 400
    assert browser.get("/api/v1/scope").json()["accounts"] == "all"


def test_t_flt_02_scope_saved_and_applied(app, browser) -> None:  # type: ignore[no-untyped-def]
    a, _b, c = _seed(app)
    assert (
        browser.put("/api/v1/scope", json={"account_ids": [c, a]}).json()["accounts"] == f"{a},{c}"
    )
    got = browser.get(f"/api/v1/accounts?accounts={a},{c}").json()
    assert [x["id"] for x in got] == [a, c]
    assert browser.put("/api/v1/scope", json={"account_ids": [999]}).status_code == 400


def test_saved_scope_narrows_when_account_removed(app, browser) -> None:  # type: ignore[no-untyped-def]
    _a, b, _ = _seed(app)
    browser.put("/api/v1/scope", json={"account_ids": [b]})
    with app.state.mh.sessions() as s, s.begin():
        s.execute(text("DELETE FROM account WHERE id=:i"), {"i": b})
    r = browser.get("/api/v1/scope").json()
    assert r == {"accounts": "all", "narrowed": True}
