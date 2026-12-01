# Self-Hosting Sheaf

This guide covers everything you need to know to run Sheaf reliably in production.

## Quick start

```bash
cp .env.example .env
# Edit .env — minimum: set POSTGRES_PASSWORD and JWT_SECRET_KEY
docker compose up -d
```

API at `http://localhost:8000`, docs at `http://localhost:8000/v1/docs`. This compose serves the backend API only - you build/serve the frontend and terminate TLS yourself (see [Frontend](#frontend)). For a batteries-included single container, use the all-in-one image below.

---

## Quick start (all-in-one)

For a small single-instance self-host, the **all-in-one image** bundles the backend, the web UI, and a Caddy reverse proxy (with automatic HTTPS) in one container, alongside a Postgres container. It generates its own secrets on first start, so a public HTTPS deploy is close to a one-liner:

```bash
cp .env.aio.example .env
# set AIO_DOMAIN=sheaf.example.com in .env, and point that domain's DNS here
docker compose -f docker-compose.aio.yml up -d --build
```

Publish ports 80 and 443; Caddy fetches and renews a Let's Encrypt certificate for `AIO_DOMAIN` automatically (that automatic-HTTPS path is why the image uses Caddy). Set `AIO_ACME_EMAIL` for expiry notices, or `AIO_ACME_CA` to the [LE staging endpoint](https://letsencrypt.org/docs/staging-environment/) to dry-run issuance first. Leave `AIO_DOMAIN` unset to serve plain HTTP on port 80 (LAN, or behind your own TLS proxy).

### Run from home (Cloudflare Tunnel)

No public IP, behind CGNAT, or can't forward ports? A Cloudflare Tunnel lets the box serve to the internet over an outbound-only connection - nothing to forward, and Cloudflare terminates TLS for you. The all-in-one image bundles `cloudflared`; you just supply a tunnel token. You need a domain whose DNS is managed by Cloudflare (a free plan is fine).

1. In the [Cloudflare Zero Trust dashboard](https://one.dash.cloudflare.com/): **Networks -> Tunnels -> Create a tunnel -> Cloudflared**. Name it, then copy the **tunnel token** it shows (the long string after `--token`).
2. On the tunnel's **Public Hostname** tab, add a hostname: pick your subdomain + domain (e.g. `sheaf.example.com`), set **Type** to `HTTP` and **URL** to `localhost:80`. Save - Cloudflare creates the DNS record for you.
3. In `.env`:

   ```env
   CF_TUNNEL_TOKEN=<the token from step 1>
   AIO_DOMAIN=sheaf.example.com
   ```

   `AIO_DOMAIN` here just makes links and cookies use the public host; TLS is Cloudflare's job, so no Let's Encrypt or open ports are involved.
4. Start it:

   ```bash
   docker compose -f docker-compose.aio.yml up -d --build
   ```

You do not need to publish or forward ports 80/443 at all in this mode - cloudflared dials out. Your instance is reachable at `https://sheaf.example.com` once the tunnel connects (a few seconds; check `docker compose -f docker-compose.aio.yml logs app | grep cloudflared`).

Other tunnel providers (Tailscale Funnel, ngrok, etc.) work the same way if you run them alongside and point them at the container's port 80; only Cloudflare is bundled today.

### What is bundled, and what is not

- **In the app container:** the backend, the web UI, Caddy, and a small redis (transient session / rate-limit / cache state only; a restart just re-authenticates users). Point `REDIS_URL` at an external server to skip the bundled one. Redis holds nothing durable but is not optional - see [Is Redis required?](#is-redis-required).
- **A separate container:** Postgres - its data must outlive the app. Point `DATABASE_URL` at an external database to drop the bundled one.
- **Filesystem storage** on a volume by default; set `STORAGE_BACKEND=s3` for object storage.

First-boot secrets (the Postgres password and JWT key) are generated into the `secrets` volume, and the encryption key into the app-data volume - you do not set them by hand. **Back up the `pgdata`, `appdata`, and `secrets` volumes** (see [Backups](#backups)); losing `secrets`/`appdata` is losing the ability to decrypt and to log in.

Everything else in this guide applies to the all-in-one too - the same env vars, set in the `.env` next to `docker-compose.aio.yml`. The image builds from source by default; to run a published image, set `image: ghcr.io/sheaf-project/sheaf-aio:X.Y.Z` on the `app` and `init` services and drop their `build:` blocks (see [Updating Sheaf](#updating-sheaf)).

**Scope:** the all-in-one is for small deployments and is not horizontally scalable. If you outgrow it, move to the split `sheaf` + `sheaf-web` images with your own reverse proxy.

---

## Required configuration

> **This document is not the complete settings list.** It covers the settings with a user-visible effect, a security consequence, or a part to play when something breaks. Plenty of internal tuning knobs (connection-pool sizing, worker lease and sweep intervals, per-tier caps) are deliberately left out so this stays readable. For the exhaustive list, `.env.example` carries every setting with a commented default, and `sheaf/config.py` is the source of truth behind it - each field there has the same name in upper case as its environment variable. Note that an unrecognised variable is ignored silently rather than rejected, so a typo produces no error and no effect: check the name against one of those two files if a setting appears to do nothing.

### Secrets

Sheaf requires **two** stable long-lived secrets. Both must be set before going live and must remain constant across restarts for the lifetime of the install — changing them has user-facing consequences (see below). Back them up wherever you back up the rest of your deployment.

Generate strong random values:

```bash
# JWT secret — signs sessions, refresh tokens, mail-delivered tokens,
# and keys the password-reset / email-verification HMACs.
python -c "import secrets; print(secrets.token_urlsafe(32))"

# Encryption key — 32 bytes hex. Encrypts emails / TOTP secrets and keys
# the blind-index used to look up users by email at login.
python -c "import secrets; print(secrets.token_hex(32))"

# Postgres password
python -c "import secrets; print(secrets.token_hex(16))"
```

Set in `.env`:
```env
JWT_SECRET_KEY=<generated>
SHEAF_ENCRYPTION_KEY=<generated>
POSTGRES_PASSWORD=<generated>
```

`DATABASE_URL` is optional - the app builds it from `POSTGRES_PASSWORD` (plus the `POSTGRES_USER`/`POSTGRES_HOST`/`POSTGRES_PORT`/`POSTGRES_DB` defaults, which match the bundled db container), so the password only lives in one place and can't drift from what the database was created with. Set `DATABASE_URL` explicitly only to point at an external database or use custom driver options.

### What each key does — and what happens if you lose or change it

**`JWT_SECRET_KEY`** — signs access tokens, refresh tokens, and keys the HMAC for password-reset and email-verification tokens stored in the DB. If you rotate it:
- All sessions and refresh tokens are invalidated — every user must log in again.
- Any outstanding password-reset or email-verification links become invalid (users request a new one).
- **Every share link ever issued stops working, permanently.** A share link's token is stored only as a keyed hash under this secret, so after a rotation nothing an owner handed out verifies against anything. There is no grace period and no dual-key window: as soon as the new secret is in use, every share link 404s, and the old URLs cannot be revived (the raw tokens were never stored). Owners have to issue fresh links from Settings → Sharing and send them out again. Public profiles survive a rotation untouched: they are located by the system's id, not by a token. Tell your users before you rotate.

Sheaf refuses to start in `saas` mode if this is left at the default, and logs a loud warning in `selfhosted` mode. The default is safe for local dev only.

**`SHEAF_ENCRYPTION_KEY`** — XChaCha20-Poly1305 key used to encrypt emails and TOTP secrets at rest. It **also** keys the blind-index (keyed HMAC-SHA-256 of the normalised email) that the login endpoint uses to look up a user by email. Practical consequences:
- **Losing it is unrecoverable.** Encrypted emails / TOTP secrets can't be decrypted, and the `email_hash` column becomes a set of opaque numbers that match nothing computable without the key. Nobody will be able to log in.
- **Rotating it** requires re-encrypting the email ciphertext AND re-computing every `email_hash` row (see `alembic/versions/k1l2m3n4o5p6_rehash_email_blind_index.py` for the pattern). Don't rotate this casually.

**If not set**, a key is auto-generated on first startup and saved to `data/encryption.key` inside the Docker volume. **Back this file up.** Prefer setting `SHEAF_ENCRYPTION_KEY` explicitly so the key isn't tied to a single volume.

### Postgres safety limits (recommended)

By default Postgres lets a single query spill unlimited temporary files to disk while it works. One runaway query can therefore fill the volume Postgres lives on and take the whole database down for every user - not just fail itself. Capping it turns that failure mode into "the one query errors out":

```sql
ALTER SYSTEM SET temp_file_limit = '2GB';   -- generous for a small instance
ALTER SYSTEM SET log_temp_files = '64MB';   -- log any query spilling more than this
SELECT pg_reload_conf();
```

Run once via `psql` against your database (for the bundled container: `docker compose exec db psql -U sheaf`). Pick a `temp_file_limit` well below the free space on the database volume. `log_temp_files` gives you a log line naming any unusually hungry query, which is the breadcrumb you want if something ever does hit the cap.

### Compose managers that don't use a `.env` file

Some stack managers keep the environment in a differently-named file: OpenMediaVault's compose plugin writes `sheaf.env`, Portainer keeps stack env in its own database, and so on. Sheaf's `docker-compose.yml` loads the app's config from a file literally named `.env`, so if your manager uses another name the app receives none of its env-file settings and falls back to defaults. The classic symptom on a brand-new stack is `password authentication failed for user "sheaf"`: Postgres was created with your `POSTGRES_PASSWORD`, but the app never saw it.

The database password itself now reaches the app either way - it's also passed through compose interpolation, so `POSTGRES_PASSWORD` from your manager's env file lands in the container and `DATABASE_URL` is derived from it. But the rest of the file (admin emails, registration mode, email backend, your own `JWT_SECRET_KEY` / `SHEAF_ENCRYPTION_KEY`) still needs loading. Make that file available as `.env`: create a `.env` next to the compose file that is a copy or symlink of your manager's env file (`ln -s sheaf.env .env`), or point the app service's `env_file:` at it.

---

## Updating Sheaf

Sheaf runs its database migrations automatically: on every start the container runs `alembic upgrade head` before launching the app. Updating is therefore just "get the new version and recreate the app container" - there is no separate migration step to run by hand.

### Published images

CI publishes multi-arch (amd64 + arm64) images to the GitHub Container Registry on every tagged release and every push to `main`:

| Image | Contents |
|-------|----------|
| `ghcr.io/sheaf-project/sheaf` | Backend: API, job runner, notification dispatcher, import runner |
| `ghcr.io/sheaf-project/sheaf-web` | Prebuilt frontend (nginx serving the static SPA). Still needs your reverse proxy to route `/v1` to the backend and to add the SPA security headers - see [Frontend](#frontend). |

Tags:

| Tag | Meaning |
|-----|---------|
| `X.Y.Z` | An exact release, e.g. `1.2.3`. **Pin this in production.** |
| `X.Y` | The latest patch on a minor line, e.g. `1.2`. |
| `latest` | The newest tagged release. |
| `head` | Tip of `main` - unreleased, may be unstable. |
| `sha-<commit>` | An exact build, by full commit SHA. |

The shipped `docker-compose.yml` builds the backend from source (`build:`) rather than pulling a published image. To run a published image instead, set `image: ghcr.io/sheaf-project/sheaf:X.Y.Z` on the `app` service and remove its `build:` block.

### Before you update

- **Back up first.** See [Backups](#backups) - at minimum the database and the encryption key. Migrations are applied forward on start and are not automatically reversed, so a clean rollback means restoring the pre-update database, not just re-pulling the old image.
- **Read the [changelog](../CHANGELOG.md)** for the version you are moving to. Note anything under Security, and any migration that rewrites a large table (the entry will say so).

### Update

Building from source (the default compose file):

```bash
git pull
docker compose build app
docker compose up -d app       # recreates the container; migrations run on start
docker compose logs -f app     # watch the "alembic upgrade" lines, then a clean boot
```

Running a pinned published image - bump the tag in your compose file, then:

```bash
docker compose pull app
docker compose up -d app
```

If you also run the `sheaf-web` image, update it to the same version.

### Verify

`GET /v1/version` reports the running version, commit, and build time:

```bash
curl https://your-instance/v1/version
```

Confirm it matches what you deployed, and that the startup logs show migrations applied without error.

### Rollback

If an update misbehaves, roll back by restoring the pre-update **database backup** and running the **previous image tag** together - the two must match, because a newer migration may already have changed the schema and Sheaf does not auto-downgrade it. This is why the back-up-first step matters.

### Multiple app replicas

Migrations run on each container's start. Alembic takes a lock so concurrent starts cannot corrupt the schema, but to avoid a startup race, roll replicas one at a time (or scale to a single app process, update, then scale back up). Background work is already single-leader (see [Multi-instance deploys](#multi-instance-deploys)); this only concerns the migration step.

---

## Admin access

### Granting admin

Set `SHEAF_ADMIN_EMAILS` to a comma-separated list of email addresses:

```env
SHEAF_ADMIN_EMAILS=you@example.com,colleague@example.com
```

**Important:** Admin promotion runs at server startup, not at registration time. The sequence is:

1. User registers their account
2. Server is restarted (or `docker compose restart app`)
3. On startup, Sheaf finds the account by email and sets `is_admin = true`

If you set `SHEAF_ADMIN_EMAILS` before the account exists, nothing happens at that startup — restart again after the account is created.

### What admins can do

- Access the `/admin` section of the web UI (user management, storage audit, maintenance)
- Change user tiers and member limits
- Create `admin:read` / `admin:write` scoped API keys for scripted access
- Trigger retention pruning and orphaned file cleanup across all users

### Admin dashboard step-up authentication

By default any admin session can access the dashboard immediately. For additional protection, require a re-authentication challenge on each new browser session:

```env
# none (default) — immediate access
# password       — re-enter account password
# totp           — enter TOTP code (account must have 2FA enabled)
ADMIN_AUTH_LEVEL=totp
```

The challenge is stored in Redis per-user and valid for 2 hours. Applies to both session-cookie auth and JWT bearer token auth. API keys with `admin:*` scope are exempt and never require step-up.

With `ADMIN_AUTH_LEVEL=totp`: if the admin account does not have TOTP enabled, access to the dashboard is blocked with an explanatory message until 2FA is set up in Settings.

---

## Is Redis required?

**Yes.** Redis holds no durable data, which sometimes reads as "optional cache" - it is not. Sessions live there, and every authenticated request checks them, so an instance without a reachable Redis cannot sign anybody in and cannot serve anybody already signed in.

What that looks like in practice, with Redis unreachable:

| | Behaviour |
|---|---|
| Sign in, register, refresh a token | Fail. `503` with rate limiting on, `500` with it off |
| Any request from a browser session or JWT | Fail (`500`) |
| The web UI and the phone apps | Unusable, immediately |
| Requests authenticated with an **API key** | **Work normally, read and write** |
| `GET /health` (liveness) | `200` - the process is alive |
| `GET /health/ready` (readiness) | `503`, body names the failed dependency |
| Rate limiting | Not enforced. Endpoints declared fail-closed (sign-in, registration, password reset) refuse rather than run unprotected |
| Your data | Untouched. Everything durable is in Postgres |

Two things worth knowing, because both are easy to assume otherwise:

- **Existing sessions do not keep working until they expire.** They stop on the next request. Sheaf re-checks the session on every authenticated call so that a revoked session dies immediately everywhere, which is the behaviour you want from "sign out all other devices" and the wrong behaviour to rely on here.
- **Turning off rate limiting does not work around it.** `RATE_LIMIT_ENABLED=false` stops the limiter touching Redis, but sign-in still fails, because creating the session is itself a Redis write. The error changes from `503` to `500`; nothing else does.

Nothing is lost when Redis restarts: everyone signs in again and rate-limit counters start from zero. Sizing is modest - sessions and short-lived counters only - which is why the all-in-one image bundles a small one rather than asking you to run a separate service. Point `REDIS_URL` at your own server to use that instead.

Monitor `GET /health/ready` rather than `GET /health`. The first reports dependency status and returns `503` when something it needs is down; the second only says the process is running:

```json
{"status": "unavailable", "checks": {"database": "ok", "redis": "error"}}
```

---

## Running without a public domain

Sheaf runs fine on a LAN with no public DNS name, and most of it is unaffected. Some features are not, because they depend on the browser treating the page as a **secure context**, which in practice means HTTPS with a real hostname. Browsers make two exceptions: `localhost` / `127.0.0.1` / `::1` count as secure over plain HTTP, and nothing else does - a private IP like `192.168.1.50` is an ordinary insecure origin.

A LAN hostname works as well as a public one. `https://sheaf.lan` with a certificate from your own CA is a secure context and a valid passkey domain; it does not have to resolve on the public internet.

| Feature | Plain HTTP on a LAN address | HTTPS on a LAN hostname |
|---|---|---|
| Everything else (members, fronting, journals, imports, API keys, notifications out to webhooks / ntfy) | Works | Works |
| Sign-in and sessions | Works, **if** `SHEAF_BASE_URL` is set to the `http://` URL - see below | Works |
| Passkeys | Unavailable, and says so | Works |
| Web push (browser notifications) | Unavailable | Works |
| Copy-to-clipboard buttons | Unavailable | Works |
| Build verification (Settings) | Unavailable | Works |
| Public profiles and share links | Reachable only from the LAN | Reachable only from the LAN |
| Link preview cards in chat apps | Never render | Never render |
| Mobile push to the Sheaf apps | Phone must be on the LAN or VPN | Phone must be on the LAN or VPN |

### Set `SHEAF_BASE_URL` to match

This is the one that silently breaks a plain-HTTP install. Auth cookies are marked `Secure` unless `SHEAF_BASE_URL` starts with `http://`, and browsers discard `Secure` cookies on a plain-HTTP origin. Leave the base URL unset or `https://` while serving HTTP and sign-in appears to succeed and then does not stick.

```bash
# Plain-HTTP LAN install: say so, or cookies are dropped.
SHEAF_BASE_URL=http://192.168.1.50:8000
```

### Passkeys specifically

Passkeys need the browser to bind a credential to a domain name. On plain HTTP they are cleanly **unavailable rather than broken**: the routes 404, clients hide the controls, and `GET /v1/auth/config` reports the reason. See [Passkeys](#passkeys-webauthn).

> **Known rough edge.** With HTTPS on a bare IP address (`https://192.168.1.50`) Sheaf currently reports passkeys as available, but browsers refuse to bind a credential to an IP literal, so enrolment fails with a browser error instead of Sheaf's own explanation. Use a hostname if you want passkeys.

### If you want it reachable from outside

A Cloudflare Tunnel needs no port forwarding and no public IP, and terminates TLS for you; the all-in-one image bundles `cloudflared`. See [Quick start (all-in-one)](#quick-start-all-in-one).

---

## Optional dependencies

Sheaf uses optional Python extras for backend integrations. **The official Docker image bundles all of them** so any storage/email backend works out of the box without a rebuild:

| Extra | Package | Required when |
|-------|---------|---------------|
| `s3` | `boto3` | `STORAGE_BACKEND=s3` |
| `smtp` | `aiosmtplib` | `EMAIL_BACKEND=smtp` |
| `ses` | `boto3` | `EMAIL_BACKEND=ses` |
| `sendgrid` | `httpx` | `EMAIL_BACKEND=sendgrid` |

If you're building a slimmed-down image (e.g. you never want SES), edit the `pip install` line in `Dockerfile.backend`:

```dockerfile
# Default — everything, matches the published image:
RUN pip install --no-cache-dir ".[s3,ses,smtp,sendgrid]"

# Minimal — filesystem storage, SMTP email only:
RUN pip install --no-cache-dir ".[smtp]"
```

If a backend is configured but its extra isn't installed, Sheaf will fail on startup with a clear error message telling you which extra to add.

For local development without Docker, install the extras you need:

```bash
pip install -e ".[dev,s3,smtp]"
```

### Building behind a private PyPI mirror

If you run a PyPI cache or mirror on your network (proxpi, devpi, Artifactory, etc.), the backend Dockerfile picks it up from two optional build args, both empty by default:

```bash
PIP_INDEX_URL=http://pypi.mirror.lan/index/
PIP_EXTRA_INDEX_URL=
```

Drop one (or both) into a gitignored `.env` next to `docker-compose.yml` and re-run `docker compose build`. `PIP_INDEX_URL` replaces PyPI entirely (use this when the mirror itself is a transparent PyPI proxy); `PIP_EXTRA_INDEX_URL` is checked first with PyPI as fallback. Empty values pass through to pip's default behaviour, so leaving them unset means public-PyPI builds as before.

### Build provenance in `/v1/version`

`GET /v1/version` reports the running version plus the commit, tag, and build time it was built from. The official ghcr images set those automatically in CI. For a **local `docker compose build`** they default to empty, because compose can't run git itself; pass them from the host (where git is available) if you want `/v1/version` to identify your build:

```bash
GIT_COMMIT=$(git rev-parse --short HEAD) \
GIT_TAG=$(git describe --tags --always) \
BUILD_TIME=$(date -u +%Y-%m-%dT%H:%M:%SZ) \
docker compose up --build -d app
```

Leaving them unset is harmless; only the provenance fields read back as null. See [VERIFYING.md](VERIFYING.md) for the full supply-chain verification story.

---

## Email

Email is needed for email verification, password reset, and account deletion notifications. Three backends are supported:

### SMTP

Works with any SMTP provider (Mailgun, Postmark, SendGrid, your own mail server, etc.):

```env
EMAIL_BACKEND=smtp
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USER=apikey
SMTP_PASSWORD=your-api-key
SMTP_FROM=noreply@example.com
SMTP_TLS=true
```

Port 465 uses implicit TLS; all other ports use STARTTLS (when `SMTP_TLS=true`).

**Requires the `smtp` extra** — see [Optional dependencies](#optional-dependencies).

Plain SMTP has no feedback channel, so by default nothing flags a bounced or complained address - the [deliverability gate](#deliverability-state) simply never trips. If your SMTP provider offers a webhook, wire it up to keep bounce suppression working (see SMTP2GO below).

#### SMTP2GO bounce/complaint feedback

If you send via SMTP2GO (`EMAIL_BACKEND=smtp` pointed at SMTP2GO's relay), add a webhook so delivery/bounce/spam events drive the deliverability state. SMTP2GO does not sign payloads, so the endpoint is guarded by a shared secret in the URL. Set it in `.env`:

```env
SMTP2GO_WEBHOOK_SECRET=your-random-secret-here
```

Then in the SMTP2GO app (Settings -> Webhooks), add a webhook with:
- **URL:** `https://your-instance/v1/webhooks/smtp2go/events?token=your-random-secret-here`
- **Output type:** JSON or Form-encoded (both accepted)
- **Events:** at minimum Delivered, Bounce, and Spam. Delivered is what lets a greylisted first attempt self-heal once the retry lands - see [Deliverability state](#deliverability-state).

When `SMTP2GO_WEBHOOK_SECRET` is empty the endpoint returns 404. For defence in depth, also restrict the endpoint to SMTP2GO's published source IPs (`webhooks.smtp2go.com`) at your reverse proxy, since the secret travels in the URL.

### AWS SES

```env
EMAIL_BACKEND=ses
SES_REGION=us-east-1
SES_FROM=noreply@example.com
# Optional — omit to use IAM role/instance profile credentials:
SES_ACCESS_KEY=...
SES_SECRET_KEY=...
```

**Requires the `ses` extra** — see [Optional dependencies](#optional-dependencies).

#### SES bounce/complaint handling

If you configure an SQS queue to receive SES bounce/complaint notifications (via SNS), Sheaf can automatically suppress sending to addresses that hard-bounce or file complaints:

```env
SES_EVENTS_QUEUE_URL=https://sqs.us-east-1.amazonaws.com/123456789/sheaf-ses-events
```

### SendGrid

```env
EMAIL_BACKEND=sendgrid
SENDGRID_API_KEY=SG.xxxxx
SENDGRID_FROM=noreply@example.com
```

**Requires the `sendgrid` extra** — see [Optional dependencies](#optional-dependencies).

#### SendGrid bounce/complaint handling

Configure a [SendGrid Event Webhook](https://docs.sendgrid.com/for-developers/tracking-events/getting-started-event-webhook) to POST to `/v1/webhooks/sendgrid/events?token=<secret>`. Set the shared secret in your `.env`:

```env
SENDGRID_WEBHOOK_SECRET=your-random-secret-here
```

When configured, Sheaf automatically handles bounce, block, drop, deferred, spam complaint, and delivered events. When `SENDGRID_WEBHOOK_SECRET` is empty, the webhook endpoint returns 404.

Enable the **Delivered** event in the SendGrid Event Webhook event selection (alongside the bounce/drop/spam events), not just the failure events. Sheaf uses a successful delivery to clear transient soft-bounce state, so without it a greylisted first attempt can leave an address flagged even after the retry delivers. See [Deliverability state](#deliverability-state) below.

### Deliverability state

Bounce and complaint feedback (SES queue or SendGrid webhook above) drives a per-account deliverability state that gates outgoing mail. It is a recoverable lifecycle, not a one-way block:

- **Soft bounces are tolerated.** A soft bounce is transient - greylisting (e.g. an rspamd-based MX defers the first attempt), a full mailbox, a momentary MTA failure. A single one never blocks mail. An address is only flagged undeliverable after `EMAIL_SOFT_BOUNCE_THRESHOLD` soft bounces accumulate *without* an intervening successful delivery, which resets the count.

  ```env
  EMAIL_SOFT_BOUNCE_THRESHOLD=5   # consecutive soft bounces before an address is flagged
  ```

- **A delivery self-heals soft state.** A `delivered`/successful-delivery event clears soft-bounce state back to healthy, so the greylist-then-retry pattern recovers on its own. (It deliberately does not clear a hard bounce or a spam complaint - those are cleared only by the user re-verifying.)

- **Hard bounces and complaints block immediately** and flag the account for revalidation.

- **A user who can still sign in is never locked out.** When an address is flagged, a banner appears in the app prompting them to re-verify or change their email. "Re-send verification" is sent even to a currently-blocked address (it is the one forced send in the codebase), and following the link clears the block. Changing the email also clears it, so a new address starts clean. No admin action needed.

- **The one case that does need you: forgotten password *plus* a flagged address.** Password-reset mail goes through the same gate, and `POST /v1/auth/request-password-reset` returns success unconditionally (it must not reveal whether an address has an account), so that user requests a reset, is told it worked, and nothing is sent. Only the log line and the `blocked_recipient` metric record it. The fix is `POST /v1/admin/users/{id}/reset-password`, which returns a new password once in the response for you to hand over out of band. Note that the two admin email actions do **not** help here: `verify-email` lifts the verification gate and leaves the deliverability block in place, and `change-email` sets a new address without clearing the block, so mail to the *new* address stays suppressed until the user themselves re-verifies.

- The flag is not graded. `soft_bouncing`, `hard_bounced`, and `complained` all suppress mail equally; the difference between them is only how they are reached and how they clear.

Bounce/complaint feedback comes from a provider webhook or queue: the SES SQS handler, the SendGrid Event Webhook, or the SMTP2GO webhook (see [SMTP2GO bounce/complaint feedback](#smtp2go-bouncecomplaint-feedback)). If you run plain SMTP with no such channel wired up, no addresses are ever auto-flagged - the deliverability gate simply never trips, which is a safe (if unfiltered) default.

### Disabling email

```env
EMAIL_BACKEND=none   # default
```

With `EMAIL_BACKEND=none`, email-dependent features (verification, password reset) are unavailable. Sheaf will refuse to start if `EMAIL_VERIFICATION=required` and `EMAIL_BACKEND=none`.

---

## Front-change notifications

System owners can invite recipients (partners, friends, therapists, bots) to receive a notification whenever fronts change. Recipients don't need a Sheaf account — anonymous push subscriptions and webhook URLs both work. Owners pre-configure the entire channel (filters, triggers, payload sensitivity, delivery shaping); recipients only get pinged for what the owner allows.

v1 supports five destination types:
- **Web push** - browser notifications. Recipient redeems a one-time activation link, grants permission, done.
- **Webhook** — POST to a URL with a configurable payload format: `json` (Sheaf's structured schema, HMAC-signed), `discord` (Discord webhook shape with avatar/username), `slack` (Slack webhook shape), or `plaintext` (title + body). SSRF-guarded; private IP ranges and IMDS are rejected at request time and re-validated on every dispatch.
- **ntfy** — POST to any [ntfy](https://ntfy.sh) server (the public one or self-hosted).
- **Pushover** - for the [Pushover](https://pushover.net) mobile app.
- **Mobile push** - native notifications to the Sheaf phone apps via FCM (Android) and APNs (iOS). See the caveat below before you plan on this one.

Notification setup is per-destination — Sheaf works fine with none configured; only the destination types you set up will be available to owners.

### Web push

Generate a VAPID keypair once and keep it stable across deploys (rotating breaks every browser subscription):

```sh
pip install py-vapid
vapid --gen
```

That writes `private_key.pem` and prints the `applicationServerKey` (base64url public key). Mount the PEM into the container or paste it inline as `VAPID_PRIVATE_KEY`:

```env
VAPID_PUBLIC_KEY=BPaJk...   # the applicationServerKey base64url string
VAPID_PRIVATE_KEY=/app/data/vapid_private.pem  # path or PEM literal
VAPID_SUBJECT=mailto:ops@example.com
```

`VAPID_SUBJECT` is the contact URI surfaced to push services (Mozilla, Google) so they can reach you if a subscription misbehaves. Use a real `mailto:` or `https://` URL.

When VAPID isn't configured, the web_push destination type is unavailable; the dispatcher treats missing VAPID as transient (channels won't auto-disable while you're getting it set up).

### Pushover

Register a Pushover application at <https://pushover.net/apps> and put the resulting app token in:

```env
PUSHOVER_APP_TOKEN=axxxxxxxxxxxxxxxxxxxxxxxxxxxxx
```

Each recipient supplies their own user_key per channel at create time. Without `PUSHOVER_APP_TOKEN`, the destination type is rejected with 501.

#### Cost shape

As of May 2026, [Pushover gives each account a pooled 10,000 messages/month free](https://blog.pushover.net/posts/2026/4/app-limits) across all apps the account owns. Paid upgrades are one-off purchases at $50/10k, $115/25k, $200/50k, $300/100k, $1000/500k, applied at the account level.

Sheaf runs one app per instance, so one Sheaf instance = one Pushover account's quota. If you expect to push past 10k/month, the simplest option is a one-off upgrade — they apply automatically since the account quota is what we hit.

[Pushover for Teams](https://pushover.net/teams) is a separate $5/user/month subscription product for organizations; team accounts get a 25k/month free limit instead of 10k, but the team subscription only makes sense if you also need its user-management features. For pure quota expansion an individual one-off upgrade is much cheaper.

Three sets of settings cap shared-app exposure:

```env
PUSHOVER_MAX_PER_MONTH=10000                     # deployment-wide ceiling
PUSHOVER_SHARED_APP_MIN_DEBOUNCE_SECONDS=1800    # 30-min minimum debounce
PUSHOVER_USER_MAX_PER_MONTH_FREE=100             # per-Sheaf-user, by tier
PUSHOVER_USER_MAX_PER_MONTH_PLUS=1000
PUSHOVER_USER_MAX_PER_MONTH_SELF_HOSTED=0        # 0 = unlimited for that tier
```

Three checks happen for every shared-app Pushover delivery:

1. **Per-user tier cap.** Each Sheaf user has a monthly allowance based on their tier. 0 disables the per-user check for that tier. Hitting the user's cap transient-fails their deliveries until the next calendar month. Counter at `pushover:usage:user:{user_id}:YYYY-MM`. Surfaced to the user via `GET /v1/notifications/pushover-usage` and shown on their notifications page.
2. **Deployment-wide cap.** `PUSHOVER_MAX_PER_MONTH` caps total instance usage. Counter at `pushover:usage:YYYY-MM`. Surfaced on `/admin` and at `GET /v1/admin/pushover-usage`. Set to 0 to disable Sheaf-side tracking entirely (Pushover's own 429s become the only ceiling).
3. **Debounce floor.** `PUSHOVER_SHARED_APP_MIN_DEBOUNCE_SECONDS` is enforced at channel create/update time, so users can't configure under it. Without this floor, one chatty system could burn the whole instance quota in a day. 30 minutes is the default. Surfaced via `GET /v1/notifications/server-config` so the UI can render the floor in the channel form.

All three apply only to channels using the deployment's shared `PUSHOVER_APP_TOKEN`. BYO channels (recipient-supplied `destination_config.app_token`) bypass all of them.

#### BYO Pushover app (recipient-side)

Recipients who want their own Pushover quota (or just don't want to compete for the shared one) can create a free Pushover account, register an application at <https://pushover.net/apps/build>, and paste its API token into the channel's "Advanced" config:

- The channel uses the BYO app token instead of the deployment's
- Counts toward the recipient's own account quota (10k/month free, pooled across any other Pushover apps they run), not yours
- Both `PUSHOVER_MAX_PER_MONTH` and `PUSHOVER_SHARED_APP_MIN_DEBOUNCE_SECONDS` no longer apply — the recipient sets debounce wherever they want

This is the pressure-relief valve when you start hitting the shared cap regularly. Document it for power users.

### Mobile push (FCM / APNs)

**Read this first: you cannot push to the Play Store / App Store builds of the Sheaf apps from your own instance.** A push credential is paired to the app build, not to the server. An APNs key belongs to one Apple Developer team and its topic has to be the published app's bundle id; an FCM token is minted against the Firebase project baked into the Android build. A self-hoster holds neither. So mobile push on your own instance means publishing your own builds of the apps, with your own bundle id and Apple Developer account and your own Firebase project. Everything else about the official apps (signing in, the whole API) works against a self-hosted instance perfectly well; it is only the push transport that is build-bound. If you just want notifications on your phone without maintaining app builds, use ntfy or Pushover, which are designed for exactly this and need no app of your own.

If you are publishing your own builds:

```env
# Android (FCM). Path wins if both are set.
FCM_SERVICE_ACCOUNT_PATH=/app/data/fcm-service-account.json
# FCM_SERVICE_ACCOUNT_JSON=  # the same JSON inline, verbatim (no \n escaping)

# iOS (APNs). All four of team/key/bundle/p8 are needed.
APNS_TEAM_ID=
APNS_KEY_ID=
APNS_BUNDLE_ID=com.example.yourapp
APNS_P8_PATH=/app/data/AuthKey_XXXXXXXX.p8
# APNS_P8_KEY=      # the .p8 inline; \n escapes ARE unescaped for this one

# Accept sandbox (TestFlight / debug build) tokens as well as production ones.
APNS_DEV_ENABLED=false
# APNS_BUNDLE_ID_DEV=   # only if your dev build uses a different bundle id

# Where mobile activation links point. The apps' associated-domains /
# app-links entitlement is baked in at build time and trusts one origin,
# so point this at YOUR host if you publish your own builds.
MOBILE_LINK_BASE_URL=https://sheaf.sh

NOTIFICATIONS_MOBILE_TOKENS_PER_ACCOUNT_MAX=20   # 0 = unlimited
NOTIFICATIONS_CONCURRENCY_FCM=10
NOTIFICATIONS_CONCURRENCY_APNS=10
```

The FCM project id is read out of the service-account JSON; there is no separate setting for it.

Three sharp edges to know about, because **none of this is validated at startup**:

- A `mobile_push` channel is only refused (501) when *neither* provider is configured. Either one alone is enough to make the destination type available, so on an FCM-only instance a recipient with an iPhone can create a channel that will never deliver.
- Device registration (`POST /v1/devices/push`) does not check credentials at all, so tokens register happily against an instance with none.
- A delivery that fails for want of credentials is classified **transient**, so it backs off to one attempt every ~32 minutes rather than killing the channel on its first send: a provider you are halfway through setting up gets the chance to start working. If it is still failing a day later the channel is switched off with `disabled_reason = delivery_failed`, which the owner sees as a banner on the watcher and an entry in their account activity. A half-configured provider therefore costs a day of quiet retries and then says so, instead of churning in the outbox indefinitely where nobody notices.

A partially configured APNs (team id set, no `.p8`), an unreadable key file, and malformed service-account JSON are all reported the same way: a `logger.error` from `sheaf.notifications.apns` / `sheaf.notifications.fcm` on the first delivery attempt. Send a test notification and watch the logs; nothing fails fast for you.

Dead tokens are reaped automatically: APNs `410`/`BadDeviceToken`/`Unregistered`/`DeviceTokenNotForTopic` and the FCM equivalents delete the device row rather than retrying.

If neither provider is configured, the web app greys "Mobile push" out in the channel-type picker and offers a "Why is mobile push unavailable?" note explaining that push credentials are bound to app builds, so nobody gets as far as submitting a channel that cannot work. The same explanation is the body of the 501 from `POST /v1/notification-channels`, and `GET /v1/notifications/server-config` reports it as `mobile_push.available` / `mobile_push.unavailable_reason` for other clients. That covers the "why can't I pick this" question on its own; if you want to point people at a specific alternative you run, say so in your `CUSTOM_SUPPORT_TEXT_FILE`.

### Discord webhook display

Owners can choose `format=discord` on a webhook channel. These two settings control how the bot renders in Discord:

```env
DISCORD_WEBHOOK_USERNAME=Sheaf
DISCORD_WEBHOOK_AVATAR_URL=  # publicly reachable PNG/JPEG; SVG rejected
```

Empty avatar = falls back to the `/sheaf-icon.png` served by the frontend. Empty username = "Sheaf".

### Webhook plumbing

```env
WEBHOOK_USER_AGENT=Sheaf-Notifications/1.0
```

Identifies Sheaf in webhook receiver logs. Bump the version if you fork or patch the dispatch code so receivers can tell.

### Webhook egress to private / LAN targets

By default Sheaf refuses to deliver a webhook or ntfy notification to any target that resolves to a non-public address. That covers RFC1918 / IPv6 ULA (`192.168.0.0/16`, `10.0.0.0/8`, `172.16.0.0/12`, `fc00::/7`), loopback, link-local, CGN (`100.64.0.0/10`), reserved ranges, and cloud metadata (`169.254.169.254`). The guard runs at delivery time on the address the hostname actually resolves to (with DNS-rebinding protection), so a public hostname that points at an internal IP is caught too. This is an SSRF defence: without it, anyone who can configure a webhook could use your Sheaf instance to probe or reach services on the network it runs in.

If you self-host and genuinely want notifications to reach a box on your own LAN (a Home Assistant instance, Node-RED, a local ntfy server), list the specific private range(s) to permit:

```env
# Allow delivery to a LAN Home Assistant on 192.168.1.x
WEBHOOK_ALLOWED_PRIVATE_CIDRS=192.168.1.0/24
```

Comma-separate multiple ranges (`192.168.1.0/24,10.10.0.0/16`). A bad entry fails startup so a typo surfaces immediately. Keep the ranges as tight as the integration needs: allowing all of `10.0.0.0/8` when you only talk to one host widens the blast radius for no benefit.

Two things this setting can **never** override:

- **Cloud metadata stays blocked.** `169.254.169.254` (and the IPv6 `fd00:ec2::254`) hand out cloud credentials; no legitimate webhook targets them, so they are refused even if your allowlist CIDR would cover them.
- **SaaS mode ignores it entirely.** On an instance running `SHEAF_MODE=saas` the allowlist is dropped and the setting logs a warning at startup. It only takes effect on a self-hosted instance.

> **Shared-instance caveat.** This is an egress hole punched in an SSRF defence. On an instance with more than one user account, *anyone who can configure a webhook* can then aim it at the permitted range and reach your LAN. Only enable it if you trust every account holder. For a single-user or family instance that is usually fine; for a public multi-tenant instance it usually is not.

Two metrics track this: `sheaf_webhook_ssrf_rejections_total` (deliveries refused for pointing at a blocked internal address, a security signal) and `sheaf_webhook_private_target_allowed_total` (deliveries permitted specifically because they matched the allowlist). See [docs/METRICS.md](METRICS.md).

### Realtime front-change stream (SSE)

`GET /v1/fronts/stream` is a Server-Sent Events endpoint that pushes an account's own front changes as they happen, instead of making a client poll `GET /v1/fronts`. It is aimed at home-automation integrations (Home Assistant, Node-RED) and live updates in the web UI. It is authenticated like the rest of the API - an API key with the `fronts:read` scope, or a browser session - and exposes nothing a client could not already read from `GET /v1/fronts`; it is the same data, pushed. Because the client dials in and holds the connection open, it works for a LAN-only consumer with no inbound reachability, which a webhook to a private sink cannot always achieve. The event shape and reconnection semantics a consumer needs are in [CLIENT_DESIGN.md](CLIENT_DESIGN.md).

It is on by default. The settings:

```env
FRONT_STREAM_ENABLED=true                     # off returns 404 for the endpoint
FRONT_STREAM_MAX_CONNECTIONS_FREE=5           # concurrent streams a free-tier account may hold (0 = unlimited)
FRONT_STREAM_MAX_CONNECTIONS_PLUS=10          # ... a plus-tier account
FRONT_STREAM_MAX_CONNECTIONS_SELFHOSTED=0     # ... a self-hosted account (0 = unlimited)
FRONT_STREAM_HEARTBEAT_SECONDS=20             # keep-alive ping interval
FRONT_STREAM_AUTH_RECHECK_SECONDS=60          # how often a live stream re-validates its key/session
```

Each open stream is a long-lived connection, so on a busy multi-account instance they are a real resource. The per-account cap bounds that, and it is per user tier (`0` means unlimited). On a self-hosted instance accounts default to the self-hosted tier, which is unlimited out of the box; set `FRONT_STREAM_MAX_CONNECTIONS_SELFHOSTED` to a positive number if you want to bound it, or set `FRONT_STREAM_ENABLED=false` to turn the endpoint off entirely. A revoked or expired API key drops its stream within `FRONT_STREAM_AUTH_RECHECK_SECONDS`. The `sheaf_realtime_*` metrics (active connections, delivery lag, drops, handshake failures) track it - see [docs/METRICS.md](METRICS.md).

If you put the endpoint behind your own reverse proxy, you must disable response buffering for it or clients see a multi-second stall on connect (for nginx, `proxy_buffering off` on the stream location; the app also sends `X-Accel-Buffering: no`).

### Dispatcher tuning

```env
NOTIFICATIONS_DISPATCH_INTERVAL_SECONDS=5
ACTIVATION_CODE_TTL_DAYS=7

NOTIFICATIONS_CONCURRENCY_WEB_PUSH=10
NOTIFICATIONS_CONCURRENCY_WEBHOOK=5
NOTIFICATIONS_CONCURRENCY_NTFY=5
NOTIFICATIONS_CONCURRENCY_PUSHOVER=5
```

The dispatcher polls the outbox every `NOTIFICATIONS_DISPATCH_INTERVAL_SECONDS`. Lower = snappier delivery, higher = less DB churn. 5s is fine for most self-hosters.

Per-destination concurrency caps how many deliveries run in parallel. Raise if you have many recipients on one destination type and your egress can take it; lower if a downstream is rate-limiting you.

### Aggregation behaviour

A single front change — even if many members move at once — produces **one notification per channel**, not one per affected member. A switch from `{Alice, Bob}` to `{Cara, Dani, Eli}` becomes one message describing all five names (filtered by the channel's per-member visibility rules). This avoids fan-out hitting webhook rate limits and keeps recipients' phones from buzzing N times for what was logically one event.

### Multi-instance deploys

Background work (the job runner, the notification dispatcher, and the import runner) is coordinated by leader election: every replica competes for a Postgres advisory lock, exactly one wins and runs the loops, and the rest stand by. If the leader dies or loses its database connection, a standby takes over within a few seconds. Single-instance deploys are unaffected — the lone process simply always wins.

Underneath the election, work items are still claimed per-row (`SELECT FOR UPDATE SKIP LOCKED` plus lease-based reclaim of claims orphaned by a crashed worker), so even a brief leadership overlap during failover cannot double-deliver.

```env
# Escape hatch: run the loops in every process (the old behaviour).
LEADER_ELECTION_ENABLED=false
```

---

## Registration

```env
# open (default) | approval | invite | closed
REGISTRATION_MODE=open

# Accept invite codes even in open/approval mode (default: false).
# In "invite" mode, codes are always required regardless of this setting.
INVITE_CODES_ENABLED=false

# off (default) | required
EMAIL_VERIFICATION=off

# Public base URL of the instance — used for email links, the JWT issuer
# claim, and to decide whether auth cookies carry the Secure flag. Required
# when email is enabled; otherwise optional. Leave unset (or set to https://...)
# in production. Set to an http:// URL only for plain-HTTP dev/LAN setups —
# see "Reverse proxy / TLS" below.
SHEAF_BASE_URL=https://sheaf.example.com
```

| Mode | Behaviour |
|------|-----------|
| `open` | Anyone can register and use their account immediately |
| `approval` | New accounts are held with `pending_approval` status until an admin approves them |
| `invite` | Registration requires a valid invite code (create and manage codes in the admin UI) |
| `closed` | No new registrations allowed |

**Invite codes** can be created and managed in the admin UI under **Invites**. In `approval` mode, users who register with a valid invite code bypass the approval queue. Set `INVITE_CODES_ENABLED=true` to accept invite codes in `open` or `approval` modes (they're always required in `invite` mode).

When `EMAIL_VERIFICATION=required`, new users must verify their email before they can access the API. A verification link is sent on registration. Users can request a new link (rate limited to once per 20 minutes).

**Invalid combinations** (Sheaf will refuse to start):
- `EMAIL_VERIFICATION=required` + `EMAIL_BACKEND=none`

**Warnings** (logged at startup):
- `REGISTRATION_MODE=approval` + `EMAIL_BACKEND=none` — approval notification emails won't be sent

### Captcha

Off by default. The only provider implemented is [Altcha](https://altcha.org/), a proof-of-work challenge solved in the browser: it runs in-process, calls no third party, and sends nothing about your users to anyone. There is deliberately no hCaptcha or reCAPTCHA option.

```env
CAPTCHA_PROVIDER=altcha       # empty (default) disables it entirely
ALTCHA_HMAC_KEY=              # required when the provider is set
ALTCHA_COMPLEXITY=50000       # PoW difficulty; higher = slower to solve
CAPTCHA_ON_LOGIN=false        # gate login as well as signup
```

Generate the key with `openssl rand -hex 32`. Setting `CAPTCHA_PROVIDER=altcha` without a key, or setting the provider to any value other than `altcha`, refuses to start rather than silently letting signups through ungated.

With it on, signup is gated. `CAPTCHA_ON_LOGIN` additionally gates login, which is worth it if you are seeing credential stuffing (see the [security-event log](#security-event-log) for how to tell) and costly otherwise, since it puts a proof-of-work in front of every legitimate sign-in too. Challenges are valid for 10 minutes. The client learns whether it needs to draw the widget from `GET /v1/auth/config`.

## Passkeys (WebAuthn)

Users can enrol passkeys (a phone's or laptop's built-in authenticator, a password manager, or a hardware key) and sign in with a tap instead of a password. The account always keeps its password; a passkey is an additional door, never a replacement, and a passkey sign-in never satisfies System Safety's confirmation prompts. The reasoning is in the changelog entry that introduced it; this section is what an operator needs to know.

**Off by default.** `PASSKEYS_ENABLED=true` turns the feature on. With it off, every `/v1/auth/passkeys/*` route answers 404, `GET /v1/auth/config` reports `passkeys_available: false` with the reason `disabled`, and clients show no passkey control; existing enrolled credentials are kept, not deleted, so turning it off and on again loses nothing. The switch exists so a release can carry the code before the clients have their buttons.

**Once on, availability is decided by `SHEAF_BASE_URL`.** Browsers only release a passkey to the exact site it was created for, so the instance has to know its own name. The relying-party ID is the host of `SHEAF_BASE_URL`, and the feature is available when that URL is `https://` (or a `localhost` / `127.0.0.1` / `::1` URL, for local development). Any other configuration, including an unset base URL or a plain-HTTP LAN install, makes passkeys **unavailable rather than broken**: every `/v1/auth/passkeys/*` route answers 404, clients hide the controls, and `GET /v1/auth/config` reports `passkeys_available: false` with the reason in `passkeys_unavailable_reason`. Nothing to configure for the ordinary https deployment. If you are running on a LAN, see [Running without a public domain](#running-without-a-public-domain) for the full list of what a non-HTTPS origin costs you, and for the bare-IP caveat.

```env
# The master switch. Off (the default) keeps the feature dark.
# PASSKEYS_ENABLED=false

# Optional. Only when one instance is served on several subdomains and you
# want passkeys to work on all of them: the registrable parent of the base
# URL's host (for example "example.net" for https://sheaf.example.net).
# Anything that is not the host itself or a parent of it is refused with a
# warning at boot and passkeys stay unavailable. So is a parent that is a
# public suffix ("co.uk", "github.io"): browsers refuse to bind a credential
# to one, so the server refuses it up front instead of advertising passkeys
# that fail at the first tap.
# PASSKEY_RP_ID=
```

**Domain moves.** A credential is bound to the hostname it was created under, and nothing else in Sheaf breaks on a domain move: sessions, API keys and trusted devices all survive one. Passkeys do not. After a move, each user's existing passkeys stay listed in their settings, marked as created for the old address, and stop being offered by the browser; they sign in with their password and enrol again. Say so in your announcement when you move.

`CSRF_TRUSTED_ORIGINS` lets you serve one instance on several hosts; passkeys cannot follow it. They work on the canonical origin, plus subdomains if you deliberately set a parent `PASSKEY_RP_ID`.

### Native apps and the association files

A native app can only use a passkey against a site that has vouched for it, through a small JSON document the site publishes under `/.well-known/`. Sheaf builds both platforms' documents from two settings. **The two platforms are not equal for self-hosters**, and it is worth knowing which wall you are up against before you file a bug:

- **Android** resolves the association at ceremony time by fetching `/.well-known/assetlinks.json` from your instance. The app needs no build-time knowledge of your domain, so setting `PASSKEY_ANDROID_APPS` to the published app's package name and signing fingerprint is enough for passkeys to work in that app against your instance.
- **iOS** also fetches `/.well-known/apple-app-site-association`, but the app's associated-domains entitlement is baked in at build time, so a published app can only use passkeys against the domains its maintainers compiled into it. `PASSKEY_IOS_APPS` is still required on those domains; it cannot make an arbitrary self-hosted domain work without a custom build of the app. This is the same wall the mobile push activation links hit.

```env
# Android apps allowed to use this instance's passkeys. Comma-separated
# "package.name=FINGERPRINT" entries; an app with several signing
# certificates (debug and release, say) joins them with "|". The fingerprint
# is the SHA-256 of the signing certificate as keytool or the Play console
# prints it: 32 colon-separated hex bytes. A leading "SHA256:" label, as
# keytool prints in front of the value, is tolerated. For a published app
# use the Play App Signing certificate (Play Console: Test and release >
# Setup > App signing), not the upload key.
# PASSKEY_ANDROID_APPS=sh.sheaf.app=AA:BB:...:FF|11:22:...:EE

# iOS apps allowed to use this instance's passkeys. Comma-separated
# "TEAMID.bundle.identifier" (the ten-character Apple team id, a dot, the
# bundle id). See the note above on why this alone does not make a
# published app work against an arbitrary domain.
# PASSKEY_IOS_APPS=ABCDE12345.sh.sheaf.app
```

Both settings are empty by default, and an empty setting means the document is not published: the route answers 404. A malformed entry is dropped with a warning at boot rather than published, because a document with a bad fingerprint in it fails the platform's check in a way that looks exactly like "no document", and the log line is the only place you would learn why. The documents grant only the credential relation; they do not claim the instance's URLs for the app (App Links / Universal Links), which is a separate decision for the app's maintainers. The values to put in them come from whoever publishes the app you want to vouch for; nothing in them is secret, since package names, bundle ids and signing fingerprints are all visible in the store listing or the signed binary.

**Your reverse proxy has to route the two documents to the backend.** The AIO image already does, and both examples in [Reverse proxy](#reverse-proxy) include the routes. If you run your own config, add exact-path routes for `/.well-known/assetlinks.json` and `/.well-known/apple-app-site-association`, the same way `security.txt` is routed, and for the same reason: do not proxy all of `/.well-known/*`, or you hand `/.well-known/acme-challenge/*` to the backend and break certificate issuance. Apple additionally requires the document to be served over https with no redirect and a JSON content type, which the backend's own response satisfies as long as the proxy passes it through unchanged.

```bash
# Both should be JSON once configured, 404 until then. Neither should ever be HTML.
curl -s https://your-instance/.well-known/assetlinks.json
curl -s https://your-instance/.well-known/apple-app-site-association
```

---

## File storage

### Filesystem (default)

Files are stored in `data/files/` inside the Docker volume. No additional config needed.

```env
STORAGE_BACKEND=filesystem
```

### S3-compatible (AWS S3, MinIO, Cloudflare R2, BackBlaze B2, etc.)

```env
STORAGE_BACKEND=s3
S3_BUCKET=sheaf-files
S3_ACCESS_KEY=...     # Omit to use IAM role/instance profile credentials
S3_SECRET_KEY=...     # Omit to use IAM role/instance profile credentials
S3_REGION=us-east-1
S3_ENDPOINT=https://your-minio.example.com  # Omit for AWS S3
# S3_PRESIGN_ENDPOINT=  # See "Presigned URL endpoint" below
```

When `S3_ACCESS_KEY`/`S3_SECRET_KEY` are unset, boto3's default credential chain is used — EC2 instance profile, ECS/EKS task role (IRSA), `~/.aws/credentials`, or the standard `AWS_*` env vars. The IAM identity needs `s3:PutObject`, `s3:GetObject`, and `s3:DeleteObject` on `arn:aws:s3:::your-bucket/*`.

### Image serving paradigms

Image URLs need to balance four things: preventing your instance from being used as free image hosting, CDN caching for performance, privacy (what the CDN sees), and operational cost/complexity. Four supported setups, pick whichever matches your deployment:

Public profiles and share links are a deliberate exception to the normal URL
shape below. Uploaded media on those anonymous pages is rewritten to an
expiring `/v1/public/files/...` URL and served through the app from the
configured storage backend. It never redirects to S3 or emits the CDN origin,
so the public page can retain `img-src 'self' data:` without breaking uploads.
Those responses are publicly cacheable until their capability expires. If you
use S3/CDN primarily to keep image bytes away from the app, include public
profile traffic when sizing the app; authenticated pages still use the chosen
paradigm normally.

#### 1. Filesystem, app-served (default, simplest)

```env
STORAGE_BACKEND=filesystem
IMAGE_SERVING=signed
```

The app serves bytes directly from local disk after validating the HMAC token on each request. No CDN, no extra infra. Fine for single-server deployments and small instances. Every image request hits your app server.

#### 2. S3 + signed presigned URLs (no CDN)

```env
STORAGE_BACKEND=s3
S3_BUCKET=sheaf-files
IMAGE_SERVING=signed
# S3_PUBLIC_URL left unset
```

Bucket stays private. Clients load `/v1/files/{key}?token=…` from your app; the app validates the token and 302s to a short-lived S3 presigned URL. Presigns are cached in Redis within the signing window so repeat loads don't re-sign. No third party sees your image URLs.

Downside: every first-view within a window round-trips through your app for the redirect, and browsers cache the final S3 URL (not the app URL). If you're okay serving images straight from S3's edge performance, this is the privacy-maximising choice.

#### 3. S3 + unsigned + CDN hotlink protection

```env
STORAGE_BACKEND=s3
IMAGE_SERVING=unsigned
S3_PUBLIC_URL=https://images.example.com   # Your CDN hostname
```

Bucket must be publicly readable (or use an origin-access token scoped to your CDN). Clients load images directly from the CDN. Hotlinking is prevented by CDN rules (Cloudflare Referer rules, Page Rules, or a WAF rule checking `X-Sheaf-Client` / Origin).

This is the cheapest setup at scale — the CDN caches aggressively and your app never sees image traffic. Tradeoff: anyone with a leaked URL can fetch the object for as long as it exists in the bucket (no expiry), and the CDN sees every image load.

#### 4. S3 + signed URLs + CDN Worker (private bucket, expiring URLs, CDN-cached)

```env
STORAGE_BACKEND=s3
IMAGE_SERVING=signed
S3_PUBLIC_URL=https://images.example.com   # CDN hostname; Worker lives here
FILE_SIGNING_KEY=...                       # 32+ bytes; shared with the Worker
```

Bucket stays private. Clients load `https://images.example.com/{key}?token=…&expires=…`. A Cloudflare Worker (see `selfhost-utils/cf-image-worker/`) on that hostname validates the HMAC against the same `FILE_SIGNING_KEY`, fetches the object from the private bucket via AWS SigV4, and returns it. The Worker caches under a canonical URL so all requests within a signing window share a cache entry; expired or invalid tokens, and URLs carrying extra or duplicated query parameters, return 403 at the edge.

This is the combination you want when you need *both* expiring URLs *and* CDN caching — e.g. a public-facing deployment where private images need hotlink protection stronger than a referer check and you don't want your app serving image bytes.

Tradeoffs: one more moving piece (the Worker); the CDN sees image paths and tokens; every image request routed to the hostname is a Worker invocation, cache hit or not (see `cf-image-worker/README.md` for what that costs). `FILE_SIGNING_KEY` must be set explicitly here - without it the app derives the signing key from `JWT_SECRET_KEY`, which you should never give to a Worker, so Sheaf refuses to start in this paradigm until one is set (`openssl rand -hex 32`).

> **Privacy note:** paradigms 3 and 4 route image loads through a third-party CDN. If you're CDN-fronting only images (not the API/web UI), this is the split most people hosting publicly as a service may want — performance where it matters, privacy for the data that matters.

#### Presigned URL endpoint

When using S3-compatible storage (MinIO, etc.) where `S3_ENDPOINT` is a Docker-internal hostname (e.g. `http://minio:9000`), presigned redirect URLs will point at that internal hostname — which the browser can't reach.

Set `S3_PRESIGN_ENDPOINT` to the externally-reachable URL for your S3 service:

```env
S3_ENDPOINT=http://minio:9000               # Used by the app container
S3_PRESIGN_ENDPOINT=http://localhost:9000    # Used in presigned URLs sent to the browser
```

Not needed for AWS S3 (the endpoint is always publicly reachable) or when using `S3_PUBLIC_URL` / `IMAGE_SERVING=unsigned`.

#### Signed URL expiry window

```env
# Window in seconds (default: 3600 = 1 hour). All requests within the
# same window get the same URL, enabling browser/CDN caching.
# Use a clean divisor of a day (e.g. 1800, 3600, 7200).
FILE_URL_EXPIRY_SECONDS=3600
```

### Storage quotas

Per-tier quotas are enforced at upload time (0 = unlimited):

```env
STORAGE_QUOTA_FREE_MB=50
STORAGE_QUOTA_PLUS_MB=500
STORAGE_QUOTA_SELFHOSTED_MB=0   # unlimited
```

### Upload size limit

```env
MAX_UPLOAD_SIZE_MB=5
```

---

## Data exports

Three flavours of "give me my data", differing by scope and gating:

| Endpoint | Scope | Gate | Format |
|---|---|---|---|
| `GET /v1/export` | Plural-system content (Article 20) | Session/JWT only | Sync JSON |
| `POST /v1/account/data` | Account identity + audit (Article 15) | Password + TOTP-if-enrolled | Sync JSON |
| `POST /v1/export/jobs` | Plural-system + image bytes | Password + TOTP-if-enrolled | Async zip |

The two POST endpoints **always** require step-up auth regardless of the system's `delete_confirmation` setting — they're the highest-value reads for an attacker with a hijacked session, and we don't let users opt out.

`POST /v1/export/jobs` takes a `format`, so the async path covers more than the full backup: `sheaf_native` (the `export.json` + `images/` zip), `pluralport` (a `.pluralport.zip` bundle), and `fronts_csv` / `fronts_json` / `fronts_ics` for fronting history on its own, as a single file rather than a zip. The ICS variant is a calendar file for dropping into a calendar app.

### Async export jobs

The user requests a backup, the worker assembles a zip in the background, the user gets an email when it's ready (and sees the job in Settings → Data export). The file is kept for 72 hours then auto-deleted.

```env
EXPORT_JOB_TTL_HOURS=72                  # how long a built file is kept
EXPORT_MAX_CONCURRENT_PER_USER=1         # one in-flight job per user
```

### S3-backed exports: use a dedicated bucket

If you're running with `STORAGE_BACKEND=s3`, the main `S3_BUCKET` is typically CDN-fronted (e.g. behind Cloudflare for free image egress). **Don't put exports in that bucket** — exports contain decrypted journal content + member names + everything else, and routing them through a CDN means cleartext personal data passes through CDN TLS termination even with presigned URLs (signatures prevent caching, but bytes still flow through CDN's network).

Set up a separate bucket and point Sheaf at it:

```env
S3_EXPORT_BUCKET=sheaf-exports
S3_EXPORT_ENDPOINT=https://s3.eu-central-1.amazonaws.com   # direct, not via CDN
# S3_EXPORT_PRESIGN_ENDPOINT=  # only set if presign URL needs different host
```

Apply an S3 lifecycle expiry rule on the bucket as belt-and-braces — if Sheaf's cleanup worker silently fails, S3 still cleans up:

```json
{
  "Rules": [{
    "ID": "expire-sheaf-exports",
    "Status": "Enabled",
    "Filter": {"Prefix": "exports/"},
    "Expiration": {"Days": 4}
  }]
}
```

(4 days = 72h app TTL + 1 day grace.)

A storage class like Standard-IA is appropriate since objects are short-lived, if you want to save pennies. Block public ACLs on this bucket; downloads always go through Sheaf's authenticated endpoint via presigned URL.

#### Encryption at rest

Set bucket default encryption rather than asking Sheaf to specify it per-object — Sheaf intentionally doesn't pass `ServerSideEncryption` headers, because MinIO rejects them when KMS isn't configured (AWS S3 silently uses the bucket default).

For AWS S3:

```sh
aws s3api put-bucket-encryption \
  --bucket sheaf-exports \
  --server-side-encryption-configuration '{
    "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
  }'
```

For MinIO with KMS configured: set bucket encryption via `mc encrypt set sse-s3 <alias>/sheaf-exports`. For MinIO without KMS: the underlying disk is your encryption boundary; the data is still application-layer-encrypted in the database for sensitive fields, and the export zips are short-lived.

### Filesystem deployments

When `STORAGE_BACKEND=filesystem`, exports live at `/app/data/exports/{user_id}/{job_id}.zip`. Same cleanup worker handles pruning. No CDN concerns since bytes never leave the box.

### Re-importing an archive, images and all

The export-with-images zip carries both `export.json` and the image bytes under `images/`, and the archive importer (`source=sheaf_archive`) restores both. Every image key the JSON actually references is re-uploaded as the importing account's own file through the same pipeline a hand upload goes through (MIME sniff, Pillow re-encode with the dimension cap and EXIF strip, storage-quota check), under a fresh key namespaced to that account, and the references in members, journals and revisions are rewritten to point at it. So a zip taken off one instance restores with its avatars and bio images intact on another, including across storage backends, because the bytes travel inside the file rather than as keys into somebody else's bucket.

Two consequences worth knowing as an operator:

- The plain JSON import (`source=sheaf_file`) has nothing to restore from, so it strips internal image references rather than leaving them pointing at keys that do not exist locally. A user who wants their images back needs the zip, not the sync JSON.
- An archive import is the most expensive thing the import runner does: one normalisation pass per referenced image. `MAX_IMPORT_RESTORED_IMAGES` (see [Image uploads](#image-uploads)) bounds how many a single job will restore, and the account's storage quota bounds the bytes. The member cap is checked before any blob is written, blobs written by a job that then fails are deleted, and uploads that no surviving row ended up referencing are discarded (the avatar of a member the dedup pass skipped, say), so a repeated import does not quietly eat quota.

---

## Imports

Every import runs as a background job: the upload is stored, a row goes in `import_jobs`, and an in-process runner claims it. The runner is woken by a Postgres `NOTIFY` on enqueue, so the poll interval is a safety net rather than the mechanism. Under [leader election](#multi-instance-deploys) exactly one replica runs it.

```env
IMPORT_RUNNER_ENABLED=true          # whether this process runs the import loop
IMPORT_RUNNER_INTERVAL_SECONDS=5    # poll fallback; NOTIFY does the real waking
IMPORT_JOB_RETENTION_DAYS=30        # how long the finished job report is kept
IMPORT_STALE_RUNNING_MINUTES=15     # a RUNNING job idle this long is reclaimed
```

The uploaded file and any credential (a PluralKit token, a Prism passphrase) are wiped when the job finalises, independent of how long the report row lives. A job whose worker died is reset to pending by the reclaim sweep, and parked as failed after three stalled attempts rather than looping forever.

Per-entity row caps bound how much of one thing a single job will process. These are parse-bomb and resource guards, not per-account product limits, and `0` disables one:

```env
IMPORT_MAX_FRONTS=100000
IMPORT_MAX_MESSAGES=100000
IMPORT_MAX_REVISIONS=100000
IMPORT_MAX_MEMBER_RELATIONSHIPS=100000
IMPORT_MAX_GROUP_RELATIONSHIPS=100000
IMPORT_MAX_JOURNAL_ENTRIES=50000
IMPORT_MAX_POLLS=10000
IMPORT_MAX_GROUPS=10000
IMPORT_MAX_TAGS=10000
IMPORT_MAX_CUSTOM_FIELDS=10000
IMPORT_MAX_RELATIONSHIP_TYPES=10000
```

There is no `IMPORT_MAX_MEMBERS`: the member ceiling is the tier setting (`MEMBER_LIMIT_*`, see [Member limits](#member-limits)), checked before anything is written. The preview warns about a cap before the user commits, and the message tells them to split the file or ask you to raise it, so expect that request.

Uploads are capped at 100 MB. `MAX_IMPORT_RESTORED_IMAGES` bounds image restores from a with-images archive; see [Image uploads](#image-uploads).

---

## API keys

Users can create named, scoped API keys from Settings → API Keys. These allow programmatic access without sharing session credentials.

Available scopes: `system:read/write`, `members:read/write/delete`, `fronts:read/write/delete`, `groups:read/write/delete`, `tags:read/write/delete`, `fields:read/write/delete`, `export:read`.

Admin users can additionally create `admin:read` / `admin:write` keys for scripted admin operations.

**Scope rules:**
- `resource:write` implies `resource:read`
- `resource:delete` implies `resource:read`
- `resource:write` does **not** imply `resource:delete` — delete is always explicit

---

## Mode: selfhosted vs saas

```env
SHEAF_MODE=selfhosted   # default
# SHEAF_MODE=saas
```

| Feature | selfhosted | saas |
|---------|-----------|------|
| Insecure defaults | warning | **refuses to start** |
| Tier a new signup lands on | `selfhosted` | `free` |
| `WEBHOOK_ALLOWED_PRIVATE_CIDRS` | honoured | ignored entirely |
| Never-verified-account cleanup job | off | on (when `EMAIL_VERIFICATION=required`) |

In `saas` mode, Sheaf will refuse to start if `JWT_SECRET_KEY` or `DATABASE_URL` contain default values.

The per-tier limits elsewhere in this guide (member count, storage quota, revision retention, poll caps, stream connections) are enforced by *tier*, not by mode. What the mode actually decides is which tier a new account starts on: `selfhosted` mode signs people up on the `selfhosted` tier, whose limits default to unlimited, which is why a self-host behaves as though the limits aren't there. Set a `*_SELFHOSTED` limit to a non-zero value and it is enforced on your own instance too.

### Front history retention

Ageing out old closed fronts is a per-system, user-opt-in privacy control (Settings -> Safety -> Fronting History Retention), not a tier limit and not a mode gate. It is off for every system until its owner turns it on, and the sweep is a no-op for systems that have not. There is no operator setting that prunes anyone's front history, on either mode.

Two operator knobs exist around it:

```env
FRONT_RETENTION_CHECK_INTERVAL_HOURS=24  # how often the sweep runs
FRONT_RETENTION_IMPORT_GRACE_DAYS=14     # newly imported fronts are exempt this long
```

The import grace is deliberately not a per-system setting: a freshly imported history is never aged out until the rows have actually lived in the database that long, so restoring an archive onto a system with a short retention window does not delete it before the owner has had a chance to look at it or raise the window. The import preview warns when this is about to be relevant.

The sweep is registered as a data-deleting job, so `DESTRUCTIVE_JOBS_ENABLED=false` freezes it along with the rest (see [Background jobs](#background-jobs)).

---

## Revision history retention

Member bios and journal entries capture a revision on every edit. The rolling sweep keeps the newest N revisions per target and trims anything older than M days. Both caps apply per-tier (0 = unlimited):

```env
JOURNAL_MAX_REVISIONS_FREE=10
JOURNAL_MAX_REVISIONS_PLUS=100
JOURNAL_MAX_REVISIONS_SELFHOSTED=0
JOURNAL_MAX_REVISION_DAYS_FREE=30
JOURNAL_MAX_REVISION_DAYS_PLUS=365
JOURNAL_MAX_REVISION_DAYS_SELFHOSTED=0

# How often the sweep runs.
JOURNAL_GC_INTERVAL_HOURS=6

# Notice period before a tier downgrade actually trims older revisions.
TIER_DOWNGRADE_GRACE_DAYS=14
```

Per-system overrides (Settings -> Safety -> Revision retention) can lower the cap below the tier max but never raise it. Reductions made while System Safety is active are deferred through the grace flow before applying.

### Pinned revisions

Pinned revisions are exempt from the rolling sweep, so they form a separate per-target storage budget. The cap applies per journal entry / per member bio (0 = unlimited):

```env
PINNED_REVISION_MAX_PER_TARGET_FREE=3
PINNED_REVISION_MAX_PER_TARGET_PLUS=5
PINNED_REVISION_MAX_PER_TARGET_SELFHOSTED=10
```

The `auto_pin_first_revision` toggle (per-system, default on) auto-pins the first captured revision so casual users get baseline protection against history-spam eviction without UI discovery. The `applies_to_revisions` Safety toggle gates whether unpin requires re-auth + grace.

---

## System Safety

Optional grace + re-auth on destructive actions: member/group/tag/field/front/journal/image/reminder/poll/message/relationship-type deletes, notification channel deletes and watcher revokes, plus revision unpin. Deleting a relationship type cascades every member and group edge drawn with it, which is why it has a category of its own. Configured per-system in Settings -> Safety, no env vars: each system picks its own grace period (0 disables), auth tier (none / password / TOTP / both), and which categories the policy applies to.

Tightening (longer grace, stronger auth tier, enabling more categories) takes effect immediately. Loosening (shorter grace, weaker auth, disabling categories, lowering revision caps, disabling auto-pin) requires re-auth and is deferred behind the current grace period as a `SafetyChangeRequest` the user can cancel before it finalizes.

Pending destructive actions and pending safety changes are visible in Settings -> Safety. Both can be cancelled before `finalize_after`.

---

## Member limits

Per-tier member limits (0 = unlimited). Enforced by tier on every deployment, not gated on `SHEAF_MODE`: a self-host looks unlimited only because new accounts there land on the `selfhosted` tier, whose default is 0. Set `MEMBER_LIMIT_SELFHOSTED` to a real number and it applies. The same cap is checked on the normal create path and on every importer, so an import cannot get around it.

```env
MEMBER_LIMIT_FREE=512
MEMBER_LIMIT_PLUS=0       # unlimited
MEMBER_LIMIT_SELFHOSTED=0 # unlimited
```

Individual users can have their limit overridden via `PATCH /v1/admin/users/{id}`.

---

## Account deletion

Users can request account deletion from Settings. Deletion has a configurable grace period during which the user can cancel:

```env
# Days between request and actual deletion (default: 7)
ACCOUNT_DELETION_GRACE_DAYS=7

# Days-before-deletion to send reminder emails (default: 5,3,1)
# Only used when EMAIL_BACKEND != none
ACCOUNT_DELETION_REMINDER_DAYS=5,3,1
```

When the grace period expires, the background job runner deletes the account and all associated data (systems, members, fronts, files, sessions, API keys).

---

## Rate limiting

Global per-IP rate limiting is enabled by default:

```env
RATE_LIMIT_ENABLED=true
RATE_LIMIT_GLOBAL_PER_IP=600   # max requests per window
RATE_LIMIT_GLOBAL_WINDOW=60    # window in seconds
```

Three other limits are worth knowing about, because they are the ones people trip over rather than the global backstop:

```env
LOGIN_MAX_FAILURES=10                    # failed logins before the account is locked
LOGIN_LOCKOUT_MINUTES=15                 # how long the lockout lasts
WRITE_RATE_PER_USER_PER_MIN=60           # per-account write budget
READ_RATE_PER_USER_PER_MIN=300           # per-account read budget (every authenticated GET)
FRONT_SWITCH_RATE_PER_SYSTEM_PER_MIN=20  # switches/min, with a burst allowance
FRONT_SWITCH_RATE_BURST=10
MAX_REQUEST_BODY_SIZE_MB=110             # rejected before the body is read
```

The lockout is per account and time-based, so it is a brute-force speed bump rather than something an attacker can use to lock a user out permanently by guessing at them. The write, read and front-switch limits are database protection rather than product limits: a system that genuinely switches more than twenty times a minute is unusual, but raise them rather than telling such a user they are wrong. All three are per account, not per IP, so several people behind one carrier or campus address do not share a budget, and one looping client is capped whichever addresses it comes from.

### In-flight requests per account

Separate from the per-minute budgets, and the one that actually protects the database: a cap on how many of one account's requests can be in flight at the same time.

```env
ACCOUNT_CONCURRENCY_LIMIT=6             # requests in flight per account; 0 disables
ACCOUNT_CONCURRENCY_WAIT_SECONDS=10     # how long a request waits for a slot before a 429
DB_POOL_TIMEOUT=5                       # how long a request waits for a DB connection before a 503
```

A client that opens a screen by firing one request per group, all at once, can check out every pooled database connection in a single second, and from then on everyone else's requests queue behind it. A per-minute limit cannot see that: the burst is over before the minute is. The cap can. A request past the limit waits for a slot (holding no connection) rather than failing, so the client still gets everything it asked for, in batches, and other accounts keep their share of the pool. Only a request that waits the full allowance is refused, with a 429 and `Retry-After`. Streaming responses (the live front stream) release their slot as soon as the response starts, so an open stream does not count against the cap for its lifetime.

The cap is per process. With `WEB_CONCURRENCY` above one, the effective ceiling per account is the limit multiplied by the worker count, which is still a bound. Size it against your pool: with the default pool of 30 connections per worker, six in flight per account leaves room for several busy accounts at once. `DB_POOL_TIMEOUT` is the backstop behind the backstop: if the pool is dry anyway, a request gives up after this many seconds with a 503 rather than hanging.

### Per-user hit history

When a rate-limit check blocks a request that can be attributed to a logged-in account, the hit (bucket, route, timestamp, IP) is recorded to a short-lived Redis list so an admin can see what that account has tripped recently (Admin -> Users -> Explain account). This is triage data, not analytics: it only records *blocked* checks, it is bounded per user, and it ages out on its own. Nothing is written to Postgres.

```env
RATE_LIMIT_HISTORY_ENABLED=true
RATE_LIMIT_HISTORY_HOURS=48          # retention window
RATE_LIMIT_HISTORY_MAX_ENTRIES=200   # cap per user
```

Set `RATE_LIMIT_HISTORY_ENABLED=false` to record nothing new; anything recorded before the switch remains visible until its retention TTL lapses. Anonymous traffic (failed logins from logged-out clients, the global per-IP backstop) is not attributable to an account and is never recorded *here* - the Prometheus metrics cover it in aggregate, and the security-event log below records failed logins (with IP) durably for abuse investigation.

### Security-event log

The auth funnel - logins (success and every failure reason), registrations, password-reset requests/completions, and self-service password changes - is recorded to an append-only `security_events` table in Postgres, each row carrying the originating client IP and user-agent. Unlike the per-user hit history above, this captures anonymous failures too: a failed login against a non-existent account is recorded with no account link, and the attempted address is never stored. That is what lets an operator spot credential stuffing and account-takeover attempts the per-account lockout and aggregate metrics miss.

Three admin endpoints read it: `POST /v1/admin/security/ip-lookup` (everything seen from an exact IP or CIDR subnet), `GET /v1/admin/security/stuffing` (top failing IPs in a window, ranked by how many distinct accounts each targeted), and `POST /v1/admin/users/{id}/security-events` (one account's auth timeline). The two per-target reads require a reason and write an admin audit row. Admin audit rows themselves now also record the acting admin's IP and user-agent, so an admin action from an unexpected origin is visible.

IP addresses are personal data, so rows age out automatically rather than accumulating:

```env
SECURITY_EVENT_RETENTION_DAYS=30   # delete security-event rows older than this
```

If you run a public instance, this is new processing of personal data (client IPs tied to authentication events): make sure your privacy policy covers logging IP and device information for security and abuse prevention, and states the retention period.

### Trusted proxies

When Sheaf sits behind a reverse proxy, the connecting IP is the proxy, not the client. Set `TRUSTED_PROXIES` to trust `X-Forwarded-For` headers from specific IPs:

```env
# Comma-separated IPs and/or CIDR ranges
TRUSTED_PROXIES=127.0.0.1

# Example for docker-compose where the reverse proxy is another container on
# an auto-assigned bridge network (IP varies across `compose up`):
# TRUSTED_PROXIES=127.0.0.1,172.16.0.0/12
```

If empty (default), `X-Forwarded-For` is never read — the direct connecting IP is used. This is safe but means all users behind the proxy share one rate-limit bucket.

Entries accept either a literal IP (`127.0.0.1`, `::1`) or a CIDR range (`172.16.0.0/12`). Invalid entries fail fast at startup rather than silently disabling XFF.

How the header is read: proxies append the peer they saw to whatever the client sent, so the left side of the chain is client-controlled. Sheaf walks `X-Forwarded-For` right to left and uses the first entry that is not itself listed in `TRUSTED_PROXIES` - the first hop the client could not have forged. Two consequences for multi-hop setups:

- List every proxy tier in `TRUSTED_PROXIES` (your edge LB and your local nginx, for example). An intermediate hop that is not listed will be treated as the client.
- A malformed entry in the chain, or a chain consisting only of trusted proxies, falls back to the direct connecting IP.

### Cross-origin request protection (CSRF)

Mutating requests that carry a Sheaf auth cookie and a browser `Origin` header must originate from the host the request was sent to (or `SHEAF_BASE_URL`). Requests without an `Origin` header (curl, scripts, the mobile apps) and pure bearer-token requests are never checked, so API consumers are unaffected.

Single-origin deployments (the normal case) need no configuration. If you legitimately serve the app from more than one origin, list the extras:

```env
# Comma-separated. Scheme optional; the host[:port] is what is compared.
CSRF_TRUSTED_ORIGINS=https://alt.example.net
```

---

## Shield mode (cf-shield)

Off by default, and only useful if you run a **break-glass CDN posture**: normally serving your origin directly, with a CDN you put in front of it only while you are under attack. If you always use a CDN, or never do, there is nothing here to flip and you should leave this alone.

```env
SHIELD_MODE_ENABLED=false
SHIELD_MODE_WEBHOOK_SECRET=      # required when enabled; openssl rand -hex 32
```

Enabling it without the secret refuses to start.

What it does on the Sheaf side, and this is the whole of it:

- `POST /v1/internal/shield-mode/state` with `{"active": true|false}` flips a Redis-held flag. The request is authenticated by an HMAC-SHA-256 of the raw body in `X-Sheaf-Signature`; a bad or missing signature is the same generic 401. With the feature off the route 404s, so nothing advertises that it exists.
- On the **up** edge only, every account that has ticked "refuse CDN proxying" has all its sessions killed. That preference lives on the user (Settings -> Account) and the card is hidden entirely on instances where the feature is off.
- `GET /v1/shield-mode/status` is unauthenticated and drives a banner telling everyone that traffic is currently going via the CDN.
- Going back down flips the flag. Nothing is restored; users just sign in again.

**Be clear with yourself about what enforces the promise.** Sheaf does not block those users' logins, change any rate limit, or gate any endpoint on shield state. What actually keeps an opted-out user's traffic off the CDN is *you* closing the direct path to the origin while the CDN is in front of it, which is an infrastructure action, not something the app does. Sheaf's contribution is dropping those users' sessions so they are not silently proxied mid-session, and telling everybody that the posture has changed.

The webhook contract is provider-agnostic: anything that can compute the HMAC can drive it. A reference implementation of the other end, the one Sheaf's own hosted instance runs, is in [`selfhost-utils/cf-shield/`](../selfhost-utils/cf-shield/) with its own README, including the two functions to replace if you are not on AWS security groups. The metrics are in [METRICS.md](METRICS.md).

---

## Background jobs

A single job runner wakes on a timer and runs the scheduled sweeps: account deletions and their reminder emails, orphaned-file cleanup, the sweep for leftover import uploads, the front-retention and revision-retention sweeps, poll purges, un-suspends, export builds and their cleanup, repeated reminders, stale-job recovery, provider email events, and the log/event retention sweeps below. Under [leader election](#multi-instance-deploys) exactly one replica runs them.

```env
JOB_CHECK_INTERVAL_MINUTES=15    # how often the runner wakes
JOB_LOG_RETENTION_DAYS=30        # how long per-run job logs are kept
```

### The kill switch

```env
DESTRUCTIVE_JOBS_ENABLED=true    # set false to halt ALL data-deleting jobs at once
```

This is the lever to reach for when you suspect a retention bug is eating data and you want everything to stop while you look, instead of zeroing each job's interval one at a time. It freezes every job that deletes user data: account deletions, orphaned files, front retention, revision trimming, poll purges, activity-event and job-log cleanup, unverified-account cleanup. Non-deleting jobs and operational sweeps carry on, and an admin who tries to trigger a frozen job by hand from the dashboard is told it is frozen rather than getting a silent no-op.

Note that it is env-only, like every other setting here: flipping it takes an app restart. There is no runtime toggle in the admin UI, so plan on a restart being part of your incident response rather than discovering that at the worst moment.

One deliberate exception: the security-event (IP) cleanup is **not** gated by it, because that sweep is what enforces the IP retention window and a blanket incident pause must not leave addresses sitting past their promised lifetime. It has its own switch:

```env
SECURITY_EVENT_CLEANUP_ENABLED=true   # only set false for a specific, considered reason
```

### Retention windows enforced by jobs

```env
SECURITY_EVENT_RETENTION_DAYS=30      # IP-bearing auth events
ACTIVITY_EVENT_RETENTION_DAYS=365     # the user's own account activity log
NOTIFICATION_OUTBOX_RETENTION_DAYS=30
IMPORT_JOB_RETENTION_DAYS=30
JOB_LOG_RETENTION_DAYS=30
UNVERIFIED_ACCOUNT_CLEANUP_DAYS=7     # only runs in saas mode with verification required
```

### Account activity log

`GET /v1/account/activity` gives each user a record of consequential things that happened to their account: password change, email change, TOTP enable/disable, recovery-code regeneration, API key created or revoked, session or trusted-device revoked, account deletion scheduled or cancelled, data export requested, plus automated entries for a completed import, a ready export, and a retention prune. Surfaced at Settings -> Account.

It deliberately holds **no IP, no user agent, and no member content**, which is why its window can be a year where the security-event log's is 30 days. The email-change entry stores a redacted address rather than the address itself, because this table is not encrypted and ends up in your database dumps. It is append-only: there is no endpoint that edits or deletes a row, and the only thing that removes one is the retention sweep. API keys cannot read it; it takes a session or a JWT.

It is not the same thing as the security-event log (operator-facing, IP-bearing, [below](#security-event-log)) or the admin audit log (admin actions on a user, shown to that user separately).

---

## Performance tuning

Two work classes run in bounded worker-thread pools so a burst cannot stall request handling or exhaust memory. The defaults suit a 2 vCPU / 4GB box; raise them on bigger hardware if logins or image-heavy imports queue up:

```env
PASSWORD_HASH_CONCURRENCY=4    # concurrent Argon2 hashes (~64MB RAM each)
IMAGE_NORMALIZE_CONCURRENCY=4  # concurrent image decodes (up to ~100MB each)
```

---

## Metrics

Sheaf exposes a Prometheus-compatible `/metrics` endpoint covering HTTP RED, the auth funnel, rate-limit hits, notification dispatch, email send, job runner, imports/exports, System Safety, cf-shield events, and core data-shape gauges. Defaults bind a separate listener on `127.0.0.1:8090` with no auth - safe for single-node deploys scraped over loopback or a private network, NOT safe to forward through your edge without flipping `METRICS_AUTH=token`.

Full catalog, cardinality rules, multi-worker setup, and scrape-config examples live in [METRICS.md](METRICS.md).

A second, opt-in tier (`METRICS_EXTENDED=true`) adds the metrics whose answers need more series or short-lived per-account state, starting with active accounts by client version. Every metric in it is named `sheaf_ext_*` so a pipeline can route or drop the lot with one regex, per-account state is folded under a day-salted token that cannot be joined across days, and nothing in it outlives 48 hours. Off by default; details in the same document.

---

## External images

By default, member bios and descriptions can reference external image URLs, and avatars can be set to an arbitrary HTTPS URL. To restrict images to only hosted uploads:

```env
ALLOW_EXTERNAL_IMAGES=false
```

When disabled:
- External `![image](https://…)` embeds are stripped from bios/descriptions on save.
- External avatar URLs are dropped to null on save.
- Importers drop external avatar links carried in other apps' exports (with a warning on the import report), so an import can't bypass the policy.
- The frontend hides the "External URL" option in the image picker and the link-icon button in the avatar picker.
- A CSP `img-src` directive blocks the browser from loading any non-hosted image as defense in depth.

Regardless of this setting, avatar URLs accepted from imports must be plain `http(s)` - other schemes are dropped.

This setting governs the authenticated app. It has no bearing on public profiles and share links, where an external image is never served at all: the visitor has no account and consented to nothing, so their browser is not made to fetch from a host the profile's owner chose. Bio embeds arrive as a placeholder the page renders as an "external image" label, and an external avatar arrives as null, so the member's initials show instead. Uploaded images use an expiring same-origin public-media route.

The toggle does not retroactively scrub existing content — it only governs new writes. CSP blocks old references at render time.

---

## Image uploads

By default, any authenticated user can upload avatars and bio images. To disable uploads globally (e.g. for a public test instance without a ToS):

```env
ALLOW_IMAGE_UPLOADS=false
```

When disabled:
- Regular users see no upload button/tab in the UI and get HTTP 403 from `POST /v1/files/upload`.
- Admins can upload regardless.
- Any individual user can be allowlisted from the admin users page (**Uploads** column) or via `PATCH /v1/admin/users/{id}` with `{"can_upload_images": true}`. External image URLs are governed separately by `ALLOW_EXTERNAL_IMAGES`.

To keep avatar uploads on but block bio-image embeds (or vice versa), use the narrower toggle:

```env
ALLOW_BIO_IMAGES=false
```

Per-purpose size caps override `MAX_UPLOAD_SIZE_MB` when set (0 = inherit):

```env
MAX_AVATAR_SIZE_MB=1
MAX_BIO_IMAGE_SIZE_MB=10
```

### Server-side normalization

Every accepted upload is decoded, dimension-capped, EXIF-stripped, and re-encoded through Pillow before it ever lands in storage. This is unconditional - there is no env var to turn it off - and it protects against three classes of issue:

- **Decompression bombs.** A small-on-disk PNG can declare 50000x50000 pixels in its header and OOM a downstream renderer. Sheaf reads the declared dimensions before decoding and rejects anything whose pixel count would exceed `MAX_ANIMATED_DECODED_BYTES` (default 100 MB).
- **Metadata leaks.** Phone photos carry GPS coordinates, camera serial numbers, and capture timestamps in EXIF. Re-encoding through a clean Pillow image drops all of it.
- **Polyglot / parser tricks.** Re-encoding canonicalises the container so anything malicious in the original bytes is normalised out.

Tuning knobs (all optional):

```env
MAX_IMAGE_DIMENSION=4096         # longest edge in px; larger gets downscaled
MAX_ANIMATED_FRAMES=100          # cap for GIF / animated WebP
MAX_ANIMATED_DECODED_BYTES=104857600  # 100 MB decompression-bomb cap
IMAGE_NORMALIZE_CONCURRENCY=4    # concurrent decodes (bounds peak memory)
MAX_IMPORT_RESTORED_IMAGES=20000 # per-import image-restore cap (archive import)
```

The last knob bounds how many images one export-with-images archive import will restore. The storage quota already bounds the restored bytes; this bounds the number of normalization passes a single job can demand, so a crafted zip full of tiny images can't monopolise the import runner. An import that hits the cap completes with a warning and strips the remaining image references. Raise it if your system genuinely has more images than the default.

PluralPort imports additionally preserve data Sheaf cannot model (other apps' `extensions` namespaces, the chat/relationships modules, non-tag taxonomy) so a Sheaf-in-the-middle round-trip is not lossy: that residual is compressed and encrypted on the system and re-emitted on the next PluralPort export. Its size is bounded by:

```env
PLURALPORT_MAX_PRESERVED_MB=8    # max preserved unsupported-data per system; 0 = unlimited
```

Measured on the raw (pre-compression) JSON. A file whose unsupported data exceeds this has its residual dropped with a warning rather than stored unbounded. `0` disables the cap (unlimited), matching the storage-quota convention. The setting was named `OPENPLURAL_MAX_PRESERVED_MB` before the format's rename from OpenPlural to PluralPort; the old env var name is still accepted (the new one wins if both are set). See `docs/PLURALPORT.md` for what gets preserved.

### Animated avatars

Animated GIF / animated WebP uploads are **flattened to their first frame by default**, regardless of how they were uploaded. To allow animation:

```env
ALLOW_ANIMATED_UPLOADS=true
```

The master switch alone is not enough - eligibility is also per-user. You can either grant it to a specific account from the admin users page (or via `PATCH /v1/admin/users/{id}` with `{"can_upload_animated_images": true}`), or - in a future release - by tier. Admins always bypass the per-user check when the master switch is on. With the master switch off, even admins get flattened uploads.

This split keeps the door open for "animated avatars as a premium feature" without code changes: SaaS deployments flip `ALLOW_ANIMATED_UPLOADS=true` and let the tier rule gate things; self-hosters who don't care just leave it off (today's behaviour) or turn it on for everyone via per-user grants.

---

## Public test / demo instance mode

For a public instance that periodically wipes itself (useful for try-before-you-host demos), Sheaf ships an optional `sheaf_dev` package that registers a scheduled wipe job and a permanent warning banner. It is **excluded from the default image** so production builds physically cannot run it.

### 1. Get the devtools image

CI publishes a separate variant built with `INCLUDE_DEV_TOOLS=true`:

```
ghcr.io/sheaf-project/sheaf-devtools:head      # tip of main
ghcr.io/sheaf-project/sheaf-devtools:X.Y.Z     # pinned release (no leading "v")
ghcr.io/sheaf-project/sheaf-devtools:latest    # latest release
```

Point your compose file at it, e.g.:

```yaml
services:
  app:
    image: ghcr.io/sheaf-project/sheaf-devtools:head
    # (omit the `build:` block)
```

Or build it yourself:

```bash
INCLUDE_DEV_TOOLS=true docker compose build app
```

### 2. Enable the wipe job

```env
DEMO_WIPE_ENABLED=true
DEMO_WIPE_INTERVAL_HOURS=24   # optional; default 24
```

When enabled, every N hours the job deletes all non-admin users along with their systems, members, fronts, uploaded files, sessions, etc. Admins are preserved. The job runner wakes every `JOB_CHECK_INTERVAL_MINUTES` (default 15), so the actual first fire may be up to that much after the interval elapses.

`SHEAF_MODE=saas` acts as a hard safety belt — the wipe job refuses to register even if `sheaf_dev` is installed and `DEMO_WIPE_ENABLED=true`.

### 3. The banner

When `sheaf_dev` is installed, a non-dismissible `ServerAnnouncement` titled **"Development Instance"** is created on first startup and shown site-wide. There is no env var — the banner is tied to the package being present. To remove it, rebuild without `INCLUDE_DEV_TOOLS=true` (and delete the row from the `server_announcements` table if it's already in your DB).

### Recommended companion settings

For a public demo you almost certainly also want:

```env
ALLOW_IMAGE_UPLOADS=false     # otherwise it's free image hosting between wipes
REGISTRATION_MODE=open        # or invite, depending on what you want to demo
EMAIL_VERIFICATION=off        # users come and go, verification loops add friction
```

---

## Support page

The in-app Support page (Support in the sidebar) has two parts. The lower half is static - it links to the Sheaf project's issue tracker and security policy, the same on every instance. The upper half is yours: an operator contact card populated from these optional env vars.

```env
SUPPORT_EMAIL=support@example.com      # mailto link
SUPPORT_URL=https://help.example.com   # your support site / help desk
SUPPORT_NOTE=Hours: Mon-Fri 9-5 UTC.   # free-text note shown above the links
STATUS_URL=https://status.example.com  # your status / uptime page
CUSTOM_SUPPORT_TEXT_FILE=/etc/sheaf/support.md  # markdown file, see below
```

The first four are independent and optional. The operator card is hidden entirely if you set none of them, so a bare self-host shows only the project section. `SUPPORT_NOTE` is plain text rather than markdown, and like `PUBLIC_ABUSE_CONTACT` it takes `\n` for a line break regardless of how your env is loaded. `STATUS_URL` lives here (rather than in the static project section) because a self-hosted instance's status page is the operator's, not the project's.

`CUSTOM_SUPPORT_TEXT_FILE` points at a file of your own freeform text (FAQ, onboarding notes, house rules, whatever) shown in its own card on the Support page. Basic markdown is supported - headings, lists, links, emphasis. Any HTML in the file is stripped server-side when it's loaded, so the API never emits raw tags and nothing relies on the browser to sanitise; write markdown, not HTML. Unlike the env vars above, this file is re-read whenever its modification time or size changes, so you can edit it without restarting. Content is capped at 20,000 characters. A path that can't be read logs a warning at startup and the card is simply omitted.

Being a markdown file, it follows ordinary markdown rules, which is the one place it differs from `PUBLIC_ABUSE_CONTACT`: a single line break inside a paragraph is whitespace, not a line break, so separate paragraphs need a blank line between them and a list needs list syntax. That is deliberate. It is a file you can open in an editor and preview, where markdown semantics are what you would expect, whereas the abuse contact is one env var typed blind and its line breaks are its layout. No escape decoding here either: a file holds real newlines already, so write them rather than `\n`.

The env vars are surfaced read-only via `GET /v1/auth/config`, alongside `TERMS_URL` / `PRIVACY_URL`; like those, they're read at startup and changing them needs a restart (the custom-text file is the exception noted above).

---

## Public profiles and share links

Sharing is **off by default** and is the one feature that gives your instance an anonymous surface, so it is opt-in per deployment:

```env
PUBLIC_PROFILES_ENABLED=false   # default
SHARE_VIEWS_MAX=100             # curated views per system
SHARE_GRANTS_MAX=100            # live grants per system (revoked ones don't count)
```

With it off, the whole surface is absent: the anonymous endpoints return nothing, no grant can be created, and the server refuses any attempt to set a member, group, field, relationship or system to Public. The web app greys Public out with an explanation rather than offering a choice that cannot work.

With it on, a user builds a *view* (a curated pick of members, custom fields, groups and relationships) and points a *grant* at it: either a public profile at `/p/<system id>`, or an opaque share link at `/s/<token>`. Read the feature summary in [the changelog](../CHANGELOG.md) for what users can do with it; what follows is only what you as the operator have to decide.

### Before you turn it on

- **Set `PUBLIC_ABUSE_CONTACT`** (next section). It is the only route a visitor has to tell you something is wrong with a page you host, and the app logs an informational nudge at startup if sharing is on without it.
- **Send `X-Robots-Tag: noindex` for `/p/` and `/s/`.** The pages carry an in-document `noindex` and ask the browser for no referrer, and the all-in-one image's bundled Caddy adds the header. If you run your own reverse proxy, add it there too; the meta tag alone is weaker.
- **Keep share-link tokens out of your access logs.** The token in `/s/<token>` is the credential. If your proxy logs full request paths, your logs are a list of working share links. Strip the path, or do not log those two prefixes. Same for the public-media access tokens on image URLs.
- **Do not put a shared cache in front of `/s/`.** Those responses are already marked private so a well-behaved CDN or corporate proxy will not store them, but a cache you have configured to ignore that would hand one visitor's page to anyone else holding the URL.

### Taking a system's public surface down

Two admin actions, both audited:

- `POST /v1/admin/systems/{system_id}/share-grants/revoke-all` revokes every grant on one system and latches `publishing_blocked`, which refuses new grants and refuses raising the system back to public. Revocation is deliberate rather than a quiet suspension: the owner sees their grants marked revoked in their own Sharing screen, so they find out their page was taken down rather than debugging a mystery 404. It does not touch their views, curation, or member privacy levels, and they can still take *more* down while blocked.
- `POST /v1/admin/systems/{system_id}/publishing/unblock` lifts the latch.

Both need `admin:write` and a stated reason, and both are idempotent, writing an audit row even when there was nothing published.

Separately, and with no operator involvement: a system whose privacy is set to anything other than public serves nothing, and an account that is suspended, banned, or scheduled for deletion serves nothing for as long as that lasts. Every one of those cases returns the same "not found" a never-published page gives.

---

## Abuse and DMCA contact

The Support page above is for people with an account. Public profiles and share links are the only pages someone without one can reach, so if you serve them, set `PUBLIC_ABUSE_CONTACT`: it is the only route a visitor has to tell you something is wrong with a page you host.

```env
PUBLIC_ABUSE_CONTACT="Report abuse: abuse@example.net\nDMCA agent: Jane Doe, 1 Example St, Exampleton\nPhone: +1 555 0100"
```

The value is markdown you write, shown to anonymous visitors behind an "Abuse / DMCA" item in the public profile footer, next to "Powered by Sheaf". Nothing is submitted or stored: it renders your text and gets out of the way, so what to put in it is up to you. At minimum, some way to reach a person - an email address, a chat contact, a link to a form you run elsewhere. Operators subject to the DMCA (broadly, anyone hosting in the US or serving US users who wants the safe harbour) should include their designated agent's details here as well: name, address, phone, email. Registering that agent with the Copyright Office is a separate step this setting does not do for you; check what your jurisdiction actually requires rather than taking a config comment's word for it.

Multi-line values work everywhere: write `\n` where you want a line break (and `\t` for a tab, `\\n` if you ever want the two characters themselves) and Sheaf decodes it at startup, whether your env came from a `.env`, a stack manager's environment box, or `docker run -e`. If your loader already turns `\n` into a real newline, that is fine too - the value arrives with nothing left to decode. Single line breaks are rendered as line breaks, so an address block stays an address block. Otherwise it renders through the same pipeline as a public bio: markdown, no HTML, no external images, and `mailto:` and `https:` links stay clickable. Empty (the default) means no footer item at all and nothing rendered. It is read at startup, so changes need a restart, and it is served in the public `GET /v1/auth/config` payload - treat it as information you are publishing, and put a role address in it rather than someone's personal one.

---

## Frontend

The Sheaf web frontend is a React SPA built with Vite. The Docker Compose setup serves the backend API only - you build and serve the frontend separately, either from a local build (below) or from the prebuilt image.

CI publishes a prebuilt frontend image, `ghcr.io/sheaf-project/sheaf-web` (nginx serving the static bundle; see [Updating Sheaf](#updating-sheaf) for the tag scheme). It saves the local `npm` build, but it is static-only: you still need the reverse proxy described below to route `/v1` to the backend and to add the SPA security headers. Build it yourself instead when you want to serve the bundle straight from your own nginx/Caddy.

### Building

```bash
cd web
npm install
npm run build
```

This produces a static build in `web/dist/`.

### Serving in production

Serve the `web/dist/` directory with any static file server (nginx, Caddy, etc.). Configure your reverse proxy to route API calls to the backend and everything else to the SPA:

**Caddy example:**
```
sheaf.example.com {
    # Realtime SSE stream: forward each event immediately. Must precede
    # /v1/* since it also matches that path. If you add `encode`, exclude
    # this route from it - compressing a live stream re-buffers it.
    handle /v1/fronts/stream {
        reverse_proxy localhost:8000 {
            flush_interval -1
        }
    }
    handle /v1/* {
        reverse_proxy localhost:8000
    }
    # RFC 9116 security.txt is served by the backend. Matched by exact path, not
    # as /.well-known/*, so Caddy keeps handling /.well-known/acme-challenge/*
    # for certificate issuance. Without these two lines the request falls through
    # to the SPA below and a researcher gets index.html.
    handle /.well-known/security.txt {
        reverse_proxy localhost:8000
    }
    handle /security.txt {
        reverse_proxy localhost:8000
    }
    # App-to-site association documents for native passkey clients (see
    # Passkeys below). Same exact-path rule, same reason. Both 404 from the
    # backend until PASSKEY_ANDROID_APPS / PASSKEY_IOS_APPS are set.
    handle /.well-known/assetlinks.json {
        reverse_proxy localhost:8000
    }
    handle /.well-known/apple-app-site-association {
        reverse_proxy localhost:8000
    }
    # Link-unfurl crawlers on a public profile (/p/) or share link (/s/) get a
    # small server-rendered document carrying that URL's Open Graph tags; every
    # other request falls through to the SPA unchanged. Crawlers do not run
    # JavaScript, so without this they only ever see the static shell's tags -
    # one generic card for every URL on the instance. Whether a given profile
    # unfurls with its name and avatar or with a generic card is the owner's
    # per-view setting; an unlisted /s/ link is always generic.
    #
    # Matching on User-Agent (rather than sending all of /p/ and /s/ to the
    # backend) fails safe in three ways: a crawler this list misses gets the
    # generic static card, real visitors never touch the preview code, and a
    # backend outage does not take profile pages down. These responses carry
    # their own headers from the backend, so they do not need the @profiles set
    # below.
    @preview {
        path /p/* /s/*
        header_regexp User-Agent (?i)(discordbot|facebookexternalhit|facebot|twitterbot|slackbot|telegrambot|whatsapp|linkedinbot|skypeuripreview|redditbot|mastodon|bluesky|cardyb|synapse|iframely|embedly|vkshare|pinterest|applebot|googlebot|bingbot|duckduckbot|qwantify|tumblr|flipboard|snapchat|viber|nuzzel|opengraph|metauri)
    }
    handle @preview {
        reverse_proxy localhost:8000
    }
    handle {
        root * /path/to/web/dist
        try_files {path} /index.html
        file_server
        # Sheaf only sets security headers on its own /v1/* responses;
        # the SPA document is served by Caddy and needs them here. Public
        # profiles (/p/) and share links (/s/) get their own set: noindex,
        # and an img-src with no third-party hosts in it. Keep the two
        # matchers mutually exclusive - `header` sets, so if both matched a
        # request, whichever handler Caddy ran last would win. `header` is
        # ordered before try_files, so the matchers see the original path.
        @profiles path /p/* /s/*
        @app not path /p/* /s/*
        header @app {
            X-Frame-Options "DENY"
            X-Content-Type-Options "nosniff"
            Referrer-Policy "no-referrer"
            Content-Security-Policy "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; frame-ancestors 'none'; object-src 'none'; base-uri 'self'"
        }
        header @profiles {
            X-Frame-Options "DENY"
            X-Content-Type-Options "nosniff"
            Referrer-Policy "no-referrer"
            X-Robots-Tag "noindex, nofollow"
            Content-Security-Policy "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; object-src 'none'; base-uri 'self'"
        }
    }
}
```

Caddy terminates TLS automatically and passes `X-Forwarded-Proto=https` to the backend, so Sheaf will emit `Strict-Transport-Security` on its own responses. Caddy does not add HSTS to its own static responses by default — add `header Strict-Transport-Security "max-age=31536000; includeSubDomains"` inside the site block once you're confident HTTPS is permanent.

**nginx example:**
```nginx
# Public profiles (/p/) and share links (/s/) are the only pages a crawler can
# reach; keep them out of search results. An empty value means nginx adds no
# header at all, so the rest of the app is unaffected. Goes in the http block,
# alongside the server blocks below. Key off $request_uri, not $uri: try_files
# rewrites $uri to /index.html for these SPA routes before add_header is
# evaluated, so a $uri map would never match and the header would go missing.
map $request_uri $sheaf_robots {
    default    "";
    ~^/[ps]/   "noindex, nofollow";
}

# Those same pages are the ones visitors with no account read, so their img-src
# allows no third-party host. Same map trick: one add_header, value by path.
map $request_uri $sheaf_csp {
    default    "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob: https:; frame-ancestors 'none'; object-src 'none'; base-uri 'self'";
    ~^/[ps]/   "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; object-src 'none'; base-uri 'self'";
}

# Link-unfurl crawlers. Requests for /p/ and /s/ from one of these go to the
# backend, which renders that URL's Open Graph tags; everything else gets the SPA
# as before. Crawlers do not run JavaScript, so without this they only ever see
# the static shell's tags - one generic card for every URL on the instance.
# Matching on User-Agent fails safe: an unmatched crawler gets the generic static
# card, real visitors never reach the preview code, and a backend outage does not
# take profile pages down.
map $http_user_agent $sheaf_link_unfurler {
    default 0;
    ~*(discordbot|facebookexternalhit|facebot|twitterbot|slackbot|telegrambot|whatsapp|linkedinbot|skypeuripreview|redditbot|mastodon|bluesky|cardyb|synapse|iframely|embedly|vkshare|pinterest|applebot|googlebot|bingbot|duckduckbot|qwantify|tumblr|flipboard|snapchat|viber|nuzzel|opengraph|metauri) 1;
}

# /s/{token} and its API route both carry the unlisted share-link bearer.
# /v1/public/files/ carries an owner id in the path and a live signed token
# in the query. Exclude all three from nginx access logs in both the redirect
# and TLS servers.
map $request_uri $sheaf_access_loggable {
    default                  1;
    ~^/s/                    0;
    ~^/v1/public/shared/     0;
    ~^/v1/public/files/      0;
}

# Redirect plain HTTP to HTTPS
server {
    listen 80;
    server_name sheaf.example.com;
    access_log /var/log/nginx/access.log combined if=$sheaf_access_loggable;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name sheaf.example.com;
    access_log /var/log/nginx/access.log combined if=$sheaf_access_loggable;

    # TLS — modern profile. Adjust paths to your certificates.
    ssl_certificate     /etc/letsencrypt/live/sheaf.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/sheaf.example.com/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers off;
    ssl_session_cache shared:SSL:10m;
    ssl_session_timeout 1d;

    # HSTS — only enable after you're confident HTTPS is permanent for this
    # domain. Once browsers receive this, they won't fall back to HTTP.
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains" always;

    # nginx defaults to a 1MB body cap, which 413s imports and uploads.
    # 110m fits the 100MB import limit plus multipart overhead.
    client_max_body_size 110m;

    # Realtime SSE stream (GET /v1/fronts/stream). nginx buffers proxied
    # responses by default, which stalls a live stream on connect; turn it
    # off for this endpoint. The long read timeout suits the long-lived
    # connection (the app heartbeats to keep it from idling out).
    location = /v1/fronts/stream {
        proxy_pass http://localhost:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_read_timeout 3600s;
    }

    # API
    location /v1/ {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # RFC 9116 security.txt is served by the backend. Exact paths, so
    # /.well-known/acme-challenge/ stays with whatever issues your certificates.
    location = /.well-known/security.txt {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
    location = /security.txt {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # App-to-site association documents for native passkey clients (see
    # Passkeys below). Same exact-path rule, same reason. Both 404 from the
    # backend until PASSKEY_ANDROID_APPS / PASSKEY_IOS_APPS are set.
    location = /.well-known/assetlinks.json {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
    location = /.well-known/apple-app-site-association {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # Public profiles and share links. A link-unfurl crawler is handed off to
    # @unfurl; everyone else gets the SPA with the headers below.
    #
    # The `return 418` / `error_page` pair is doing real work and is not just a
    # flourish: putting `proxy_pass` directly inside the `if` would leave this
    # location's `add_header` directives applying to the proxied response, so the
    # SPA's `default-src 'self'` CSP would land on top of the preview document's
    # own `default-src 'none'`. Browsers intersect multiple CSP headers, and the
    # intersection blocks the avatar fetch. Bouncing into a named location gives
    # the proxied response only the backend's own headers.
    location ~ ^/[ps]/ {
        error_page 418 = @unfurl;
        if ($sheaf_link_unfurler) {
            return 418;
        }
        root /path/to/web/dist;
        try_files $uri /index.html;
        add_header X-Frame-Options "DENY" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header Referrer-Policy "no-referrer" always;
        add_header Content-Security-Policy $sheaf_csp always;
        add_header X-Robots-Tag $sheaf_robots always;
    }

    location @unfurl {
        proxy_pass http://localhost:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # Frontend SPA. Sheaf only sets security headers on its own /v1/*
    # responses; the SPA document is served by nginx and needs them here.
    location / {
        root /path/to/web/dist;
        try_files $uri /index.html;
        add_header X-Frame-Options "DENY" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header Referrer-Policy "no-referrer" always;
        add_header Content-Security-Policy $sheaf_csp always;
        add_header X-Robots-Tag $sheaf_robots always;
    }
}
```

#### Updating an existing proxy for link previews, security.txt and passkey association files

The examples above gained three route groups over time. If you are running an older config, these are the changes to make; none is required for Sheaf to work, and you can make them independently.

**Link previews (`/p/` and `/s/`).** Add the User-Agent-matched route that sends link-unfurl crawlers to the backend. Without it, a crawler that fetches a profile URL gets the static SPA shell, so every Sheaf link on your instance unfurls with the same generic site card no matter what a profile owner has chosen. The per-view **Show the system name and avatar in link previews** setting on the Sharing screen has no effect until this route exists. Nothing breaks without it - the setting simply does nothing, which is the safe direction.

If you would rather not add it, you can leave it out permanently and every link keeps unfurling generically. There is no partial state to worry about: the backend decides per URL, and an unlisted `/s/` link is served a generic card whether or not the route is present.

**security.txt.** Add the two exact-path routes for `/.well-known/security.txt` and `/security.txt`. The backend has always served RFC 9116 there, but both example configs routed only `/v1/*` and `/health` to it, so the request fell through to the SPA and anyone looking for the file got the web app's `index.html` instead. Match by **exact path** rather than proxying all of `/.well-known/*`, or you will hand `/.well-known/acme-challenge/*` to the backend and break certificate issuance.

**Passkey association files.** Add the two exact-path routes for `/.well-known/assetlinks.json` and `/.well-known/apple-app-site-association`. They only matter if you want a native app to use passkeys against your instance (see [Passkeys](#passkeys-webauthn)); until you set the matching settings the backend answers 404 on both, so adding the routes early is harmless. Same exact-path rule as security.txt, for the same ACME reason.

To check any of them, ask for it the way a crawler or a researcher would:

```bash
# Should be the security.txt body, not HTML
curl -s https://your-instance/.well-known/security.txt | head -3

# Should be a small HTML document whose og: tags describe that profile
curl -s -A 'Discordbot/2.0' https://your-instance/p/<system-id> | grep 'og:'

# Same URL without the crawler User-Agent: the SPA shell, as before
curl -s https://your-instance/p/<system-id> | grep -c 'id="root"'
```

You can also confirm what the backend *would* say without touching your proxy at all, because every preview route has a `/v1/link-preview/...` alias that your existing `/v1/*` rule already forwards:

```bash
curl -s https://your-instance/v1/link-preview/p/<system-id> | grep 'og:title'
```

Set `SHEAF_BASE_URL` if you have not already. The preview document builds its absolute `og:image` and `og:url` from it, and falls back to the request's own `Host` header when it is unset.

#### Keep share-link tokens out of your access logs

An unlisted share link is a bearer capability, and the whole capability is in
the URL **path**: `/s/{token}` for the page and `/v1/public/shared/{token}/...`
for the API calls it makes. A default access-log line records the request path
verbatim, so with logging on as shipped by most distributions, every visit to
a share link writes a working key to that link into a file - one that is world
readable on plenty of systems, gets shipped to a log aggregator, and outlives
the link's rotation by however long you keep logs. Anybody who can read the log
can open the profile. `/v1/public/files/` is the same problem in a second
shape: the path carries the owner's account id and the query string carries a
live signed token for the image.

The nginx example above already covers all three with a `map` and a conditional
`access_log`, which is nginx's way of dropping a line entirely:

```nginx
map $request_uri $sheaf_access_loggable {
    default                  1;
    ~^/s/                    0;
    ~^/v1/public/shared/     0;
    ~^/v1/public/files/      0;
}

server {
    # ... and in EVERY server block, including the plain-HTTP redirect one:
    access_log /var/log/nginx/access.log combined if=$sheaf_access_loggable;
}
```

Caddy does not write access logs unless you ask it to, so an unmodified Caddy
config is already safe - but the moment somebody adds a `log` directive it
starts recording tokens, which is a booby trap to leave lying around. Mark the
paths instead, with `log_skip`, which costs nothing while logging is off and
keeps them out of the log when it is turned on:

```
sheaf.example.com {
    # Bearer token in the path (/s/, /v1/public/shared/) and a signed image
    # token in the query (/v1/public/files/). Never log these requests.
    @secret_urls path /s/* /v1/public/shared/* /v1/public/files/*
    log_skip @secret_urls

    log {
        output file /var/log/caddy/access.log
    }

    # ... handle blocks as above
}
```

If you would rather keep the line and lose only the secret, replace `log_skip`
with a redacting filter on the URI:

```
log {
    output file /var/log/caddy/access.log
    format filter {
        wrap console
        fields {
            request>uri regexp "^(/s/|/v1/public/shared/)[^/?]+" "${1}REDACTED"
        }
    }
}
```

Whatever proxy you run, the rule is the same: those paths must not reach a log
in full. Check the layers above it too - a CDN, a cloud load balancer, or a WAF
in front of Sheaf keeps its own request log, and that one is usually on by
default with no way to see it from here.

Those tokens are verified against a hash keyed from `JWT_SECRET_KEY`, so
rotating that secret breaks every link ever issued and owners must re-issue
them; see "What each key does" above.

Sheaf's own application logs already redact these - it is only the proxy's log
that needs configuring.

Sheaf sets security headers (`X-Frame-Options`, `X-Content-Type-Options`, `Referrer-Policy`, `Content-Security-Policy`, `Permissions-Policy`, `Cross-Origin-Opener-Policy`, and conditionally `Strict-Transport-Security`) on its own `/v1/*` responses only. The SPA document and static assets are served by your proxy, which is why the examples above add the headers there too - without them the app page itself ships with no clickjacking or XSS defence-in-depth.

The examples also send `X-Robots-Tag: noindex, nofollow` for `/p/` and `/s/` (public profiles and share links). Those are the only pages a crawler can reach, since everything else needs a login, and they are meant for sharing with people you gave the link to, not for turning up in search results. The pages set a `robots` meta tag themselves as well; the header covers a crawler that indexes on headers alone without running the app.

Those same two paths get a tighter `img-src` (`'self' data:`, dropping `https:` and `blob:`). They are read by visitors with no account, and Sheaf never sends them an external image URL: it withholds it, so a visitor's browser is never made to fetch from a host the profile's owner picked, which would hand that host the visitor's address on every view. Uploaded media is rewritten to the same-origin `/v1/public/files/...` route, including under S3/CDN configurations, so it remains compatible with the narrower policy. The policy is the backstop - if a bug ever let an owner-chosen URL through, the browser refuses the fetch and the visitor sees a broken image rather than being quietly announced.

**Streaming endpoints (SSE).** The realtime front-change stream (`GET /v1/fronts/stream`, Server-Sent Events) needs your proxy to forward each event as it arrives rather than buffering the response - otherwise clients (Home Assistant, Node-RED) stall for seconds on connect before the first event. The examples above disable buffering for that path (`proxy_buffering off` for nginx, `flush_interval -1` for Caddy). The app also sends `X-Accel-Buffering: no`, which nginx honours to disable buffering per-response, but Caddy and some other proxies ignore it, so set it explicitly for whatever proxy you run. For Traefik, HAProxy, or others, disable response buffering (enable streaming/flush) for that route, and make sure the route is not gzipped - compressing a live stream re-buffers it. A revoked or expired key drops its stream on its own, so the long read timeout in the nginx example is just to stop an idle-looking (but heartbeating) connection being cut.

**Do not expose `/metrics`.** The Prometheus endpoint is unauthenticated and is meant to be reachable only from your monitoring network. The examples above route only `/v1/` and the SPA, so `/metrics` is never proxied to the public internet; if you add routes, keep it that way and scrape it from inside your network instead.

Two notes on the SPA CSP:
- `script-src` needs `'unsafe-inline'` because `index.html` carries a small inline script that applies the saved theme before first paint. A stricter hash-based policy would break on every release that touches that script.
- If you set `ALLOW_EXTERNAL_IMAGES=false`, you can tighten `img-src` to `'self' data: blob:` to match the API's own CSP.

If you serve the SPA from a different host than the API, set `CSRF_TRUSTED_ORIGINS` (see the CSRF section) or cookie-authenticated requests from the app will be rejected.

### Development

For local development, the Vite dev server runs on port 5173 and proxies `/v1/*` requests to the backend at `localhost:8000`:

```bash
cd web
npm run dev
```

---

## Reverse proxy / TLS

Sheaf has no built-in TLS. Use a reverse proxy (nginx, Caddy, Traefik) for HTTPS termination. See the [Frontend](#frontend) section above for split-routing examples that serve both the API and the SPA.

If you don't want uvicorn directly exposed on the network:

```env
SHEAF_HOST=127.0.0.1
```

### Cookie Secure flag and `SHEAF_BASE_URL`

Auth cookies (`sheaf_session`, `sheaf_refresh`, trusted-device cookie) are marked `Secure` by default. Browsers silently drop Secure cookies on plain-HTTP origins, which breaks refresh-token rotation and login persistence.

Sheaf decides based on `SHEAF_BASE_URL`:

| `SHEAF_BASE_URL` | Cookie `Secure` flag | Use case |
|---|---|---|
| Unset / empty | **Set** | Production behind HTTPS reverse proxy (default) |
| `https://...` | **Set** | Production with explicit base URL |
| `http://...` | **Not set** | Plain-HTTP dev or trusted LAN only |

If you serve the UI over plain HTTP (e.g. `http://sheaf.lan` for a home setup) and don't set `SHEAF_BASE_URL`, login appears to work but refresh fails the moment the access token expires. Either put TLS in front (recommended) or set `SHEAF_BASE_URL=http://your-host` to opt out of the Secure flag.

---

## Backups

Back up:
1. **PostgreSQL data** — the `pgdata` Docker volume, or use `pg_dump`
2. **File storage** — the `appdata` Docker volume (filesystem backend), or your S3 bucket
3. **Encryption key** — `data/encryption.key` inside `appdata`, or your `SHEAF_ENCRYPTION_KEY` env var

```bash
# Postgres dump
docker compose exec db pg_dump -U sheaf sheaf > sheaf-backup.sql

# Restore
docker compose exec -T db psql -U sheaf sheaf < sheaf-backup.sql
```

### Handling backups responsibly

Sheaf stores GDPR Article 9 special-category data, so the dump itself is
sensitive — treat the backup file with the same care as the live database.

- **Encrypt the dump at rest.** Pipe `pg_dump` through `age` or `gpg`
  before it lands on disk, e.g.
  `docker compose exec db pg_dump -U sheaf sheaf | age -r <your-key> > sheaf-backup.sql.age`.
  An unencrypted `.sql` file on a laptop or in object storage is a breach
  waiting to happen.
- **Keep a copy off-host**, and rotate it — a backup on the same machine
  doesn't survive a disk failure or a ransomware event. Rotate old copies
  out so a single leaked snapshot has a bounded lifetime.
- **Back up the encryption key separately from the database.** If both
  live in the same archive, that archive is a single-file total
  compromise. The key (item 3 above) belongs in a different store than
  the dump.
- **Test your restore.** A backup you have never restored is a guess.
  Periodically restore into a throwaway database and confirm the app
  starts and decrypts data. The encryption key and the database must be
  from a consistent point in time, or login (blind-index lookup) breaks.

---

## MinIO (local S3-compatible storage)

A MinIO service is included in docker-compose for local S3 testing:

```bash
docker compose --profile s3 up -d
```

```env
STORAGE_BACKEND=s3
S3_BUCKET=sheaf-files
S3_ACCESS_KEY=minioadmin
S3_SECRET_KEY=minioadmin
S3_ENDPOINT=http://minio:9000
S3_PRESIGN_ENDPOINT=http://localhost:9000  # So the browser can reach presigned URLs
```

MinIO console at `http://localhost:9001`.
