# Operations

How this repo is run. End-user overview: [README](../README.md). Inclusion rules: [METHOD.md](METHOD.md).

HZZ ads are public. Telegram tokens stay in gitignored `.env` / Actions secrets. Do not commit `.env`.

## Secrets

| Name | Where | Used by |
|------|--------|---------|
| `TELEGRAM_BOT_TOKEN` | `.env` locally; repo **Actions secret** | scrape/alert workflows, `telegram-check` |
| `TELEGRAM_CHAT_ID` | same | same |
| `GOOGLE_CLIENT_ID` | repo **Actions variable** (not a secret) | Pages deploys write it to `docs/sync-config.js`; setup: [GOOGLE_SYNC_SETUP.md](GOOGLE_SYNC_SETUP.md) |
| `PIA_SOCKS_USERNAME` | repo **Actions secret** | `proxy-probe.yml` only, until that probe prints `REACHABLE` |
| `PIA_SOCKS_PASSWORD` | repo **Actions secret** | same |
| `PIA_OPENVPN_USERNAME` | repo **Actions secret** | `vpn-probe.yml` only |
| `PIA_OPENVPN_PASSWORD` | repo **Actions secret** | same |

`PIA_SOCKS_*` is the SOCKS login from the PIA client control panel (Downloads → VPN Settings → SOCKS → Generate). It starts with `x` and is not the PIA account password. Put it only in Actions secrets. Do not commit it and do not paste it into chat.

`PIA_OPENVPN_USERNAME` is the PIA username that starts with `p` (welcome email). `PIA_OPENVPN_PASSWORD` is the PIA account password from that same email. That pair is not the SOCKS login.

The bot is **send-only**. Silence after Start in Telegram is expected.

1. [@BotFather](https://t.me/BotFather) → `/newbot` → token.
2. Open **your** bot, tap Start, send `hi`.
3. `python main.py chat-id` prints `TELEGRAM_CHAT_ID=…` and sends a ping.
4. Paste both values into `.env` **and** Settings → Secrets and variables → Actions.

A user chat id is a positive integer. A channel/group id is usually negative (often `-100…`). For a channel, add the bot as admin, post once, re-run `chat-id`.

`python main.py telegram-check` calls Telegram `getMe` + `getChat` only.

## Quick start (local)

```bash
pip install -r requirements.txt
cp .env.example .env
# set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID

python main.py chat-id
python main.py telegram-check
python main.py smoke
```

Unattended collection is **GitHub Actions**, not a laptop cron. There is no `python main.py serve`. Pages: Settings → Source **GitHub Actions**. Public repo recommended.

## GitHub Actions

Seven workflows. Scheduled jobs only run from `main`.

| Workflow | When | Manual? |
|----------|------|---------|
| `test.yml` | every push and PR | no |
| `daily.yml` | cron `06:00 UTC` and manual | yes |
| `full-scrape.yml` | manual | yes |
| `pages.yml` | push to `main` that touches `docs/**`, and manual | yes |
| `uv-list.yml` | Monday `08:00 UTC`, UV file push, manual | yes |
| `proxy-probe.yml` | manual | yes |
| `vpn-probe.yml` | manual | yes |

`proxy-probe.yml` sends one listing-page GET through PIA's Netherlands SOCKS exit. That exit answered `Host unreachable` for `burzarada.hzz.hr`. `vpn-probe.yml` retries the same GET through a PIA Croatia OpenVPN tunnel (UDP, then TCP if the tunnel does not come up). On 14 Dec 2026 the Croatia probe printed `REACHABLE` over UDP.

`daily.yml` and `full-scrape.yml` open that same tunnel only for the scrape steps. The route is limited to `burzarada.hzz.hr`. Git persist and the Telegram alert jobs stay on the runner's own network. The tunnel uses `PIA_OPENVPN_USERNAME` and `PIA_OPENVPN_PASSWORD`.

**Shared**

- Runner `ubuntu-latest`, Python 3.12.
- Concurrency `hzz-pipeline`: daily and full-scrape **queue** (they share SQLite).
- Concurrency `github-pages`: newer Pages deploy can cancel an older one.
- Persist: `.github/scripts/persist-state.sh` commits `data/hzz_jobs.sqlite3` + `docs/jobs.json` with `[skip ci]`. If `main` moved, persist rebases and retries.
- Smoke is silent on success. Telegram only on failure (CRITICAL).

### Tests — `test.yml`

`unittest` + `telegram-check`. No scrape.

### Daily digest — `daily.yml`

Main product path. Cron is always **full**. Manual input `run_size`: `smoke` (probe only) or `full`.

Smoke first. If it fails: CRITICAL Telegram, no collect. If it passes: `python main.py daily`, persist, deploy Pages.

Empty DB on first full collect: matches go to a **6-day backlog**, not one “new today” flood. If the last success was **2+ days** ago, the new-matches title is a catch-up.

Timeouts: smoke 10 min, collect 90 min, Pages 10 min, alerts 5 min.

### Full scrape — `full-scrape.yml`

Complete Grad Zagreb pass (~1,000 detail pages). Resume from what is **on GitHub**.

| Input | Default | Meaning |
|-------|---------|---------|
| `start_phase` | `all` | `all` / `list` / `details` / `notify` |
| `detail_batch_size` | `40` | Detail pages between git commits |
| `reset_list` | `false` | `true` starts a new category walk |

On failure, the log and Telegram print **Resume settings**. Copy those three inputs into Run workflow.

- List never landed on `main` → `start_phase = all`, `reset_list = false`
- List on `main`, details pending → `start_phase = details`
- Details done, Telegram not sent → `start_phase = notify`

Timeout 180 min. `python main.py full-scrape --phase status --resume-help` prints the same card locally.

### Pages — `pages.yml`

Redeploys the board when `docs/` HTML/CSS/JS changes, or on Run workflow (use after setting `GOOGLE_CLIENT_ID`). Data-only persist commits skip this workflow; daily/full-scrape deploy Pages themselves.

All three deploy paths run `python3 -m web.sync_config` right before upload. It writes `docs/sync-config.js` from the `GOOGLE_CLIENT_ID` variable into the artifact only; the committed file keeps an empty ID, which hides "Save my list to Google". Marks sync to each user's Drive `appDataFolder` (scope `drive.appdata`); there is no server copy. The board header opens **My jobs**; **Method** is a footer link to [METHOD.md](METHOD.md). Drive API use for this stays inside Google's free daily quota.

### UV list — `uv-list.yml`

Downloads the official MUP PDF and fails if SHA-256 ≠ `listMeta.sourceSha256`. Unit tests fail if `verifiedDate` is older than 90 days. Refresh: [METHOD.md](METHOD.md).

## CLI

`python main.py <mode>`. No `serve` mode. `.env` does not override variables already in the environment.

| Mode | What it does |
|------|----------------|
| `bootstrap` | Score matches; 6-day backlog. No Telegram. |
| `daily` | Collect, Telegram, prune, export board. |
| `full-scrape` | `--phase` `status`/`list`/`details`/`notify`/`all`; `--limit`; `--reset-list`; `--resume-help` |
| `export-web` | Promote UV title matches; rewrite `docs/jobs.json` |
| `smoke` | Tiny live probe. No digest. |
| `telegram-check` | `getMe` + `getChat` |
| `chat-id` | Print chats; ping |
| `alert-critical` | Send CRITICAL Telegram |

```bash
python main.py full-scrape --phase status --resume-help
python main.py full-scrape --phase details --limit 40
```

| Env | Default | Effect |
|-----|---------|--------|
| `HZZ_DB_PATH` | `data/hzz_jobs.sqlite3` | SQLite file |
| `HZZ_MAX_CATEGORIES` | `0` (all) | Cap occupation categories |
| `HZZ_MAX_LISTINGS` | `0` (all) | Cap detail fetches |
| `HZZ_SMOKE` | unset | Prefix Telegram titles with `SMOKE TEST —` |

Retention (`config.py`): dated ads gone **3 days** after deadline; open-ended gone **90 days** after first seen.

## Storage

| Table / file | Role |
|--------------|------|
| `jobs` | Matches. Board keeps every Grad Zagreb track. Telegram keeps plain `ZAGREB` plus foreigner-text or a UV shortage title |
| `translations` | Cached HR→EN for Telegram |
| `inspected` | Every listed `WebSifra` |
| `scrape_runs` / `scrape_categories` | Full-scrape checkpoints |
| `category_counts` | Last browse-page count per occupation group. Daily opens a group when this count changes, and once a week when it does not |
| `meta` | e.g. `last_successful_collect_on` |
| `data/uv-occupations.json` | Official UV occupation list |
| `docs/jobs.json` | Public board payload |
| browser `hzz-job-tracker` | Interested/Applied marks. Not in SQLite. Optional copy in the user's Drive `appDataFolder` |

SQLite and `docs/jobs.json` are committed after each successful collect. Stay on git-as-SQLite until history is painful (~1 GB). Public repo Actions minutes are free; do not use macOS/Windows runners.

## Scraper notes (verified 2026-08-21)

- Session warm-up + cookies. Bare `requests.get()` hits a redirect loop.
- County radio `rblZupanija` value **`4` = GRAD ZAGREB** (not ZAGREBAČKA `21`).
- Walk `lnkKategorija`. “Svi poslovi” is capped at 300 rows.
- Never POST `btnTrazilica`. Delay `REQUEST_DELAY_SECONDS = 3`.
- Daily opens an occupation group when its browse-page count changed, plus one weekday a week when the count is flat. A same-count swap can wait until that weekday. The manual full scrape still walks every group.
- Dedup: `WebSifra`. Telegram: MyMemory HR→EN, cache in `translations`, fail open.

Expiry-soon Telegram and weekly publish cadence are reserved; collection stays daily.
