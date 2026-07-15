"""Tests for the free directory collector: parsing, filtering, dedupe, input.

No network: every test feeds mock HTML straight to the adapters.
"""
from collect_free import dedupe_new, load_searches
from directories import DIRECTORIES

YELLOWPAGES_HTML = """
<html><body>
  <div class="result">
    <a class="business-name"><span>Acme Agency</span></a>
    <a class="track-visit-website" href="https://acme.com/">Visit Website</a>
  </div>
  <div class="result">
    <a class="business-name">Beta Design</a>
    <a class="track-visit-website" href="http://www.Beta.com/contact">Visit Website</a>
  </div>
  <div class="result">
    <a class="business-name">NoSite Co</a>
    <a class="phone" href="tel:5551234567">Call</a>
  </div>
  <div class="result">
    <a class="business-name">Directory Self-Link</a>
    <a class="track-visit-website" href="https://www.yellowpages.com/austin-tx">More</a>
  </div>
</body></html>
"""

CLUTCH_HTML = """
<html><body>
  <li class="provider-row">
    <a class="company_title">Gamma Studio</a>
    <a class="website-link__item" href="https://gamma.io">Visit Website</a>
  </li>
  <li class="provider-row">
    <a class="company_title">Redirect Co</a>
    <a class="website-link__item" href="https://clutch.co/go/redirect/123">Visit Website</a>
  </li>
</body></html>
"""


class TestYellowPagesParser:
    def test_extracts_name_and_own_domain(self):
        cards = DIRECTORIES["yellowpages"].cards(YELLOWPAGES_HTML)
        assert cards == [("Acme Agency", "acme.com"), ("Beta Design", "beta.com")]

    def test_skips_cards_without_a_website_link(self):
        # "NoSite Co" has no track-visit-website link and must not appear.
        names = [name for name, _ in DIRECTORIES["yellowpages"].cards(YELLOWPAGES_HTML)]
        assert "NoSite Co" not in names

    def test_filters_directory_owned_links(self):
        # The self-link back to yellowpages.com must be dropped, not recorded.
        domains = [d for _, d in DIRECTORIES["yellowpages"].cards(YELLOWPAGES_HTML)]
        assert not any("yellowpages.com" in d for d in domains)


class TestClutchParser:
    def test_extracts_and_filters_directory_redirects(self):
        cards = DIRECTORIES["clutch"].cards(CLUTCH_HTML)
        assert cards == [("Gamma Studio", "gamma.io")]  # clutch.co redirect filtered


class TestDedupeNew:
    def test_dedupes_case_insensitively_first_wins(self):
        seen: set[str] = set()
        pairs = [("Acme", "Acme.com"), ("Acme Copy", "acme.com"), ("Beta", "beta.com")]
        out = dedupe_new(pairs, seen)
        assert out == [("Acme", "Acme.com"), ("Beta", "beta.com")]
        assert seen == {"acme.com", "beta.com"}

    def test_respects_preexisting_seen_set(self):
        seen = {"acme.com"}
        out = dedupe_new([("Acme", "acme.com"), ("Beta", "beta.com")], seen)
        assert out == [("Beta", "beta.com")]


class TestLoadSearches:
    def test_parses_and_skips_blanks_comments_and_malformed(self, tmp_path):
        f = tmp_path / "searches.txt"
        f.write_text(
            "# a comment\n"
            "marketing agency|Austin|TX\n"
            "\n"
            "missing pipes\n"
            "web design|Tampa|FL\n"
            "too|many|parts|here\n"
            "  spaced | City | ST  \n",
            encoding="utf-8",
        )
        assert load_searches(f) == [
            ("marketing agency", "Austin", "TX"),
            ("web design", "Tampa", "FL"),
            ("spaced", "City", "ST"),
        ]
