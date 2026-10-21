# Scrapers, Background Scraper, and DMM

## Scraper Execution Model

`ScraperManager` discovers scraper classes dynamically and runs enabled scrapers concurrently.

Enablement is controlled by `SCRAPE_*` settings with context modes:

- `both` / `true`
- `live`
- `background`
- `false`

For URL-based scrapers, each URL can also override context with a suffix:

- `:both` (default when omitted)
- `:live`
- `:background`

Effective execution is the intersection of scraper-level mode (`SCRAPE_*`) and URL-level mode.

Anime-only gates are enforced for specific scrapers (`NYAA_ANIME_ONLY`, `ANIMETOSHO_ANIME_ONLY`, `SEADEX_ANIME_ONLY`, `NEKOBT_ANIME_ONLY`).

### Scraper Timeouts

Each scraper invocation has a context-specific runtime budget:

- `LIVE_SCRAPE_TIMEOUT`
- `BACKGROUND_SCRAPE_TIMEOUT`

`SCRAPER_TIMEOUT_OVERRIDES` accepts a JSON object for provider-specific tuning.
Selectors are case-insensitive and may optionally include a `:live` or
`:background` suffix:

```env
LIVE_SCRAPE_TIMEOUT=10
BACKGROUND_SCRAPE_TIMEOUT=60
SCRAPER_TIMEOUT_OVERRIDES={"Zilean":90,"Jackett:live":20}
```

Resolution order is context-specific scraper override, scraper override, then
the context default. A timeout cancels only the affected scraper invocation;
other providers continue and their results are retained.

Without an explicit override, Jackett and Prowlarr also reserve
`INDEXER_MANAGER_WAIT_TIMEOUT` for cold indexer-manager initialization before
their context-specific scrape budget begins.

`HTTP_CLIENT_TIMEOUT_TOTAL` remains the timeout for one HTTP request. Scraper
budgets cover the complete provider operation, including pagination and retries.

## Indexer Manager (Jackett/Prowlarr)

`IndexerManager` periodically refreshes active indexers:

- Jackett: Torznab indexer listing.
- Prowlarr: indexer and status endpoints.

Refresh interval is `INDEXER_MANAGER_UPDATE_INTERVAL`.

## Ext.to Torznab Bridge

`ExttoScraper` queries an Ext.to-compatible Torznab bridge directly through
`EXTTO_URL`; it does not use Jackett or Prowlarr. Enable it with
`SCRAPE_EXTTO=both` (or a context-specific mode).

Ext.to limits broad searches to 1,000 results. The scraper avoids that upstream
limit by searching each requested title and its season/episode variants instead
of catalog-wide terms. It sends the standard Torznab categories advertised by
the bridge's `t=caps` endpoint (`2000` for movies, `5000` for series) and
requests results sorted by seeders descending (`sort=seeds&order=desc`).
Ordering is what a single page can contain: ext.to's `q` is a loose OR match
(`Show S07E04` returns ~1000 torrents), so sorted by seeders a fresh episode
sits under older, popular seasons and the page matched no episode at all. A
**season** query (`Show S07`) therefore asks the bridge to walk the whole result
set in a single request: `pages=20&enrich=0&season=&ep=`, newest-first. The walk
runs on the season query, not the episode one: naming the episode twice (`q=Show
S07E04` together with `season`/`ep`) made ext.to answer with nothing. The `season`/`ep` parameters make the bridge keep only the
releases that can hold that episode while still reading every page, so the
~1000-result cap costs time but never precision. The season is the target and
the episode only narrows it: `S07E04`, `S7E4`, `7x04` and a range such as
`S07E04E05` count, and so does a season pack (`S07.Complete`, or a multi-season
`S06-S07`) because a pack holds the episode. A release of another season, or of
another episode of the same season, is never kept. `EXTTO_INCLUDE_SEASON_PACKS`
(default true) turns the pack rule off; a pack whose title names no season at
all ("Complete Series") cannot be matched by season either way. Each ext.to page is a Cloudflare-bypassed FlareSolverr round
trip, so walking pages from here would pay the challenge once per page and time
out — one request pays it once. Every walked row is inspected and the rows
naming the requested episode are kept; the parser downstream stays the
authority on validity, and nothing is cut at the first match, so no quality it
would accept is dropped. Those rows are resolved per release through
`t=download`, and no query enriches in the feed: a page with enrichment costs
~30s (up to 20 magnet round trips) against ~3s without, while the rows that
survive filtering are resolved individually anyway, best-seeded first, because
each is a bridge round trip and 49 releases cost ~63s of one scrape.
`EXTTO_RESOLVE_MAX_ITEMS` (default 0 = no cap) is only a safety valve: nothing
is discarded by default. Resolution runs as a sliding window that only starts a
release while the budget still has room — the reserve is
`min(2.0, budget × 0.1)` seconds — so a slower host resolves fewer (still the
best-seeded) releases instead of launching work it has to cancel; a fixed item
cap could not know how slow the host is. Each scrape logs the outcome
(`N row(s) after filtering, M resolved, K unresolved, T torrent(s) returned`), so
a truncated resolution is visible instead of looking like a small result set. Comet's own CPU cost is negligible next to
this: parsing and filtering a 1000-row walk response takes ~33ms. A redirect to
the release page instead of a magnet is retried once, not three times, while `EXTTO_EPISODE_PAGES`
(default 0 = the bridge's full ~1000-result walk) caps the depth and the scrape
deadline still wins if resolution would be starved. Title and season queries
keep the seeder-sorted single page. Merged results are ordered by seeders
before resolution, so a spent resolution budget is never spent on weaker
releases.
Ext.to's native category IDs (`1`/`2`) are not used: in that mode the bridge
can return group-level magnets shared by distinct releases, which would
collapse separate torrents under one infohash. A feed magnet whose display name
matches the release's own title is already the correct per-release magnet and
is used as-is. The remaining results are resolved through the bridge's
`t=download` endpoint — either the link supplied in the feed or one built from
a release details link — before processing the torrent. The scraper
deduplicates releases returned by several title queries before resolving them,
so each magnet costs at most one bridge round-trip per scrape. Resolution runs
concurrently across the remaining items (`EXTTO_RESOLVE_CONCURRENCY`, default
4 — a process-wide cap shared by every concurrent Ext.to scrape) with a
per-request timeout (`EXTTO_RESOLVE_TIMEOUT`, default 20s) and retries
transient bridge failures (`EXTTO_RESOLVE_ATTEMPTS`, default 3;
`EXTTO_RESOLVE_RETRY_DELAY`, default 1s). Title queries are sent at most
`EXTTO_SEARCH_CONCURRENCY` at a time (default 2 — again shared process-wide) so
a burst of aliases queues on the client instead of consuming each request's
search timeout while waiting for a bridge session. Each query requests
`EXTTO_RESULT_LIMIT` results (default 50; the bridge caps at 100). After
`EXTTO_RESOLVE_MAX_FAILURES` consecutive failures (default 6) the scraper stops
resolving and uses validated search magnets. The resolution phase is capped at
the smaller of `EXTTO_RESOLVE_BUDGET` seconds (default 450) and the scraper's
own timeout minus a safety margin, so partial results are returned instead of
being cancelled by the scraper timeout. Resolved magnets are also checked
against the release title, so when the bridge returns a sibling release's
magnet it is retried and, if the mismatch persists, skipped.

The bridge resolves each magnet through FlareSolverr and serves requests from a
single-threaded HTTP server, so raising `EXTTO_RESOLVE_CONCURRENCY` only queues
work in front of it. Because a search itself can take over a minute, Ext.to uses
`EXTTO_SEARCH_TIMEOUT` (default 180s) instead of the shared indexer timeout, and
background scrapes get `EXTTO_BACKGROUND_TIMEOUT` (default 600s) and live
scrapes get `EXTTO_LIVE_TIMEOUT` (default 120s) instead of the generic
30-second budget. Ext.to still works best in background mode
(`SCRAPE_EXTTO=background`) because the first search for a title can take
around 40 seconds; the bridge cache makes repeat searches fast. Set
`SCRAPER_TIMEOUT_OVERRIDES` only to use a different budget, e.g.
`{"Extto":900}`.

## Torrent Orchestration

`TorrentManager` combines:

1. cached torrents from DB
2. live scraper results
3. filter pass (`filter_worker`)
4. ranking pass (`rank_worker`)
5. async cache write queue

## Background Scraper

`BackgroundScraperWorker` provides autonomous discovery/scraping cycles with:

- distributed lock (`background_scraper_lock`)
- queue watermark/hard-cap policy
- run budgeting (`BACKGROUND_SCRAPER_RUN_TIME_BUDGET`)
- pause/resume/start/immediate-stop controls
- a cancellable drain mode that finishes the active run before stopping
- dead-item requeue API
- run history and SLO-style status output

Dashboard APIs are under `/admin/api/background-scraper/*`.

## DMM Ingester

`DMMIngester` downloads and ingests DMM hashlist data into local DB tables:

- `dmm_entries`
- `dmm_ingested_files`

It runs in cycles controlled by `DMM_INGEST_*` settings and uses a distributed lock to avoid concurrent ingests across instances.

## Debrid Account Snapshot Scraper

`debrid_account_scraper.py` can sync user account magnets and merge matched account torrents into stream results.

Legacy account-derived cache associations can be audited and repaired manually
through `python -m comet.db_cli cleanup-debrid-account`. The stream request path
does not perform this validation or cleanup.

Relevant controls:

- `DEBRID_ACCOUNT_SCRAPE_REFRESH_INTERVAL`
- `DEBRID_ACCOUNT_SCRAPE_CACHE_TTL`
- `DEBRID_ACCOUNT_SCRAPE_MAX_SNAPSHOT_ITEMS`
- `DEBRID_ACCOUNT_SCRAPE_MAX_MATCH_ITEMS`

## Next

- [Database and Operations](05-database-and-operations.md)
