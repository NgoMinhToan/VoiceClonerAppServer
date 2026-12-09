# Project Context: VoiceClonerAppServer

Current state of the gateway. Git history is the changelog.

## 1. Role

Central API gateway and reverse proxy for the Voice Cloner platform. It terminates client authentication, enforces quotas and rate limits, caches audio, selects workers, and serves the management dashboard.

- Port: `8000`
- Configuration: `config/settings.json`, hot-reloaded on modification
- Persistence: PostgreSQL (SQLAlchemy async) with SQLite fallback; Redis for quotas, rate limits, and token revocation, with an in-memory fallback

## 2. Modules

| Module | Responsibility |
| :--- | :--- |
| `api/auth.py` | Registration, login, Google auth, refresh, logout, profile |
| `api/tokens.py` | Daily quota usage and bonus-character balance (`/v1/tokens/balance`) |
| `api/ads.py` | AdMob SSV callback (`/ads/ssv`) and rewarded-ad client config (`/v1/ads/config`) |
| `api/voices.py` | Catalog, preview, cloning, update, delete, reference audio |
| `api/speech.py` | Speech pipeline and preview pipeline |
| `api/management.py` | Keys, workers, settings, users (including anonymous accounts), metrics, cache purge |
| `api/system.py` | Health and system status |
| `core/security.py` | JWT dependencies, management key, client key |
| `core/accounts.py` | Account union of `User` and `AnonymousUser`, account-type helpers, typed account lookup |
| `core/redis_client.py` | Daily quota, sliding-window rate limit, token blacklist |
| `core/settings_manager.py` | Pydantic settings, disk watcher, change hooks |
| `services/anonymous_service.py` | Anonymous install-account lookup/creation and per-IP daily signup rate limit |
| `services/admob_ssv.py` | AdMob signed-content rebuild, ECDSA-SHA256 verification, verifier-key fetch and 1-hour cache |
| `services/ad_rewards_service.py` | Ad reward claims, daily ad cap, and bonus-character crediting |
| `services/model_dispatcher.py` | Health state, breaker, capability filtering, utilization routing |
| `services/voice_service.py` | Dynamic discovery and catalog aggregation |
| `services/cache_service.py` | Standard and unbilled cache lifecycle |
| `services/inflight_manager.py` | Singleflight tasks and claim locks |
| `services/quota_service.py` | Daily quota consumption, bonus-character debit/refund, usage persistence |
| `services/concurrency_limiter.py` | Per-user concurrency and queue |
| `services/clone_reference.py` | Base64 `.npz` resolution and WAV backfill |
| `services/usage_tracker.py` | Usage logs and dashboard analytics |

## 3. Security and Limits

- 3-tier keys plus user JWTs. All `/v1/*` client routes require an active client key; management routes accept `X-Management-Key`, a bearer token from `POST /v1/management/session`, the `management_key` query, or a dashboard session cookie; speech, preview, and clone require a user token.
- Access tokens carry an `acct` claim (`user` or `anonymous`) and resolve against `users` or `anonymous_users`; refresh preserves `acct`, and legacy tokens without the claim are treated as normal users.
- Anonymous install accounts live in the separate `anonymous_users` table, keyed by the unique client-generated UUID `install_id` with the synthetic email `anon+<install_id>@anonymous.local`. `POST /v1/auth/anonymous` creates or resumes the account and recreates it if the row is missing (a desync after a database reset), rather than failing. New accounts use `default_anonymous_limits` with `max_cloned_slots = 0`; profile responses expose `bonus_tts_chars`.
- Anonymous signups are rate-limited per IP per business day (`anon_signup:{ip}:{date}` in Redis, `anonymous_signup_per_ip_per_day`); only new accounts count, and `X-Forwarded-For` is honored only when `trust_forwarded_for` is enabled. With `trusted_proxies` (CIDRs) set, the header is used only when the direct peer is a trusted proxy, and trusted hops are skipped from the right. `client_ip_header` (e.g. `CF-Connecting-IP`) names a CDN-set header that takes precedence over `X-Forwarded-For` under the same trust check; behind Cloudflare the rightmost `X-Forwarded-For` hop is a Cloudflare edge, so this header is what identifies the client. Behind a reverse proxy without forwarding trust, every caller shares the proxy's IP and therefore one signup bucket.
- Anonymous accounts cannot clone voices: `POST /v1/voices/clone` returns 403 before the slot check.
- Anonymous accounts are managed through `GET`, `PATCH`, and `DELETE /v1/management/anonymous-users[/{id}]`: the list reports today's TTS usage and `bonus_tts_chars`, `PATCH` accepts `full_name` and the per-account limits but rejects `max_cloned_slots` with 400, and `DELETE` removes the account with its daily usage rows.
- Access tokens 15 minutes, refresh tokens 7 days; revoked tokens are blacklisted in Redis, and `/v1/auth/refresh` rejects a blacklisted refresh token.
- `JWT_SECRET_KEY` must be set (32+ characters): startup fails closed on the public development default unless `ALLOW_INSECURE_JWT_SECRET=1`.
- Google sign-in fails closed when `GOOGLE_CLIENT_ID` is empty, checks the audience against its comma-separated ids, and requires `email_verified`, because accounts are linked by email.
- Password logins are throttled per account (hashed email key `login_fail:*`, `LOGIN_FAILURE_LIMIT` in `LOGIN_FAILURE_WINDOW_SECONDS`), not per IP, so callers sharing a proxy IP do not lock each other out; a successful login clears the counter.
- Default per-user limits: 3 cloned slots, 50,000 chars/day, 60 requests/minute, 2,000 chars per speech, 250 chars per preview, 1 concurrent stream, 1 queue waiter.
- Limits are copied onto each user row at registration and editable per user through the dashboard or `PATCH /v1/management/users/{id}`.
- Rate limiting uses a Cloudflare-style sliding-window counter with weighted previous-minute data.
- `bonus_tts_chars` is spent only after the daily limit is exhausted, on both speech cache-miss paths and preview cache misses; cache hits remain quota-exempt. Debits use a conditional `UPDATE` (never negative); failed synthesis refunds through a `tts_refund` ledger row. Exhausted requests return 403 with the remaining daily characters, the bonus balance, and an ad hint.
- `GET /v1/tokens/balance` (JWT) reports `bonus_tts_chars`, today's `daily_tts_chars_used`, the effective `daily_tts_chars_limit` from the account row (falling back to the account-type defaults), and `daily_tts_chars_remaining = max(0, limit - used)`.
- Rewarded ads are credited only by AdMob SSV at `GET /ads/ssv`, which sits outside `/v1` (no client key, no JWT). The raw query is rebuilt without `signature`/`key_id`, with each parameter value URL-decoded (AdMob signs the decoded values), and verified as ECDSA-SHA256 against Google verifier keys cached for 1 hour; the signature itself is base64url. Unknown `key_id`s fail closed while the cached set is fresh; refetches are capped at one attempt per 60 s (counted from any fetch attempt) and failed fetches back off for 60 s, so the unauthenticated endpoint cannot drive unbounded outbound requests. Invalid signatures, disallowed ad units, and disabled rewards return 403; unknown accounts return 404; verifier outages return 503 so AdMob retries. AdMob's console "verify URL" callback carries no `user_id`; a signature-checked callback without `user_id` is acknowledged with 200 and never records a claim, while callbacks with `user_id` are credited after the same signature check. `allowed_ad_unit_ids` matches either the full `ca-app-pub-<publisher>/<unit>` form or the bare `<unit>` that SSV reports.
- Rewards are server-decided: the callback's `reward_amount` is ignored and `ad_rewards.chars_per_ad` is credited. `ad_reward_claims.transaction_id` is the primary key, so replays return 200 without a second credit; over `max_ads_per_user_per_day` the claim is stored with `chars_granted=0` and returns 200. `GET /v1/ads/config` (JWT) reports the ad config plus today's watched/remaining ads.

## 4. Speech Pipeline

- Step 0: voice resolution and clone ownership check happen before cache or quota work.
- Standard cache: `storage/audio_cache/{sha256}.wav`, served under 10 ms, quota-exempt.
- Unbilled cache: `unbilled_{sha256}.wav`, produced when the client disconnects; claimed and promoted on retry.
- Singleflight: one worker job per cache key; waiters share an `asyncio.Future` without consuming concurrency slots.
- Quota and rate limits are checked per user; failures roll back quota. `consume_speech_quota` spills overflow into bonus characters, and `persist_daily_usage` writes to `daily_usages` or `anonymous_daily_usages` by account type.
- Client disconnect is detected by an active `receive()` watcher plus a `X-Client-Timeout` fallback; abandoned waiters return 499.
- Cache key: `sha256(voice_id:normalized_text:smart_pause:e{emotion}:48000hz)`. Speed and pitch are client-side: workers always receive speed `1.0` and pitch `0`, so a cached recording is neutral. Emotion changes the audio and is part of the key; preview keys use the preview emotion (default 85).
- Speech requests carrying `ref_npz_base64`, `ref_npz_path`, or `ref_audio_path` are rejected with 400: a client-supplied reference would be cached under the named `voice_id` and served to everyone. Clones are referenced by `voice_id` and resolved server-side after the ownership check.
- `run_periodic_cleanup` evicts cache files (standard and unbilled) unused for `audio_cache.ttl_days`, then least-recently-used files above `max_size_mb`, and temp files older than 1 h; cache hits refresh file mtime.
- Clone uploads are read in chunks and capped at 25 MB (413).

## 5. Worker Routing

- Discovery calls `GET /internal/v1/voices` on active workers at boot, on settings changes, and after a worker recovers.
- Health probes run every 15 s (3 s timeout) and update `healthy` without changing breaker counters.
- Open circuits are excluded until the 30 s cooldown; then half-open. Unhealthy closed workers are excluded.
- Candidates must support the voice (or cloning) and have free capacity. Lowest utilization wins; ties round-robin.
- One retry to a different capable worker on 5xx/network errors; `WorkerInputError` (4xx) fails fast with no strike.
- Cloned voices are resolved to `ref_npz_base64` by `clone_reference.py`; the gateway never forwards `ref_audio_path`.

## 6. Dashboard

- `/dashboard` is a 7-tab dark console: Overview, Analysis, Realtime, Request Events, Voice Workers, API Keys, Settings.
- `/dashboard` requires a session cookie minted from the management key; unauthenticated requests redirect (`303`) to `/dashboard/login`. The console never sees or stores the key: `POST /v1/dashboard/session` verifies it server-side and sets an `HttpOnly`, `SameSite=Strict` cookie (8 h, `Secure` via `DASHBOARD_COOKIE_SECURE`).
- The management key comes from `MANAGEMENT_KEY` (never persisted) or `config/settings.json` and is used verbatim; the server keeps no history or notion of old keys. Only an empty or whitespace-only value counts as unset. Settings API responses redact the key and the console cannot rotate it (rotating a config-file key uses `PUT /v1/management/settings` with `X-Management-Key`). An empty effective key fails closed: unkeyed login returns `503`, while `GET /v1/dashboard/session` returns `401`; the dashboard stays locked.
- The console is being replaced by the standalone VoiceClonerDashboard repository. It logs in with `POST /v1/management/session` (management key → 12 h bearer token signed with a key derived from `JWT_SECRET_KEY` + management key, type `management_access`) and calls `/v1/management/*` with `Authorization: Bearer`. Endpoints added for it: `whoami`, `system/info`, `events` (server-side filters and offset paging), `events/export`, `cache/stats`, `keys/usage`, `PATCH keys/{id}`, `PATCH workers/{id}`. `DashboardOriginMiddleware` rejects browser calls to management paths from origins outside `DASHBOARD_ORIGINS` (unset = no check; no `Origin` header or the gateway's own host always pass). The built-in `/dashboard` and cookie flow stay until the new dashboard is live.
- Metrics are backed by `api_usage_logs` and `/v1/management/metrics/{summary,analysis}`.
- Calendar day bounds honor a client timezone offset; the activity heatmap maps requests to discrete time blocks.
- Settings edits ad rewards (enabled, chars per ad, daily ad cap where `0` disables all rewards, rewarded/allowed ad unit IDs, SSV verifier URL) and default anonymous limits; anonymous clone slots are fixed and shown disabled at 0.
- The anonymous accounts table lists masked email, install ID, today's usage, limits, and bonus characters. Edit sends `full_name` plus per-account limits (never `max_cloned_slots`); Delete removes the account.

## 7. Known Constraints and Gaps

- Worker HTTP read timeout is 300 s; queue wait and Android read timeout are 120 s. Keep these aligned when changing clients.
- Serials and voice names come from workers; the gateway keeps a cold-boot fallback catalog only.
- The pre-push hook calls bare `python`; on Windows, run the suite with the root `.venv`.
- Cross-cutting platform work is tracked in `PLAN.md`.

## 8. Verification

```bash
pytest tests/ -v
```

Current suite: 207 tests across 28 modules. Run before every commit; the pre-push hook does the same.
