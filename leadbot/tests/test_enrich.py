"""Tests for website-only enrichment + quality grading (no real network).

MX lookups are exercised by monkeypatching dnspython's resolver, so nothing
here touches DNS or HTTP.
"""
import pytest

import enrich
from enrich import (
    MXCache,
    detect_platform,
    email_format_status,
    extract_linkedin,
    extract_owner_name,
    extract_phone,
    grade_for,
    is_personal_on_domain,
    score_lead,
)


# --------------------------------------------------------------------------- #
# Phone
# --------------------------------------------------------------------------- #
class TestExtractPhone:
    def test_prefers_tel_link(self):
        assert extract_phone('<a href="tel:+1 (415) 555-0132">call</a>') == "+1 (415) 555-0132"

    def test_falls_back_to_phone_shaped_text(self):
        assert extract_phone("<p>Reach us at (212) 555-8080 today</p>") == "(212) 555-8080"

    def test_ignores_non_phone_numbers(self):
        # A price / year / zip is not a phone.
        assert extract_phone("<p>Est. 2004, only $1999 today, zip 90210</p>") == ""

    def test_ignores_version_and_coordinate_strings(self):
        # Real false positive seen in the wild: "1.15311.0" (a version string).
        assert extract_phone("<span>build 1.15311.0</span>") == ""
        assert extract_phone("<meta content='lat 52.5200, lng 13.4050'>") == ""

    def test_ignores_dates_and_datetimes(self):
        # Real false positives: ISO dates/datetimes have phone-like digit counts.
        assert extract_phone("<p>Posted 2023-07-08 in the news</p>") == ""
        assert extract_phone("<time>2018-02-06 14:30:00</time>") == ""

    def test_rejects_triple_zero_prefix(self):
        # Real case: a site's tel: link held '000-000501327315' — 00 is a valid
        # international prefix, 000 never is.
        assert extract_phone('<a href="tel:000-000501327315">x</a>') == ""

    def test_tel_link_allows_shorter_local_number(self):
        # A tel: link is explicit, so a 7-digit local number is still accepted.
        assert extract_phone('<a href="tel:555-8080">call</a>') == "555-8080"

    def test_blank_when_absent(self):
        assert extract_phone("<p>no number here</p>") == ""


# --------------------------------------------------------------------------- #
# LinkedIn — only if literally present
# --------------------------------------------------------------------------- #
class TestExtractLinkedin:
    def test_captures_present_url(self):
        html = '<a href="https://www.linkedin.com/company/acme-co/">us</a>'
        assert extract_linkedin(html) == "https://www.linkedin.com/company/acme-co"

    def test_blank_when_absent(self):
        assert extract_linkedin('<a href="https://facebook.com/acme">fb</a>') == ""

    def test_share_widget_links_are_not_the_profile(self):
        html = (
            '<a href="https://www.linkedin.com/sharing/share-offsite/?url=x">share</a>'
            '<a href="https://www.linkedin.com/in/jane-smith">profile</a>'
        )
        assert extract_linkedin(html) == "https://www.linkedin.com/in/jane-smith"

    def test_only_share_links_yields_blank(self):
        html = '<a href="https://www.linkedin.com/shareArticle?mini=true&url=x">share</a>'
        assert extract_linkedin(html) == ""


class TestExtractStructured:
    def test_reads_telephone_and_founder_from_jsonld(self):
        from enrich import extract_structured
        html = (
            '<script type="application/ld+json">'
            '{"@type": "Restaurant", "telephone": "+49 30 1234567",'
            ' "founder": {"@type": "Person", "name": "Dilek Topkara"}}'
            "</script>"
        )
        assert extract_structured(html) == {
            "phone": "+49 30 1234567", "owner_first": "Dilek", "owner_last": "Topkara",
        }

    def test_nested_and_list_forms(self):
        from enrich import extract_structured
        html = (
            '<script type="application/ld+json">'
            '[{"@graph": [{"contactPoint": {"telephone": "030 999 8877"}},'
            ' {"founder": ["Jane Smith"]}]}]'
            "</script>"
        )
        got = extract_structured(html)
        assert got["phone"] == "030 999 8877"
        assert (got["owner_first"], got["owner_last"]) == ("Jane", "Smith")

    def test_malformed_json_is_ignored(self):
        from enrich import extract_structured
        html = '<script type="application/ld+json">{not json at all</script>'
        assert extract_structured(html) == {"phone": "", "owner_first": "", "owner_last": ""}

    def test_junk_values_are_still_validated(self):
        from enrich import extract_structured
        # A date-shaped "telephone" and a nav-word "founder" must not pass.
        html = (
            '<script type="application/ld+json">'
            '{"telephone": "2023-07-08", "founder": {"name": "Impressum Datenschutz"}}'
            "</script>"
        )
        assert extract_structured(html) == {"phone": "", "owner_first": "", "owner_last": ""}


# --------------------------------------------------------------------------- #
# Owner name — role keyword next to a Titlecase name
# --------------------------------------------------------------------------- #
class TestExtractOwnerName:
    def test_name_then_role(self):
        html = "<div class='team'><p>Jane Smith, Founder &amp; CEO</p></div>"
        assert extract_owner_name(html) == ("Jane", "Smith")

    def test_role_then_name(self):
        html = "<p>Owner: Robert Alvarez has run the shop since 1998.</p>"
        assert extract_owner_name(html) == ("Robert", "Alvarez")

    def test_founded_by_pattern(self):
        assert extract_owner_name("<p>Acme was founded by Maria Gonzalez in 2004.</p>") == (
            "Maria", "Gonzalez",
        )

    def test_requires_a_connector_not_bare_adjacency(self):
        # Flattened HTML that merely places a name next to a role, with no
        # punctuation/"by" connector, must NOT be trusted (this is where
        # business names like "Bagel Culture" leaked in).
        assert extract_owner_name("<h4>Bagel Culture</h4><span>Founder</span>") == ("", "")

    def test_mocked_team_page(self):
        team = (
            "<html><body><section id='team'>"
            "<div><img src='p.jpg'><h4>Principal — Maria Gonzalez</h4></div>"
            "</section></body></html>"
        )
        assert extract_owner_name(team) == ("Maria", "Gonzalez")

    def test_no_role_no_name(self):
        # A capitalized phrase with no role keyword must not be invented into a person.
        assert extract_owner_name("<h1>Welcome To Our Bakery</h1>") == ("", "")

    def test_blank_when_nothing(self):
        assert extract_owner_name("<p>fresh bread daily</p>") == ("", "")

    def test_rejects_nav_and_legal_words_as_names(self):
        # Real false positives seen in output: nav/legal headings flattened next
        # to a role word must NOT become a person.
        assert extract_owner_name("<nav>Impressum Datenschutz</nav><p>Owner</p>") == ("", "")
        assert extract_owner_name("<a>Home Kitchen</a> Founder") == ("", "")

    def test_skips_stopword_hit_and_finds_the_real_name_later(self):
        # A nav-word false match is skipped; a genuine "Owner: Real Person" wins.
        html = "<nav>Login Links</nav> ... Owner: Robert Alvarez runs the shop"
        assert extract_owner_name(html) == ("Robert", "Alvarez")


class TestSanitizeOwner:
    def test_keeps_real_name(self):
        from enrich import sanitize_owner
        assert sanitize_owner("Jane", "Smith") == ("Jane", "Smith")

    def test_blanks_stopword_name(self):
        from enrich import sanitize_owner
        assert sanitize_owner("Impressum", "Datenschutz") == ("", "")
        assert sanitize_owner("Home", "Kitchen") == ("", "")
        assert sanitize_owner("", "") == ("", "")

    def test_blanks_when_owner_is_the_business_name(self):
        from enrich import sanitize_owner
        # "Koneko Sushi" is the company, not a person.
        assert sanitize_owner("Koneko", "Sushi", "Koneko Sushi Berlin") == ("", "")
        # a real owner whose name isn't the business name is kept
        assert sanitize_owner("Jane", "Smith", "Koneko Sushi Berlin") == ("Jane", "Smith")


class TestOwnerIsBusinessName:
    def test_detects_business_name(self):
        from enrich import owner_is_business_name
        assert owner_is_business_name("Bagel", "Culture", "Bagel Culture") is True

    def test_real_owner_is_not_flagged(self):
        from enrich import owner_is_business_name
        assert owner_is_business_name("Jane", "Smith", "Acme Bakery") is False


# --------------------------------------------------------------------------- #
# Platform
# --------------------------------------------------------------------------- #
class TestDetectPlatform:
    @pytest.mark.parametrize("html,expected", [
        ('<script src="https://cdn.shopify.com/x.js">', "Shopify"),
        ('<link href="/wp-content/plugins/woocommerce/x.css">', "WooCommerce"),
        ('<div class="wix" src="https://static.wixstatic.com/a.png">', "Wix"),
        ('<img src="https://static1.squarespace.com/x.jpg">', "Squarespace"),
        ('<html data-wf-page="123"><body>', "Webflow"),
        ('<link href="/wp-content/themes/x/style.css">', "WordPress"),
        ("<html><body>hand-rolled site</body></html>", "custom/unknown"),
    ])
    def test_signatures(self, html, expected):
        assert detect_platform(html) == expected

    def test_woocommerce_beats_wordpress(self):
        # WooCommerce is WordPress under the hood — the more specific label wins.
        html = '<link href="/wp-content/plugins/woocommerce/x.css"><meta name="generator" content="WordPress">'
        assert detect_platform(html) == "WooCommerce"


# --------------------------------------------------------------------------- #
# MX check — mocked resolver, and graceful degradation
# --------------------------------------------------------------------------- #
class _FakeResolver:
    def __init__(self, behavior):
        self.behavior = behavior
        self.timeout = None
        self.lifetime = None

    def resolve(self, domain, rdtype):
        if self.behavior == "ok":
            return ["mx1", "mx2"]  # non-empty = has MX
        if self.behavior == "noanswer":
            raise enrich.dns.resolver.NoAnswer()
        if self.behavior == "nxdomain":
            raise enrich.dns.resolver.NXDOMAIN()
        raise enrich.dns.resolver.LifetimeTimeout()  # generic failure -> unknown


@pytest.fixture
def patch_resolver(monkeypatch):
    def apply(behavior):
        monkeypatch.setattr(enrich, "_HAVE_DNS", True)
        monkeypatch.setattr(
            enrich.dns.resolver, "Resolver", lambda: _FakeResolver(behavior)
        )
    return apply


class TestMXCache:
    def test_mx_present_is_true(self, patch_resolver):
        patch_resolver("ok")
        assert MXCache().status("acme.com") is True

    def test_no_mx_is_false(self, patch_resolver):
        patch_resolver("noanswer")
        assert MXCache().status("acme.com") is False

    def test_timeout_degrades_to_none(self, patch_resolver):
        patch_resolver("timeout")
        assert MXCache().status("acme.com") is None  # never raises

    def test_missing_dnspython_is_none(self, monkeypatch):
        monkeypatch.setattr(enrich, "_HAVE_DNS", False)
        assert MXCache().status("acme.com") is None

    def test_result_is_cached(self, patch_resolver, monkeypatch):
        patch_resolver("ok")
        cache = MXCache()
        assert cache.status("acme.com") is True
        # Second call must not hit the resolver again.
        monkeypatch.setattr(enrich.dns.resolver, "Resolver",
                            lambda: (_ for _ in ()).throw(AssertionError("re-queried")))
        assert cache.status("acme.com") is True

    def test_empty_domain_is_none(self):
        assert MXCache().status("") is None


# --------------------------------------------------------------------------- #
# email_format_status
# --------------------------------------------------------------------------- #
class _StubMX:
    def __init__(self, value):
        self.value = value

    def status(self, _domain):
        return self.value


class TestEmailFormatStatus:
    def test_mx_ok(self):
        assert email_format_status("jane@acme.com", _StubMX(True)) == "mx_ok"

    def test_format_ok_when_no_mx(self):
        assert email_format_status("jane@acme.com", _StubMX(False)) == "format_ok"

    def test_unknown_on_lookup_failure(self):
        assert email_format_status("jane@acme.com", _StubMX(None)) == "unknown"

    def test_blank_when_no_email(self):
        assert email_format_status("", _StubMX(True)) == ""

    def test_blank_when_malformed(self):
        assert email_format_status("not-an-email", _StubMX(True)) == ""


# --------------------------------------------------------------------------- #
# Scoring / grading
# --------------------------------------------------------------------------- #
class TestScoreLead:
    def test_full_house_scores_high(self):
        row = {
            "best_email": "jane@acme.com", "domain": "acme.com",
            "email_format_valid": "mx_ok", "owner_first_name": "Jane",
            "owner_last_name": "Smith", "business_phone": "555-1212",
            "linkedin_url": "https://linkedin.com/in/jane", "platform": "Shopify",
        }
        # +2 personal on-domain, +1 mx_ok, +2 owner, +1 phone, +1 linkedin, +1 platform
        assert score_lead(row) == 8

    def test_generic_email_scores_no_personal_points(self):
        row = {"best_email": "info@acme.com", "domain": "acme.com",
               "email_format_valid": "mx_ok"}
        assert score_lead(row) == 1  # only the mx_ok point

    def test_off_domain_personal_is_not_on_domain(self):
        assert is_personal_on_domain("jane@gmail.com", "acme.com") is False

    def test_unknown_platform_scores_nothing(self):
        row = {"best_email": "info@acme.com", "domain": "acme.com",
               "platform": "custom/unknown"}
        assert score_lead(row) == 0

    def test_empty_row_is_zero(self):
        assert score_lead({}) == 0


class TestGradeFor:
    @pytest.mark.parametrize("score,grade", [
        (8, "A"), (6, "A"), (5, "B"), (4, "B"), (3, "C"), (2, "C"), (1, "D"), (0, "D"),
    ])
    def test_thresholds(self, score, grade):
        assert grade_for(score) == grade


class TestSanitizePhone:
    def test_keeps_a_real_phone(self):
        from enrich import sanitize_phone
        assert sanitize_phone("+49 30 8094150") == "+49 30 8094150"
        assert sanitize_phone("(212) 555-8080") == "(212) 555-8080"

    def test_scrubs_dates_and_versions(self):
        from enrich import sanitize_phone
        assert sanitize_phone("2023-07-08") == ""
        assert sanitize_phone("1.15311.0") == ""
        assert sanitize_phone("") == ""
