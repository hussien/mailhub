"""Conversation threading (MAIL-2). Pure functions, no I/O.

Rules:

* Messages are linked by their ``References`` and ``In-Reply-To`` ids (union-find, so the order
  in which messages arrive, cycles and self-references do not matter).
* A message whose headers are missing or broken (no usable ids, or ids that point to no known
  message) and whose subject says it is a reply or forward (``Re:``, ``Fwd:``, ``AW:``...) joins
  the closest earlier conversation with the same normalized subject. Messages that start a
  conversation never merge by subject alone, so unrelated mail called "Hello" stays apart.
* Threads never cross accounts: every id is namespaced by its account.
* A thread can span folders of one account (Inbox and Sent); each message keeps its own row.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

# Re:, RE:, Fwd:, FW:, AW: (de), WG: (de), SV: (nordic), VS:, Antw:, TR: (fr), RIF: (it),
# R: (it), Odp: (pl), also "Re[2]:" / "Re(2):" counters and the full-width colon.
_PREFIX = re.compile(
    r"^\s*(?:re|fwd?|aw|wg|sv|vs|antw|tr|rif|r|odp|ynt)\s*(?:\[\d+\]|\(\d+\))?\s*[:\uff1a]\s*",
    re.IGNORECASE,
)
_LIST_TAG = re.compile(r"^\s*\[[^\]]{1,40}\]\s*")
_WS = re.compile(r"\s+")
_MSGID = re.compile(r"<[^<>\s]+>")


def _strip_prefixes(subject: str) -> tuple[str, bool]:
    """Remove reply/forward prefixes (and mailing-list tags between them)."""
    s = subject or ""
    had_prefix = False
    while True:
        m = _PREFIX.match(s)
        if m:
            s = s[m.end() :]
            had_prefix = True
            continue
        # "[list] Re: topic": a list tag in front of a reply prefix
        t = _LIST_TAG.match(s)
        if t and _PREFIX.match(s[t.end() :]):
            s = s[t.end() :]
            continue
        return s, had_prefix


def normalize_subject(subject: str | None) -> str:
    """Subject with reply/forward prefixes removed, whitespace collapsed and case folded."""
    core, _ = _strip_prefixes(subject or "")
    return _WS.sub(" ", core).strip().casefold()


def is_reply_subject(subject: str | None) -> bool:
    """True if the subject carries a reply or forward prefix."""
    _, had = _strip_prefixes(subject or "")
    return had


def parse_ids(raw: str | None) -> tuple[str, ...]:
    """The ``<...>`` message ids in a header value, in order, without duplicates."""
    seen: dict[str, None] = {}
    for mid in _MSGID.findall(raw or ""):
        seen.setdefault(mid, None)
    return tuple(seen)


@dataclass(frozen=True, slots=True)
class ThreadItem:
    """What threading needs to know about one stored message."""

    id: int  # local row id
    account_id: int
    message_id: str
    in_reply_to: str | None
    references: tuple[str, ...]
    subject: str
    date: datetime

    def links(self) -> tuple[str, ...]:
        """Ids this message points to, without itself (self-references are ignored)."""
        out: dict[str, None] = {}
        for mid in (*self.references, *parse_ids(self.in_reply_to)):
            if mid != self.message_id:
                out.setdefault(mid, None)
        return tuple(out)


class _UnionFind:
    def __init__(self) -> None:
        self.parent: dict[tuple[int, str], tuple[int, str]] = {}

    def find(self, x: tuple[int, str]) -> tuple[int, str]:
        self.parent.setdefault(x, x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:  # path compression
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a: tuple[int, str], b: tuple[int, str]) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            # deterministic: the smaller key becomes the root
            lo, hi = (ra, rb) if ra < rb else (rb, ra)
            self.parent[hi] = lo


def _order(item: ThreadItem) -> tuple[datetime, int]:
    return item.date, item.id


def build_threads(items: Iterable[ThreadItem]) -> dict[int, str]:
    """Map each message row id to a thread key ``"<account_id>:<root id>"``.

    Messages with the same key form one conversation. Keys of different accounts never match.
    """
    msgs = sorted(items, key=_order)
    uf = _UnionFind()
    known: dict[int, set[str]] = defaultdict(set)
    for m in msgs:
        known[m.account_id].add(m.message_id)
        uf.find((m.account_id, m.message_id))

    for m in msgs:
        for ref in m.links():
            uf.union((m.account_id, m.message_id), (m.account_id, ref))

    def members() -> dict[tuple[int, str], list[ThreadItem]]:
        found: dict[tuple[int, str], list[ThreadItem]] = defaultdict(list)
        for m in msgs:
            found[uf.find((m.account_id, m.message_id))].append(m)
        return found

    # Subject fallback for replies whose headers are missing or point nowhere we know
    # (a link to a known message would already have put the reply in a larger group).
    groups = members()
    subjects = {root: {normalize_subject(x.subject) for x in g} for root, g in groups.items()}
    for m in msgs:
        if not is_reply_subject(m.subject):
            continue
        subject = normalize_subject(m.subject)
        if not subject:
            continue
        mine = uf.find((m.account_id, m.message_id))
        if any(x.message_id != m.message_id for x in groups[mine]):
            continue  # headers already tie it to other known mail
        best: tuple[datetime, int] | None = None
        best_root: tuple[int, str] | None = None
        for root, group in groups.items():
            if root == mine or root[0] != m.account_id or subject not in subjects[root]:
                continue
            start = _order(min(group, key=_order))
            if start > _order(m):
                continue  # a conversation cannot start after its reply
            if best is None or start > best:
                best, best_root = start, root
        if best_root is not None:
            uf.union(mine, best_root)
            new_root = uf.find(mine)
            merged = groups.pop(mine) + groups.pop(best_root)
            merged_subjects = subjects.pop(mine) | subjects.pop(best_root)
            groups[new_root], subjects[new_root] = merged, merged_subjects

    out: dict[int, str] = {}
    for group in groups.values():
        first = min(group, key=_order)
        root_id = first.references[0] if first.references else first.message_id
        key = f"{first.account_id}:{root_id}"
        for m in group:
            out[m.id] = key
    return out


def thread_of(items: Iterable[ThreadItem], message_row_id: int) -> list[ThreadItem]:
    """The conversation containing ``message_row_id``, oldest first. Empty if it is unknown."""
    pool = list(items)
    keys = build_threads(pool)
    key = keys.get(message_row_id)
    if key is None:
        return []
    return sorted((m for m in pool if keys[m.id] == key), key=_order)
