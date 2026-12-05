# Deploying mikeryan.ie

This folder is everything the server needs. The image is pulled from
Docker Hub, pinned to a version tag in `docker-compose.yml`
(`mikeryan56/mikeryanie:<version>`). There's nothing to build here.

| File | Purpose |
|---|---|
| `docker-compose.yml` | The one service, Traefik labels, volumes, secrets |
| `.env.pre-prd` | Template for the app's `.env` (copy and fill in) |
| `common.env.sample` | Template for the shared `/opt/docker/shared/common.env` |
| `db-backup.sh` | Consistent snapshot of the live DB into `./backups/` |
| `ARPHOST.md` | Step-by-step first install on the arphost server |

## What persists where

| Data | Location | Survives image updates |
|---|---|---|
| Notes, links (incl. preview thumbnails), About page + its uploaded images | SQLite file on volume `mrie-db` (`/app/sqlite_db/mrie.db`) | Yes |
| Log files | Volume `mrie-logs` (`/app/logs`) | Yes |
| Site images (favicon, headshot, background), CSS, JS | Baked into the image (`static/`) | Replaced by each new image |

## Publishing an image

From the repo (not the server): `make docker-login` once, then
`make docker-push`. That builds `mikeryan56/mikeryanie` and pushes the
version tag. There is no `latest`: `make release` writes the new version into
`docker-compose.yml`, which is what the server pulls.

## First-time setup

0. **Old data:** run `docker volume ls`. The volumes here are named `mrie-db`
   and `mrie-logs`; an earlier deployment's `<folder>_db-volume` won't be
   picked up automatically. Back it up, then copy its `mrie.db` into
   `mrie-db` before the first start.

1. **Shared secrets** (one file per value, no quotes; skip any that already exist):

   ```sh
   sudo mkdir -p /opt/docker/shared/secrets && cd /opt/docker/shared/secrets
   printf '%s' 'your-phrase'     | sudo tee phrase     >/dev/null
   printf '%s' 'your-salt'       | sudo tee salt       >/dev/null
   printf '%s' 'sk-...'          | sudo tee openai_key >/dev/null
   sudo touch career_smtp_password mailgun_api_key mailgun_webhook_signing_key   # empty until used
   sudo chmod 0444 phrase salt openai_key career_smtp_password mailgun_api_key mailgun_webhook_signing_key
   ```

   `phrase` and `salt` must be exactly the values the notes were encrypted
   with. If they're wrong, every note becomes unreadable.

2. **Shared config:** copy `common.env.sample` to `/opt/docker/shared/common.env`.
   This is optional; without it the app's defaults apply.

3. **App settings:** in this folder:

   ```sh
   cp .env.pre-prd .env && chmod 600 .env
   ```

   Replace every `__FILL_ME__` value.

4. **Network:** the external `web` network must exist (`docker network create web`)
   and Traefik must provide the `redirect@file` middleware and the
   `mytlschallenge` cert resolver.

5. **Start:**

   ```sh
   docker compose up -d
   docker compose logs -f mikeryan
   ```

   On start, the container applies database migrations (`alembic upgrade head`)
   and then starts the app.

6. **First passkey:** open `https://mikeryan.ie/users/register` and use the
   `REGISTRATION_BOOTSTRAP_TOKEN`. Afterwards, blank that value in `.env` and
   run `docker compose up -d` again.

## Updating

After a `make release`, set the new version on the `image:` line of the
server's `docker-compose.yml` (or copy the file over), then:

```sh
./db-backup.sh         # before any release that adds a migration
docker compose up -d   # pulls that version if it isn't on the host yet
```

To roll back, put the previous version back on the `image:` line and
`docker compose up -d` (restore the backup first if the newer release ran a
migration).

## Enabling the career module

Off by default. The release that adds it carries several migrations, so back up first
(`./db-backup.sh`). Then, in the server's `.env`:

1. `CAREER_ENABLED=True`, then `docker compose up -d`. `/career` appears for the admin. Set up
   the profile, search policy and résumés there; nothing is sent anywhere yet.
2. For AI assessment: `CAREER_QUALIFICATION_MODEL=<model id>` and
   `CAREER_MODEL_PRICES={"<model id>": {"input_per_mtok": <USD>, "output_per_mtok": <USD>}}`
   (from OpenAI's pricing page; a model without a price is refused), then
   `CAREER_AI_ENABLED=True`. The caps `CAREER_MONTHLY_AI_BUDGET_USD` (30) and
   `CAREER_DAILY_AI_BUDGET_USD` (3) apply site-wide, the admin included.
3. Assess one job and check its page before relying on it.

To switch it off again, set `CAREER_AI_ENABLED=False` (stops all spending) or
`CAREER_ENABLED=False` (hides the module). Neither deletes data.

### Scheduled worker (optional)

Assessments run right after you add a job. The worker catches up on anything that was waiting
(budget, a failed call, a restart), and checks the job boards you follow (Career → Sources)
when `CAREER_SEARCH_ENABLED=True`. It's one bounded pass,
started by the host every 5 minutes, never by the web app. Supported boards are Greenhouse, Lever (US and
EU) and Ashby, read only through their public JSON APIs. The container needs outbound HTTPS to
`boards-api.greenhouse.io`, `api.lever.co`, `api.eu.lever.co` and `api.ashbyhq.com`. A job a
board stops listing is marked "may have closed" after two complete checks at least an interval
apart. Your applications are never changed. Start the pass from the host:

```sh
sudo cp mrie-career-worker.service mrie-career-worker.timer /etc/systemd/system/
# edit WorkingDirectory in the .service to this folder's path on the server
sudo systemctl daemon-reload
sudo systemctl enable --now mrie-career-worker.timer
journalctl -u mrie-career-worker.service    # one summary line per pass
```

Or, with cron instead: `*/5 * * * * cd /opt/docker/mrie && flock -n /run/lock/mrie-career.lock docker compose exec -T mikeryan python -m src.functions.career.worker --max-runtime 240`.

Exit codes: 0 ran or nothing to do (or the module is off), 1 systemic failure, 2 refused because
the database isn't migrated to the image's version. `--dry-run` shows what would run without
doing it. **Stop the timer before a deploy that migrates** (`sudo systemctl stop
mrie-career-worker.timer`), then start it again after the app is up.

### Email alerts (optional)

Career alerts and the daily digest can be emailed. The message is generic ("New item in MRIE,
sign in to review") and never names a job. Each user enters and confirms their own address on
Career → Email alerts. To set it up with Mailgun's API:

1. In Mailgun, add a sending domain, e.g. `mg.mikeryan.ie` (or `mikeryan.ie` itself). Add the DNS
   records it lists (SPF and DKIM TXT records) in Cloudflare. If the domain already has an SPF
   record, add Mailgun's `include:` to that one record: a domain may have only one. Until it
   verifies, the sandbox domain works, but only for recipients added and confirmed under
   "Authorized recipients" in Mailgun.
2. Put the API key in the secret file, with no newline:
   `printf '%s' '<key>' | sudo tee /opt/docker/shared/secrets/mailgun_api_key >/dev/null`.
3. In `.env`:
   ```sh
   CAREER_EMAIL_ENABLED=True
   MAILGUN_DOMAIN=mg.mikeryan.ie
   MAILGUN_BASE_URL=https://api.mailgun.net     # EU accounts: https://api.eu.mailgun.net
   CAREER_MAIL_FROM=MRIE <no-reply@mg.mikeryan.ie>   # optional; this is the default
   ```
   The From address must be on the domain Mailgun verified.
4. `docker compose up -d`. Then on Career → Email alerts, enter your address, confirm the code,
   and press "Send a test email". The worker (above) sends the alerts and digests, so its timer
   must be running. The page lists recent email and why any failed.

Any other SMTP service works instead: leave `MAILGUN_DOMAIN` empty and set the
`CAREER_SMTP_*` values and the `career_smtp_password` secret (see `.env.pre-prd`). The container
needs outbound HTTPS to Mailgun (or the SMTP port). Turn email off with
`CAREER_EMAIL_ENABLED=False`: queued mail waits, and alerts older than 48 hours expire unsent.

### Forwarded job-alert email (optional)

Job-alert emails (LinkedIn, Indeed, employers) forwarded from your confirmed address become
jobs or leads. Nothing reads a mailbox: Mailgun receives the forwarded mail and posts it to the
site. One Mailgun route serves every user.

1. **DNS (Cloudflare)**: MX records for `mikeryan.ie` pointing to `mxa.mailgun.org` and
   `mxb.mailgun.org` (priority 10 each, DNS only). Mailgun then receives all mail for the domain
   and drops anything no route matches. Also add DMARC if missing: TXT `_dmarc` with
   `v=DMARC1; p=none;`.
2. **Signing key**: copy the "HTTP webhook signing key" from Mailgun's API security settings
   into the secret file, with no newline:
   `printf '%s' '<key>' | sudo tee /opt/docker/shared/secrets/mailgun_webhook_signing_key >/dev/null`.
3. **`.env`**: `CAREER_INBOUND_DOMAIN=mikeryan.ie`, then `docker compose up -d`.
4. **The route** (once, from any machine, with the API key):
   ```sh
   curl -s --user "api:<api key>" https://api.mailgun.net/v3/routes \
     -F priority=0 -F description="MRIE job alerts" \
     -F expression='match_recipient("jobs-.*@mikeryan.ie")' \
     -F action='forward("https://mikeryan.ie/career/inbound/mailgun")' \
     -F action='stop()'
   ```
5. **In the app**: confirm your address on Career → Email alerts, then on Career → Sources
   press "Create my forwarding address" and copy it.
6. **In Outlook** (on the confirmed address): a rule for the job-alert senders with the action
   **Forward to** that address. Use "Forward", not "Redirect": a redirected message keeps the
   original sender and is refused.

The Sources page shows the last refused message's reason (not from your address, SPF/DKIM
failed, no job links). The worker checks the links on its next pass. Turn it off by emptying
`CAREER_INBOUND_DOMAIN`: the endpoint then refuses everything, and Mailgun doesn't retry a refusal.

## Backups

```sh
./db-backup.sh         # writes backups/mrie-YY-MM-DD-HHMM.db
```

This uses SQLite's backup API inside the running container, on the file
named by the container's `DB_NAME`. Never `cp` the
`.db` file off the volume while the app is running: recent writes still in the
`-wal` file would be missing from the copy.

## Rules

- Run exactly one container. Don't scale this service.
- Keep the volumes on local disk (not NFS/SMB): SQLite's WAL mode needs it.
- Never put `PHRASE`/`SALT`/`OPENAI_KEY` in `.env`: a `.env` value overrides
  the secret file.
