import asyncio
import os
import re
import threading
import weakref
import xml.etree.ElementTree as ET
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

import aiohttp

from comet.core.constants import INDEXER_TIMEOUT
from comet.core.logger import logger
from comet.core.models import settings
from comet.core.scrape import ScrapeContext
from comet.scrapers.base import deduplicate_torrents, gather_with_error_logging
from comet.scrapers.jackett import JackettScraper
from comet.scrapers.models import ScrapeRequest, ScrapeResult
from comet.utils.formatting import normalize_info_hash

class _NoMagnetRedirect(Exception):
    """The bridge redirected to the release page instead of a magnet.

    Retried ONCE (the bridge's page fetch does recover sometimes) but not the
    full three attempts with backoff: a dead release then costs ~2 tries instead
    of ~6s of retries, and a scrape can hold several.
    """


_TORZNAB_ATTR = "{http://torznab.com/schemas/2015/feed}attr"
# S07E04 / S7E4 / 7x04 — one episode, however the release spells it — plus the
# multi-episode forms (S07E04E05, S07E04-E05, S07E04-05) which name several
# episodes of the SAME season.
_RE_SE_MARKER = re.compile(r"^(?:s(\d{1,2})e(\d{1,4})|(\d{1,2})x(\d{1,4}))$")
# An episode range names two episodes of one season: S07E04E05, S07E04-E05,
# S07E04-05. Read from the RAW title, because tokenisation flattens the hyphen.
# The two-digit minimum on the bare form keeps "S07E04-5.1" (audio) out.
_RE_EPISODE_RANGE = re.compile(
    r"s(\d{1,2})[\s._-]*e(\d{1,4})[\s._-]*"
    r"(?:e[\s._-]*(\d{1,4})|-[\s._-]*e?[\s._-]*(\d{2,4})(?!\d))"
)
# A season on its own: s07 / season.7 — the pack marker.
_RE_SEASON_TOKEN = re.compile(r"^(?:s(\d{1,2})|season(\d{1,2}))$")
# A multi-season pack names a range: S01-S03 / S01-03 / S01 - S03.
# Leave room for the results to reach the manager before its own timeout.
_RESOLVE_RESERVE = 2.0

_RE_SEASON_RANGE = re.compile(r"s(\d{1,2})[\s._-]*-[\s._-]*s?(\d{1,2})(?!\d)")
# ext.to stops returning browse results past ~1000 rows, so that is how deep a
# query's result set can go regardless of how many pages we are willing to read.
_EXT_TO_RESULT_CEILING = 1000
# A season pack holds the requested episode, so it is a valid result even though
# its title names no episode: the target is always the SEASON and the episode
# only narrows it. Packs written with season markers match (S07.Complete,
# S06-S07, S01-S07); a pack naming no season at all ("Complete Series") cannot
# be matched by season and is not returned by a filtered walk.
_INCLUDE_SEASON_PACKS = os.environ.get(
    "EXTTO_INCLUDE_SEASON_PACKS", "true"
).strip().lower() not in ("0", "false", "no", "off")
_RESOLVE_SEMAPHORES = weakref.WeakKeyDictionary()
_RESOLVE_SEMAPHORES_LOCK = threading.Lock()
_SEARCH_SEMAPHORES = weakref.WeakKeyDictionary()
_SEARCH_SEMAPHORES_LOCK = threading.Lock()


def _search_semaphore() -> asyncio.Semaphore:
    """Share one in-flight search cap across concurrent Ext.to scrapes."""

    loop = asyncio.get_running_loop()
    with _SEARCH_SEMAPHORES_LOCK:
        semaphore = _SEARCH_SEMAPHORES.get(loop)
        if semaphore is None:
            semaphore = asyncio.Semaphore(
                settings.EXTTO_SEARCH_CONCURRENCY or 2
            )
            _SEARCH_SEMAPHORES[loop] = semaphore
        return semaphore


def _resolve_semaphore() -> asyncio.Semaphore:
    """Share one in-flight resolution cap across concurrent Ext.to scrapes."""

    loop = asyncio.get_running_loop()
    with _RESOLVE_SEMAPHORES_LOCK:
        semaphore = _RESOLVE_SEMAPHORES.get(loop)
        if semaphore is None:
            semaphore = asyncio.Semaphore(
                settings.EXTTO_RESOLVE_CONCURRENCY or 4
            )
            _RESOLVE_SEMAPHORES[loop] = semaphore
        return semaphore


class ExttoScraper(JackettScraper):
    """Search Ext.to's Torznab bridge with title-scoped Comet queries."""

    # Standard Torznab categories advertised by the bridge's t=caps endpoint.
    # Ext.to's native IDs (1/2) return group-level magnets shared by distinct
    # releases, so per-release results require standard mode.
    _CATEGORY_BY_MEDIA_TYPE = {"movie": 2000, "series": 5000}

    # The bridge occasionally returns the magnet of a sibling release instead of
    # the requested one. These groups distinguish releases that share a title.
    _QUALITY_TOKEN_GROUPS = (
        frozenset({"2160p", "4k", "uhd"}),
        frozenset({"1080p", "1080i"}),
        frozenset({"720p"}),
        frozenset({"576p", "480p", "360p"}),
        frozenset({"hdr", "hdr10", "dv", "dolbyvision"}),
        frozenset({"x264", "h264", "avc"}),
        frozenset({"x265", "h265", "hevc"}),
    )
    _TITLE_MATCH_THRESHOLD = 0.7

    async def _fetch_extto_items(
        self,
        query: str,
        media_type: str,
        *,
        sort: str = "seeds",
        offset: int = 0,
        pages: int = 1,
        enrich: bool = True,
        season: int | None = None,
        episode: int | None = None,
    ) -> list[dict]:
        """One page of bridge results for a query.

        The bridge passes ext.to's text search straight through, and that
        search is a loose OR: "Show S07E04" matches ~1000 torrents. Ordering
        therefore decides what a single page contains — sorted by seeders the
        fresh episode sits under older, popular seasons, while newest-first
        puts it on page 1. `offset` walks further pages.
        """

        category = self._CATEGORY_BY_MEDIA_TYPE[media_type]
        params = {
            "t": "search",
            "q": query,
            "cat": category,
            "limit": settings.EXTTO_RESULT_LIMIT or 50,
            "sort": sort,
            "order": "desc",
        }
        if offset:
            params["offset"] = offset
        if pages > 1:
            # The bridge walks N ext.to pages on ONE FlareSolverr session: the
            # Cloudflare challenge is paid once instead of once per page.
            params["pages"] = pages
        if pages > 1 and season is not None:
            # The bridge filters a deep walk by the target, so a ~1000-row
            # loose match set comes back as the releases that can hold this
            # episode (plus its season pack) instead of raw noise.
            params["season"] = season
            if episode is not None:
                params["ep"] = episode
        if not enrich:
            # Enrichment costs one FlareSolverr round trip per magnet (up to 20
            # per page) and we discard most rows anyway, so the magnet is
            # resolved per kept release instead. Measured on the live bridge:
            # an enriched page takes ~30s, the same page unenriched ~3s.
            params["enrich"] = "0"
        async with self.session.get(
            self.url,
            params=params,
            timeout=settings.EXTTO_SEARCH_TIMEOUT or INDEXER_TIMEOUT,
        ) as response:
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            body = await response.text()

        root = ET.fromstring(body)
        items = []
        for element in root.findall(".//item"):
            parsed = self._parse_item(element)
            if parsed is not None:
                items.append(parsed)
        return items

    async def _search_query_pages(
        self,
        query: str,
        media_type: str,
        *,
        season: int | None = None,
        episode: int | None = None,
        deep: bool = False,
        deadline: float | None = None,
    ) -> list[dict]:
        """Fetch a query's results, walking the whole result set for an episode.

        ext.to returns a loose OR match set: the query that names the episode
        ("Show S07E04") matches ~1000 torrents, so one page — however ordered —
        cannot be trusted to hold the release. Such a query asks the bridge to
        walk the whole set in a SINGLE request (`pages`), newest-first, because
        each page fetch is a Cloudflare-bypassed round trip: issuing one request
        per page from here would pay the challenge once per page and blow the
        scrape timeout.

        Every row of the walk is inspected, and the rows naming the requested
        episode are kept for the parser downstream — which remains the authority
        on validity. The walk is not stopped at the first match, so no quality
        the parser would accept is dropped; the bridge's own request budget and
        this scrape's deadline bound the work.

        Title and season queries keep the single seeder-sorted page they always
        used: they are not hunting one release, and season packs cover older
        episodes that no episode-query walk would reach either.
        """

        if not deep:
            rows = await self._fetch_extto_items(query, media_type, enrich=False)
            if season is None:
                return rows
            # Every query is held to the request: a release naming another
            # season or another episode is dropped here instead of costing a
            # magnet resolution round trip only for the manager to discard it.
            # Releases naming no season at all are kept for the manager, whose
            # parser understands absolute numbering.
            return [
                row for row in rows
                if self._target_state(row["_title"], season, episode) != "wrong"
            ]

        pages = settings.EXTTO_EPISODE_PAGES or _EXT_TO_RESULT_CEILING // (
            settings.EXTTO_RESULT_LIMIT or 50
        )
        loop = asyncio.get_running_loop()
        if deadline is not None and deadline - loop.time() <= 0:
            logger.debug(
                f"Ext.to: no budget left to walk {query!r}; skipping the query"
            )
            return []

        items = await self._fetch_extto_items(
            query,
            media_type,
            sort="age",
            pages=pages,
            enrich=False,
            season=season,
            episode=episode,
        )
        # The bridge already filters a deep walk, but an older bridge returns
        # the raw set; this keeps the walk's promise either way (including the
        # season packs, which hold the episode).
        matched = [
            item for item in items
            if self._matches_target(item["_title"], season, episode)
        ]
        target = (
            f"S{season:02d}E{episode:02d}" if episode is not None
            else f"season {season}"
        )
        logger.debug(
            f"Ext.to: {query!r} walked {len(items)} row(s) over {pages} page(s) "
            f"in one bridge request, {len(matched)} for {target}"
        )
        return matched

    async def _resolve_pending_items(self, items: list[dict], *, deadline=None) -> None:
        """Resolve per-release magnets, falling back to validated feed magnets."""

        pending = [item for item in items if item["_needs_resolution"]]
        if not pending:
            return

        # Resolution is one bridge round trip per release (~1-3s through
        # FlareSolverr) and it is the dominant cost once the walk returns its
        # rows: 49 releases took 63s of a 79s scrape. The addon cannot use
        # dozens of streams for one episode anyway, and `items` is ordered by
        # seeders, so the tail is dropped rather than paid for.
        resolve_cap = settings.EXTTO_RESOLVE_MAX_ITEMS or 0
        if resolve_cap > 0 and len(pending) > resolve_cap:
            logger.warning(
                f"Ext.to: EXTTO_RESOLVE_MAX_ITEMS={resolve_cap} drops "
                f"{len(pending) - resolve_cap} of {len(pending)} release(s)"
            )
            dropped = pending[resolve_cap:]
            pending = pending[:resolve_cap]
            for item in dropped:
                items.remove(item)

        remaining = None
        if deadline is not None:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                for item in pending:
                    item["_magnet"] = item["_fallback_magnet"]
                return

        budget = settings.EXTTO_RESOLVE_BUDGET
        if remaining is not None:
            budget = remaining if not budget else min(budget, remaining)

        semaphore = _resolve_semaphore()
        max_failures = settings.EXTTO_RESOLVE_MAX_FAILURES or 6
        failure_state = {"consecutive": 0, "tripped": False}

        async def resolve_one(item):
            async with semaphore:
                if failure_state["tripped"]:
                    item["_magnet"] = item["_fallback_magnet"]
                    return
                try:
                    item["_magnet"] = await self.resolve_download_url(
                        item["_download_url"], item["_title"]
                    )
                    failure_state["consecutive"] = 0
                except Exception as e:
                    failure_state["consecutive"] += 1
                    fallback = item["_fallback_magnet"]
                    item["_magnet"] = fallback
                    if failure_state["consecutive"] >= max_failures:
                        if not failure_state["tripped"]:
                            failure_state["tripped"] = True
                            logger.warning(
                                "Ext.to: "
                                f"{failure_state['consecutive']} consecutive "
                                "resolution failures; using search magnets "
                                "for remaining items"
                            )
                    elif not fallback:
                        logger.warning(
                            f"Ext.to: skipping unresolved item "
                            f"{item['_title']!r}: {type(e).__name__}: {e}"
                        )

        # Resolution runs as a sliding window, not "launch everything and
        # cancel what did not finish": on a slow host (a busy VPS, a slow
        # FlareSolverr) the old shape launched the whole queue, cancelled most
        # of it at the budget and left that work running at the bridge. Here a
        # new release is only started while the budget still has room, so a
        # slower machine simply resolves fewer releases instead of failing.
        queue = list(pending)
        running: dict = {}
        deadline_budget = (
            None if budget is None
            else asyncio.get_running_loop().time() + budget
        )
        window = max(1, settings.EXTTO_RESOLVE_CONCURRENCY or 4)
        # Keep a slice of the budget for the results to reach the manager, but
        # never so much that a short budget cannot resolve anything at all.
        reserve = min(_RESOLVE_RESERVE, (budget or 0) * 0.1)

        def budget_left() -> bool:
            return (
                deadline_budget is None
                or asyncio.get_running_loop().time() < deadline_budget - reserve
            )

        try:
            while queue or running:
                while queue and len(running) < window and budget_left():
                    item = queue.pop(0)
                    running[asyncio.create_task(resolve_one(item))] = item
                if not running:
                    break
                timeout = None
                if deadline_budget is not None:
                    timeout = max(0.0, deadline_budget - asyncio.get_running_loop().time())
                done, _pending = await asyncio.wait(
                    list(running), timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    running.pop(task, None)
                if not done:
                    break
        except BaseException:
            # The scrape was cancelled (usually by the manager timeout).
            # Stop resolving immediately instead of leaving work queued at the
            # bridge, which would keep slowing down later scrapes.
            for task in list(running) + list(queue):
                if hasattr(task, "cancel"):
                    task.cancel()
            await asyncio.gather(*running, return_exceptions=True)
            raise

        if running:
            logger.warning(
                f"Ext.to: resolution budget spent; {len(running) + len(queue)} "
                f"release(s) left unresolved"
            )
            for task, item in list(running.items()):
                task.cancel()
                if item["_magnet"] is None:
                    item["_magnet"] = item["_fallback_magnet"]
            await asyncio.gather(*running, return_exceptions=True)
        for item in queue:
            item["_magnet"] = item["_fallback_magnet"]

    def _build_results(self, items: list[dict]) -> list[dict]:
        results = []
        for item in items:
            magnet = item["_magnet"]
            info_hash = item["_info_hash"]
            if magnet:
                info_hash = self._extract_info_hash(magnet) or info_hash
            link = None
            if not magnet and not item["_needs_resolution"]:
                link = item["_link"] or None
            if not magnet and not info_hash and not link:
                continue
            results.append(
                {
                    "Title": item["_title"],
                    "Link": link,
                    "InfoHash": info_hash,
                    "MagnetUri": magnet,
                    "Seeders": item["_seeders"],
                    "Size": item["_size"],
                    "Tracker": item["_tracker"],
                }
            )
        return results

    async def fetch_extto_results(self, query: str, media_type: str) -> list[dict]:
        items = await self._fetch_extto_items(query, media_type)
        await self._resolve_pending_items(items)
        return self._build_results(items)

    @staticmethod
    def _parse_size(value: str | None) -> int | None:
        try:
            return int(value) if value else None
        except ValueError:
            return None

    @staticmethod
    def _parse_seeders(value: str | None) -> int | None:
        try:
            return int(value) if value else None
        except ValueError:
            return None

    @staticmethod
    def _extract_info_hash(magnet_url: str) -> str | None:
        """Pull the btih infohash out of a magnet URI (mirrors debrid-cacher)."""

        marker = "urn:btih:"
        index = magnet_url.lower().find(marker)
        if index < 0:
            return None
        rest = magnet_url[index + len(marker) :]
        hash_characters = []
        for character in rest:
            if character.isalnum():
                hash_characters.append(character)
            else:
                break
        if not hash_characters:
            return None
        return normalize_info_hash("".join(hash_characters))

    @staticmethod
    def _is_download_url(raw_url: str) -> bool:
        return dict(parse_qsl(urlsplit(raw_url).query)).get("t") == "download"

    def _download_url_for(self, link: str) -> str:
        """Build a per-release bridge download URL from a details link."""

        if not link:
            return ""
        if self._is_download_url(link):
            return link

        parts = urlsplit(link)
        hostname = parts.hostname or ""
        if parts.scheme not in {"http", "https"} or not (
            hostname == "ext.to" or hostname.endswith(".ext.to")
        ):
            return ""

        bridge = urlsplit(self.url)
        query = dict(parse_qsl(bridge.query))
        query.update({"t": "download", "guid": link})
        return urlunsplit(
            (bridge.scheme, bridge.netloc, bridge.path, urlencode(query), "")
        )

    def _parse_item(self, element) -> dict | None:
        """Parse one Torznab <item> without network calls."""

        try:
            attrs = {
                attr.get("name"): attr.get("value")
                for attr in element.findall(f".//{_TORZNAB_ATTR}")
            }
            link = element.findtext("link") or ""
            guid = element.findtext("guid") or ""
            title = element.findtext("title") or ""
            magnet = attrs.get("magneturl") or ""
            if not magnet:
                enclosure = element.find("enclosure")
                if enclosure is not None:
                    magnet = enclosure.get("url") or ""
            if not magnet and guid.lower().startswith("magnet:"):
                magnet = guid
            if not magnet and link.lower().startswith("magnet:"):
                magnet = link
            if magnet and not magnet.lower().startswith("magnet:"):
                # The feed's enclosure carries the bridge's deferred
                # t=download link when enrichment is off. That is not a magnet:
                # treating it as one marked the item resolved and dropped it
                # (no infohash), which silently threw away every walked row.
                magnet = ""

            magnet_matches = bool(magnet) and self._magnet_matches_title(magnet, title)
            download_url = self._download_url_for(link)
            info_hash = attrs.get("infohash")
            if download_url and not magnet_matches:
                info_hash = None
            return {
                "_title": title,
                "_link": link,
                # A feed magnet whose display name matches this release is
                # already the per-release magnet. Resolving it again would only
                # add a FlareSolverr round-trip through the bridge, which is
                # both slow and serialized upstream.
                "_magnet": magnet if magnet_matches else None,
                "_fallback_magnet": magnet if magnet_matches else None,
                "_info_hash": normalize_info_hash(info_hash) if info_hash else None,
                "_seeders": self._parse_seeders(attrs.get("seeders")),
                "_size": self._parse_size(
                    attrs.get("size") or element.findtext("size")
                ),
                "_tracker": attrs.get("indexername") or "Ext.to",
                "_needs_resolution": bool(download_url) and not magnet_matches,
                "_download_url": download_url,
            }
        except Exception as e:
            logger.warning(f"Ext.to: skipping malformed item: {type(e).__name__}: {e}")
            return None

    @classmethod
    def _release_tokens(cls, value: str) -> set[str]:
        return set(re.findall(r"[a-z0-9]+", unquote(value).lower()))

    @classmethod
    def _episode_marker(cls, value: str) -> str | None:
        """Return a normalized "sxxeyy" marker when the text names one episode.

        Accepts the forms releases use interchangeably (S07E04, S7E4, 7x04), so
        an item title can be compared against the query that asked for it.
        """

        marks = cls._episode_marks(value)
        return next(iter(marks)) if marks else None

    @classmethod
    def _episode_marks(cls, value: str) -> set[str]:
        """Every "sxxeyy" marker a title names (a range names several)."""

        raw = (value or "").lower()
        marks: set[str] = set()
        for token in cls._release_tokens(raw):
            match = _RE_SE_MARKER.match(token)
            if not match:
                continue
            season = int(match.group(1) or match.group(3))
            episode = int(match.group(2) or match.group(4))
            marks.add(f"s{season:02d}e{episode:02d}")
        for match in _RE_EPISODE_RANGE.finditer(raw):
            season = int(match.group(1))
            marks.add(f"s{season:02d}e{int(match.group(2)):02d}")
            marks.add(f"s{season:02d}e{int(match.group(3) or match.group(4)):02d}")
        return marks

    @classmethod
    def _season_marks(cls, value: str) -> set[int]:
        """Every season a title names (S07, Season 7, S07E04, S01-S07)."""

        seasons = {int(mark[1:3]) for mark in cls._episode_marks(value)}
        for token in cls._release_tokens(value or ""):
            match = _RE_SEASON_TOKEN.match(token)
            if match:
                seasons.add(int(match.group(1)))
        # S01-S03 covers 1, 2 and 3: the seasons in between belong to the pack
        # even though no marker names them.
        for match in _RE_SEASON_RANGE.finditer((value or "").lower()):
            low, high = int(match.group(1)), int(match.group(2))
            if low <= high and high - low <= 20:
                seasons.update(range(low, high + 1))
        return seasons

    @classmethod
    def _season_marker(cls, value: str) -> int | None:
        """The first season a title names, if any."""

        seasons = cls._season_marks(value)
        return min(seasons) if seasons else None

    @classmethod
    def _target_state(
        cls, title: str, season: int | None, episode: int | None
    ) -> str:
        """Classify a release against the request: target / pack / wrong / unknown.

        "unknown" is a title that names no season at all — an absolute-numbered
        release ("Show - 04", common for anime) cannot be judged here, so it is
        left for the manager's episode parser instead of being dropped.
        """

        if season is None:
            return "unknown"
        seasons = cls._season_marks(title)
        if not seasons:
            return "unknown"
        if season not in seasons:
            return "wrong"
        marks = cls._episode_marks(title)
        if not marks:
            return "pack" if _INCLUDE_SEASON_PACKS else "wrong"
        if episode is None:
            return "target"
        return "target" if f"s{season:02d}e{episode:02d}" in marks else "wrong"

    @classmethod
    def _matches_target(
        cls, title: str, season: int | None, episode: int | None
    ) -> bool:
        """Whether a release can hold the requested episode.

        A season pack contains the episode, so it is kept alongside the
        episode's own releases — dropping packs would hide a perfectly good
        source for every episode of that season.
        """

        if season is None:
            return True
        # The season is always the target: another season, or a title naming no
        # season at all, is never a match.
        if season not in cls._season_marks(title):
            return False
        marks = cls._episode_marks(title)
        if not marks:
            # A season-level release: the pack holds the requested episode.
            return _INCLUDE_SEASON_PACKS
        if episode is None:
            return True  # any episode of the season satisfies a season target
        # A range counts when it covers the episode; another episode never does.
        return f"s{season:02d}e{episode:02d}" in marks

    @classmethod
    def _magnet_matches_title(cls, magnet: str, title: str) -> bool:
        """Reject magnets the bridge resolved for a sibling release."""

        dn = dict(parse_qsl(urlsplit(magnet).query)).get("dn")
        if not dn or not title:
            return True

        magnet_tokens = cls._release_tokens(dn)
        title_tokens = cls._release_tokens(title)
        if not magnet_tokens or not title_tokens:
            return True

        def quality_groups(tokens):
            return {
                index
                for index, group in enumerate(cls._QUALITY_TOKEN_GROUPS)
                if tokens & group
            }

        magnet_groups = quality_groups(magnet_tokens)
        title_groups = quality_groups(title_tokens)
        if magnet_groups and title_groups and magnet_groups != title_groups:
            return False

        overlap = len(magnet_tokens & title_tokens)
        union = len(magnet_tokens | title_tokens)
        return overlap / union >= cls._TITLE_MATCH_THRESHOLD

    async def resolve_download_url(
        self, raw_url: str, expected_title: str | None = None
    ) -> str:
        """Resolve Ext.to's Torznab download endpoint to its magnet URI.

        The bridge intermittently redirects to the Cloudflare-protected release
        page or returns 502/504 while Ext.to is slow, so failures are retried
        before the item is dropped.
        """

        parts = urlsplit(raw_url)
        query = dict(parse_qsl(parts.query))
        query.setdefault("t", "download")
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))

        attempts = settings.EXTTO_RESOLVE_ATTEMPTS or 3
        retry_delay = settings.EXTTO_RESOLVE_RETRY_DELAY or 1
        redirect_failures = 0
        for attempt in range(1, attempts + 1):
            try:
                magnet = await self._resolve_download_url_once(url)
                if expected_title and not self._magnet_matches_title(
                    magnet, expected_title
                ):
                    raise ValueError(
                        f"resolved magnet does not match release {expected_title!r}"
                    )
                return magnet
            except _NoMagnetRedirect as e:
                redirect_failures += 1
                if redirect_failures >= 2 or attempt == attempts:
                    logger.debug(f"Ext.to: no magnet for {raw_url!r}: {e}")
                    raise
                await asyncio.sleep(retry_delay)
            except Exception as e:
                if attempt == attempts:
                    raise
                logger.warning(
                    f"Ext.to: resolution attempt {attempt}/{attempts} failed for "
                    f"{raw_url!r}: {type(e).__name__}: {e}; retrying"
                )
                await asyncio.sleep(retry_delay * attempt)

    async def _resolve_download_url_once(self, url: str) -> str:
        resolve_timeout = aiohttp.ClientTimeout(
            total=settings.EXTTO_RESOLVE_TIMEOUT or 20
        )
        async with self.session.get(
            url, timeout=resolve_timeout, allow_redirects=False
        ) as response:
            location = response.headers.get("Location", "")
            if 300 <= response.status < 400:
                if location.lower().startswith("magnet:"):
                    return location
                raise _NoMagnetRedirect(
                    f"HTTP {response.status} to {location[:70] or 'no location'}"
                )
            if response.status != 200:
                raise RuntimeError(f"HTTP {response.status}")
            body = (await response.text()).strip()

        if body.lower().startswith("magnet:"):
            return body

        root = ET.fromstring(body)
        for item in root.findall(".//item"):
            for attr in item.findall(f".//{_TORZNAB_ATTR}"):
                if attr.get("name") == "magneturl" and attr.get("value"):
                    return attr.get("value")
            for value in (item.findtext("link"), item.findtext("guid")):
                if value and value.lower().startswith("magnet:"):
                    return value
        raise ValueError("Ext.to download response did not contain a magnet URI")

    def _outer_timeout(self, context: ScrapeContext) -> float:
        """Use the manager's budget so resolution finishes before it fires."""

        if self.timeout is not None:
            return self.timeout

        overrides = settings.SCRAPER_TIMEOUT_OVERRIDES
        context_selector = f"extto:{context.value}"
        if context_selector in overrides:
            return overrides[context_selector]
        if "extto" in overrides:
            return overrides["extto"]
        dedicated_timeout = (
            settings.EXTTO_BACKGROUND_TIMEOUT
            if context == ScrapeContext.BACKGROUND
            else settings.EXTTO_LIVE_TIMEOUT
        )
        if dedicated_timeout:
            return dedicated_timeout
        return (
            settings.LIVE_SCRAPE_TIMEOUT
            if context == ScrapeContext.LIVE
            else settings.BACKGROUND_SCRAPE_TIMEOUT
        )

    async def scrape(self, request: ScrapeRequest) -> list[ScrapeResult]:
        if not self.url:
            logger.warning("Ext.to URL is not configured, skipping scrape.")
            return []

        loop = asyncio.get_running_loop()
        outer_timeout = self._outer_timeout(request.context)
        # Leave a margin so partial results reach the manager before its own
        # timeout cancels the scrape and discards everything.
        deadline = loop.time() + max(0.0, outer_timeout - min(2.0, outer_timeout * 0.1))

        search_semaphore = _search_semaphore()

        async def search_one(query: str):
            # Waiting for a search slot must not consume the request's own
            # timeout, otherwise queued queries fail before they are sent.
            if deadline - loop.time() <= 0:
                raise TimeoutError("Ext.to scrape deadline exceeded before search")
            async with search_semaphore:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError(
                        "Ext.to scrape deadline exceeded while queued"
                    )
                async with asyncio.timeout(remaining):
                    return await self._search_query_pages(
                        query,
                        request.media_type,
                        season=request.season,
                        episode=request.episode,
                        deep=query in walk_queries,
                        deadline=deadline,
                    )

        # The deep walk runs on the SEASON query: it names the season (the
        # target) without repeating the episode marker, and the bridge filters
        # its rows to the requested episode. Walking the episode query instead
        # duplicated the marker ("... S01E14 S01E14"), which ext.to answers
        # with nothing, and matched more noise for no benefit.
        walk_queries = set()
        if request.media_type == "series" and request.season is not None:
            walk_queries = {
                f"{title} S{request.season:02d}" for title in request.query_titles
            }

        # The season walk is both the cheapest and the most productive query
        # (measured: 3.3s for 49 usable rows, against ~30s for the seeder-sorted
        # episode query returning the same rows). Run the walks first and only
        # fall back to the title/episode queries when a walk found nothing —
        # which is also what keeps absolute-numbered anime (no season marker)
        # reachable through the title query.
        all_queries = list(request.title_queries(include_episode_variants=True))
        walk_list = [q for q in all_queries if q in walk_queries]
        fallback_list = [q for q in all_queries if q not in walk_queries]

        walked = await gather_with_error_logging(
            (f"Ext.to query {query!r}", search_one(query))
            for query in walk_list
        )
        result_sets = walked
        if not any(walked):
            logger.debug(
                "Ext.to: no season-walk result for %r; trying the title and "
                "episode queries", request.title
            )
            result_sets = walked + await gather_with_error_logging(
                (f"Ext.to query {query!r}", search_one(query))
                for query in fallback_list
            )

        # The same release is returned by several title queries. Deduplicate
        # before resolving so each magnet costs at most one bridge round-trip.
        items = []
        seen_items = set()
        for result_set in result_sets:
            for item in result_set:
                identity = (
                    item["_download_url"]
                    or item["_link"]
                    or item["_fallback_magnet"]
                )
                if identity:
                    if identity in seen_items:
                        continue
                    seen_items.add(identity)
                items.append(item)

        # Several loose queries can each contribute rows; resolve the strongest
        # releases first so a spent resolution budget is never wasted on them.
        items.sort(key=lambda item: item.get("_seeders") or 0, reverse=True)

        await self._resolve_pending_items(items, deadline=deadline)

        seen = set()
        tasks = []
        for result in self._build_results(items):
            identity = (
                result.get("MagnetUri")
                or result.get("Link")
                or result.get("InfoHash")
            )
            if not identity or identity in seen:
                continue
            seen.add(identity)
            tasks.append(
                (
                    f"Ext.to result {identity!r}",
                    self.process_torrent(
                        result, request.media_only_id, request.season
                    ),
                )
            )

        torrents: list[ScrapeResult] = []
        for processed in await gather_with_error_logging(tasks):
            torrents.extend(
                torrent
                for torrent in processed
                if isinstance(torrent, dict) and torrent.get("infoHash")
            )
        final = deduplicate_torrents(torrents)
        unresolved = sum(1 for item in items if not item["_magnet"])
        logger.debug(
            f"Ext.to: {len(items)} row(s) after filtering, "
            f"{len(items) - unresolved} resolved, {unresolved} unresolved, "
            f"{len(final)} torrent(s) returned"
        )
        return final