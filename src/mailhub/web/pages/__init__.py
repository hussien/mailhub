"""HTML pages (HTMX). Each feature group owns one module and one templates/ subfolder."""

from __future__ import annotations

from fastapi import APIRouter

from mailhub.web.pages import (
    about,
    accounts,
    attachments,
    calendar,
    chat,
    compose,
    events,
    google,
    inbox,
    microsoft,
    reader,
    safety,
    search,
    settings,
    tags,
    web_accounts,
)

router = APIRouter()
router.include_router(inbox.router)
router.include_router(reader.router)
router.include_router(compose.router)
router.include_router(accounts.router)
router.include_router(microsoft.router)
router.include_router(google.router)
router.include_router(events.router)
router.include_router(search.router)
router.include_router(tags.router)
router.include_router(settings.router)
router.include_router(safety.router)
router.include_router(web_accounts.router)
router.include_router(about.router)
router.include_router(calendar.router)
router.include_router(chat.router)
router.include_router(attachments.router)
