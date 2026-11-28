"""ITJobs.pt source tests, offline against a saved real API response.

fixtures/itjobs_search.json was captured live from job/search.json
(q="AI Engineer", location=18 = Porto, limit=3) on 28 Nov 2026. Company
contact fields, an e-mail address in one description and the API's
per-key tracking parameter were scrubbed; nothing else was changed.
"""

import datetime as dt
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from jobradar.config import load_settings
from jobradar.models import SearchConfig
from jobradar.sources.base import RateLimitedError
from jobradar.sources.itjobs import PAGE_SIZE, ITJobsSource

FIXTURE = Path(__file__).parent / "fixtures" / "itjobs_search.json"
# publishedAt of the newest posting in the fixture, as a timestamp.
NEWEST = dt.datetime(2026, 11, 27, 17, 33, 58, tzinfo=ZoneInfo("Europe/Lisbon")).timestamp()
SEARCH = SearchConfig(name="AI Engineer - Porto (itjobs)", keywords="AI Engineer", location="18", source="itjobs",
                      time_posted_seconds=86400, max_pages=3)


def load_results() -> list[dict]:
    return json.loads(FIXTURE.read_text())["results"]


def test_parses_every_result_within_a_wide_cutoff():
    postings, reached_cutoff = ITJobsSource._parse(load_results(), "s", cutoff=0)
    assert [p.job_id for p in postings] == ["519748", "519584", "519475"]
    assert not reached_cutoff


def test_cutoff_drops_older_postings_and_says_the_window_was_reached():
    # Anchored to the fixture's own dates, not time.time(), so the test does
    # not start failing as the snapshot ages.
    postings, reached_cutoff = ITJobsSource._parse(load_results(), "s", cutoff=NEWEST - 5 * 86400)
    assert [p.job_id for p in postings] == ["519748", "519584"]  # 519475 is from 20 Nov
    assert reached_cutoff


def test_extracts_expected_fields_for_a_known_job():
    by_id = {p.job_id: p for p in ITJobsSource._parse(load_results(), "s", cutoff=0)[0]}
    job = by_id["519475"]

    assert job.title == "AI Software Engineer"
    assert job.company == "Adentis"
    assert job.source == "itjobs"
    assert job.url == "https://www.itjobs.pt/oferta/519475/ai-software-engineer"
    assert job.location == "Porto · Remote"
    assert job.search_name == "s"
    assert job.dedup_key == "itjobs:519475"


def test_description_is_the_full_text_without_html():
    job = ITJobsSource._parse(load_results(), "s", cutoff=0)[0][0]
    assert job.description and len(job.description) > 500
    assert "<p>" not in job.description and "&amp;" not in job.description
    assert "IT Operations & Application Support Engineer" in job.description
    assert job.location == "Porto · Hybrid"


def test_malformed_entries_are_skipped_not_fatal():
    results = [{"id": 1}, "junk", {"id": 2, "title": "X", "publishedAt": "not a date"}, *load_results()]
    postings, _ = ITJobsSource._parse(results, "s", cutoff=0)
    assert len(postings) == 3


class _Response:
    def __init__(self, payload, status_code=200):
        self._payload, self.status_code = payload, status_code

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def _source_answering(monkeypatch, *answers):
    source = ITJobsSource(api_key="test-key")
    calls = []
    replies = iter(answers)

    def post(url, data):
        calls.append((url, data))
        return next(replies)

    monkeypatch.setattr(source._client, "post", post)
    return source, calls


def test_fetch_sends_the_key_as_form_data_not_in_the_url(monkeypatch):
    source, calls = _source_answering(monkeypatch, _Response({"results": []}))
    assert source.fetch(SEARCH) == []

    url, data = calls[0]
    assert "test-key" not in url
    assert data == {"api_key": "test-key", "q": "AI Engineer", "location": "18", "limit": PAGE_SIZE, "page": 1}


def test_fetch_stops_after_a_short_page(monkeypatch, freezer_at_fixture):
    source, calls = _source_answering(monkeypatch, _Response({"results": load_results()}))
    assert len(source.fetch(SEARCH)) == 1  # only 519748 is within a day of the snapshot
    assert len(calls) == 1


def test_fetch_walks_full_pages_until_max_pages(monkeypatch, freezer_at_fixture):
    newest = load_results()[0]
    full_page = [{**newest, "id": i} for i in range(1, PAGE_SIZE + 1)]
    source, calls = _source_answering(monkeypatch, *[_Response({"results": full_page})] * 3)
    postings = source.fetch(SEARCH)
    assert len(calls) == SEARCH.max_pages
    assert len(postings) == PAGE_SIZE  # the same ids on every page are kept once


def test_api_error_payload_is_raised_not_read_as_no_jobs(monkeypatch):
    source, _ = _source_answering(monkeypatch, _Response({"error": {"message": "Invalid API Key"}}))
    with pytest.raises(RuntimeError, match="Invalid API Key"):
        source.fetch(SEARCH)


def test_rate_limit_is_reported_as_such(monkeypatch):
    source, _ = _source_answering(monkeypatch, _Response({}, status_code=429))
    with pytest.raises(RateLimitedError):
        source.fetch(SEARCH)


def test_missing_key_fails_at_construction(monkeypatch):
    monkeypatch.delenv("ITJOBS_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="ITJOBS_API_KEY"):
        ITJobsSource()


def test_config_rejects_itjobs_searches_without_a_key(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "c")
    monkeypatch.delenv("ITJOBS_API_KEY", raising=False)
    path = tmp_path / "config.yaml"
    path.write_text("locations:\n  - name: Porto\n    itjobs: 18\nsources:\n  itjobs:\n    keywords: [AI]\n")

    with pytest.raises(RuntimeError, match="ITJOBS_API_KEY"):
        load_settings(path, env_path=tmp_path / "missing.env")

    monkeypatch.setenv("ITJOBS_API_KEY", "k")
    search = load_settings(path, env_path=tmp_path / "missing.env").searches[0]
    assert (search.name, search.location, search.source) == ("AI - Porto (itjobs)", "18", "itjobs")


@pytest.fixture
def freezer_at_fixture(monkeypatch):
    """Pins 'now' to the fixture's newest posting, so a 1-day window keeps
    exactly that posting."""
    monkeypatch.setattr("jobradar.sources.itjobs.time.time", lambda: NEWEST + 3600)
