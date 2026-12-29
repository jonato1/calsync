# calsync

Two-way sync between Google and iCloud calendars.

**Status: milestone 4.** Syncing works, but writing is locked to calendars whose title starts with
"calsync test". On your real calendars it can still only read, back up and do dry runs.

## Setup (once, on the Mac)

### 1. Google

1. At [console.cloud.google.com](https://console.cloud.google.com), signed in with the Google
   account that owns the calendars, create a project.
2. Enable the **Google Calendar API** for it.
3. Set up Google Auth Platform. If **Personal** is offered as the audience, choose it. Otherwise
   choose **External**, leave it in Testing, and add your own email under Audience > Test users.
   In Testing the sign-in expires after 7 days, so run `calsync auth` again when it does.
4. Create an OAuth client of type **Desktop app** and download its JSON file.
5. Create a folder named `data` here, and save the file in it as `google_client.json`.

### 2. Apple

At [account.apple.com](https://account.apple.com), under Sign-In and Security, create an
**app-specific password**. Then copy `.env.example` to `.env` and fill in both lines.
Changing your Apple Account password cancels app-specific passwords, so you would repeat this step.

### 3. Make both files private

```bash
chmod 600 .env data/google_client.json
```

### 4. Sign in to Google

```bash
uv run calsync auth
```

Sign in with the same Google account that created the project. It asks only to *view* calendars.
An External app also shows a warning that it is being tested; it is your own app, so continue.

## Turning on writing (test calendars)

calsync writes to Google through a *service account*: a robot account that can only reach calendars
shared with it, and whose access does not expire.

1. In your project at [console.cloud.google.com](https://console.cloud.google.com), open
   **IAM & Admin > Service Accounts** and create one named `calsync`. It needs no roles.
2. Open it, then **Keys > Add key > Create new key > JSON**. Save the file as
   `data/google_service.json`, then run `chmod 600 data/google_service.json`.
   Anyone with this file can edit the calendars you share, so treat it like a password.
3. Copy `config.test.example.yaml` to `config.test.yaml` and fill in two iCloud calendars whose
   titles start with "calsync test".
4. Run `uv run calsync --config config.test.yaml google-setup`. Approve it in the browser, ticking
   every box. It creates the Google test calendar and shares it with the service account. This
   sign-in is used once and not saved.

`uv run python scripts/live_test.py --google` then runs the full checklist. It **deletes every
event** in the test calendars, so keep nothing real in them.

## Everyday commands

| Command | What it does |
|---|---|
| `uv run calsync list-calendars` | Shows the calendars in both accounts |
| `uv run calsync list-calendars --suggest > config.yaml` | Drafts a config with one Google calendar per Apple calendar. Overwrites `config.yaml` |
| `uv run calsync routes` | Checks the config and explains it in plain English |
| `uv run calsync backup` | Saves every calendar in the config to `data/backups/`, keeping 30 days |
| `uv run calsync sync` | Dry run: lists what a sync would do |
| `uv run calsync sync --titles` | The same, with event titles and dates |
| `uv run calsync sync --apply` | Really syncs (test calendars only), after a daily backup |
| `uv run calsync review` | Lists events that may already exist on both sides, to link or keep apart |
| `uv run calsync rebuild` | Recreates a lost ledger from the copies in your calendars |

Add `--config config.test.yaml` right after `calsync` to use the test calendars. Each config has its
own ledger and backups.

Exit codes: 0 fine, 1 something needs attention, 2 setup or config problem.

## Running it on a QNAP

calsync runs as a Container Station application and checks every 5 minutes. It opens no ports, runs
without root, and is limited to half a CPU core and 256 MB of memory. The image is
`ghcr.io/jonato1/calsync`. It contains no accounts or calendars: those stay in one folder on the NAS.

1. Create a folder on the SSD pool, signed in to File Station with an ordinary account, not `admin`.
   Limit it to your own account, because it will hold passwords.
2. Copy these files into it. Upload them; do not create them on the NAS:

   | File on the Mac | Name on the NAS |
   |---|---|
   | `.env` | `calsync.env` |
   | `data/google_service.json` | `google_service.json` |
   | `config.test.yaml` | `config.test.yaml` |
   | `data/ledger-config.test.sqlite` | `ledger-config.test.sqlite` |

3. On the Mac, rename `data/ledger-config.test.sqlite` to end in `.moved-to-nas`. The Mac then refuses
   to sync, which is what you want: only one computer may sync.
4. In Container Station, open **Applications**, choose **Create**, and paste `docker-compose.yml`. Change
   the folder on the `volumes` line to yours.
5. Look at the container's log. If it names a different `user:` line, put that in the compose file and
   recreate the application.

To update, change the version on the `image` line and recreate the application.

Never run `sync --apply` or `scripts/live_test.py` on the Mac while the NAS is syncing.

**Alerts.** You are alerted at once if a sign-in is rejected, the mass-delete guard trips or the setup
is wrong, after three bad runs in a row for anything else, and by healthchecks.io itself if calsync
goes silent.

## Good to know

- `.env`, `config.yaml` and everything in `data/` are ignored by Git. Backups contain your full
  calendars, so treat them as private.
- Apple backups are exact copies. Google backups are a complete `.json` plus an `.ics` for
  importing elsewhere; the `.ics` leaves out guests so that importing it cannot invite anyone.
- Google birthdays and working locations are not synced.
- An event calsync cannot understand is reported and left alone.

## Development

```bash
uv run pytest
```
