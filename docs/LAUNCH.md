# Launch readiness

Status of the pre-launch review (2026-10-30) and what still has to happen before real users and real money.
Run `python -m hotload.preflight` against the production environment first: it reports the configuration mistakes below.

## 1. What the review did
Four independent reviews (accounts/sessions, billing, the fetch-and-process pipeline, client side) were commissioned from
fresh readers with no knowledge of my conclusions. Every finding was verified against the code before acting, several were
reproduced with an experiment, and each fix has a regression test. The reviews found real problems, including three that
contradicted things I had told you earlier. They are listed here so nobody relies on the old claims.

| Finding | Severity | Status |
|---|---|---|
| **SSRF guard did not cover redirects/DNS rebinding** (my M1 claim was wrong; reproduced: an internal server was reached) | High | Fixed: connect-time guard, every FFmpeg URL validated, FFmpeg protocol whitelist; FFmpeg features need the egress filter |
| Hardened overlay did not protect the API container; FFmpeg ignores upper-case proxy vars | High | Fixed (overlay rewritten); egress proxy now run for real (see 2a); the full stack still not brought up |
| Cheaper plan could extend a higher plan (~395 Pro days for ~$114) | High | Fixed: such payments are held for review |
| Pre-hijack: unverified registration + OAuth link kept the attacker's password | High | Fixed: takeover on first verified login (password, sessions, keys, cookies cut off) |
| Metadata fetch could pin threads/memory (endless or dripping page) | High | Fixed: deadline + byte cap, bounded pool, 503 when busy |
| Duration/size limits bypassable (site reports no duration) | High | Fixed: per-plan size cap, running watchdog, FFmpeg -t/-fs, ffprobe check |
| X-Forwarded-For left-most entry trusted | Med/High | Fixed: Nth from the right, validated |
| One URL could download a whole channel/playlist | Med | Fixed: one item per URL |
| Late payments (after our window) never granted; payment for deleted account stuck; lost update on concurrent grants | Med | Fixed (grant late, hold, row lock / BEGIN IMMEDIATE) |
| Sessions not revocable; login limits too coarse; tokens in URLs/logs; job status leaked tokens | Med | Fixed (session epoch, 3-layer limits, redaction, owner-only status) |
| Thumbnails disclosed the visitor's IP to arbitrary hosts | Med | Fixed: signed same-origin proxy, CSP `img-src 'self'` |
| Service worker never served the offline shell | Low | Fixed (verified offline in a browser) |
| Registered emails can be enumerated (409 on register) | Low | **Open, accepted**: sign-up says the address is taken. Password reset does not leak it. |
| Bookmarklet sends the full page URL (incl. query) to your server | Low | Open: user-initiated, documented |
| `?url=` links auto-fetch (forced server-side fetch on the visitor's quota) | Low | Open, accepted (needed for share target / extension) |

Also found by testing, not by the reviewers: the `no_proxy` list was being treated as a proxy list (exempting loopback), a
hostname-only proxy exemption exposed every port on a loopback proxy, a test that "proved" bot tokens stay out of logs was
capturing nothing, and the pinned-IP technique fails behind proxies that refuse CONNECT to a bare IP.

## 2a. What running the checklist found (2026-10-31)
A PostgreSQL 16 server and a Docker daemon turned out to be available, so part of the infrastructure checklist could be run for real.
Running it found four bugs that reading the code, and a SQLite-only test suite, had not:

| Found by running | Impact | Status |
|---|---|---|
| `squid.conf` used `access_log stdio:/dev/stdout`; squid runs as an unprivileged user and cannot open it: **squid crashed at startup** | The hardened stack could not start (api and workers depend on it) | Fixed: logs to the file the image forwards to `docker logs` |
| Squid ignores its IPv6 deny list when IPv6 is disabled, so a NAT64 / 6to4 literal (e.g. `[64:ff9b::a00:1]`, which is 10.0.0.1) was **not refused by policy** | Egress filter gap for IPv6-literal targets | Fixed: IPv6 literals are refused outright (`acl ipv6_literal`) |
| **Concurrent first-run migrations collided** on PostgreSQL: with 3 processes starting together, 2 crashed with a duplicate-key error (the checklist already warned of it) | A first deploy of api + worker + worker-priority could fail to come up | Fixed: a PostgreSQL advisory lock in `migrations/env.py`; 3 rounds of 4 simultaneous starts all succeed |

| **Concurrent refunds of one payment could take the plan's days back more than once on PostgreSQL**: `reverse_payment` changed the user before its compare-and-set on the payment, and a losing caller's change was committed anyway. SQLite serialises writers, so every SQLite test passed | High (customers losing paid days) | Fixed: the payment row is locked first. Found only by running the suite on PostgreSQL; the test fails without the fix |

Run and passing: migrations from empty and from an older revision with data (PostgreSQL 16); the **whole test suite on PostgreSQL**
(`tests/postgres_plugin.py`, usage in its docstring; `tests/test_postgres.py` holds the checks that only mean something there); `pg_dump` / `pg_restore` into a new database with the app starting cleanly on the copy (users,
password hashes, payments and their audit trail, schedules, cookies intact); the preflight on the documented hosted configuration
(0 failures) and on the review's mistakes (each a failure); the egress filter's deny rules (`deploy/egress/check.sh`, on an
internal Docker network with no route out, with a negative control that fails without the fix).

**Not run, and why:** the app image build and the full hardened stack (building needs outbound network access that this session's
policy does not give containers, and Caddy needs a real domain); the egress filter's *allow* side from a real worker (a public
address is only shown to be "not refused by policy", not reached); a trim job whose media URL redirects to an internal address
(needs the full stack); managed PostgreSQL / Redis, S3 and every real third-party service; load testing.

## 2b. Running the whole hardened stack (2026-12-24)
The app image was built and the full production overlay brought up for the first time: Caddy edge (TLS), the squid egress
filter, the API, both workers, Redis and PostgreSQL 16, with a free-only hosted configuration (plans enforced, no payment
provider). A local media server on a public test range (11.0.0.0/24) stood in for a real site, so nothing third-party was
downloaded. Running it found six problems that no earlier review or test had:

| Found by running | Impact | Status |
|---|---|---|
| The image had **no PostgreSQL driver** (`asyncpg` is an optional extra the Dockerfile did not install) | The hosted service (PostgreSQL is required) could not start | Fixed: the image installs `.[postgres]` |
| `/data` did not exist in the image, so Docker created the **named volume owned by root**; the app runs as uid 10001 | API crashed at startup (`Permission denied`); no database or download could be written, with either compose file | Fixed: `/data` is created and owned by the app user in the image |
| Containers on the egress-filtered **internal network cannot resolve outside names**, and the address guard resolved every host itself | **Every download failed** ("Host cannot be resolved") behind the egress filter | Fixed: with `HOTLOAD_EGRESS_FILTERED=true`, a name the app cannot resolve is left to the filter, which resolves it and refuses internal ranges. IP literals, names that resolve locally to private addresses and blocked sites are still refused by the app |
| The 1080p/720p/480p presets required a known height; direct file links report none | "Requested format is not available" for direct links | Fixed: `height<=?N` (unknown heights accepted, known ones still capped) |
| **No Terms, Privacy or copyright pages** on the site (drafts only in `docs/legal`) | Not publishable as a public service | Fixed: `/legal/terms/`, `/legal/privacy/`, `/legal/copyright/` built from `docs/legal`, linked from the footer and sign-up; the preflight FAILS while any `[placeholder]` remains |
| A free-only server still showed an Upgrade card and Pro/Premium-only sections | Advertised plans nobody can buy | Fixed: hidden when no payment method is configured |

Also: the image's own `pip` had known advisories (now upgraded in the image; not used at run time) and Vite's dev server had a
critical advisory (development only, never deployed; upgraded). The application's Python dependencies have no known
advisories (`pip-audit`), nor do the web app's runtime dependencies (`npm audit`).

**Proven on the running stack:** sign-up and sign-in over HTTPS through the edge; downloads (best, 720p, audio) fetched by a
worker through the egress filter and served back intact; an audio trim (FFmpeg fetching through the filter); PostgreSQL
migrations from empty; the preflight (0 failures apart from the unfinished legal drafts); `/metrics` refused without its token;
a forged `X-Forwarded-For` ignored and anonymous limits applied per real address; video trimming refused on the free plan.
Refused, as they must be: the cloud metadata address, private and loopback addresses, the database, any port but 80/443, a
public-looking name that resolves to a private address (refused by the filter after it resolves), a redirect to an internal
or metadata address, and a direct connection that bypasses the filter.

**Not run:** real sites (this environment intercepts outbound TLS, so the canaries could not be judged); a real domain and
certificate (Caddy issued a local one); S3; SMTP; a production host's own network.

## 2. Gates: do not launch publicly until these are true
Things that **only you / a staging environment can verify**. I could not do them here.

**Legal and money**
- [ ] Lawyer reviews Terms, Privacy, DMCA policy, refund policy (`docs/legal/` are drafts, not advice) and the adult-content model.
- [ ] DMCA designated agent registered (US) and an abuse/legal mailbox that is monitored; CSAM reporting procedure agreed.
- [ ] Payment processor decisions made (`docs/PAYMENTS.md`): Paystack's written answer; quotes from adult-friendly card processors.
- [ ] Tax treatment (VAT/digital services) decided; business bank account and payout flow in place.

**Infrastructure (staging first)**
- [x] Build the image and bring up the hardened overlay (section 2b; `docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.hardened.yml --profile hosted up -d`). Repeat on your host: it has run here, not on your network.
- [ ] **Re-check the egress filter on your host** (proven here, section 2b). From a worker (the image has no curl):
  `docker compose ... exec worker python -c "import urllib.request as u; print(u.urlopen('https://example.com', timeout=8).status)"`
  must print 200; the same with `http://169.254.169.254/` and `http://10.0.0.1/` must fail (HTTP 403 from the filter). Keep
  `HOTLOAD_EGRESS_FILTERED=true`: behind the filter, downloads need it (section 2b).
- [ ] Managed PostgreSQL (the suite, migrations and a dump/restore drill pass on PostgreSQL 16), managed Redis, S3/R2 bucket (private), TLS via the edge proxy, and *your* backup system with *its* restore drill (the application side of one has been proven).
- [ ] Pin the Caddy image (squid is pinned to the tested digest); add memory/disk alerts; put `/data` (or the scratch volume) on a size-limited volume.
- [x] Migrations are safe to start from several processes at once (advisory lock; tested). Running `alembic upgrade head` once first is still tidy but no longer required.

**Integrations with real services**
- [ ] Paystack **test mode** end to end (checkout, webhook, verify, return page). API details were cross-checked from third-party guides only.
- [ ] BTCPay staging store: invoice, testnet payment, `InvoiceSettled` grants the plan; a late/underpaid/expired invoice behaves as documented.
- [ ] OAuth (GitHub/Google) live; Telegram webhook registered and a test chat; Discord endpoint saved in the portal, commands registered and each run once; S3/R2 upload, signed URL, ZIP stream, cleanup.
- [ ] **Load test on staging** (`loadtest/README.md`, "Against staging"): PostgreSQL, S3, your real job length; size workers with the formula in docs/LOADTEST.md.
- [ ] Schedule a real recording of a real channel that goes live (docs/SCHEDULING.md) and set `HOTLOAD_MAX_SCHEDULED_RUNNING` below your worker slots.
- [ ] Confirm YouTube and the other top sites work from your production egress IPs (datacentre IPs get blocked); budget proxies.

**Product gaps to decide on**
- [ ] **Email**: set the `HOTLOAD_SMTP_*` variables and `HOTLOAD_MAIL_FROM` (code is built and tested against a local sink; docs/ACCOUNTS.md), send a real test message, set SPF/DKIM/DMARC, then consider `HOTLOAD_REQUIRE_VERIFIED_EMAIL=true`.
- [ ] Refunds and chargebacks are built (docs/PAYMENTS.md section 5) but need an owner: who watches `payment DISPUTED` / `dispute RESOLVED` alerts and the console's decision list, and within what time. Confirm Paystack's refund/dispute events in test mode.
- [ ] Native-speaker review of the es/fr/de/pt/sw translations.

## 3. Hosted configuration (minimum)
```
HOTLOAD_QUOTAS_ENABLED=true
HOTLOAD_SECRET_KEY=<openssl rand -hex 32>
HOTLOAD_PUBLIC_URL=https://your.domain            # also makes session cookies Secure
HOTLOAD_DATABASE_URL=postgresql+asyncpg://...
HOTLOAD_REDIS_URL=redis://redis:6379/0
HOTLOAD_STORAGE_BACKEND=s3  (+ bucket, endpoint, keys, prefix)
HOTLOAD_TRUST_PROXY_HEADERS=true  HOTLOAD_TRUSTED_PROXY_HOPS=1   # = proxies in front of the API
HOTLOAD_METRICS_TOKEN=<random>
HOTLOAD_EGRESS_FILTERED=true                       # only after the filter is proven (section 2)
HOTLOAD_COOKIE_KEY=<python -m hotload.admin cookie-key>   # only if you offer saved cookies
HOTLOAD_SMTP_HOST=smtp.example  HOTLOAD_SMTP_USER=...  HOTLOAD_SMTP_PASSWORD=...  HOTLOAD_MAIL_FROM='Hotload <no-reply@your.domain>'
```
Then: `python -m hotload.preflight` (inside the api container) must report **0 failures**, and every warning should be one you have chosen to accept.

## 4. Operating it
- Alerts: load `deploy/monitoring/alerts.yml` into Prometheus and scrape `/metrics` with `HOTLOAD_METRICS_TOKEN` (example in `deploy/monitoring/prometheus.yml`). Paging alerts: API or database down, 5xx rate, priority queue backlog, workers not working, a disputed payment, an open CSAM report, disk filling. The rules are unit-tested, but they have not run against a live deployment. A few alerts stay log-based (`payment amount mismatch`, `dispute RESOLVED`): see `deploy/monitoring/README.md`.
- Weekly: review held payments and open reports; rotate nothing automatically (there is no key rotation tooling except `HOTLOAD_COOKIE_KEY` lists).
- Rollback: redeploy the previous image tag; migrations are additive.
- Admin: `python -m hotload.admin grant <email>` (server only); the admin console is `/admin/`.

## 5. Known limitations (honest list)
FFmpeg-based trimming/live recording depend on the network egress filter; upstream proxies resolve names themselves;
quota windows are fixed 12 h; email (verification, reset, receipts) needs SMTP and is untested against a real provider;
no automatic refunds; no per-job disk quota; no seccomp profile; load has been tested only
locally (docs/LOADTEST.md: throughput scales with job slots); a staging load test with PostgreSQL, S3 and real sites remains.
