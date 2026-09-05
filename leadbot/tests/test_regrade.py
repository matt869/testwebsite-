"""Tests for the no-network regrade/clean pass."""
from collect_and_scrape import FIELDS
from regrade import regrade_rows


def _row(**kw):
    r = {k: "" for k in FIELDS}
    r.update(kw)
    return r


def test_junk_phone_is_cleaned_and_grade_recomputed():
    # A date was stored as the phone, inflating the score by 1. Cleaning it must
    # drop the phone AND lower the grade.
    rows = [_row(domain="acme.com", best_email="info@acme.com",
                 email_format_valid="mx_ok", business_phone="2023-07-08",
                 platform="Shopify", lead_quality="3", grade="C")]
    out, stats = regrade_rows(rows)
    assert out[0]["business_phone"] == ""          # date scrubbed
    assert out[0]["lead_quality"] == 2             # was 3 (had bogus phone point)
    assert out[0]["grade"] == "C"                  # 2 is still C, but recomputed
    assert stats["phones_cleaned"] == 1


def test_real_phone_and_grade_are_preserved():
    rows = [_row(domain="acme.com", best_email="jane@acme.com",
                 email_format_valid="mx_ok", owner_first_name="Jane",
                 owner_last_name="Smith", business_phone="+49 30 8094150",
                 platform="Shopify", lead_quality="7", grade="A")]
    out, stats = regrade_rows(rows)
    assert out[0]["business_phone"] == "+49 30 8094150"
    assert out[0]["grade"] == "A"
    assert stats["phones_cleaned"] == 0


def test_bogus_owner_name_is_cleaned_and_grade_recomputed():
    # "Impressum Datenschutz" was stored as an owner, adding a bogus +2. Cleaning
    # it must blank the name and drop the grade.
    rows = [_row(domain="acme.com", best_email="info@acme.com",
                 email_format_valid="mx_ok", owner_first_name="Impressum",
                 owner_last_name="Datenschutz", lead_quality="3", grade="C")]
    out, stats = regrade_rows(rows)
    assert out[0]["owner_first_name"] == "" and out[0]["owner_last_name"] == ""
    assert out[0]["lead_quality"] == 1     # was 3 (bogus owner gave +2)
    assert out[0]["grade"] == "D"
    assert stats["owners_cleaned"] == 1


def test_unenriched_rows_are_left_untouched():
    # A row with no grade (never enriched) must pass through unchanged.
    rows = [_row(domain="old.com", best_email="a@old.com", all_emails="a@old.com")]
    out, stats = regrade_rows(rows)
    assert out[0]["grade"] == "" and out[0]["lead_quality"] == ""
    assert out[0]["all_emails"] == "a@old.com"
    assert stats == {
        "phones_cleaned": 0, "owners_cleaned": 0, "grade_changed": 0,
        "emails_deduped": 0, "junk_emails_removed": 0, "newly_graded": 0,
    }


def test_same_email_listed_twice_in_one_row_is_collapsed():
    # Real case from the old era: a row's own all_emails held the same address
    # twice (and one row held '&lt', a mangled non-email). Both must be scrubbed.
    rows = [_row(domain="thai.com", best_email="a@thai.com",
                 all_emails="a@thai.com;a@thai.com;&lt", email_count="3")]
    out, stats = regrade_rows(rows)
    assert out[0]["all_emails"] == "a@thai.com"
    assert out[0]["email_count"] == 1
    assert out[0]["best_email"] == "a@thai.com"  # unchanged, so page/MX kept
    assert stats["emails_deduped"] == 1
    assert stats["junk_emails_removed"] == 1


def test_duplicate_emails_across_rows_are_removed():
    # The same address recorded for two businesses (pre-dating the live de-dup
    # guarantee) is kept only for the FIRST row, matching Runner.write.
    rows = [
        _row(domain="first.com", best_email="shared@x.com",
             all_emails="shared@x.com", email_count="1"),
        _row(domain="second.com", best_email="shared@x.com",
             all_emails="shared@x.com;own@second.com", email_count="2",
             best_email_page="https://second.com/", email_format_valid="mx_ok"),
    ]
    out, stats = regrade_rows(rows)
    assert out[0]["all_emails"] == "shared@x.com"          # first keeps it
    assert out[1]["all_emails"] == "own@second.com"        # dup dropped
    assert out[1]["best_email"] == "own@second.com"        # promoted
    assert out[1]["email_count"] == 1
    # the stored page/MX belonged to the dropped address — blanked, not lied about
    assert out[1]["best_email_page"] == ""
    assert out[1]["email_format_valid"] == ""
    assert stats["emails_deduped"] == 1


def test_grade_ungraded_surfaces_rows_that_would_otherwise_be_invisible():
    # A blank grade puts a row in NO tier file (high/medium/low each select a
    # grade), so pre-grading-era rows with a working email were unreachable in
    # every usable output. --grade-ungraded scores them from what was captured.
    rows = [_row(domain="old.com", best_email="jane@old.com", all_emails="jane@old.com")]

    default_out, default_stats = regrade_rows(rows)
    assert default_out[0]["grade"] == ""            # unchanged by default
    assert default_stats["newly_graded"] == 0

    out, stats = regrade_rows(rows, grade_ungraded=True)
    assert out[0]["grade"] in ("A", "B", "C", "D")  # now lands in a tier
    assert out[0]["lead_quality"] != ""
    assert stats["newly_graded"] == 1
