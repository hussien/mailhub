"""Read-only copies of mail from Outlook on the web: the collector of the desktop window.

For each web account whose mail is collected, the window keeps one more page of the account's
site, never shown on screen, in the account's own browser profile (so it is signed in like the
page the user sees, which it never touches). A collection round opens the account's inbox there,
watches the answers the Outlook page gets to its own mail requests (``collector_hook.js``, which
keeps only message fields), and posts them to the mailhub server in the batch format of
:mod:`mailhub.domain.web_mail`. The server answers which messages still lack their text; the
collector opens those one by one in the same hidden page and posts what that brings. When the
page's data is not seen, it reads the message list and the reading pane off the page instead.

mailhub never reads the site's passwords, cookies, tokens or storage, and makes no request to
the site itself: it only loads the account's own mail pages, as the user would.
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from PySide6.QtCore import QFile, QIODevice, QObject, Qt, QTimer, QUrl, Slot
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEnginePermission, QWebEngineScript
from PySide6.QtWebEngineWidgets import QWebEngineView

from mailhub.clock import Clock, SystemClock
from mailhub.desktop.collect_plan import (
    FOLDER,
    STATUS_EMPTY,
    STATUS_FALLBACK,
    STATUS_LOAD,
    STATUS_SIGN_IN,
    Capture,
    NeedItem,
    Record,
    batch,
    clean_record,
    item_records,
    label_shapes,
    list_batches,
    merge,
    merge_events,
    page_body_batch,
    parse_calendar_labels,
    parse_capture,
    parse_need_items,
    row_records,
    site_hosts,
)
from mailhub.desktop.shell import WebPage, _delete_now
from mailhub.domain.web_mail import (
    CONV_PREFIX,
    MAX_BATCH,
    calendar_url,
    collect_base,
    folder_url,
    item_url,
)

if TYPE_CHECKING:
    from mailhub.desktop.shell import WebAccountView

log = logging.getLogger(__name__)

HOOK_JS = Path(__file__).with_name("collector_hook.js")
BRIDGE_JS = Path(__file__).with_name("collector_bridge.js")
APP_WORLD = QWebEngineScript.ScriptWorldId.ApplicationWorld
MAX_CAPTURES = 1000
MAX_KNOWN = 5000

# poster(method, path, body, done): calls the mailhub server; ``done`` is called later, on the Qt
# thread, with the JSON answer ({} for an empty answer) or None when the call failed.
Done = Callable[[Any], None]
Poster = Callable[[str, str, dict[str, Any] | None, Done], None]
Waiter = Callable[[Done], None]
Round = Generator[Waiter, Any, None]


@dataclass(frozen=True)
class CollectorTimings:
    """How long a round waits for the page (seconds); tests make them short."""

    quiet: float = 3.0  # no new listing data for this long after the page loaded: done
    json_timeout: float = 30.0  # no data at all for this long: read the page instead
    load_timeout: float = 60.0
    item_timeout: float = 20.0  # Outlook can take a while to show an opened message
    row_timeout: float = 45.0  # for the message list to show a conversation's row
    calendar_every: float = 900.0  # read the calendar at most this often (Refresh: now)
    calendar_timeout: float = 30.0  # for the calendar page's events
    item_quiet: float = 1.0
    item_pause: float = 1.5  # between two opened messages
    poll: float = 0.25
    backfill_scrolls: int = 8  # first round: scroll the list this often for older mail
    backfill_max: int = 300  # ... until this many conversations are known
    min_interval: float = 60.0
    extra_hosts: tuple[str, ...] = ()  # tests: more hosts that count as the account's site


class _Sink(QObject):
    """The only object the collector page's isolated-world script can call."""

    def __init__(self, receive: Callable[[str], None], parent: QObject) -> None:
        super().__init__(parent)
        self._receive = receive

    @Slot(str)
    def collected(self, payload: str) -> None:
        self._receive(payload)


class CollectorPage(WebPage):
    """The hidden page: the account's navigation rules, but no pop-ups, no permissions, mute."""

    def createWindow(self, type: QWebEnginePage.WebWindowType) -> QWebEnginePage:
        return None  # type: ignore[return-value]  # no window: nobody would see it

    def _permission(self, permission: QWebEnginePermission) -> None:
        permission.deny()

    def javaScriptConsoleMessage(
        self, level: QWebEnginePage.JavaScriptConsoleMessageLevel, message: str, line: int, src: str
    ) -> None:
        pass

    def _close_requested(self) -> None:
        pass


def _qwebchannel_js() -> str:
    f = QFile(":/qtwebchannel/qwebchannel.js")
    if not f.open(QIODevice.OpenModeFlag.ReadOnly):
        raise RuntimeError("Qt WebChannel's qwebchannel.js is missing")
    try:
        return bytes(f.readAll().data()).decode("utf-8")
    finally:
        f.close()


def _script(name: str, source: str, world: int) -> QWebEngineScript:
    s = QWebEngineScript()
    s.setName(name)
    s.setSourceCode(source)
    s.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    s.setWorldId(world)
    s.setRunsOnSubFrames(False)
    return s


class WebCollector(QObject):
    """Collects one web account's inbox in a hidden page of the account's profile."""

    def __init__(
        self,
        account: WebAccountView,
        base: str,
        interval: float,
        poster: Poster,
        *,
        timings: CollectorTimings | None = None,
        clock: Clock | None = None,
    ) -> None:
        super().__init__(account.shell)
        self.account = account
        self.base = base
        self.t = timings or CollectorTimings()
        self._poster = poster
        self._clock: Clock = clock or SystemClock()
        p = urlsplit(base)
        self.site_host = (p.hostname or "").lower()
        self.site_origin = f"{p.scheme}://{p.netloc}".lower()
        # Outlook on the web redirects between its hosts (outlook.office.com now sends work and
        # school accounts to outlook.cloud.microsoft): all of them are the same site.
        self.site_hosts, origins = site_hosts(base, self.t.extra_hosts)

        # A real window that is never on screen: Chromium lays out and runs it like a shown one.
        self.view = QWebEngineView(account.shell)
        self.view.setWindowFlags(Qt.WindowType.Tool)
        self.view.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        self.view.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.view.resize(1280, 900)
        self.page = CollectorPage(account, self.view)
        self.page.setAudioMuted(True)
        self._sink = _Sink(self._captured, self)
        self.channel = QWebChannel(self.page)
        self.channel.registerObject("mailhubCollector", self._sink)
        self.page.setWebChannel(self.channel, APP_WORLD)
        bridge = BRIDGE_JS.read_text("utf-8").replace(
            "__MAILHUB_SITE_ORIGINS__", json.dumps(sorted(origins))
        )
        hook = HOOK_JS.read_text("utf-8").replace(
            "__MAILHUB_SITE_HOSTS__", json.dumps(sorted(self.site_hosts))
        )
        scripts = self.page.scripts()
        scripts.insert(
            _script(
                "mailhub-collector-hook",
                hook,
                QWebEngineScript.ScriptWorldId.MainWorld,
            )
        )
        scripts.insert(
            _script("mailhub-collector-bridge", _qwebchannel_js() + "\n" + bridge, APP_WORLD)
        )
        self.view.setPage(self.page)
        self.view.show()
        self.page.loadFinished.connect(self._load_finished)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self.set_interval(interval)

        self._gen: Round | None = None
        self._token: object | None = None
        self._again = False
        self._stopped = False
        self._load_resume: Done | None = None
        self._captures: list[tuple[float, Capture]] = []
        self._known: dict[str, Record] = {}
        self._folder_ids: dict[str, tuple[str, ...]] = {}
        self._failed: Counter[str] = Counter()
        self._urgent: list[tuple[NeedItem, Record | None]] = []  # asked for by the reader
        self._calendar_at: float | None = None  # when the calendar was last read (monotonic)
        self._calendar_due = True
        self.rounds_started = 0
        self.rounds_done = 0
        self.navigations: list[str] = []  # every address this collector loaded (tests, logs)
        self.last_status: tuple[bool, str] | None = None
        QTimer.singleShot(0, self, self._start_round)

    # -- control -----------------------------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self._gen is not None

    @property
    def stopped(self) -> bool:
        return self._stopped

    def set_interval(self, seconds: float) -> None:
        self._timer.start(int(max(seconds, self.t.min_interval) * 1000))

    def _tick(self) -> None:
        """The periodic round (the calendar only when it is due)."""
        self._start_round()

    def refresh(self) -> None:
        """Collect now, the calendar too (or once more right after the running round)."""
        self._calendar_due = True
        self._start_round()

    def _start_round(self) -> None:
        if self._stopped:
            return
        if self._gen is not None:
            self._again = True
            return
        self._timer.start()  # the next periodic round counts from now
        self.rounds_started += 1
        self._gen = self._round(first=self.rounds_started == 1)
        self._step(None)

    def fetch_now(self, request: dict[str, Any]) -> None:
        """Get one message's text now (the reader opened it): ahead of everything else in the
        round that is running, or in a short round of its own."""
        remote_id, open_id = request.get("remote_id"), request.get("open_id")
        if self._stopped or not isinstance(remote_id, str) or not isinstance(open_id, str):
            return
        known = clean_record(request.get("record"))
        if all(n.remote_id != remote_id for n, _ in self._urgent):
            self._urgent.append((NeedItem(remote_id, open_id), known))
        self._failed.pop(remote_id, None)
        if self._gen is None:
            self._gen = self._urgent_round()
            self._step(None)

    def _urgent_round(self) -> Round:
        collected = f"/api/v1/web-accounts/{self.account.id}/collected"
        yield from self._collect_items([], collected)

    def stop(self) -> None:
        """Stop collecting and delete the hidden page (before the account's profile goes)."""
        if self._stopped:
            return
        self._stopped = True
        self._timer.stop()
        gen, self._gen, self._token, self._load_resume = self._gen, None, None, None
        if gen is not None:
            gen.close()
        self.view.hide()
        _delete_now(self.page, self.view)
        self.deleteLater()

    # -- the round driver: a generator that yields what it waits for -------------------------------

    def _step(self, value: Any) -> None:
        gen = self._gen
        if gen is None or self._stopped:
            return
        try:
            waiter = gen.send(value)
        except StopIteration:
            self._finish()
            return
        except Exception:
            log.exception("web account %s: collection round failed", self.account.id)
            self._finish()
            return
        token = object()
        self._token = token

        def resume(result: Any = None) -> None:
            if self._token is token and not self._stopped:
                self._token = None
                QTimer.singleShot(0, self, lambda: self._step(result))

        waiter(resume)

    def _finish(self) -> None:
        self._gen = None
        self._token = None
        self._load_resume = None
        self.rounds_done += 1
        if self._again and not self._stopped:
            self._again = False
            QTimer.singleShot(0, self, self._start_round)

    def _sleep(self, seconds: float) -> Waiter:
        return lambda resume: QTimer.singleShot(int(seconds * 1000), self, lambda: resume(None))

    def _js(self, code: str) -> Waiter:
        return lambda resume: self.page.runJavaScript(code, APP_WORLD, resume)

    def _post(self, path: str, body: dict[str, Any]) -> Waiter:
        return lambda resume: self._poster("POST", path, body, resume)

    def _load(self, url: str) -> Waiter:
        def start(resume: Done) -> None:
            self._load_resume = resume
            self.navigations.append(url)
            self.page.load(QUrl(url))
            QTimer.singleShot(int(self.t.load_timeout * 1000), self, lambda: resume(False))

        return start

    def _load_finished(self, ok: bool) -> None:
        resume, self._load_resume = self._load_resume, None
        if resume is not None:
            resume(ok)

    # -- what the page reports ---------------------------------------------------------------------

    def _off_site(self) -> bool:
        """The page left the account's site (Microsoft sign-in, for one)."""
        host = self.page.url().host().lower()
        return bool(host) and host not in self.site_hosts

    def _follow_redirect(self) -> None:
        """When Outlook moved to another of its hosts, go there directly from now on."""
        url = self.page.url()
        host = url.host().lower()
        if host and host != urlsplit(self.base).hostname and host in self.site_hosts:
            moved = collect_base(url.toString(), allow_loopback_http=bool(self.t.extra_hosts))
            moved = moved or ""
            if moved:
                log.info("web account %s: Outlook is at %s now", self.account.id, host)
                self.base = moved

    def _diagnose(self, detail: str, limit: int = 12) -> Generator[Waiter, Any, str]:
        """``detail`` plus where the page was and which Outlook operations it called (names
        only), so a problem can be reported and fixed."""
        raw = yield self._js("window.__mailhubCollectorSeen && __mailhubCollectorSeen()")
        try:
            seen = [str(x) for x in json.loads(raw)] if isinstance(raw, str) and raw else []
        except ValueError:
            seen = []
        url = self.page.url()
        where = f"{url.host()}{url.path()}"[:120]
        ops = ", ".join(seen[:limit]) or "none"
        return f"{detail} (page: {where}; Outlook data seen: {ops})"

    def _calendar_diagnosis(self, labels: list[Any]) -> Generator[Waiter, Any, str]:
        """Why the calendar was not read: the page's requests, what their answers held (counts
        and field names only) and how its event labels are written (masked)."""
        why = "Outlook's calendar page showed no events MailHub could read"
        detail = yield from self._diagnose(why, limit=50)
        raw = yield self._js("window.__mailhubCollectorShapes && __mailhubCollectorShapes()")
        shapes = [str(x) for x in _json_list(raw)]
        detail += f"; answers: {'; '.join(shapes[:20]) or 'none with times'}"
        detail += f"; event labels on the page: {len(labels)}"
        if labels:
            detail += f" ({label_shapes(labels)})"
        return detail

    def _captured(self, payload: str) -> None:
        if self._stopped or self._gen is None or self._off_site():
            return
        capture = parse_capture(payload)
        if capture is None or len(self._captures) >= MAX_CAPTURES:
            return
        if capture.records or capture.kind == "events":  # an empty month is news too
            self._captures.append((time.monotonic(), capture))

    def _status(self, ok: bool, detail: str) -> None:
        self.last_status = (ok, detail)
        self._poster(
            "POST",
            f"/api/v1/web-accounts/{self.account.id}/collect-status",
            {"ok": ok, "detail": detail},
            lambda _: None,
        )

    def _wait(self, kind: str, timeout: float, quiet: float, after: int = 0) -> Round:
        """Wait for captures of ``kind`` (from index ``after``) until ``quiet`` s pass without a
        new one, or ``timeout`` s without any."""
        start = time.monotonic()
        while True:
            yield self._sleep(self.t.poll)
            times = [t for t, c in self._captures[after:] if c.kind == kind]
            now = time.monotonic()
            if (times and now - times[-1] >= quiet) or (not times and now - start >= timeout):
                return
            if now - start >= timeout + 60:  # the page never stops talking
                return

    def _remember(self, records: list[Record]) -> None:
        for r in records:
            self._known.pop(r.remote_id, None)
            self._known[r.remote_id] = r
            if r.folder_item_ids:
                self._folder_ids[r.remote_id] = r.folder_item_ids
        while len(self._known) > MAX_KNOWN:
            self._known.pop(next(iter(self._known)))

    # -- a round -----------------------------------------------------------------------------------

    def _round(self, *, first: bool) -> Round:
        aid = self.account.id
        collected = f"/api/v1/web-accounts/{aid}/collected"
        self._captures.clear()
        loaded = yield self._load(folder_url(self.base, FOLDER))
        if self._off_site():
            self._status(False, (yield from self._diagnose(STATUS_SIGN_IN)))
            return
        self._follow_redirect()
        yield from self._wait("list", self.t.json_timeout, self.t.quiet)
        if first and self._captures:
            for _ in range(self.t.backfill_scrolls):
                if len(merge(self._lists(), "list")) >= self.t.backfill_max:
                    break
                mark = len(self._captures)
                yield self._js("window.__mailhubCollectorScroll && __mailhubCollectorScroll()")
                yield from self._wait("list", self.t.quiet * 2, self.t.quiet, after=mark)
                if len(self._captures) == mark:
                    break
        if self._off_site():
            self._status(False, STATUS_SIGN_IN)
            return

        lists = self._lists()
        if lists:
            self._remember(merge(lists, "list"))
            batches = list_batches(lists)
            detail = ""
        else:
            raw = yield self._js("window.__mailhubCollectorRows && __mailhubCollectorRows()")
            page = _json(raw)
            if not page.get("list"):
                why = STATUS_SIGN_IN if loaded else STATUS_LOAD
                self._status(False, (yield from self._diagnose(why)))
                return
            rows = row_records(page.get("rows"), self._clock.now())
            if not rows:
                self._status(False, (yield from self._diagnose(STATUS_EMPTY)))
                return
            self._remember(rows)
            batches = [batch([r.message for r in rows], "page", None)]
            detail = STATUS_FALLBACK

        need: list[NeedItem] = []
        for b in batches:
            answer = yield self._post(collected, b)
            if answer is None:  # the server did not take it; try again next round
                return
            need = parse_need_items(answer)
        self._status(True, detail)
        if self._calendar_due or (
            self._calendar_at is None
            or time.monotonic() - self._calendar_at >= self.t.calendar_every
        ):
            yield from self._collect_calendar()
        yield from self._collect_items(need, collected)

    def _collect_calendar(self) -> Round:
        """Read this month and the next in Outlook's calendar (its own page asks for the
        events) and post them, each month as a whole."""
        self._calendar_due = False
        self._calendar_at = time.monotonic()
        aid = self.account.id
        today = self._clock.now().date()
        first = today.replace(day=1)
        nxt = (first + timedelta(days=32)).replace(day=1)
        after = (nxt + timedelta(days=32)).replace(day=1)
        root = calendar_url(self.base)
        months = [(root, first, nxt), (f"{root}/{nxt.year}/{nxt.month}/1", nxt, after)]
        for i, (url, start, end) in enumerate(months):
            mark = len(self._captures)
            yield self._load(url)
            if self._off_site():
                return
            yield from self._wait("events", self.t.calendar_timeout, self.t.quiet, after=mark)
            captures = [c for _, c in self._captures[mark:] if c.kind == "events"]
            if captures:
                events = merge_events(captures)
                complete = any(c.offset == 0 for c in captures)
            else:
                # The page's data held no events MailHub can read: read the calendar as the
                # page shows it (the events' labels), adding to what is known.
                raw = yield self._js(
                    "window.__mailhubCollectorCalendarLabels && __mailhubCollectorCalendarLabels()"
                )
                labels = _json_list(raw)
                events, complete = parse_calendar_labels(labels), False
                if not events:
                    if i == 0:
                        self._poster(
                            "POST",
                            f"/api/v1/web-accounts/{aid}/calendar-status",
                            {"detail": (yield from self._calendar_diagnosis(labels))},
                            lambda _: None,
                        )
                    return
            if not complete and not events:
                continue
            body = {
                "start": datetime.combine(start, dtime(), UTC).isoformat(),
                "end": datetime.combine(end, dtime(), UTC).isoformat(),
                "events": events,
                # Only an answer known to hold the whole month removes events not in it.
                "complete": complete,
            }
            if (yield self._post(f"/api/v1/web-accounts/{aid}/calendar", body)) is None:
                return

    def _lists(self) -> list[Capture]:
        return [c for _, c in self._captures if c.kind == "list"]

    def _next_item(self, need: list[NeedItem]) -> tuple[NeedItem, bool] | None:
        """The next message to open: one the reader asked for first, then the round's list."""
        if self._urgent:
            item, known = self._urgent.pop(0)
            if known is not None and item.remote_id not in self._known:
                self._known[item.remote_id] = known
            return item, True
        while need:
            item = need.pop(0)
            if self._failed[item.remote_id] < 2:
                return item, False
        return None

    def _pause(self, seconds: float) -> Round:
        """Wait between two opened messages, but not when the reader asks for one."""
        end = time.monotonic() + seconds
        while time.monotonic() < end and not self._urgent:
            yield self._sleep(min(self.t.poll, max(0.0, end - time.monotonic())))

    def _collect_items(self, need: list[NeedItem], collected: str) -> Round:
        opened = 0
        need = list(need)
        while (picked := self._next_item(need)) is not None:
            item, urgent = picked
            if opened and not urgent:
                yield from self._pause(self.t.item_pause)
                if self._urgent:  # the reader asked for a message meanwhile: that one first
                    need.insert(0, item)
                    continue
            opened += 1
            known = self._known.get(item.remote_id)
            conv = self._conversation_id(item, known)
            # Outlook opens a message from an address with its item id, but not a conversation
            # from its id: those are opened by clicking their row in the list, as a person would.
            ways = ["url", "row"] if item.open_id != conv else ["row"]
            if conv is None:
                ways = ["url"]
            tried: list[str] = []
            done = False
            for way in ways:
                result = yield from self._open(item, conv, way, known)
                if result is None:  # off the site (signed out)
                    self._status(False, STATUS_SIGN_IN)
                    return
                posted, why = result
                if posted is None:  # the server did not take it
                    return
                if posted:
                    done = True
                    break
                tried.append(why)
            if done:
                continue
            self._failed[item.remote_id] += 1
            if urgent or self._failed[item.remote_id] >= 2:
                # Tell the reader (and the person) why, with what the page showed.
                detail = yield from self._diagnose("; ".join(tried))
                self._poster(
                    "POST",
                    f"/api/v1/web-accounts/{self.account.id}/item-failed",
                    {"remote_id": item.remote_id, "detail": detail},
                    lambda _: None,
                )

    @staticmethod
    def _conversation_id(item: NeedItem, known: Record | None) -> str | None:
        if item.remote_id.startswith(CONV_PREFIX):
            return item.remote_id[len(CONV_PREFIX) :] or None
        cid = known.message.get("conversation_id") if known is not None else None
        return cid if isinstance(cid, str) and cid else None

    def _open_row(self, conv: str) -> Generator[Waiter, Any, str]:
        """Click the conversation's row in the message list. Says what happened."""
        call = f"window.__mailhubCollectorOpenRow && __mailhubCollectorOpenRow({json.dumps(conv)})"
        answer = yield self._js(call)
        if answer == "opened":
            return "opened"
        if answer != "missing":  # not on the list page: open it
            yield self._load(folder_url(self.base, FOLDER))
            if self._off_site():
                return "offsite"
            self._follow_redirect()
        start = time.monotonic()
        scrolls = 0
        while time.monotonic() - start < self.t.row_timeout:
            answer = yield self._js(call)
            if answer == "opened":
                return "opened"
            if answer == "missing" and scrolls < self.t.backfill_scrolls:
                # Older mail: the row may only show after scrolling the list.
                moved = yield self._js(
                    "window.__mailhubCollectorScroll && __mailhubCollectorScroll()"
                )
                scrolls += 1 if moved else 0
            yield self._sleep(max(self.t.poll, 0.5))
        return "missing"

    def _open(
        self, item: NeedItem, conv: str | None, way: str, known: Record | None
    ) -> Generator[Waiter, Any, tuple[bool | None, str] | None]:
        """Open one message in the page and post its text. ``None`` when off the site; else
        (posted, why not): posted is None when the server did not take the batch."""
        collected = f"/api/v1/web-accounts/{self.account.id}/collected"
        mark = len(self._captures)
        if way == "row" and conv is not None:
            state = yield from self._open_row(conv)
            if state == "offsite":
                return None
            if state != "opened":
                return False, "its row was not in Outlook's message list"
            failed = "Outlook did not show the message after its row was clicked"
        else:
            yield self._load(item_url(self.base, FOLDER, item.open_id))
            failed = "the message did not open in Outlook from its address"
        if self._off_site():
            return None
        yield from self._wait("items", self.t.item_timeout, self.t.item_quiet, after=mark)
        captures = [c for _, c in self._captures[mark:] if c.kind == "items"]
        folder_ids = self._folder_ids.get(item.remote_id, ())
        records = item_records(captures, item, folder_ids, self.account.email)
        if any(r.has_body for r in records):
            for i in range(0, len(records), MAX_BATCH):
                chunk = [r.message for r in records[i : i + MAX_BATCH]]
                if (yield self._post(collected, batch(chunk, "json", None))) is None:
                    return None, ""
            return True, ""
        html = _json(
            (yield self._js("window.__mailhubCollectorBody && __mailhubCollectorBody()"))
        ).get("html")
        if known is not None and isinstance(html, str) and html.strip():
            if (yield self._post(collected, page_body_batch(known, html))) is None:
                return None, ""
            return True, ""
        if captures:
            return False, f"Outlook answered but its reply had no text for this message ({way})"
        return False, failed


def _json(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _json_list(raw: Any) -> list[Any]:
    if not isinstance(raw, str) or not raw:
        return []
    try:
        value = json.loads(raw)
    except ValueError:
        return []
    return value if isinstance(value, list) else []
