from __future__ import annotations

from collections import Counter
from email import message_from_bytes, policy

from tests.fixtures.corpus import build_corpus


def test_corpus_size_categories_and_parses() -> None:
    corpus = build_corpus()
    assert 290 <= len(corpus) <= 320
    cats = Counter(s.category for s in corpus)
    assert set(cats) == {
        "plain",
        "multipart_alternative",
        "inline_image",
        "attachment",
        "charset",
        "malformed",
        "academic",
        "thread",
    }
    assert len({s.name for s in corpus}) == len(corpus)
    for s in corpus:  # stdlib parser must not crash; real parsing is tested in Sprint 1
        message_from_bytes(s.raw, policy=policy.default)


def test_corpus_deterministic() -> None:
    a = [s.name for s in build_corpus()]
    assert a == [s.name for s in build_corpus()]
