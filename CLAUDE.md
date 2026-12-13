# mailhub: notes for agents working in this repo

- Python 3.12+, managed with `uv`. Run everything through `uv run`.
- Before you finish: `uv run ruff format . && uv run ruff check . && uv run mypy` must be clean,
  and `uv run pytest` must pass (E2E: `MAILHUB_E2E_CHANNEL=chrome uv run pytest -m e2e`
  when Playwright's own Chromium is not installed).
- Layers point one way: web -> services -> storage/providers -> domain. Services never import
  provider code directly; web never touches the DB session except through `web/deps.py`.
- Every query of account data takes an `AccountScope` (`domain/scope.py`).
- Times are timezone-aware UTC everywhere (`storage/types.UTCDateTime`); use the injected `Clock`.
- Remote changes go through the outbox (`sync/outbox.py`, `services/mail_actions.py`), with an
  optimistic local change and an `undo` list.
- Tests name the test-plan IDs they prove (e.g. `test_t_mail_02_...`). Integration tests use
  GreenMail (`tests/greenmail.py`): create a fresh mailbox per test with `greenmail.new_mailbox()`.
- Templates autoescape. Never mark user or mail content `|safe`; mail HTML is shown only through
  the sanitizer and the sandboxed reader.
- Schema changes: add an Alembic migration in `storage/migrations/versions/` (hand-written,
  next number). FTS5 tables are managed by hand and excluded from autogenerate.
