# mailhub

A local-first, cross-platform app that brings several email accounts, one unified calendar,
and email-linked tasks into a single browser UI. It runs on your own computer at
`http://127.0.0.1:8765` and keeps everything in a local SQLite database.

Status: **Sprint 2 done (unified inbox, reading, compose, account filter)**. See the sprint plan and design documents linked below.

## Run it on your laptop

Works on Linux, macOS and Windows.

1. **Install uv** (it also installs the right Python, 3.12 or newer, for you):
   - Linux and macOS: `curl -LsSf https://astral.sh/uv/install.sh | sh`
   - Windows (PowerShell): `powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"`

   Then open a new terminal.
2. **Get the code** (the repository is private, so sign in to GitHub first, for example with
   `gh auth login`):
   ```bash
   git clone https://github.com/hussien/mailhub.git
   cd mailhub
   ```
3. **Install and start:**
   ```bash
   uv sync
   uv run mailhub
   ```
   Your browser opens by itself. If it does not, open the `http://127.0.0.1:8765/auth/launch?token=...`
   link printed in the terminal. Each start prints a new link; the plain address without the token
   is refused on purpose. Stop the app with Ctrl+C.
4. **Add your first account:** the inbox shows **Add an account** (or go to
   `http://127.0.0.1:8765/ui/accounts`). Pick a preset or Custom, enter the address and password,
   and press Add. The connection is tested before anything is saved.
   - **Gmail:** turn on 2-Step Verification, create an app password at
     https://myaccount.google.com/apppasswords and use it as the password.
   - **Outlook.com and Microsoft 365 (work/university) accounts** use **Sign in with
     Microsoft** (OAuth) in the Microsoft 365 / Outlook section of the Accounts page. One-time
     setup: register mailhub in Microsoft Entra (https://entra.microsoft.com → App
     registrations → New registration; name `mailhub`; account types "Accounts in any
     organizational directory and personal Microsoft accounts"; redirect URI platform
     "Public client/native (mobile & desktop)" with exactly
     `http://localhost/auth/microsoft/callback`), then paste its Application (client) ID on the
     Accounts page (or set `MAILHUB_MS_CLIENT_ID`). No client secret is needed. If your
     organization requires admin approval, mailhub shows the message to send to IT.
   - **Other IMAP providers:** use the host names and ports your provider publishes
     (usually IMAP 993 and SMTP 465 or 587 with SSL/STARTTLS).

Options: `uv run mailhub --port 9000` uses another port; `--no-browser` only prints the link.
Data lives in your user data folder (override with `MAILHUB_DATA_DIR`). Passwords and tokens
go to the system keychain; without one they go to an encrypted file and the app shows a notice.

To update later: `git pull && uv sync`, then start it again.

## Develop

```bash
uv run pytest -m "not e2e"          # unit + integration (GreenMail needs Java 17+)
uv run playwright install chromium
uv run pytest -m e2e                # browser tests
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
