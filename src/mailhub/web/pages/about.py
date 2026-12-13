"""The About page: what mailhub is, its version and who to contact."""

from __future__ import annotations

import platform

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from mailhub import __version__
from mailhub.web.templating import render

router = APIRouter()

CONTACT = "hussein.abdallah@mcgill.ca"


@router.get("/ui/about", response_class=HTMLResponse)
def about_page(request: Request) -> HTMLResponse:
    return render(
        request,
        "about/about.html",
        {"version": __version__, "python": platform.python_version(), "contact": CONTACT},
    )
