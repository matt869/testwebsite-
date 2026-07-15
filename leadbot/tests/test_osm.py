"""Tests for the OpenStreetMap / Overpass source (query building + JSON parse).

No network: parse_overpass and build_query are pure.
"""
from osm import NICHE_TAGS, build_query, parse_overpass


class TestParseOverpass:
    def test_extracts_name_and_domain(self):
        data = {"elements": [
            {"tags": {"name": "Galaxy Cafe", "website": "https://www.GalaxyCafe.com/menu"}},
            {"tags": {"name": "Contact Co", "contact:website": "http://contactco.com"}},
        ]}
        assert parse_overpass(data) == [
            ("Galaxy Cafe", "galaxycafe.com"),
            ("Contact Co", "contactco.com"),
        ]

    def test_skips_elements_without_website_or_name(self):
        data = {"elements": [
            {"tags": {"name": "No Website Diner"}},          # no website -> skip
            {"tags": {"website": "https://noname.com"}},      # no name -> skip
            {"tags": {"name": "Good Biz", "website": "https://goodbiz.com"}},
        ]}
        assert parse_overpass(data) == [("Good Biz", "goodbiz.com")]

    def test_empty_response(self):
        assert parse_overpass({"elements": []}) == []
        assert parse_overpass({}) == []


class TestBuildQuery:
    def test_known_niche_uses_mapped_tags(self):
        q = build_query("dentist", "Austin")
        assert '[out:json]' in q
        assert '"amenity"="dentist"' in q
        assert '["website"]' in q and '["contact:website"]' in q

    def test_matches_city_by_local_and_english_name(self):
        q = build_query("cafe", "Vienna")
        assert 'area["name"="Vienna"]["boundary"="administrative"]' in q
        assert 'area["name:en"="Vienna"]["boundary"="administrative"]' in q
        assert '"admin_level"' not in q  # no US-only level pin

    def test_niche_is_case_insensitive(self):
        assert '"amenity"="restaurant"' in build_query("RESTAURANT", "Denver")

    def test_unknown_niche_falls_back_to_name_regex(self):
        q = build_query("underwater basket weaving", "Denver")
        assert '["name"~"underwater basket weaving",i]' in q

    def test_escapes_quotes_in_city(self):
        q = build_query("cafe", 'O"Fallon')
        assert 'O\\"Fallon' in q

    def test_every_mapped_niche_builds_without_error(self):
        for niche in NICHE_TAGS:
            q = build_query(niche, "Austin")
            assert "area." in q and "out tags" in q
