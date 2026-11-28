"""ITJobs.pt job source, through its official API.

Unlike the LinkedIn and Wellfound sources this is a documented, keyed API
(https://www.itjobs.pt/api/docs), so it should not break when the site's
markup changes. Requesting a key is free; it lives in .env as ITJOBS_API_KEY.

What the API gives us, and how it is used:
  * `job/search.json` takes a free-text query (`q`) and a district id
    (`location`, e.g. 18 = Porto, 4 = Braga, 14 = Lisboa; the full list is at
    `location/list.json`). The district filter is not in the docs but was
    verified live: it narrows results to that district.
  * Results come newest first, each with the FULL description (`body`, as
    HTML). So, like Wellfound, a posting needs no separate description fetch:
    the language check and deep scoring get their text from the search itself.
  * There is no server-side recency filter, so the search window is enforced
    here from `publishedAt` (Lisbon local time). ITJobs postings stay up for
    weeks, which is why its window is set wide in config.yaml; anything
    already seen is skipped by the pipeline.

The key is sent as POST form data, never in the URL, so it cannot leak into
an exception message or a log line. An invalid key is answered with HTTP 200
and an `error` object, which is raised as an error (it counts towards the
consecutive-failure warning) rather than read as "no new jobs".
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import time
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from jobradar.models import JobPosting, SearchConfig
from jobradar.sources.base import RateLimitedError
from jobradar.sources.linkedin_jd import MAX_DESCRIPTION_CHARS
from jobradar.sources.wellfound import _relative_label

log = logging.getLogger(__name__)

API_URL = "https://api.itjobs.pt/job/search.json"
API_KEY_ENV = "ITJOBS_API_KEY"
PAGE_SIZE = 100
JOB_URL = "https://www.itjobs.pt/oferta/{id}/{slug}"

# `workModel` codes, from the API docs.
WORK_MODELS = {0: "On-site", 1: "Remote", 2: "Hybrid"}

# publishedAt has no offset; it is the board's local time.
_BOARD_TZ = ZoneInfo("Europe/Lisbon")


class ITJobsSource:
    name = "itjobs"

    def __init__(self, api_key: str | None = None, timeout: float = 20.0) -> None:
        self._api_key = api_key if api_key is not None else os.environ.get(API_KEY_ENV, "")
        if not self._api_key:
            raise RuntimeError(f"{API_KEY_ENV} must be set in .env to search ITJobs.pt (request one at itjobs.pt/api).")
        self._client = httpx.Client(timeout=timeout, headers={"User-Agent": "job-radar (personal job alerts)"})

    def close(self) -> None:
        self._client.close()

    def fetch(self, search: SearchConfig) -> list[JobPosting]:
        """Walks pages until a page reaches past the window, comes back
        short, or max_pages is hit. A quiet search costs one request."""
        cutoff = time.time() - search.time_posted_seconds
        postings: list[JobPosting] = []
        seen_ids: set[str] = set()

        for page in range(1, search.max_pages + 1):
            results = self._fetch_page(search, page)
            page_postings, reached_cutoff = self._parse(results, search.name, cutoff)
            for posting in page_postings:
                if posting.job_id not in seen_ids:
                    seen_ids.add(posting.job_id)
                    postings.append(posting)
            if reached_cutoff or len(results) < PAGE_SIZE:
                break
        return postings

    def _fetch_page(self, search: SearchConfig, page: int) -> list[dict]:
        resp = self._client.post(API_URL, data={
            "api_key": self._api_key,
            "q": search.keywords,
            "location": search.location,
            "limit": PAGE_SIZE,
            "page": page,
        })
        if resp.status_code in (429, 503):
            raise RateLimitedError(f"ITJobs returned {resp.status_code} for search '{search.name}'")
        resp.raise_for_status()

        payload = resp.json()
        if not isinstance(payload, dict):
            raise RuntimeError(f"ITJobs: unexpected response for '{search.name}'")
        if "error" in payload:
            message = (payload.get("error") or {}).get("message", "unknown error")
            raise RuntimeError(f"ITJobs API error for '{search.name}': {message}")
        results = payload.get("results") or []
        return results if isinstance(results, list) else []

    @staticmethod
    def _parse(results: list[dict], search_name: str, cutoff: float) -> tuple[list[JobPosting], bool]:
        """Returns the postings inside the window, and whether any result
        fell outside it (results are newest first, so the walk can stop)."""
        postings: list[JobPosting] = []
        reached_cutoff = False
        for entry in results:
            if not isinstance(entry, dict):
                continue
            published = _published_ts(entry.get("publishedAt"))
            if published is None:
                continue
            if published < cutoff:
                reached_cutoff = True
                continue

            job_id, title = entry.get("id"), entry.get("title")
            if not job_id or not title:
                continue

            company = entry.get("company") or {}
            postings.append(JobPosting(
                job_id=str(job_id),
                title=title,
                company=company.get("name") or "Unknown company",
                location=_location(entry),
                url=JOB_URL.format(id=job_id, slug=entry.get("slug") or "").rstrip("/"),
                posted_label=_relative_label(published),
                search_name=search_name,
                source="itjobs",
                description=_html_to_text(entry.get("body")),
            ))
        return postings, reached_cutoff


def _published_ts(value) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        return dt.datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=_BOARD_TZ).timestamp()
    except ValueError:
        return None


def _location(entry: dict) -> str:
    """'Porto · Hybrid'. The work mode is part of the location string
    because that is what the deep pass checks against location_preferences."""
    names = [loc.get("name") for loc in entry.get("locations") or [] if isinstance(loc, dict) and loc.get("name")]
    place = ", ".join(names) or "Portugal"
    mode = WORK_MODELS.get(entry.get("workModel"))
    return f"{place} · {mode}" if mode else place


def _html_to_text(html) -> str | None:
    if not isinstance(html, str) or not html.strip():
        return None
    text = BeautifulSoup(html, "html.parser").get_text(separator="\n", strip=True)
    return text[:MAX_DESCRIPTION_CHARS] or None
