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
   - **Gmail:** use **Sign in with Google** (see [Gmail (Google sign-in)](#gmail-google-sign-in)
     below). The older way still works: turn on 2-Step Verification, create an app password at
     https://myaccount.google.com/apppasswords and add the account with the "Gmail (IMAP, app
     password)" preset.
   - **Outlook.com and Microsoft 365 (work/university) accounts** use **Sign in with
     Microsoft** (OAuth) in the Microsoft 365 / Outlook section of the Accounts page. Pick the
     connection first:
     - **Microsoft Graph (recommended, the default):** mail syncs over the Microsoft Graph API
       (faster change tracking, every Outlook folder, sending through Outlook itself) and the
       same sign-in serves the Outlook calendar.
     - **IMAP/SMTP:** mail over IMAP and SMTP with OAuth (XOAUTH2), for organizations that
       allow those protocols but not the Graph permissions.

     Signing an existing account in again keeps its connection. One-time setup: register
     mailhub in Microsoft Entra (https://entra.microsoft.com → App registrations → New
     registration; name `mailhub`; account types "Accounts in any organizational directory and
     personal Microsoft accounts"; redirect URI platform "Public client/native (mobile &
     desktop)" with exactly `http://localhost/auth/microsoft/callback`), then paste its
     Application (client) ID on the Accounts page (or set `MAILHUB_MS_CLIENT_ID`). No client
     secret is needed. Under API permissions → Microsoft Graph → Delegated permissions add, for
     the Graph connection, `Mail.ReadWrite`, `Mail.Send`, `Calendars.ReadWrite`, `User.Read`
     and `offline_access`; for IMAP/SMTP, `IMAP.AccessAsUser.All`, `SMTP.Send` and
     `offline_access` (personal accounts consent at sign-in; listing them lets an
     administrator approve them all at once). If your organization requires admin approval,
     mailhub shows the message to send to IT. Some tenants (many universities) do not let you
     register apps or consent to mail permissions at all: register the app in a free personal
     Entra tenant instead, or add the mailbox as an Outlook on the web window (below).
   - **Other IMAP providers:** use the host names and ports your provider publishes
     (usually IMAP 993 and SMTP 465 or 587 with SSL/STARTTLS).

Options: `uv run mailhub --port 9000` uses another port; `--no-browser` only prints the link;
`--window` opens mailhub's own desktop window instead of your browser (see below); it starts
with the MailHub logo for a few seconds (`--no-splash` skips it). On Linux,
`uv run mailhub --install-launcher` adds MailHub to your app menu with its icon (it opens the
desktop window; pin it to your dock or desktop from there).
Data lives in your user data folder (override with `MAILHUB_DATA_DIR`). Passwords and tokens
go to the system keychain; without one they go to an encrypted file and the app shows a notice.

To update later: `git pull && uv sync`, then start it again.

## Gmail (Google sign-in)

Gmail and Google Workspace accounts sign in with Google; mailhub then reads and sends mail
through the Gmail API, and the same sign-in gives the Calendar access to your Google calendars.
Google requires each app to have its own Google Cloud client, and mailhub ships none, so you
create one once (free):

1. Open https://console.cloud.google.com and create a project (any name).
2. **APIs & Services → Library:** enable the **Gmail API** and the **Google Calendar API**.
3. **Google Auth Platform → Branding:** app name `mailhub`, your address as support and
   developer contact.
4. **Audience:** pick **Personal** if it is offered. Otherwise pick **External** and add your
   Google address under **Test users**. While the app is in testing, Google ends sign-ins after
   7 days; mailhub then marks the account "Needs re-auth" and you click **Sign in with Google
   again**.
5. **Clients → Create client →** application type **Desktop app**. Copy the **Client ID** and
   **Client secret**.
6. In mailhub open **Accounts → Gmail (Google sign-in)**, paste both and click Save, then click
   **Sign in with Google**. Google warns that the app is not verified (it is your own): continue
   and tick every box on the consent screen.

The Client ID is kept in mailhub's settings and the Client secret and your sign-in tokens in the
system keychain (never in the database). `MAILHUB_GOOGLE_CLIENT_ID` and
`MAILHUB_GOOGLE_CLIENT_SECRET` can provide defaults. Gmail's labels show as folders; Archive
shows mail that is not in the Inbox (like Gmail's All Mail). "Delete forever" from Trash is
refused by Gmail for mailhub's access level: Gmail empties Trash itself after 30 days.

## Desktop window and Outlook on the web accounts

Some Microsoft 365 work and school mailboxes (for example at universities) block every mail app:
no IMAP and no Sign in with Microsoft for apps that are not approved by the organization. For
those, mailhub can show **Microsoft's own Outlook on the web** as an account in its sidebar. Outlook
on the web refuses to be shown inside another web page, so this works in mailhub's **desktop
window**, which is a small browser built on Qt WebEngine (Chromium):

```bash
uv sync --extra desktop      # once; a development checkout (plain `uv sync`) already has it
uv run mailhub --window      # or: uv run mailhub-desktop
```

- **Linux:** works on any desktop (X11 or Wayland). On a minimal system Qt needs a few system
  libraries; on Ubuntu/Debian: `sudo apt install libegl1 libgl1 libopengl0 libxkbcommon0
  libxkbcommon-x11-0 libnss3 libxcomposite1 libxdamage1 libxrandr2 libxtst6 libxshmfence1 libgbm1
  libasound2t64 libfontconfig1 libdbus-1-3 libxkbfile1 libxcb-cursor0 libxcb-icccm4
  libxcb-keysyms1 libxcb-shape0 libxcb-xinerama0 libxcb-randr0 libxcb-image0
  libxcb-render-util0 libxcb-xkb1` (a normal desktop install has them).
- **Windows and macOS:** nothing else to install. Start it from a terminal with the same command.

Then on the **Accounts** page use **Add Outlook on the web account**: give it a name (e.g.
Concordia), the email address, a colour, and pick *Microsoft 365 work or school*
(`https://outlook.office.com/mail/`), *Outlook.com personal* (`https://outlook.live.com/mail/`) or
a custom `https://` address. The account appears in the sidebar under your mail accounts with a
small **web** marker. Click it and Outlook on the web opens in the area of the message list and
reading pane, and follows it when you resize the window or drag the dividers. The first time you
sign in on Microsoft's own page (with your organization's usual sign-in and MFA).

What web accounts can do:
- Everything Outlook on the web does (read, write, search, calendar), signed in like any browser.
  Each account has its own browser profile (cookies) in the mailhub data folder under
  `web-profiles/<id>/`, so two university accounts stay separate and stay signed in.
- Outlook's own desktop notifications show as mailhub notifications (if notifications are on for
  that account) and add a count to the account in the sidebar; opening the account clears it.
  If the page title shows an unread count such as "(3)", that count is shown instead.
- Sign-in and other pop-ups open in a mailhub window with the same profile; other links that open
  a new window go to your normal browser. Downloads ask where to save (Downloads by default).
  Sites get no permissions except notifications.

**Their inbox in the unified inbox (read-only).** While the desktop window is open, mailhub
copies the Inbox of each Outlook on the web account into the unified inbox, every 5 minutes and
when you press **Refresh** above the message list. A hidden page of the site, in the account's own
browser profile, reads the message fields that Outlook itself loads; mailhub never reads the
site's password, cookies or tokens. The copies:
- show as **grey rows with a lock** in the account's colour, and are part of search, tags, the
  account selection and groups;
- are read-only: replying, forwarding, flagging, moving, deleting and read state stay in Outlook
  (**Reply or forward in Outlook** opens the site at that message), and mailhub follows what
  Outlook shows at the next collection;
- start as one row per conversation with its preview; the full text and each message of the
  conversation follow over the next collections.
Turn it off per account on the Accounts page (**Stop copying its mail into the unified inbox**);
that removes the copies from mailhub. If collecting stops working (signed out, or Outlook changed
its page), the account shows a "!" in the sidebar and the reason on its card.

What they cannot do:
- mailhub cannot send from them, and only the Inbox is copied (not Sent or other folders).
- In a normal browser (`uv run mailhub`) the account page only shows a link that opens Outlook on
  the web in a new tab.
- Organizations can require a managed or compliant device (Conditional Access). If yours does,
  Microsoft may refuse the sign-in in mailhub's window just as in any unmanaged browser.

Removing a web account also deletes its browser profile (cookies and site data) from this
computer.

**If the window fails with `libgssapi_krb5.so.2: undefined symbol: k5_buf_cstring`** (or another
"undefined symbol" error): the Python running mailhub comes from conda/Anaconda/Miniforge or a
snap, and its older Kerberos libraries clash with the system ones that Qt loads. mailhub already
drops conda/snap folders from `LD_LIBRARY_PATH` and retries once; if the Python itself is the
conda one, rebuild the environment on uv's own Python:

```bash
conda deactivate            # if a conda environment is active (repeat until none)
cd mailhub
rm -rf .venv
UV_PYTHON_PREFERENCE=only-managed uv sync
uv run mailhub --window
```

## Chats: Teams, Zoom, Google Meet and other chat apps

The **Chats** tab in the top bar lists your chat and meeting apps in the left pane, each with
its icon. Click one and it opens in the main pane of the desktop window
(`uv run mailhub --window`), in its own browser profile, so it stays signed in and MailHub never
sees its password. Microsoft Teams, Zoom and Google Meet are there from the start; add any other
web app (name, https address, colour and an optional PNG/JPEG/GIF/WebP icon) from
**+ Add or manage apps**, where you can also rename, reorder or remove apps (removing one also
deletes its sign-in).

- The first time an app wants your camera, microphone or screen, MailHub asks; "Allow" is
  remembered for that app, "Don't allow" only for that time. Screen sharing lets you pick the
  screen or window.
- Apps stay loaded when you switch to mail or another app, so a call keeps going.
- Their desktop notifications (messages, calls) show like MailHub's own, with a badge on the
  app's icon; each app's notifications can be turned off on the manage page.
- Links to other sites open in your normal browser; sign-in and meeting pop-ups stay in MailHub.
- In a normal browser tab (`uv run mailhub`), each app has a button that opens it in a new tab.

## Calendar

**Calendar** in the top bar shows every account's events in one month, week, day or agenda
view, coloured by account and filtered by the same account picker as the inbox. Times are in
your computer's time zone (`MAILHUB_TZ=America/Toronto` overrides it).

- **On this computer** is MailHub's own calendar: add (click a day, an hour or *New event*),
  edit, delete, and repeat daily, weekly, monthly or yearly.
- **Outlook on the web accounts**: while the desktop window is open, its hidden Outlook page
  reads this month's and next month's events (about every 15 minutes, or *Refresh*). They are
  read-only. *New event* for such an account opens Outlook's own new-event form, filled in;
  you click Save there.
- **Google and Microsoft calendars**: a Gmail account signed in with Google, or a Microsoft
  account signed in through Microsoft Graph, brings its calendars straight from the Google
  Calendar API or Graph; no link needed. The main calendar is shown; the account's other
  calendars are listed in the sidebar and can be ticked on. Events are read from 60 days back
  to a year ahead, again when the calendar is opened after 30 minutes and on *Refresh* (Google
  sends only what changed). *New event* can save into any calendar you may edit; editing and
  deleting work too (for a repeating event, only that occurrence changes). If the event was
  changed elsewhere meanwhile, MailHub says so, shows the latest version and does not
  overwrite it. A calendar that needs a new sign-in says so in the sidebar.
- **Calendar links**: *Add a calendar from a link* takes any iCal link: only needed for
  accounts that are not signed in with Google or Microsoft. For Gmail, Google Calendar ›
  Settings › your calendar › "Secret address in iCal format"; for Outlook, Settings ›
  Calendar › Shared calendars › Publish a calendar (ICS). Read-only; the link is kept in your
  keychain. *New event* for such a Gmail account opens Google Calendar's filled-in page. Once
  the account's calendars come through the Google API, its link is hidden (so events are not
  shown twice) and marked "Now read directly from Google" with a one-click remove.

## Sending safeguards and the activity log

- **Undo send:** every message waits in the outbox before it leaves (10 seconds by default;
  off/5/10/20/30 s in **Settings → Sending**). The compose pane shows "Sending in N s… Undo";
  Undo brings the draft back unchanged.
- **Ask before sending** when a message goes outside your accounts' domains, to many people,
  mentions an attachment that is not there, has no subject, or answers from another account
  than the one the mail came to. Each check can be turned off. The server enforces it too.
- **Only your Send click sends.** Nothing else in mailhub (rules, reminders, future scheduled
  tasks) can queue a message; an outbox row without your action is refused and you are alerted.
- **Sending disabled:** turn sending off for all accounts (Settings → Sending) or per account
  (Accounts page). Messages already waiting are held and go out once it is on again.
- **Sent audit** (Settings → Sent audit): every send attempt and what happened to it.
- **Activity log:** a plain-text file per week in the data folder, `activity/2026-W50.log`
  (Settings → Activity shows it and where the folder is). One line per action: read, search,
  sent, replied, tagged, archived and so on, with subjects and addresses only, never message
  text, passwords or tokens. It can be turned off or limited to the last N weeks.

## Develop

```bash
uv run pytest -m "not e2e and not desktop"   # unit + integration (GreenMail needs Java 17+)
uv run playwright install chromium
uv run pytest -m e2e                # browser tests
QT_QPA_PLATFORM=offscreen uv run pytest -m desktop   # desktop window (headless; Linux libs above)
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
