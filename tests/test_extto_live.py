import os
import unittest
from unittest.mock import patch

from comet.core.models import settings
from comet.core.scrape import ScrapeContext
from comet.scrapers.extto import ExttoScraper
from comet.scrapers.manager import ScraperManager
from comet.scrapers.models import ScrapeRequest
from comet.utils.network_manager import network_manager

LIVE_TEST_ENABLED = os.getenv("EXTTO_LIVE_TEST") == "1"


class _RecordingSession:
    """Record the requests Comet's scraper issues, then delegate to the client."""

    def __init__(self, inner):
        self.inner = inner
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, dict(kwargs.get("params") or {})))
        return self.inner.get(url, **kwargs)


@unittest.skipUnless(
    LIVE_TEST_ENABLED, "set EXTTO_LIVE_TEST=1 to scrape the configured bridge"
)
class ExttoLiveBridgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        if not settings.EXTTO_URL:
            self.skipTest("EXTTO_URL is not configured")

        self.sessions = []
        self._original_get_client = network_manager.get_client

        def recording_get_client(*args, **kwargs):
            session = _RecordingSession(self._original_get_client(*args, **kwargs))
            self.sessions.append(session)
            return session

        network_manager.get_client = recording_get_client
        self.manager = ScraperManager()
        self.manager.scrapers = {"ExttoScraper": ExttoScraper}

    async def asyncTearDown(self):
        network_manager.get_client = self._original_get_client
        await network_manager.close_all()

    async def test_live_bridge_is_hit_by_the_comet_scraper(self):
        request = ScrapeRequest(
            media_type="movie",
            media_id="tt0133093",
            media_only_id="tt0133093",
            title="The Matrix",
            context=ScrapeContext.BACKGROUND,
        )

        # Bound the manual run; the scraper still uses its real HTTP path.
        with (
            patch.object(settings, "SCRAPE_EXTTO", True),
            patch.object(settings, "EXTTO_RESOLVE_BUDGET", 120.0),
            patch.object(settings, "EXTTO_RESOLVE_CONCURRENCY", 4),
            patch.object(settings, "EXTTO_RESOLVE_TIMEOUT", 15),
            patch.object(settings, "EXTTO_RESOLVE_ATTEMPTS", 2),
        ):
            scraped = []
            async for name, torrents, duration in self.manager.scrape_all(request):
                scraped.append((name, torrents, duration))

        calls = [call for session in self.sessions for call in session.calls]
        searches = [call for call in calls if call[1].get("t") == "search"]
        downloads = [call for call in calls if call[1].get("t") == "download"]

        print(f"URL: {settings.EXTTO_URL}")
        print(f"search requests: {len(searches)}")
        for url, params in searches:
            print(f"  {url} {params}")
        print(f"download requests: {len(downloads)}")

        self.assertTrue(searches, "Comet's scraper never issued a search request")
        self.assertEqual(len(scraped), 1)
        name, torrents, duration = scraped[0]
        self.assertEqual(name, "Extto #1")
        self.assertTrue(torrents, f"Ext.to returned no torrents in {duration:.1f}s")
        self.assertTrue(all(torrent["tracker"] == "Ext.to" for torrent in torrents))
        self.assertLessEqual(duration, settings.EXTTO_BACKGROUND_TIMEOUT or 600)
