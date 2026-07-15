"""Tests for scrape.py email extraction, filtering, scoring, and selection."""
from scrape import extract_emails, is_junk, pick_best_email, score_email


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
