import os

from hiring_scraper.http import OriginPacer

ORIGIN_PACER = OriginPacer()
HOMEPAGE_RESOLUTION_MAX_ATTEMPTS = min(
    3, max(1, int(os.getenv("HOMEPAGE_RESOLUTION_MAX_ATTEMPTS", "3"))))
