import asyncio
import base64
from xml.etree import ElementTree as ET
import time
import unittest
from unittest.mock import AsyncMock, patch

from comet.core.models import settings
from comet.core.scrape import ScrapeContext
import comet.scrapers.extto as ext_module
from comet.scrapers.extto import ExttoScraper
from comet.scrapers.models import ScrapeRequest


class _Response:
    def __init__(self, body="", status=200, headers=None):
        self.body = body
        self.status = status
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def text(self):
        return self.body


class _Session:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return next(self.responses)


class ExttoScraperTests(unittest.IsolatedAsyncioTestCase):
    async def test_bridge_download_link_is_resolved_before_processing(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><item>
          <title>Exodus.Gods.and.Kings.2014.1080p</title>
          <link>https://ext.test/api?t=download&amp;id=1</link>
          <torznab:attr name="infohash" value="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" />
          <torznab:attr name="seeders" value="4" />
          <torznab:attr name="size" value="3260000000" />
        </item></channel></rss>
        """
        magnet = "magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        session = _Session([_Response(search), _Response(magnet)])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        results = await scraper.fetch_extto_results(
            "Exodus Gods and Kings 2014", "movie"
        )

        self.assertEqual(results[0]["MagnetUri"], magnet)
        self.assertIsNone(results[0]["Link"])
        self.assertEqual(session.calls[0][1]["params"]["cat"], 2000)
        self.assertEqual(session.calls[0][1]["params"]["sort"], "seeds")
        self.assertEqual(session.calls[0][1]["params"]["order"], "desc")
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(session.calls[1][0], "https://ext.test/api?t=download&id=1")
        self.assertFalse(session.calls[1][1]["allow_redirects"])

    async def test_bridge_redirect_to_magnet_is_not_followed_as_http(self):
        magnet = "magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        session = _Session([_Response(status=302, headers={"Location": magnet})])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        resolved = await scraper.resolve_download_url(
            "https://ext.test/api?t=download&id=2"
        )

        self.assertEqual(resolved, magnet)
        self.assertFalse(session.calls[0][1]["allow_redirects"])

    async def test_details_redirect_is_retried_until_magnet(self):
        magnet = "magnet:?xt=urn:btih:" + "f" * 40
        session = _Session(
            [
                _Response(
                    status=302,
                    headers={"Location": "https://ext.to/some-release/"},
                ),
                _Response(status=302, headers={"Location": magnet}),
            ]
        )
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        with patch.object(settings, "EXTTO_RESOLVE_RETRY_DELAY", 0.01):
            resolved = await scraper.resolve_download_url(
                "https://ext.test/api?t=download&id=4"
            )

        self.assertEqual(resolved, magnet)
        self.assertEqual(len(session.calls), 2)

    async def test_transient_server_error_is_retried(self):
        magnet = "magnet:?xt=urn:btih:" + "e" * 40
        session = _Session([_Response(status=504), _Response(magnet)])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        with patch.object(settings, "EXTTO_RESOLVE_RETRY_DELAY", 0.01):
            resolved = await scraper.resolve_download_url(
                "https://ext.test/api?t=download&id=5"
            )

        self.assertEqual(resolved, magnet)
        self.assertEqual(len(session.calls), 2)

    async def test_mismatched_magnet_is_retried(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><item>
          <title>The Housemaid 2025 1080p WEBRip</title>
          <link>https://ext.test/api?t=download&amp;id=6</link>
        </item></channel></rss>
        """
        wrong = (
            "magnet:?xt=urn:btih:"
            + "9" * 40
            + "&dn=The%20Housemaid%202025%202160p%204k%20WEBRip"
        )
        right = (
            "magnet:?xt=urn:btih:"
            + "8" * 40
            + "&dn=The%20Housemaid%202025%201080p%20WEBRip"
        )
        session = _Session([_Response(search), _Response(wrong), _Response(right)])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        with patch.object(settings, "EXTTO_RESOLVE_RETRY_DELAY", 0.01):
            results = await scraper.fetch_extto_results("Focus", "movie")

        self.assertEqual(results[0]["MagnetUri"], right)
        self.assertEqual(results[0]["InfoHash"], "8" * 40)
        self.assertEqual(len(session.calls), 3)

    async def test_mismatched_search_magnet_is_resolved_per_release(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><item>
          <title>The Housemaid 2025 1080p WEBRip</title>
          <link>https://ext.to/the-housemaid-2025-1080p-webrip/</link>
          <torznab:attr name="infohash" value="9999999999999999999999999999999999999999" />
          <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:9999999999999999999999999999999999999999&amp;dn=The%20Housemaid%202025%202160p%204k%20WEBRip" />
        </item></channel></rss>
        """
        right = (
            "magnet:?xt=urn:btih:"
            + "8" * 40
            + "&dn=The%20Housemaid%202025%201080p%20WEBRip"
        )
        session = _Session([_Response(search), _Response(right)])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        results = await scraper.fetch_extto_results("Focus", "movie")

        self.assertEqual(results[0]["MagnetUri"], right)
        self.assertEqual(results[0]["InfoHash"], "8" * 40)
        self.assertIn("https://ext.test/api?t=download&guid=", session.calls[1][0])

    def test_magnet_title_validation(self):
        match = ExttoScraper._magnet_matches_title
        base = "magnet:?xt=urn:btih:" + "a" * 40

        self.assertTrue(
            match(
                base + "&dn=The%20Housemaid%20(2025)%201080p%20WEBRip",
                "The Housemaid (2025) 1080p WEBRip",
            )
        )
        self.assertFalse(
            match(
                base + "&dn=The%20Housemaid%20(2025)%202160p%204k%20WEBRip",
                "The Housemaid (2025) 1080p WEBRip",
            )
        )
        self.assertFalse(match(base + "&dn=Some%20Other%20Movie", "The Housemaid"))
        self.assertTrue(match(base, "The Housemaid"))

    async def test_result_limit_is_configurable(self):
        session = _Session([_Response("<rss><channel /></rss>")])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        with patch.object(settings, "EXTTO_RESULT_LIMIT", 25):
            await scraper.fetch_extto_results("Focus", "movie")

        self.assertEqual(session.calls[0][1]["params"]["limit"], 25)

    async def test_search_uses_extto_search_timeout(self):
        session = _Session([_Response("<rss><channel /></rss>")])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        with patch.object(settings, "EXTTO_SEARCH_TIMEOUT", 180):
            await scraper.fetch_extto_results("Focus", "movie")

        self.assertEqual(session.calls[0][1]["timeout"], 180)

    def test_manager_timeout_takes_precedence_for_resolution_deadline(self):
        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper.timeout = 42.0

        self.assertEqual(scraper._outer_timeout(ScrapeContext.BACKGROUND), 42.0)
        self.assertEqual(scraper._outer_timeout(ScrapeContext.LIVE), 42.0)

    def test_live_fallback_uses_extto_live_timeout(self):
        scraper = ExttoScraper(None, None, "https://ext.test/api")

        with (
            patch.object(settings, "SCRAPER_TIMEOUT_OVERRIDES", {}),
            patch.object(settings, "EXTTO_LIVE_TIMEOUT", 120.0),
        ):
            self.assertEqual(scraper._outer_timeout(ScrapeContext.LIVE), 120.0)

    async def test_resolve_semaphore_is_shared_per_loop(self):
        from comet.scrapers import extto

        self.assertIs(extto._resolve_semaphore(), extto._resolve_semaphore())

    async def test_circuit_breaker_stops_after_consecutive_failures(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
          <item>
            <title>One 1080p</title>
            <link>https://ext.test/api?t=download&amp;id=1</link>
          </item>
          <item>
            <title>Two 1080p</title>
            <link>https://ext.test/api?t=download&amp;id=2</link>
          </item>
          <item>
            <title>Three 1080p</title>
            <link>https://ext.test/api?t=download&amp;id=3</link>
          </item>
        </channel></rss>
        """
        session = _Session(
            [_Response(search)] + [_Response("not a magnet") for _ in range(2)]
        )
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        with (
            patch.object(settings, "EXTTO_RESOLVE_CONCURRENCY", 1),
            patch.object(settings, "EXTTO_RESOLVE_ATTEMPTS", 1),
            patch.object(settings, "EXTTO_RESOLVE_MAX_FAILURES", 2),
            patch.object(settings, "EXTTO_RESOLVE_RETRY_DELAY", 0.01),
            patch.object(settings, "EXTTO_RESOLVE_BUDGET", None),
        ):
            results = await scraper.fetch_extto_results("Focus", "movie")

        self.assertEqual(results, [])
        self.assertEqual(len(session.calls), 3)

    async def test_resolution_budget_returns_partial_results(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
          <item>
            <title>One 1080p</title>
            <link>https://ext.test/api?t=download&amp;id=1</link>
          </item>
          <item>
            <title>Two 1080p</title>
            <link>https://ext.test/api?t=download&amp;id=2</link>
          </item>
        </channel></rss>
        """
        session = _Session([_Response(search)])
        scraper = ExttoScraper(None, session, "https://ext.test/api")
        fast_magnet = "magnet:?xt=urn:btih:" + "a" * 40
        slow_magnet = "magnet:?xt=urn:btih:" + "b" * 40

        async def fast(_link, _title=None):
            return fast_magnet

        async def slow(_link, _title=None):
            await asyncio.sleep(5)
            return slow_magnet

        resolutions = iter([fast, slow])

        async def resolve(link, title=None):
            return await next(resolutions)(link, title)

        scraper.resolve_download_url = AsyncMock(side_effect=resolve)

        started = time.perf_counter()
        with (
            patch.object(settings, "EXTTO_RESOLVE_CONCURRENCY", 1),
            patch.object(settings, "EXTTO_RESOLVE_BUDGET", 0.05),
        ):
            results = await scraper.fetch_extto_results("Focus", "movie")
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 2)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["MagnetUri"], fast_magnet)

    async def test_series_query_uses_tv_category(self):
        session = _Session([_Response("<rss><channel /></rss>")])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        await scraper.fetch_extto_results("Focus S01", "series")

        self.assertEqual(session.calls[0][1]["params"]["cat"], 5000)

    async def test_infohash_is_derived_from_resolved_magnet(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><item>
          <title>Exodus.Gods.and.Kings.2014.1080p</title>
          <link>https://ext.test/api?t=download&amp;id=9</link>
          <torznab:attr name="seeders" value="4" />
          <torznab:attr name="size" value="3260000000" />
        </item></channel></rss>
        """
        magnet = "magnet:?xt=urn:btih:cccccccccccccccccccccccccccccccccccccccc"
        session = _Session([_Response(search), _Response(magnet)])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        results = await scraper.fetch_extto_results(
            "Exodus Gods and Kings 2014", "movie"
        )

        self.assertEqual(results[0]["InfoHash"], "c" * 40)

    async def test_bad_item_is_skipped_without_losing_query(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
          <item>
            <title>Broken Item</title>
            <link>https://ext.test/api?t=download&amp;id=broken</link>
          </item>
          <item>
            <title>Good Item</title>
            <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:dddddddddddddddddddddddddddddddddddddddd" />
            <torznab:attr name="infohash" value="dddddddddddddddddddddddddddddddddddddddd" />
          </item>
        </channel></rss>
        """
        session = _Session(
            [_Response(search)]
            + [_Response("not a magnet") for _ in range(3)]
        )
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        with patch.object(settings, "EXTTO_RESOLVE_RETRY_DELAY", 0.01):
            results = await scraper.fetch_extto_results("Focus", "movie")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["Title"], "Good Item")
        self.assertEqual(results[0]["InfoHash"], "d" * 40)

    async def test_malformed_seeders_do_not_crash(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><item>
          <title>Junk Seeders</title>
          <torznab:attr name="infohash" value="eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee" />
          <torznab:attr name="seeders" value="N/A" />
        </item></channel></rss>
        """
        session = _Session([_Response(search)])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        results = await scraper.fetch_extto_results("Focus", "movie")

        self.assertIsNone(results[0]["Seeders"])

    async def test_all_download_items_are_resolved_concurrently(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
          <item>
            <title>One</title>
            <link>https://ext.test/api?t=download&amp;id=1</link>
            <torznab:attr name="infohash" value="1111111111111111111111111111111111111111" />
          </item>
          <item>
            <title>Two</title>
            <link>https://ext.test/api?t=download&amp;id=2</link>
            <torznab:attr name="infohash" value="2222222222222222222222222222222222222222" />
          </item>
          <item>
            <title>Three</title>
            <link>https://ext.test/api?t=download&amp;id=3</link>
            <torznab:attr name="infohash" value="3333333333333333333333333333333333333333" />
          </item>
        </channel></rss>
        """
        session = _Session([_Response(search)])
        scraper = ExttoScraper(None, session, "https://ext.test/api")
        scraper.resolve_download_url = AsyncMock(
            side_effect=[
                "magnet:?xt=urn:btih:" + "a" * 40,
                "magnet:?xt=urn:btih:" + "b" * 40,
                "magnet:?xt=urn:btih:" + "c" * 40,
            ]
        )

        results = await scraper.fetch_extto_results("Focus", "movie")

        self.assertEqual(len(results), 3)
        self.assertEqual(scraper.resolve_download_url.await_count, 3)
        self.assertEqual(
            {result["InfoHash"] for result in results},
            {"a" * 40, "b" * 40, "c" * 40},
        )

    async def test_failed_resolution_uses_valid_search_magnet(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
          <item>
            <title>Valid Magnet 1080p</title>
            <link>https://ext.test/api?t=download&amp;id=1</link>
            <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&amp;dn=Valid%20Magnet%201080p" />
          </item>
          <item>
            <title>Untrusted Hash 1080p</title>
            <link>https://ext.test/api?t=download&amp;id=2</link>
            <torznab:attr name="infohash" value="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" />
          </item>
        </channel></rss>
        """
        session = _Session(
            [_Response(search)] + [_Response("not a magnet") for _ in range(6)]
        )
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        with patch.object(settings, "EXTTO_RESOLVE_RETRY_DELAY", 0.01):
            results = await scraper.fetch_extto_results("Focus", "movie")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["Title"], "Valid Magnet 1080p")
        self.assertEqual(results[0]["InfoHash"], "a" * 40)
        self.assertIn("dn=Valid%20Magnet%201080p", results[0]["MagnetUri"])

    async def test_base32_magnet_hash_is_normalized_to_hex(self):
        base32_hash = base64.b32encode(bytes.fromhex("aa" * 20)).decode()
        magnet = f"magnet:?xt=urn:btih:{base32_hash}"
        session = _Session([_Response(status=302, headers={"Location": magnet})])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        resolved = await scraper.resolve_download_url(
            "https://ext.test/api?t=download&id=3"
        )

        self.assertEqual(resolved, magnet)
        self.assertEqual(scraper._extract_info_hash(resolved), "aa" * 20)

    async def test_matching_search_magnet_skips_resolution(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><item>
          <title>Focus 2015 1080p WEBRip</title>
          <link>https://ext.to/focus-2015-1080p-webrip-123/</link>
          <torznab:attr name="infohash" value="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" />
          <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa&amp;dn=Focus%202015%201080p%20WEBRip" />
        </item></channel></rss>
        """
        session = _Session([_Response(search)])
        scraper = ExttoScraper(None, session, "https://ext.test/api")
        scraper.resolve_download_url = AsyncMock()

        results = await scraper.fetch_extto_results("Focus", "movie")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["InfoHash"], "a" * 40)
        scraper.resolve_download_url.assert_not_awaited()
        self.assertEqual(len(session.calls), 1)

    async def test_enclosure_magnet_is_used(self):
        search = """
        <rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><item>
          <title>Focus 2015 1080p WEBRip</title>
          <enclosure url="magnet:?xt=urn:btih:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb&amp;dn=Focus%202015%201080p%20WEBRip" type="application/x-bittorrent" />
        </item></channel></rss>
        """
        session = _Session([_Response(search)])
        scraper = ExttoScraper(None, session, "https://ext.test/api")

        results = await scraper.fetch_extto_results("Focus", "movie")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["InfoHash"], "b" * 40)

    async def test_expired_deadline_skips_resolution(self):
        item = {
            "_title": "Focus 1080p",
            "_download_url": "https://ext.test/api?t=download&id=1",
            "_fallback_magnet": None,
            "_magnet": None,
            "_needs_resolution": True,
        }
        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper.resolve_download_url = AsyncMock()

        await scraper._resolve_pending_items([item], deadline=0)

        scraper.resolve_download_url.assert_not_awaited()

    async def test_search_queries_are_bounded(self):
        active = 0
        peak = 0

        async def fetch(_query, _media_type, **_kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.02)
            active -= 1
            return []

        request = ScrapeRequest(
            media_type="series",
            media_id="tt1:1:1",
            media_only_id="tt1",
            title="A",
            season=1,
            episode=1,
            search_titles=("A", "B", "C", "D"),
            context=ScrapeContext.BACKGROUND,
        )
        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper._fetch_extto_items = fetch

        with (
            patch.object(settings, "EXTTO_SEARCH_CONCURRENCY", 2),
            patch.object(settings, "EXTTO_BACKGROUND_TIMEOUT", 10.0),
        ):
            await scraper.scrape(request)

        self.assertLessEqual(peak, 2)

    async def test_duplicate_release_is_resolved_once_across_title_queries(self):
        item = {
            "_title": "Focus 1080p",
            "_link": "https://ext.to/focus-1080p-1/",
            "_download_url": "https://ext.test/api?t=download&guid=focus",
            "_fallback_magnet": None,
            "_magnet": None,
            "_needs_resolution": True,
            "_info_hash": None,
            "_seeders": 1,
            "_size": 1,
            "_tracker": "Ext.to",
        }
        magnet = "magnet:?xt=urn:btih:" + "d" * 40 + "&dn=Focus%201080p"
        request = ScrapeRequest(
            media_type="series",
            media_id="tt1:1:1",
            media_only_id="tt1",
            title="Focus",
            season=1,
            episode=1,
        )
        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper._fetch_extto_items = AsyncMock(return_value=[item])
        scraper.resolve_download_url = AsyncMock(return_value=magnet)
        scraper.process_torrent = AsyncMock(
            return_value=[{"infoHash": "d" * 40, "fileIndex": None}]
        )

        torrents = await scraper.scrape(request)

        # One fetch per title query: the stub answers with a short page, which
        # ends the episode walk (a full page would continue it).
        self.assertEqual(scraper._fetch_extto_items.await_count, 3)
        self.assertEqual(scraper.resolve_download_url.await_count, 1)
        self.assertEqual(len(torrents), 1)

    async def test_missing_url_skips_scrape(self):
        scraper = ExttoScraper(None, None, None)
        scraper.fetch_extto_results = AsyncMock()
        request = ScrapeRequest(
            media_type="movie",
            media_id="tt1",
            media_only_id="tt1",
            title="Focus",
        )

        torrents = await scraper.scrape(request)

        self.assertEqual(torrents, [])
        scraper.fetch_extto_results.assert_not_awaited()

    async def test_scrape_uses_title_scoped_queries_and_preserves_successes(self):
        request = ScrapeRequest(
            media_type="series",
            media_id="tt123:1:2",
            media_only_id="tt123",
            title="English",
            season=1,
            episode=2,
            search_titles=("English", "Italiano"),
        )
        scraper = ExttoScraper(None, None, "https://ext.test/api")
        resolved_item = {
            "_title": "Release",
            "_link": "",
            "_download_url": "",
            "_fallback_magnet": "magnet:?xt=urn:btih:" + "a" * 40,
            "_magnet": "magnet:?xt=urn:btih:" + "a" * 40,
            "_needs_resolution": False,
            "_info_hash": "a" * 40,
            "_seeders": 1,
            "_size": 1,
            "_tracker": "Ext.to",
        }
        async def fetch(query, media_type, *, sort="seeds", offset=0,
                        pages=1, enrich=True, season=None, episode=None):
            if query.startswith("Italiano"):
                raise RuntimeError("temporary failure")
            # Only the season walk answers; the title/episode fallbacks are
            # skipped once it produces rows.
            return [resolved_item] if query.startswith("English S01") else []

        scraper._fetch_extto_items = AsyncMock(side_effect=fetch)
        scraper.process_torrent = AsyncMock(
            return_value=[
                {
                    "title": "Release",
                    "infoHash": "a" * 40,
                    "fileIndex": None,
                    "seeders": 1,
                    "size": 1,
                    "tracker": "Ext.to",
                    "sources": [],
                }
            ]
        )

        torrents = await scraper.scrape(request)

        self.assertEqual([torrent["infoHash"] for torrent in torrents], ["a" * 40])
        self.assertEqual(
            {call.args[0] for call in scraper._fetch_extto_items.await_args_list},
            {"English", "English S01", "English S01E02", "Italiano", "Italiano S01", "Italiano S01E02"},
        )
        self.assertTrue(
            all(call.args[1] == "series" for call in scraper._fetch_extto_items.await_args_list)
        )

def _search_item(title: str, seeders: int = 1) -> dict:
    slug = title.lower().replace(" ", "-")
    return {
        "_title": title,
        "_link": f"https://ext.to/{slug}-1/",
        "_download_url": f"https://ext.test/api?t=download&guid={slug}",
        "_fallback_magnet": None,
        "_magnet": None,
        "_needs_resolution": False,
        "_info_hash": None,
        "_seeders": seeders,
        "_size": 1,
        "_tracker": "Ext.to",
    }


class ExttoSearchStrategyTests(unittest.IsolatedAsyncioTestCase):
    """Search ordering and depth for the Ext.to bridge.

    The bridge passes ext.to's text search straight through, and that search is
    a loose OR: "Show S07E04" matches ~1000 torrents. With sort=seeds the fresh
    episode sits under older, popular seasons, so a single seeder-sorted page
    matched no episode at all and the addon returned nothing for a release that
    ext.to actually had. Every page is a Cloudflare-bypassed round trip, so the
    walk happens in ONE bridge request (`pages`), not one request per page.
    """

    async def _run(self, query, media_type, rows, season=None, episode=None, deep=True):
        calls = []

        async def fetch(q, _media_type, *, sort="seeds", offset=0, pages=1,
                        enrich=True, season=None, episode=None):
            calls.append({"query": q, "sort": sort, "offset": offset,
                          "pages": pages, "enrich": enrich,
                          "season": season, "episode": episode})
            return rows

        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper._fetch_extto_items = fetch
        return await scraper._search_query_pages(
            query, media_type, season=season, episode=episode, deep=deep
        ), calls

    async def test_the_season_query_carries_the_whole_set(self):
        """The walk runs on the SEASON query, so the marker is never repeated."""

        items, calls = await self._run(
            "Show S01",
            "series",
            [_search_item("Show S01E02 1080p"), _search_item("Show S01E01 1080p")],
            season=1,
            episode=2,
        )

        self.assertEqual(len(calls), 1, "one bridge request, not one per page")
        self.assertNotIn("E02", calls[0]["query"], "the episode lives in the filter")
        self.assertEqual(calls[0]["pages"], 20)
        self.assertEqual(calls[0]["sort"], "age")
        self.assertFalse(calls[0]["enrich"])
        self.assertEqual(calls[0]["season"], 1)
        self.assertEqual(calls[0]["episode"], 2)
        self.assertEqual([item["_title"] for item in items], ["Show S01E02 1080p"])

    async def test_only_the_requested_episode_or_its_season_pack_survives(self):
        rows = [
            _search_item("Show S01E02 1080p"),
            _search_item("Show S01E02 720p"),
            _search_item("Show.S1E2.480p"),
            _search_item("Show S01E02E03 1080p"),      # a range covering E02
            _search_item("Show S01 Complete 1080p"),   # pack: holds the episode
            _search_item("Show S01E01 1080p"),
            _search_item("Show S01E03 1080p"),
            _search_item("Show S02E02 1080p"),         # another season
            _search_item("Show S02 Complete 1080p"),   # another season's pack
        ]

        items, _calls = await self._run("Show S01", "series", rows, season=1, episode=2)

        self.assertEqual(
            [item["_title"] for item in items],
            [
                "Show S01E02 1080p",
                "Show S01E02 720p",
                "Show.S1E2.480p",
                "Show S01E02E03 1080p",
                "Show S01 Complete 1080p",
            ],
        )

    async def test_season_packs_can_be_switched_off(self):
        rows = [_search_item("Show S01 Complete 1080p")]

        with patch.object(ext_module, "_INCLUDE_SEASON_PACKS", False):
            items, _calls = await self._run(
                "Show S01", "series", rows, season=1, episode=2
            )

        self.assertEqual(items, [])

    async def test_multi_season_packs_match_but_unlabelled_ones_cannot(self):
        rows = [
            _search_item("Show S01-S03 Complete 1080p"),
            _search_item("Show.Complete.Series.1080p"),
        ]

        items, _calls = await self._run("Show S02", "series", rows, season=2, episode=5)

        self.assertEqual(
            [item["_title"] for item in items],
            ["Show S01-S03 Complete 1080p"],
            "a pack written with season markers matches; 'Complete Series' names no season",
        )

    async def test_title_and_keyword_queries_keep_the_seeder_sorted_single_page(self):
        for query in ("Show", "latino"):
            with self.subTest(query=query):
                _items, calls = await self._run(
                    query, "series", [_search_item("Show 1080p")], deep=False
                )
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0]["sort"], "seeds")
                self.assertFalse(
                    calls[0]["enrich"],
                    "enrichment costs one round trip per magnet and is always off",
                )
                self.assertEqual(calls[0]["pages"], 1)

    async def test_a_query_with_no_budget_left_is_skipped(self):
        scraper = ExttoScraper(None, None, "https://ext.test/api")
        calls = []

        async def fetch(*_args, **_kwargs):
            calls.append(1)
            return []

        scraper._fetch_extto_items = fetch
        items = await scraper._search_query_pages(
            "Show S01", "series", season=1, episode=2, deep=True,
            deadline=asyncio.get_running_loop().time() - 1,
        )

        self.assertEqual(items, [])
        self.assertEqual(calls, [])

    async def test_episode_marker_accepts_release_spellings(self):
        for title in ("Show S01E02 1080p", "Show.S1E2.720p", "Show.1x02.HDTV"):
            with self.subTest(title=title):
                self.assertEqual(ExttoScraper._episode_marker(title), "s01e02")
        for title in ("Show S01 Complete", "Show 1080p", "Focus 1080p"):
            with self.subTest(title=title):
                self.assertIsNone(ExttoScraper._episode_marker(title))


class TestTargetState(unittest.TestCase):
    """Every Ext.to query is held to the request, not just the deep walk."""

    def test_releases_of_another_season_or_episode_are_wrong(self):
        for title in (
            "The.Rookie.S08E03.720p",
            "The.Rookie.S06E07.1080p",
            "The.Rookie.S07E12.1080p",
            "The.Rookie.S17E09.1080p",
        ):
            with self.subTest(title=title):
                self.assertEqual(
                    ExttoScraper._target_state(title, 7, 4), "wrong"
                )

    def test_the_requested_episode_is_the_target_and_its_pack_is_kept(self):
        self.assertEqual(
            ExttoScraper._target_state("The.Rookie.S07E04.1080p", 7, 4), "target"
        )
        self.assertEqual(
            ExttoScraper._target_state("The.Rookie.S7E4.720p", 7, 4), "target"
        )
        self.assertEqual(
            ExttoScraper._target_state("The.Rookie.S07.Complete", 7, 4), "pack"
        )

    def test_a_title_naming_no_season_is_left_to_the_manager(self):
        """Absolute numbering ("Show - 04") cannot be judged here."""

        self.assertEqual(
            ExttoScraper._target_state("Dragon Ball Super - 04 [1080p]", 7, 4),
            "unknown",
        )

    def test_non_walk_queries_drop_wrong_releases(self):
        rows = [
            _search_item("Show S01E02 1080p"),
            _search_item("Show S02E02 1080p"),
            _search_item("Show S01E03 1080p"),
            _search_item("Show - 02 [1080p]"),
        ]

        async def fetch(_q, _media_type, **_kwargs):
            return rows

        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper._fetch_extto_items = fetch
        items = asyncio.run(
            scraper._search_query_pages(
                "Show", "series", season=1, episode=2, deep=False
            )
        )

        self.assertEqual(
            [item["_title"] for item in items],
            ["Show S01E02 1080p", "Show - 02 [1080p]"],
            "another season/episode is dropped; absolute numbering is kept",
        )


class TestQueryBudget(unittest.IsolatedAsyncioTestCase):
    """The season walk answers first; the slow queries only run when it can't.

    Measured on the live bridge for one episode: the title query cost 31s and
    yielded 2 usable rows, the season walk 3.3s and yielded 49 (the same rows
    the 30s episode query returned). So the fallbacks are a fallback.
    """

    def _request(self):
        return ScrapeRequest(
            media_type="series",
            media_id="tt1:1:2",
            media_only_id="tt1",
            title="Show",
            season=1,
            episode=2,
        )

    async def test_the_walk_alone_is_enough_when_it_finds_rows(self):
        calls = []

        async def fetch(query, _media_type, *, sort="seeds", offset=0, pages=1,
                        enrich=True, season=None, episode=None):
            calls.append(query)
            if query == "Show S01":
                return [_search_item("Show S01E02 1080p")]
            return []

        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper._fetch_extto_items = fetch
        scraper.process_torrent = AsyncMock(
            return_value=[{"title": "Show S01E02 1080p", "infoHash": "a" * 40,
                           "fileIndex": None, "seeders": 1, "size": 1,
                           "tracker": "Ext.to", "sources": []}]
        )

        await scraper.scrape(self._request())

        self.assertEqual(calls, ["Show S01"], "title and episode queries skipped")

    async def test_the_fallbacks_run_when_the_walk_finds_nothing(self):
        calls = []

        async def fetch(query, _media_type, *, sort="seeds", offset=0, pages=1,
                        enrich=True, season=None, episode=None):
            calls.append(query)
            return []

        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper._fetch_extto_items = fetch

        await scraper.scrape(self._request())

        self.assertEqual(
            sorted(calls), ["Show", "Show S01", "Show S01E02"],
            "the fallbacks are what keep absolute-numbered releases reachable",
        )

    async def test_no_query_enriches_in_the_feed(self):
        enrich_flags = []

        async def fetch(query, _media_type, *, sort="seeds", offset=0, pages=1,
                        enrich=True, season=None, episode=None):
            enrich_flags.append((query, enrich))
            return []

        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper._fetch_extto_items = fetch

        await scraper.scrape(self._request())

        self.assertTrue(enrich_flags)
        self.assertFalse(
            any(enrich for _q, enrich in enrich_flags),
            "feed enrichment is always off: ~30s per page against ~3s",
        )


class TestDeferredEnclosure(unittest.TestCase):
    """A feed without enrichment carries t=download links, not magnets.

    Treating that enclosure as a magnet marked every walked row resolved and
    dropped it for having no infohash - the walk found 49 rows and the scrape
    returned none.
    """

    def _item(self, enclosure_url, title="Show S01E02 1080p"):
        root = ET.fromstring(
            f'<rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel><item>'
            f"<title>{title}</title>"
            f"<link>{enclosure_url}</link>"
            f'<enclosure url="{enclosure_url}" length="1" type="application/x-bittorrent"/>'
            f"</item></channel></rss>"
        )
        return root.find(".//item")

    def test_a_deferred_download_link_is_not_a_magnet(self):
        scraper = ExttoScraper(None, None, "https://ext.test/api")
        item = self._item("https://ext.test/api?t=download&amp;guid=abc")

        parsed = scraper._parse_item(item)

        self.assertIsNone(parsed["_magnet"])
        self.assertTrue(parsed["_needs_resolution"])
        self.assertTrue(parsed["_download_url"])

    def test_a_real_magnet_is_still_a_magnet(self):
        magnet = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Show%20S01E02"
        scraper = ExttoScraper(None, None, "https://ext.test/api")

        parsed = scraper._parse_item(
            self._item(magnet.replace("&", "&amp;"), title="Show S01E02")
        )

        self.assertEqual(parsed["_magnet"], magnet)
        self.assertFalse(parsed["_needs_resolution"])


class TestResolutionCap(unittest.IsolatedAsyncioTestCase):
    """Resolution is one bridge round trip per release: the tail is not worth it."""

    async def test_only_the_best_n_are_resolved(self):
        items = [
            {"_title": f"Show S01E02 {quality}", "_seeders": seeders,
             "_needs_resolution": True}
            for quality, seeders in [("1080p", 500), ("720p", 400), ("480p", 300), ("SD", 10)]
        ]
        resolved = []

        async def resolve(_url, title):
            resolved.append(title)
            return "magnet:?xt=urn:btih:" + "a" * 40

        for item in items:
            item["_download_url"] = item["_title"]
        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper.resolve_download_url = resolve

        with patch.object(settings, "EXTTO_RESOLVE_MAX_ITEMS", 2):
            await scraper._resolve_pending_items(items)

        self.assertEqual(len(resolved), 2, "the two best releases are resolved")
        self.assertEqual(len(items), 2, "the unresolved tail is dropped")


class TestNoMagnetRedirect(unittest.IsolatedAsyncioTestCase):
    """A redirect to the release page is final, not a transient failure."""

    async def test_a_page_redirect_is_retried_at_most_once(self):
        calls = []

        class _Resp:
            status = 302
            headers = {"Location": "https://ext.to/some-release-123/"}

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                return None

            async def text(self):
                return ""

        class _Sess:
            def get(self, url, **kwargs):
                calls.append(url)
                return _Resp()

        scraper = ExttoScraper(None, _Sess(), "https://ext.test/api")

        with patch.object(settings, "EXTTO_RESOLVE_RETRY_DELAY", 0.01):
            with self.assertRaises(ext_module._NoMagnetRedirect):
                await scraper.resolve_download_url(
                    "https://ext.test/api?t=download&guid=x", "Show S01E02 1080p"
                )

        self.assertEqual(len(calls), 2, "one retry, not the full three attempts")


class TestAdaptiveResolution(unittest.IsolatedAsyncioTestCase):
    """A slower host resolves fewer releases rather than failing.

    Resolution is one bridge round trip per release, so its cost scales with the
    machine/FlareSolverr speed. The window only starts a release while the
    budget has room, and stops when it cannot finish another one.
    """

    def _items(self, count):
        return [
            {"_title": f"Show S01E02 {n}p", "_download_url": f"u{n}",
             "_fallback_magnet": None, "_magnet": None, "_needs_resolution": True}
            for n in range(count)
        ]

    async def test_a_slow_host_resolves_only_what_fits_the_budget(self):
        items = self._items(10)
        resolved = []

        async def resolve(url, _title=None):
            resolved.append(url)
            await asyncio.sleep(0.05)
            return "magnet:?xt=urn:btih:" + "a" * 40

        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper.resolve_download_url = resolve

        started = time.perf_counter()
        with (
            patch.object(settings, "EXTTO_RESOLVE_CONCURRENCY", 2),
            patch.object(settings, "EXTTO_RESOLVE_BUDGET", 0.2),
            patch.object(settings, "EXTTO_RESOLVE_MAX_ITEMS", 0),
        ):
            await scraper._resolve_pending_items(items)
        elapsed = time.perf_counter() - started

        self.assertLess(elapsed, 1.0, "the budget is honoured")
        self.assertGreater(len(resolved), 0, "work still gets done")
        self.assertLess(len(resolved), 10, "the tail is not attempted")
        self.assertTrue(
            all(item["_magnet"] is None for item in items[len(resolved):]),
            "unattempted releases keep their fallback",
        )

    async def test_a_fast_host_resolves_everything(self):
        items = self._items(4)

        async def resolve(_url, _title=None):
            return "magnet:?xt=urn:btih:" + "a" * 40

        scraper = ExttoScraper(None, None, "https://ext.test/api")
        scraper.resolve_download_url = resolve

        with (
            patch.object(settings, "EXTTO_RESOLVE_CONCURRENCY", 2),
            patch.object(settings, "EXTTO_RESOLVE_BUDGET", 30),
            patch.object(settings, "EXTTO_RESOLVE_MAX_ITEMS", 0),
        ):
            await scraper._resolve_pending_items(items)

        self.assertTrue(all(item["_magnet"] for item in items))
