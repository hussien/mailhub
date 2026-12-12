# mailhub

A local-first, cross-platform app that brings several email accounts, one unified calendar,
and email-linked tasks into a single browser UI. It runs on your own computer at
`http://127.0.0.1:8765` and keeps everything in a local SQLite database.

Status: **Sprint 1 (accounts and IMAP sync)**. See the sprint plan and design documents linked below.

## Run

```bash
uv sync
uv run mailhub            # opens the browser with a one-time login link
uv run mailhub --no-browser --port 8765
```

Data lives in your user data folder (override with `MAILHUB_DATA_DIR`). Passwords and tokens
go to the system keychain; without one they go to an encrypted file and the app shows a notice.

## Develop

```bash
uv run pytest                       # unit + integration (no Docker)
docker compose -f docker-compose.test.yml up -d --wait
uv run pytest -m docker             # GreenMail / Radicale integration tests
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

Layers point one way: `web -> services -> storage/providers -> domain`. Every query of
account data takes an `AccountScope`; an empty scope cannot be built.

## Sprint gate

A sprint is done when its listed tests pass, all earlier tests still pass, ruff and mypy
(strict) are clean, and coverage on domain, services and sync is at least 85%.

## Documents

- Requirements: https://claude.ai/artifact/PMY4KiGTrfaPGxv1gMnU3N
- Architecture, design and test plan: https://claude.ai/artifact/TFWxVUa7W2obMwUs31Bfhm
- Sprint plan and test gates: https://claude.ai/artifact/V3QHDHUEGogM9SinmV2qXw

## Integration test servers

IMAP/SMTP tests run against [GreenMail](https://greenmail-mail-test.github.io/greenmail/),
started from its standalone jar by the test suite (needs Java 17+; the jar is downloaded once
to `~/.cache/mailhub-tests`). Without Java those tests are skipped locally; CI requires them.
