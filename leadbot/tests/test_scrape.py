"""Tests for scrape.py email extraction, filtering, scoring, and selection."""
from scrape import extract_description, extract_emails, is_junk, pick_best_email, score_email


def _cfemail(email: str, key: int = 0x42) -> str:
    """Encode an email the way Cloudflare's email protection does."""
    return bytes([key] + [b ^ key for b in email.encode()]).hex()


class TestIsJunk:
    def test_valid_personal_email_is_not_junk(self):
        assert is_junk("someone@company.com") is False

    def test_placeholder_domain_is_junk(self):
        assert is_junk("info@example.com") is True

    def test_platform_domain_is_junk(self):
        assert is_junk("hello@sentry.wixpress.com") is True

    def test_image_filename_is_junk(self):
        assert is_junk("logo@company.png") is True

    def test_missing_at_sign_is_junk(self):
        assert is_junk("not-an-email") is True

    def test_empty_is_junk(self):
        assert is_junk("") is True

    def test_overlong_local_part_is_junk(self):
        assert is_junk("a" * 65 + "@foo.com") is True

    def test_bracket_chars_are_junk(self):
        assert is_junk("weird<>@foo.com") is True


class TestScoreEmail:
    def test_personal_beats_generic(self):
        assert score_email("john@foo.com") > score_email("info@foo.com")

    def test_info_beats_noreply_among_generics(self):
        assert score_email("info@foo.com") > score_email("noreply@foo.com")


class TestExtractEmails:
    def test_pulls_from_text_and_mailto_and_filters_junk(self):
        html = (
            '<a href="mailto:john@foo.com?subject=Hi">Email</a>'
            "Contact: info@foo.com or sales@foo.com "
            '<img src="logo@2x.png"> '
            "Fake: someone@example.com"
        )
        assert extract_emails(html) == {
            "john@foo.com",
            "info@foo.com",
            "sales@foo.com",
        }

    def test_lowercases(self):
        assert extract_emails("Reach JOHN@FOO.COM today") == {"john@foo.com"}

    def test_no_emails(self):
        assert extract_emails("<p>no contact here</p>") == set()

    def test_decodes_cloudflare_protected_email(self):
        html = f'<a href="/cdn-cgi/l/email-protection" data-cfemail="{_cfemail("jane@acme.com")}">…</a>'
        assert extract_emails(html) == {"jane@acme.com"}

    def test_html_entity_obfuscation(self):
        assert extract_emails("jane&#64;acme&#46;com") == {"jane@acme.com"}

    def test_bracketed_at_dot_obfuscation(self):
        assert extract_emails("write jane [at] acme [dot] com today") == {"jane@acme.com"}
        assert extract_emails("write jane(at)mail(dot)acme(dot)com") == {"jane@mail.acme.com"}

    def test_plain_words_at_dot_are_not_hallucinated_into_emails(self):
        # "at"/"dot" in prose must never be invented into an address.
        assert extract_emails("we met at the acme dot com office") == set()

    def test_malformed_candidates_never_survive(self):
        assert extract_emails('<a href="mailto:not an email">x</a> data-cfemail="zz"') == set()

    def test_font_license_emails_in_style_and_comments_are_ignored(self):
        # Real pattern from mariescoffeedeli.com: web-font copyright headers
        # embed the font designers' addresses — not the business's contact.
        html = (
            "<style>/* Copyright (c) 2012, Pablo Impallari "
            "(www.impallari.com|impallari@gmail.com) */ body{}</style>"
            "<!-- built by dev@agency.example -->"
            "<script>/*! themekit — support: team@latofonts.com */</script>"
            "<p>write us: owner@cafe.com</p>"
        )
        assert extract_emails(html) == {"owner@cafe.com"}

    def test_js_unicode_escapes_do_not_mangle_emails(self):
        # Real pattern from starbucks.com: a JSON blob with backslash-u escapes
        # ('u003e' = '>') glued to an address must yield press@starbucks.com,
        # not a mangled 'u003epress@...' duplicate.
        bs = chr(92)  # backslash, kept out of the literal so nothing pre-decodes it
        html = (
            '{"html":"' + bs + "u003ca" + bs + "u003epress@starbucks.com"
            + bs + "u003c/a" + bs + 'u003e"}'
        )
        assert extract_emails(html) == {"press@starbucks.com"}


class TestExtractEmailsPerformance:
    def test_base64_data_uri_does_not_blow_up(self):
        # A base64 logo is a huge run of [A-Za-z0-9+/] — the exact input that
        # made the obfuscation pattern backtrack quadratically. `re` holds the
        # GIL, so that one page froze every scraper thread at once. Extraction
        # must stay linear: 64KB in well under a second.
        import time

        blob = "A" * 64_000
        html = f'<img src="data:image/png;base64,{blob}"><p>owner@cafe.com</p>'
        start = time.monotonic()
        emails = extract_emails(html)
        elapsed = time.monotonic() - start

        assert emails == {"owner@cafe.com"}  # real address still found
        assert elapsed < 1.0, f"extraction took {elapsed:.1f}s — quadratic again?"


class TestExtractDescription:
    def test_prefers_meta_description(self):
        html = (
            '<head><title>Acme</title><meta name="description" '
            'content="Fresh tacos &amp; margaritas in Austin"></head>'
        )
        assert extract_description(html) == "Fresh tacos & margaritas in Austin"

    def test_falls_back_to_og_description_then_title(self):
        og = '<meta property="og:description" content="Custom cakes">'
        assert extract_description(og) == "Custom cakes"
        assert extract_description("<title>  Bob's  Plumbing </title>") == "Bob's Plumbing"

    def test_empty_when_nothing_to_extract(self):
        assert extract_description("<p>hi</p>") == ""

    def test_truncates_long_descriptions(self):
        html = f'<meta name="description" content="{"word " * 100}">'
        out = extract_description(html)
        assert len(out) <= 200 and out.endswith("…")


class TestPickBestEmail:
    def test_prefers_on_domain_personal(self):
        candidates = {
            "info@foo.com": "/contact",
            "john@foo.com": "/about",
            "jane@other.com": "/",
        }
        assert pick_best_email(candidates, "foo.com") == ("john@foo.com", "/about")

    def test_on_domain_generic_beats_off_domain_personal(self):
        candidates = {"info@foo.com": "/c", "john@other.com": "/a"}
        assert pick_best_email(candidates, "foo.com") == ("info@foo.com", "/c")

    def test_single_candidate(self):
        assert pick_best_email({"a@b.com": "/"}, "b.com") == ("a@b.com", "/")
