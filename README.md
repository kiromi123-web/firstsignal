# FirstSignal

**Who said it first, how far has it spread — and can you bridge the gap?**

[中文说明](README.zh-CN.md)

FirstSignal is an open-source intelligence radar with a web dashboard. It collects first-hand sources
(Hacker News, GitHub, official policy pages, Product Hunt, Hugging Face, Reddit, X, RSS, Chinese hot
lists, SEC / HKEX / CNINFO filings, Polymarket, Telegram and YouTube channels…), clusters mentions of the
same thing into an *event*, records **who said it first** and **how far it has spread**, and scores each
event through a *lens*. The default lens, `barrier_gap`, looks for overseas things that already make
money or draw hype but are hard for Chinese users to reach — a gap someone could bridge.

Boards in the dashboard: 科技应用 (tech), 国内热点 (cn), 股票 (stocks), 加密 (crypto) and your own
keyword boards (自建板块). Also: event detail with score breakdown and diffusion timeline, policy-page
diffs, 博主跟踪 (follow X / Truth Social / Telegram / YouTube accounts), weekly picks and project
tracking for tech leads, and an optional 问问 AI chat panel.

Stock and crypto boards are event intelligence only — no trading advice.

## Run it locally

Python 3.11+.

```bash
git clone <this repo> firstsignal && cd firstsignal
python -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
cp firstsignal.example.yaml firstsignal.yaml     # sources, thresholds, sinks
cp .env.example .env                             # optional keys, see below
set -a; . ./.env; set +a                         # or export the variables any other way
firstsignal serve --host 127.0.0.1 --port 8000 --config firstsignal.yaml --interval 3600
```

Open http://127.0.0.1:8000 and press **立即扫描** (or wait for the interval). With no keys at all the
dashboard starts and the keyless sources fill it (Hacker News, GitHub, policy pages, Hugging Face,
Product Hunt feed, App Store, V2EX, RSS, Chinese hot lists, filings, Polymarket, Google News…).

CLI without the web UI:

```bash
firstsignal sources                    # which sources are available / enabled / skipped and why
firstsignal run --since 48h --dry-run  # print cards, save nothing
firstsignal run --since 48h            # save and send to the configured sinks
firstsignal cards --today
firstsignal review                     # cards whose 30-day review is due
```

## Deploying to a server

Docker Compose: one container and one data directory.

```bash
git clone <this repo> firstsignal && cd firstsignal
cp firstsignal.example.yaml firstsignal.yaml   # must exist first, or Docker creates a directory in its place
cp .env.example .env                           # keys, see below; set at least the two lines that follow
mkdir -p data && sudo chown 1000:1000 data     # the process in the container is uid 1000 and writes here
docker compose up -d --build
```

Two settings a server needs in `.env`:

```bash
FS_AUTH_USER=your-user
FS_AUTH_PASS=a-long-password
```

This edition has no login system: whoever can reach the port is the operator and can change source
settings and start scans. With both variables set, the whole site is behind HTTP basic auth (except
`/healthz`). Without them, bind it to localhost or a private network only.

- **Port**: 8000 by default, change with `FS_PORT`.
- **Scan schedule**: `FS_INTERVAL` (seconds, default 3600); look-back window `FS_SINCE` (default `48h`).
- **HTTPS**: basic auth sends the password in clear text, so put a TLS reverse proxy in front of anything
  public. With Caddy this is enough, and the certificate is issued automatically:

  ```
  radar.example.com {
      reverse_proxy 127.0.0.1:8000
  }
  ```

  With Nginx, turn off response buffering for `/api/chat` (`proxy_buffering off`), or the chat panel's
  streamed answers stall.
- **Data**: everything is in `data/firstsignal.db` (SQLite); your private lists live in `data/` too.
  Backing up means backing up that directory. Copying the file while it is being written can give an
  incomplete copy; use `sqlite3 data/firstsignal.db ".backup data/backup.db"`, or `docker compose stop` first.
- **Upgrading**: `git pull && docker compose up -d --build`. The schema upgrades itself at start-up.
  A restart interrupts the scan in progress; the next one runs as usual.
- **Checking on it**: `docker compose logs -f`; `curl http://127.0.0.1:8000/healthz`; the Sources page
  shows whether each source succeeded in the last scan and why it failed.

Without Docker: install as in "Run it locally" and keep
`firstsignal serve --host 127.0.0.1 --port 8000 --interval 3600` running under systemd or similar.

## How it works

One scan:

```
fetch sources → store raw items → cluster into events → rule score → model judgement → Chinese-web diffusion check → cards / pushes / briefs
```

- **Clustering**: items with the same link, similar titles (Jaccard ≥ 0.6), or about the same model or
  product topic become one event.
- **Story merge**: cards that tell the same story in different words are paired by shared names and numbers and
  merged once the model agrees (`stories.py`).
- **Rule score**: a lens (`lenses/*.yaml`) gives points for freshness, revenue evidence, velocity, barrier,
  demand, risk and spread. Every point comes with a reason.
- **Model judgement**: events above the rule floor are read by an LLM; on the tech and 国内热点 boards it only
  fills in facts (who pays, what stage, is it already done in Chinese) and a rubric turns them into the score, with
  the rule score as a ±6 nudge; other boards use 0.4 × rule score + 0.6 × model score. Verdicts are cached and an event is judged again only when it has clearly grown.
  Without an LLM configured there is only the rule score.
- **Diffusion check**: how much the Chinese web already mentions it; a lot means points off.
- **Storage**: one Python process and one SQLite file, no other services. The frontend is plain ES modules
  with no build step.

The details of each step, the maximum of each score component, a code map and the tables are in
[docs/architecture.md](docs/architecture.md) (in Chinese).

## Development

Tests: `pytest`. Frontend module check (needs Node):
`node --experimental-vm-modules scripts/check_frontend.mjs src/firstsignal/web/static/js`.

## Environment variables

All of them are listed with comments in [`.env.example`](.env.example). Everything is optional.

| Variable(s) | What for |
| --- | --- |
| `FS_CONFIG`, `FS_DB`, `FS_INTERVAL`, `FS_SINCE` | config file, SQLite path, scan interval, look-back window |
| `FS_AUTH_USER`, `FS_AUTH_PASS` | HTTP basic auth in front of the whole UI — set both on any reachable server |
| `FS_LLM_BASE_URL`, `FS_LLM_API_KEY`, `FS_LLM_MODEL` (`FS_LLM_FORMAT`) | LLM triage, Chinese headlines, cards, briefs, policy-diff reading |
| `FS_CHAT_TOKEN`, `OPENROUTER_API_KEY`, `FERRYAI_API_KEY`, `FS_CHAT_MODELS` | 问问 AI panel: passphrase + model keys (panel stays off without them) |
| `FS_TG_BOT_TOKEN`/`FS_TG_CHAT_ID`, `FS_FEISHU_WEBHOOK`, `FS_WEBHOOK_URL` | push sinks |
| source keys below | extra sources |

### Keys you need to apply for yourself

| Source | Variable | Without it | Where |
| --- | --- | --- | --- |
| X / Twitter (`x`, X follows) | `X_BEARER_TOKEN` | source skipped | developer.x.com (pay per read) |
| Reddit (`reddit`) | `REDDIT_CLIENT_ID`, `REDDIT_CLIENT_SECRET`, `REDDIT_USER_AGENT` | skipped | reddit.com/prefs/apps |
| Reddit through Apify (`reddit_apify`) | `APIFY_TOKEN` | skipped | console.apify.com (billed per post; daily spend cap in the config) |
| Meta Ad Library (`metaads`) | `META_ADS_TOKEN` | skipped | facebook.com/ads/library/api |
| Brave Search (`brave_search`, custom boards) | `BRAVE_API_KEY` | skipped | api-dashboard.search.brave.com |
| US movers (`polygon_movers`) | `POLYGON_API_KEY` | skipped | polygon.io |
| GitHub | `GITHUB_TOKEN` | works, lower rate limit, no surge / README checks | github.com/settings/tokens |
| Product Hunt | `PRODUCTHUNT_TOKEN` | public feed only | producthunt.com/v2/oauth/applications |
| Hugging Face, V2EX | `HF_TOKEN`, `V2EX_TOKEN` | works, fewer requests / nodes | their settings pages |
| 中文扩散检查 / look-ups | `BOCHA_API_KEY`, `SERPER_API_KEY`, `TAVILY_API_KEY`, `SERPAPI_API_KEY` | that check is skipped | bochaai.com, serper.dev, tavily.com, serpapi.com |
| LLM | `FS_LLM_*` | rule scores only, no AI verdicts / briefs | any OpenAI-compatible provider or Anthropic |

Keys can also be saved per source in the dashboard (信源 page); they are stored in SQLite and never
returned by the API, and a real environment variable wins.

## Your own lists

Some sources read lists you curate yourself. They live in `data/` (git-ignored) and are **not** part
of this repository; `examples/` shows the format:

| File | Used by |
| --- | --- |
| `data/x_watchlist.txt` (or `FS_X_WATCHLIST`) | `x`: accounts to read |
| `data/telegram_channels.txt` | `telegram`: public channels |
| `data/youtube_channels.txt` | `youtube`: channels |
| `data/zhihu_columns.txt` | `zhihu_columns`: 知乎专栏 |

```bash
mkdir -p data && cp examples/telegram_channels.example.txt data/telegram_channels.txt   # then edit
```

## What is not in this repository

- **The account system.** The hosted edition has user accounts, sessions, plans, invites and a user
  admin console. None of that is open source. This edition runs in single-user mode: every request is
  the local operator, with every board, unlimited custom boards and follows, and no login page. To
  restrict access, set `FS_AUTH_USER` / `FS_AUTH_PASS` or put your own auth proxy in front.
- **Private lists** (X accounts, Telegram / YouTube channels, 知乎专栏) — bring your own, see above.
- **Databases, collected data, keys and deployment configuration** of the hosted edition.

Because of this, the following are not available here: sign-up / login, per-user boards and projects
(everyone shares the single user's), plans and quotas, invite codes, and the 管理后台 user console.
The chat panel uses a shared passphrase (`FS_CHAT_TOKEN`) instead of per-user quotas.

## Configuration

`firstsignal.yaml` (start from `firstsignal.example.yaml`):

- `sources`: list of `{name, enabled, params}`; params go to the source constructor.
- `lens`: a name from `lenses/` or a path to a lens YAML.
- `thresholds.min_score` (default 60), `thresholds.candidate_score`, `thresholds.max_cards`.
- `sinks`: `stdout`, `markdown`, `telegram`, `feishu`, `webhook` — skipped when their variables are missing.

A failing source (missing key, network error, API change) is reported in the run stats and never
stops the run.

## Writing a source

```python
# src/firstsignal/sources/lobsters.py  (then import it in sources/__init__.py)
from datetime import datetime
from ..models import RawItem
from ._http import make_client, parse_iso
from .base import Source, register

@register
class LobstersSource(Source):
    name = "lobsters"
    layer = "discussion"          # fact | primary | money | hype | discussion

    def __init__(self, config=None, client=None):
        self.client = make_client(client)

    def fetch(self, since: datetime) -> list[RawItem]:
        rows = self.client.get("https://lobste.rs/newest.json").json()
        return [RawItem(source=self.name, layer=self.layer, external_id=r["short_id"],
                        url=r["url"] or r["comments_url"], title=r["title"],
                        published_at=parse_iso(r["created_at"]), metrics={"score": r["score"]})
                for r in rows if parse_iso(r["created_at"]) >= since]
```

Raise `SourceSkipped("why")` when credentials are missing.

## Lenses

A lens is a YAML file of weights, keyword groups and risk lists plus the scorer in `lens.py`
(`lenses/barrier_gap.yaml` for tech; `lenses/cn.yaml`, `stocks.yaml`, `crypto.yaml` for the other
boards). Every point awarded is explained in the event's `reasons`.

## Compliance

- Official APIs, public feeds and public pages only; no anti-bot bypass, no CAPTCHA solving, no proxy rotation.
- You are responsible for each platform's terms of service, rate limits and your own keys.
- The risk lists drop events about fraud, carding, account theft and money laundering.

## License

Apache-2.0, see [LICENSE](LICENSE).
