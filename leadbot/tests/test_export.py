"""Tests for export.build_outreach_rows (dedupe + preserving manual edits)."""
from export import build_outreach_rows


def test_dedupes_by_email_case_insensitively_first_wins():
    leads = [
        {"email": "John@Foo.com", "business_name": "Foo", "domain": "foo.com"},
        {"email": "john@foo.com", "business_name": "Foo dup", "domain": "foo.com"},
    ]
    rows = build_outreach_rows(leads, {})
    assert len(rows) == 1
    assert rows[0]["email"] == "john@foo.com"
    assert rows[0]["company"] == "Foo"  # first occurrence kept
    assert rows[0]["status"] == "new"
    assert rows[0]["personalization_note"] == ""
    assert rows[0]["name"] == ""


def test_preserves_prior_note_and_status():
    leads = [{"email": "a@b.com", "business_name": "B", "domain": "b.com"}]
    prior = {"a@b.com": {"personalization_note": "loved their blog", "status": "sent"}}
    rows = build_outreach_rows(leads, prior)
    assert rows[0]["personalization_note"] == "loved their blog"
    assert rows[0]["status"] == "sent"


def test_skips_rows_without_email():
    leads = [
        {"email": "", "business_name": "X", "domain": "x.com"},
        {"business_name": "Y", "domain": "y.com"},  # no email key at all
    ]
    assert build_outreach_rows(leads, {}) == []


def test_preserves_prior_note_and_status_case_insensitively():
    leads = [{"email": "John@Foo.com", "business_name": "Foo", "domain": "foo.com"}]
    prior = {"john@foo.com": {"personalization_note": "loved their blog", "status": "sent"}}
    rows = build_outreach_rows(leads, prior)
    assert rows[0]["personalization_note"] == "loved their blog"
    assert rows[0]["status"] == "sent"
