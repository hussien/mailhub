"""The unified calendar (CAL-1..6): month, week, day and agenda views of every account's events,
MailHub's own calendar (add, change, delete), Google and Microsoft calendars read and written
through their APIs (Sprint 5), iCal links, and new events for accounts MailHub can only read
(their own new-event form, filled in).

Times are shown in the calendar's time zone (the computer's own, ``Settings.tz``); all-day
events keep their dates.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select

from mailhub.domain.calendar import REPEATS, EventInput, event_input
from mailhub.domain.errors import (
    AuthExpired,
    Conflict,
    ProviderUnavailable,
    RateLimited,
    Rejected,
    ValidationError,
)
from mailhub.domain.scope import AccountScope
from mailhub.services.calendar import CalendarService, EventView, Shown
from mailhub.storage.models import Account
from mailhub.storage.repos import SettingsRepo
from mailhub.web.pages.accounts import _form, _one
from mailhub.web.templating import render

router = APIRouter()

VIEWS = ("month", "week", "day", "agenda")
AGENDA_DAYS = 30
HOUR_PX = 48  # height of one hour in the week and day views
MONTH_MAX = 4  # events shown in a month cell before "+N more"
CHANGED = "calendar-changed"
# What a save in a Google or Microsoft calendar can fail with, shown in the event dialog.
WRITE_ERRORS = (ValidationError, Conflict, AuthExpired, RateLimited, ProviderUnavailable, Rejected)


def _svc(request: Request) -> CalendarService:
    service: CalendarService = request.app.state.mh.calendar
    return service


def _scope(request: Request) -> AccountScope:
    with request.app.state.mh.sessions() as s:
        scope, _ = SettingsRepo(s).active_scope()
        return scope


def _today(request: Request) -> date:
    now: datetime = request.app.state.mh.clock.now()
    return now.astimezone(_svc(request).tz).date()


def _parse_day(raw: str | None, fallback: date) -> date:
    try:
        return date.fromisoformat(raw) if raw else fallback
    except ValueError:
        return fallback


def _at(d: date, tz: tzinfo) -> datetime:
    """Local midnight of a day, in UTC."""
    return datetime.combine(d, time(), tz).astimezone(UTC)


@dataclass
class Placed:
    """An event as drawn: in a month cell, a list, or the time grid (top/height in px, and
    which of ``cols`` side-by-side columns it takes)."""

    o: Shown
    label: str  # "09:30" or "All day"
    time_range: str
    top: int = 0
    height: int = 0
    col: int = 0
    cols: int = 1
    continues: bool = False  # started on an earlier day


@dataclass
class Day:
    day: date
    in_month: bool = True
    today: bool = False
    all_day: list[Placed] = field(default_factory=list)
    timed: list[Placed] = field(default_factory=list)

    @property
    def items(self) -> list[Placed]:
        return self.all_day + self.timed


def _range_for(view: str, d: date) -> tuple[date, date]:
    """First day and the day after the last of what a view shows."""
    if view == "day":
        return d, d + timedelta(days=1)
    if view == "week":
        first = d - timedelta(days=(d.weekday() + 1) % 7)  # weeks start on Sunday
        return first, first + timedelta(days=7)
    if view == "agenda":
        return d, d + timedelta(days=AGENDA_DAYS)
    first = d.replace(day=1)
    grid = first - timedelta(days=(first.weekday() + 1) % 7)
    after = (first + timedelta(days=32)).replace(day=1)  # the next month's first day
    last = after - timedelta(days=1)
    end = last + timedelta(days=(5 - last.weekday()) % 7 + 1)  # the day after that Saturday
    return grid, end


def _step(view: str, d: date, n: int) -> date:
    if view == "day":
        return d + timedelta(days=n)
    if view == "week":
        return d + timedelta(days=7 * n)
    if view == "agenda":
        return d + timedelta(days=AGENDA_DAYS * n)
    month = d.month - 1 + n
    return date(d.year + month // 12, month % 12 + 1, 1)


def _long(d: date) -> str:
    """ "Sunday, December 13, 2026" (no %-d: it does not exist on Windows)."""
    return f"{d:%A}, {d:%B} {d.day}, {d.year}"


def _short(d: date) -> str:
    return f"{d:%a}, {d:%b} {d.day}"


def _title(view: str, first: date, end: date, d: date) -> str:
    if view == "month":
        return f"{d:%B} {d.year}"
    if view == "day":
        return _long(d)
    last = end - timedelta(days=1)
    if first.month == last.month:
        return f"{first:%B} {first.day}\u2013{last.day}, {last.year}"
    return f"{first:%b} {first.day} \u2013 {last:%b} {last.day}, {last.year}"


def _hm(t: datetime) -> str:
    return f"{t:%H:%M}"


def _days(
    occs: list[Shown], first: date, end: date, tz: tzinfo, today: date, month: int | None
) -> list[Day]:
    days = []
    d = first
    while d < end:
        days.append(Day(d, in_month=month is None or d.month == month, today=d == today))
        d += timedelta(days=1)
    index = {x.day: x for x in days}
    for o in occs:
        if o.all_day:
            s_day, e_day = o.start.date(), max(o.end.date(), o.start.date() + timedelta(days=1))
            cur = max(s_day, first)
            while cur < min(e_day, end):
                index[cur].all_day.append(Placed(o, "All day", "All day", continues=cur != s_day))
                cur += timedelta(days=1)
            continue
        ls, le = o.start.astimezone(tz), o.end.astimezone(tz)
        cur = max(ls.date(), first)
        last = (le - timedelta(microseconds=1)).date() if le > ls else ls.date()
        while cur <= min(last, end - timedelta(days=1)):
            day_start = datetime.combine(cur, time(), tz)
            seg_s = max(ls, day_start)
            seg_e = min(le, day_start + timedelta(days=1))
            minutes = (seg_s - day_start).total_seconds() / 60
            length = max((seg_e - seg_s).total_seconds() / 60, 20)
            index[cur].timed.append(
                Placed(
                    o,
                    _hm(ls) if cur == ls.date() else "",
                    f"{_hm(ls)}\u2013{_hm(le)}",
                    top=round(minutes * HOUR_PX / 60),
                    height=round(length * HOUR_PX / 60),
                    continues=cur != ls.date(),
                )
            )
            cur += timedelta(days=1)
    for x in days:
        _columns(x.timed)
    return days


def _columns(items: list[Placed]) -> None:
    """Side by side columns for events that overlap in time (a simple greedy layout)."""
    items.sort(key=lambda p: (p.top, -p.height))
    group: list[Placed] = []
    group_end = -1
    ends: list[int] = []
    for p in items:
        if p.top >= group_end and group:
            for g in group:
                g.cols = len(ends)
            group, ends = [], []
        for i, e in enumerate(ends):
            if e <= p.top:
                p.col, ends[i] = i, p.top + p.height
                break
        else:
            p.col = len(ends)
            ends.append(p.top + p.height)
        group.append(p)
        group_end = max(group_end, p.top + p.height)
    for g in group:
        g.cols = max(len(ends), 1)


def _view_context(request: Request, view: str, raw_date: str | None) -> dict[str, object]:
    svc = _svc(request)
    tz = svc.tz
    today = _today(request)
    view = view if view in VIEWS else "month"
    d = _parse_day(raw_date, today)
    first, end = _range_for(view, d)
    occs = svc.occurrences(_scope(request), _at(first, tz), _at(end, tz))
    days = _days(occs, first, end, tz, today, d.month if view == "month" else None)
    weeks = [days[i : i + 7] for i in range(0, len(days), 7)] if view == "month" else []

    def link(v: str, day: date) -> str:
        return "/ui/calendar?" + urlencode({"view": v, "date": day.isoformat()})

    now_local = request.app.state.mh.clock.now().astimezone(tz)
    return {
        "view": view,
        "date": d,
        "today": today,
        "title": _title(view, first, end, d),
        "days": days,
        "weeks": weeks,
        "agenda": [x for x in days if x.items] if view == "agenda" else [],
        "prev": link(view, _step(view, d, -1)),
        "next": link(view, _step(view, d, 1)),
        "today_link": link(view, today),
        "links": {v: link(v, d) for v in VIEWS},
        "link": link,
        "hours": list(range(24)),
        "hour_px": HOUR_PX,
        "month_max": MONTH_MAX,
        "now_top": round((now_local.hour * 60 + now_local.minute) * HOUR_PX / 60),
        "now_day": now_local.date(),
        "tz_name": str(getattr(tz, "key", "") or tz),
    }


@router.get("/ui/calendar", response_class=HTMLResponse)
async def calendar_page(
    request: Request,
    view: Annotated[str, Query(max_length=10)] = "month",
    date_: Annotated[str | None, Query(alias="date", max_length=10)] = None,
) -> HTMLResponse:
    svc = _svc(request)
    await asyncio.gather(svc.refresh_feeds(stale_only=True), svc.refresh_api(stale_only=True))
    return render(request, "calendar/page.html", _view_context(request, view, date_))


@router.get("/ui/calendar/view", response_class=HTMLResponse)
def calendar_view(
    request: Request,
    view: Annotated[str, Query(max_length=10)] = "month",
    date_: Annotated[str | None, Query(alias="date", max_length=10)] = None,
) -> HTMLResponse:
    return render(request, "calendar/_view.html", _view_context(request, view, date_))


@router.get("/ui/calendar/sidebar", response_class=HTMLResponse)
def calendar_sidebar(request: Request) -> HTMLResponse:
    svc = _svc(request)
    with request.app.state.mh.sessions() as s:
        rows = s.scalars(select(Account).order_by(Account.id)).all()
        accounts = [(a.id, a.display_name or a.email) for a in rows]
    scope = _scope(request)
    return render(
        request,
        "calendar/_sidebar.html",
        {
            "calendars": svc.calendars(scope),
            "accounts": accounts,
            "api_problems": svc.api_problems(scope),
        },
    )


@router.post("/ui/calendar/calendars/{calendar_id}/shown", response_class=HTMLResponse)
async def set_shown(calendar_id: int, request: Request) -> Response:
    form = await _form(request)
    await _svc(request).show(calendar_id, _one(form, "shown") == "1")
    return _changed(Response(status_code=204))


@router.post("/ui/calendar/calendars/{calendar_id}/remove", response_class=HTMLResponse)
def remove_calendar(calendar_id: int, request: Request) -> Response:
    _svc(request).remove_calendar(calendar_id)
    return _changed(Response(status_code=204))


@router.post("/ui/calendar/feeds", response_class=HTMLResponse)
async def add_feed(request: Request) -> HTMLResponse:
    form = await _form(request)
    url, name = _one(form, "url"), _one(form, "name")
    raw_account = _one(form, "account_id")
    account_id = int(raw_account) if raw_account.isdigit() else None
    try:
        await _svc(request).add_feed(url, name, account_id)
    except ValidationError as exc:
        return render(request, "calendar/_feed_result.html", {"error": str(exc)})
    return _changed(render(request, "calendar/_feed_result.html", {"error": None}))


@router.post("/ui/calendar/refresh", response_class=HTMLResponse)
async def refresh(request: Request) -> HTMLResponse:
    mh = request.app.state.mh
    svc = _svc(request)
    count, api = await asyncio.gather(svc.refresh_feeds(), svc.refresh_api())
    window = mh.web_mail.request_refresh(None) if mh.web.list() else False
    return _changed(
        render(
            request,
            "calendar/_refresh_status.html",
            {"feeds": count, "api": api, "window": window},
        )
    )


# -- events ---------------------------------------------------------------------------------------


def _local_inputs(ev: EventView | None, start: str, all_day: bool, tz: tzinfo) -> dict[str, object]:
    """The form's values: the event's, or a new one at ``start`` (a date or date+time)."""
    if ev is not None:
        if ev.all_day:
            last = ev.end - timedelta(days=1)
            return {
                "summary": ev.summary,
                "all_day": True,
                "start_date": ev.start.date().isoformat(),
                "end_date": max(last, ev.start).date().isoformat(),
                "start_time": "09:00",
                "end_time": "10:00",
                "location": ev.location,
                "description": ev.description,
                "repeat": ev.repeat if ev.repeat in REPEATS else "",
            }
        ls, le = ev.start.astimezone(tz), ev.end.astimezone(tz)
        return {
            "summary": ev.summary,
            "all_day": False,
            "start_date": ls.date().isoformat(),
            "end_date": le.date().isoformat(),
            "start_time": _hm(ls),
            "end_time": _hm(le),
            "location": ev.location,
            "description": ev.description,
            "repeat": ev.repeat if ev.repeat in REPEATS else "",
        }
    day = start[:10] if len(start) >= 10 else date.today().isoformat()
    hour = start[11:16] if len(start) >= 16 else "09:00"
    h = int(hour[:2]) if hour[:2].isdigit() else 9
    return {
        "summary": "",
        "all_day": all_day,
        "start_date": day,
        "end_date": day,
        "start_time": f"{h:02d}:{hour[3:5] or '00'}",
        "end_time": f"{min(h + 1, 23):02d}:{hour[3:5] or '00'}",
        "location": "",
        "description": "",
        "repeat": "",
    }


def _form_ctx(
    request: Request,
    values: dict[str, object],
    *,
    event_id: int | None,
    error: str | None,
    event: EventView | None = None,
) -> dict[str, object]:
    targets = _svc(request).add_targets()
    if event_id is not None and event is None:
        event = _svc(request).event(_scope(request), event_id)
    return {
        "v": values,
        "event_id": event_id,
        "targets": targets if event_id is None else [],
        "target": values.get("target") or (targets[0].value if targets else ""),
        "repeats": list(REPEATS),
        "error": error,
        # Events of Google and Microsoft calendars are changed one occurrence at a time.
        "repeat_editable": event is None or not event.remote,
        "series": event is not None and event.series,
        "provider": event.provider if event is not None else "",
    }


@router.get("/ui/calendar/new", response_class=HTMLResponse)
def new_event(
    request: Request,
    start: Annotated[str, Query(max_length=16)] = "",
    all_day: bool = False,
) -> HTMLResponse:
    if not start:
        start = _today(request).isoformat()
    values = _local_inputs(None, start, all_day, _svc(request).tz)
    return render(
        request, "calendar/_form.html", _form_ctx(request, values, event_id=None, error=None)
    )


def _read_form(form: dict[str, list[str]], tz: tzinfo) -> tuple[dict[str, object], EventInput]:
    all_day = _one(form, "all_day") == "1"
    values: dict[str, object] = {
        "summary": _one(form, "summary"),
        "all_day": all_day,
        "start_date": _one(form, "start_date"),
        "end_date": _one(form, "end_date") or _one(form, "start_date"),
        "start_time": _one(form, "start_time") or "09:00",
        "end_time": _one(form, "end_time") or "10:00",
        "location": _one(form, "location"),
        "description": _one(form, "description"),
        "repeat": _one(form, "repeat"),
        "target": _one(form, "target"),
    }
    start = str(values["start_date"]) + ("" if all_day else f"T{values['start_time']}")
    end = str(values["end_date"]) + ("" if all_day else f"T{values['end_time']}")
    ev = event_input(
        summary=str(values["summary"]),
        start=start,
        end=end,
        all_day=all_day,
        location=str(values["location"]),
        description=str(values["description"]),
        repeat=str(values["repeat"]),
        local=tz,
    )
    return values, ev


@router.post("/ui/calendar/events", response_class=HTMLResponse)
async def create_event(request: Request) -> Response:
    form = await _form(request)
    svc = _svc(request)
    values: dict[str, object] = {}
    try:
        values, ev = _read_form(form, svc.tz)
        target = str(values["target"])
        if target.startswith("cal:") and target[4:].isdigit():
            await svc.add_event(int(target[4:]), ev)
            return _changed(render(request, "calendar/_saved.html", {"summary": ev.summary}))
        url, account_id = svc.form_url(target, ev)
    except WRITE_ERRORS as exc:
        if not values:
            values = _local_inputs(
                None, _one(form, "start_date"), _one(form, "all_day") == "1", svc.tz
            )
            values.update({k: _one(form, k) for k in ("summary", "location", "description")})
        return render(
            request,
            "calendar/_form.html",
            _form_ctx(request, values, event_id=None, error=str(exc)),
        )
    if target.startswith("outlook:"):
        # Outlook's own form opens in the account's page of the desktop window.
        resp = Response(status_code=204)
        resp.headers["HX-Redirect"] = f"/ui/web/{account_id}?" + urlencode({"compose": url})
        return resp
    return render(request, "calendar/_external.html", {"url": url, "summary": ev.summary})


@router.get("/ui/calendar/events/{event_id}", response_class=HTMLResponse)
def show_event(event_id: int, request: Request) -> HTMLResponse:
    svc = _svc(request)
    ev = svc.event(_scope(request), event_id)
    tz = svc.tz
    when = _when(ev, tz)
    open_url = None
    if ev.source == "web" and ev.account_id is not None:
        open_url = f"/ui/web/{ev.account_id}"
    return render(request, "calendar/_event.html", {"e": ev, "when": when, "open_url": open_url})


def _when(ev: EventView, tz: tzinfo) -> str:
    if ev.all_day:
        last = (ev.end - timedelta(days=1)).date()
        first = ev.start.date()
        if last <= first:
            return f"{_long(first)} · all day"
        return f"{_short(first)} \u2013 {_short(last)}, {last.year} · all day"
    ls, le = ev.start.astimezone(tz), ev.end.astimezone(tz)
    if ls.date() == le.date():
        return f"{_long(ls.date())} · {_hm(ls)}\u2013{_hm(le)}"
    return f"{_short(ls.date())}, {_hm(ls)} \u2013 {_short(le.date())}, {le.year}, {_hm(le)}"


@router.get("/ui/calendar/events/{event_id}/edit", response_class=HTMLResponse)
def edit_event(event_id: int, request: Request) -> HTMLResponse:
    svc = _svc(request)
    ev = svc.event(_scope(request), event_id)
    if not ev.writable:
        raise ValidationError("This calendar can only be read from MailHub.")
    values = _local_inputs(ev, "", ev.all_day, svc.tz)
    return render(
        request,
        "calendar/_form.html",
        _form_ctx(request, values, event_id=event_id, error=None, event=ev),
    )


@router.post("/ui/calendar/events/{event_id}", response_class=HTMLResponse)
async def update_event(event_id: int, request: Request) -> Response:
    form = await _form(request)
    svc = _svc(request)
    svc.event(_scope(request), event_id)  # NotFound outside the scope
    try:
        values, ev = _read_form(form, svc.tz)
        await svc.update_event(event_id, ev)
    except Conflict as exc:
        # Changed elsewhere: the form shows the latest version (just read) to change again.
        latest = svc.event(_scope(request), event_id)
        values = _local_inputs(latest, "", latest.all_day, svc.tz)
        return _changed(
            render(
                request,
                "calendar/_form.html",
                _form_ctx(request, values, event_id=event_id, error=str(exc), event=latest),
            )
        )
    except WRITE_ERRORS as exc:
        values = {
            k: _one(form, k)
            for k in (
                "summary",
                "start_date",
                "end_date",
                "start_time",
                "end_time",
                "location",
                "description",
                "repeat",
            )
        }
        values["all_day"] = _one(form, "all_day") == "1"
        return render(
            request,
            "calendar/_form.html",
            _form_ctx(request, values, event_id=event_id, error=str(exc)),
        )
    return _changed(render(request, "calendar/_saved.html", {"summary": ev.summary}))


@router.post("/ui/calendar/events/{event_id}/delete", response_class=HTMLResponse)
async def delete_event(event_id: int, request: Request) -> Response:
    svc = _svc(request)
    ev = svc.event(_scope(request), event_id)
    if not ev.writable:
        raise ValidationError("This calendar can only be read from MailHub.")
    try:
        await svc.delete_event(event_id)
    except WRITE_ERRORS as exc:
        latest = svc.event(_scope(request), event_id)
        ctx = {"e": latest, "when": _when(latest, svc.tz), "open_url": None, "error": str(exc)}
        return _changed(render(request, "calendar/_event.html", ctx))
    return _changed(
        render(request, "calendar/_saved.html", {"summary": ev.summary, "deleted": True})
    )


def _changed[R: Response](resp: R) -> R:
    resp.headers["HX-Trigger"] = json.dumps({CHANGED: True})
    return resp
