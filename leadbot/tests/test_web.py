"""Tests for the polite-HTTP helpers, especially the robots.txt timeout.

A robots fetch with no timeout hangs forever on a blackholed host and stalls a
whole scraping worker — these tests pin down that it can't happen again.
No network: a stub session serves the responses.
"""
import requests

from web import MAX_HTML_BYTES, TIMEOUT, USER_AGENT, fetch, robots_allows


class StubResp:
    def __init__(self, text="", status=200, ctype="text/html", chunks=None):
        self.text = text
        self.status_code = status
        self.headers = {"Content-Type": ctype}
        self.encoding = "utf-8"
        self.chunks = chunks  # explicit byte chunks; overrides text when given
        self.closed = False

    def iter_content(self, chunk_size=None):
        if self.chunks is not None:
            yield from self.chunks
        else:
            yield self.text.encode("utf-8")

    def close(self):
        self.closed = True


class StubSession:
    def __init__(self, resp=None, raise_exc=None):
        self.resp = resp
        self.raise_exc = raise_exc
        self.calls = []

    def get(self, url, **kw):
        self.calls.append((url, kw))
        if self.raise_exc is not None:
            raise self.raise_exc
        return self.resp


class TestRobotsAllows:
    def test_always_passes_a_timeout(self):
        # The whole point: never an unbounded fetch.
        session = StubSession(StubResp("User-agent: *\nDisallow: /private\n"))
        robots_allows("example.com", session)
        url, kw = session.calls[0]
        assert url == "https://example.com/robots.txt"
        assert kw["timeout"] == TIMEOUT

    def test_parses_rules(self):
        session = StubSession(StubResp("User-agent: *\nDisallow: /private\n"))
        rp = robots_allows("example.com", session)
        assert rp.can_fetch(USER_AGENT, "https://example.com/contact") is True
        assert rp.can_fetch(USER_AGENT, "https://example.com/private") is False

    def test_unreachable_robots_defaults_to_allowed(self):
        session = StubSession(raise_exc=requests.ConnectionError("boom"))
        rp = robots_allows("example.com", session)
        assert rp.can_fetch(USER_AGENT, "https://example.com/anything") is True

    def test_missing_robots_defaults_to_allowed(self):
        session = StubSession(StubResp("", status=404))
        rp = robots_allows("example.com", session)
        assert rp.can_fetch(USER_AGENT, "https://example.com/anything") is True


class TestFetch:
    def test_returns_html_on_200(self):
        session = StubSession(StubResp("<html>hi</html>"))
        assert fetch(session, "https://example.com") == "<html>hi</html>"

    def test_returns_none_on_non_html(self):
        session = StubSession(StubResp("{}", ctype="application/json"))
        assert fetch(session, "https://example.com") is None

    def test_returns_none_on_error_status(self):
        session = StubSession(StubResp("nope", status=500))
        assert fetch(session, "https://example.com") is None

    def test_returns_none_on_request_exception(self):
        session = StubSession(raise_exc=requests.Timeout("slow"))
        assert fetch(session, "https://example.com") is None

    def test_caps_endless_body_instead_of_hanging(self):
        # A tarpit that streams forever must not pin the worker: fetch stops
        # at MAX_HTML_BYTES and returns what it has.
        def endless():
            while True:
                yield b"x" * 65536
        resp = StubResp(ctype="text/html", chunks=endless())
        session = StubSession(resp)
        html = fetch(session, "https://tarpit.example")
        assert html is not None
        assert len(html) <= MAX_HTML_BYTES + 65536
        assert resp.closed  # connection released, not left dangling

    def test_always_closes_the_response(self):
        resp = StubResp("nope", status=500)
        session = StubSession(resp)
        assert fetch(session, "https://example.com") is None
        assert resp.closed
