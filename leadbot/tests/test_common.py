"""Tests for shared helpers in common.py (domain parsing, IO, retry session)."""
import requests

from common import (
    BACKOFF_MAX,
    RETRY_AFTER_MAX,
    _RETRY_PARAMS,
    load_queries,
    make_session,
    normalize_domain,
    read_csv_rows,
)


class TestNormalizeDomain:
    def test_strips_scheme_www_path_and_lowercases(self):
        assert normalize_domain("https://www.Foo.com/x") == "foo.com"

    def test_bare_host(self):
        assert normalize_domain("foo.com") == "foo.com"

    def test_strips_port(self):
        assert normalize_domain("https://foo.com:8080/path") == "foo.com"

    def test_strips_userinfo(self):
        assert normalize_domain("https://user@foo.com/") == "foo.com"

    def test_keeps_non_www_subdomain(self):
        assert normalize_domain("https://blog.foo.com") == "blog.foo.com"

    def test_surrounding_whitespace(self):
        assert normalize_domain("  http://FOO.com  ") == "foo.com"

    def test_empty(self):
        assert normalize_domain("") == ""


class TestLoadQueries:
    def test_skips_blanks_and_comments_and_strips(self, tmp_path):
        f = tmp_path / "queries.txt"
        f.write_text(
            "# a comment\n"
            "  marketing agency in Austin  \n"
            "\n"
            "dental clinic in Denver\n"
            "# trailing comment\n",
            encoding="utf-8",
        )
        assert load_queries(f) == [
            "marketing agency in Austin",
            "dental clinic in Denver",
        ]

    def test_missing_file_returns_empty(self, tmp_path):
        assert load_queries(tmp_path / "nope.txt") == []


class TestReadCsvRows:
    def test_reads_dicts(self, tmp_path):
        f = tmp_path / "d.csv"
        f.write_text("domain,name\nfoo.com,Foo\nbar.com,Bar\n", encoding="utf-8")
        rows = read_csv_rows(f)
        assert rows == [
            {"domain": "foo.com", "name": "Foo"},
            {"domain": "bar.com", "name": "Bar"},
        ]

    def test_missing_file_returns_empty(self, tmp_path):
        assert read_csv_rows(tmp_path / "nope.csv") == []


class TestMakeSession:
    def test_returns_session_with_retry_adapters(self):
        session = make_session(retries=4, backoff=0.25)
        assert isinstance(session, requests.Session)
        for url in ("https://example.com", "http://example.com"):
            retry = session.get_adapter(url).max_retries
            assert retry.total == 4
            assert retry.backoff_factor == 0.25
            # Transient statuses are retried; a hard 404 is not.
            assert 429 in retry.status_forcelist
            assert 503 in retry.status_forcelist
            assert 404 not in retry.status_forcelist

    def test_still_returns_final_response_after_exhausting_retries(self):
        # raise_on_status=False means callers see the final status, not an error.
        retry = make_session().get_adapter("https://x").max_retries
        assert retry.raise_on_status is False

    def test_retry_sleeps_are_capped(self):
        # A scraped site once pinned a worker for minutes via a huge Retry-After.
        # Never let a remote server decide how long we block.
        retry = make_session().get_adapter("https://x").max_retries
        if "backoff_max" in _RETRY_PARAMS:
            assert retry.backoff_max == BACKOFF_MAX
        if "retry_after_max" in _RETRY_PARAMS:
            assert retry.retry_after_max == RETRY_AFTER_MAX

    def test_connection_failures_are_not_retried_hard(self):
        # Dead DNS / bad certs are permanent; retrying them burns seconds per site.
        retry = make_session(retries=3).get_adapter("https://x").max_retries
        assert retry.connect == 1
        assert retry.read == 1
        assert retry.status == 3  # but real server hiccups still get retried
