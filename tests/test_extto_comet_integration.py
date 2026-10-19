import asyncio
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from comet.core.models import settings
from comet.core.scrape import ScrapeContext
from comet.scrapers.extto import ExttoScraper
from comet.scrapers.manager import ScraperManager
from comet.scrapers.models import ScrapeRequest
from comet.utils.network_manager import network_manager

MATCHING_HASH = "a" * 40
RESOLVED_HASH = "b" * 40

FEED = """
<rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>
  <item>
    <title>Focus 2015 1080p WEBRip</title>
    <link>https://ext.to/focus-2015-1080p-webrip-1/</link>
    <torznab:attr name="infohash" value="{matching_hash}" />
    <torznab:attr name="seeders" value="11" />
    <torznab:attr name="size" value="111" />
    <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:{matching_hash}&amp;dn=Focus%202015%201080p%20WEBRip" />
  </item>
  <item>
    <title>Focus 2015 2160p WEBRip</title>
    <link>https://ext.to/focus-2015-2160p-webrip-2/</link>
    <torznab:attr name="infohash" value="{matching_hash}" />
    <torznab:attr name="seeders" value="22" />
    <torznab:attr name="size" value="222" />
    <torznab:attr name="magneturl" value="magnet:?xt=urn:btih:{matching_hash}&amp;dn=Focus%202015%201080p%20WEBRip" />
  </item>
  <item>
    <title>Focus 2015 720p WEBRip</title>
    <link>https://ext.to/focus-2015-720p-webrip-3/</link>
    <torznab:attr name="seeders" value="33" />
    <torznab:attr name="size" value="333" />
  </item>
</channel></rss>
""".format(matching_hash=MATCHING_HASH)

RESOLVED_MAGNET = (
    f"magnet:?xt=urn:btih:{RESOLVED_HASH}&dn=Focus%202015%202160p%20WEBRip"
    "&tr=udp%3A%2F%2Ftracker.example%3A1337"
)


class _Bridge:
    def __init__(self):
        self.search_requests = []
        self.download_requests = []
        self.search_delay = 0.0

    async def handle(self, request):
        params = dict(request.query)
        if params.get("t") == "search":
            self.search_requests.append(params)
            if self.search_delay:
                await asyncio.sleep(self.search_delay)
            return web.Response(text=FEED, content_type="application/xml")

        if params.get("t") == "download":
            self.download_requests.append(params)
            if params.get("guid", "").endswith("-2/"):
                return web.Response(status=302, headers={"Location": RESOLVED_MAGNET})
            return web.Response(status=504, text="Gateway Timeout")

        return web.Response(status=400, text="bad request")


class ExttoCometIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bridge = _Bridge()
        app = web.Application()
        app.router.add_get("/torznab/api", self.bridge.handle)
        self.server = TestServer(app)
        await self.server.start_server()
        self.url = str(self.server.make_url("/torznab/api"))

        self.manager = ScraperManager()
        # Restrict the manager to Ext.to so the test only exercises this path.
        self.manager.scrapers = {"ExttoScraper": ExttoScraper}

        self.request = ScrapeRequest(
            media_type="movie",
            media_id="tt1",
            media_only_id="tt1",
            title="Focus",
            context=ScrapeContext.BACKGROUND,
        )

    async def asyncTearDown(self):
        await self.server.close()
        await network_manager.close_all()

    async def _scrape_through_manager(self, **settings_overrides):
        defaults = {
            "SCRAPE_EXTTO": True,
            "EXTTO_URL": self.url,
            "EXTTO_BACKGROUND_TIMEOUT": 10.0,
            "EXTTO_SEARCH_TIMEOUT": 10,
            "SCRAPER_TIMEOUT_OVERRIDES": {},
            "EXTTO_RESOLVE_TIMEOUT": 0.5,
            "EXTTO_RESOLVE_ATTEMPTS": 1,
            "EXTTO_RESOLVE_RETRY_DELAY": 0.01,
            "EXTTO_RESOLVE_MAX_FAILURES": 6,
            "EXTTO_RESOLVE_BUDGET": 5.0,
            "EXTTO_RESOLVE_CONCURRENCY": 2,
            "DOWNLOAD_TORRENT_FILES": False,
        }
        defaults.update(settings_overrides)

        with self.subTest(settings=settings_overrides):
            patches = [patch.object(settings, key, value) for key, value in defaults.items()]
            for patcher in patches:
                patcher.start()
            try:
                results = []
                async for name, torrents, duration in self.manager.scrape_all(
                    self.request
                ):
                    results.append((name, torrents, duration))
                return results
            finally:
                for patcher in reversed(patches):
                    patcher.stop()

    async def test_extto_runs_through_comet_manager_end_to_end(self):
        results = await self._scrape_through_manager()

        self.assertEqual(len(results), 1)
        name, torrents, duration = results[0]
        self.assertEqual(name, "Extto #1")
        self.assertEqual(
            {torrent["infoHash"] for torrent in torrents},
            {MATCHING_HASH, RESOLVED_HASH},
        )
        self.assertEqual(
            {torrent["title"] for torrent in torrents},
            {"Focus 2015 1080p WEBRip", "Focus 2015 2160p WEBRip"},
        )
        self.assertTrue(all(torrent["tracker"] == "Ext.to" for torrent in torrents))
        self.assertLess(duration, 5)

        # One title-scoped search for a movie.
        self.assertEqual(len(self.bridge.search_requests), 1)
        search = self.bridge.search_requests[0]
        self.assertEqual(search["q"], "Focus")
        self.assertEqual(search["cat"], "2000")
        self.assertEqual(search["sort"], "seeds")
        self.assertEqual(search["order"], "desc")

        # Only the two releases without a validated feed magnet are resolved.
        self.assertEqual(len(self.bridge.download_requests), 2)
        guids = {request["guid"] for request in self.bridge.download_requests}
        self.assertNotIn("https://ext.to/focus-2015-1080p-webrip-1/", guids)
        self.assertIn("https://ext.to/focus-2015-2160p-webrip-2/", guids)
        self.assertIn("https://ext.to/focus-2015-720p-webrip-3/", guids)

    async def test_extto_specific_budget_outlives_the_generic_background_timeout(self):
        self.bridge.search_delay = 0.3

        results = await self._scrape_through_manager(
            BACKGROUND_SCRAPE_TIMEOUT=0.1,
            EXTTO_BACKGROUND_TIMEOUT=5.0,
        )

        self.assertEqual(len(results), 1)
        name, torrents, _ = results[0]
        self.assertEqual(name, "Extto #1")
        self.assertIn(MATCHING_HASH, {torrent["infoHash"] for torrent in torrents})
