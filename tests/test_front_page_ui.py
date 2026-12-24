from __future__ import annotations

import json
import re
from pathlib import Path

import pytest


UI = Path(__file__).resolve().parents[1] / "ui"
PAGE = UI / "front.html"
SITE = UI / "front" / "data" / "site.json"
GEO = UI / "front" / "data" / "geo.json"


@pytest.fixture(scope="module")
def source() -> str:
    assert PAGE.exists(), f"{PAGE} is missing"
    return PAGE.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def site() -> dict:
    return json.loads(SITE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def geo() -> dict:
    return json.loads(GEO.read_text(encoding="utf-8"))


def test_page_loads_its_own_snapshot(source):
    assert "fetch('front/data/site.json')" in source
    assert "fetch('front/data/geo.json')" in source
    for name in ("streets.jpg", "aerial.jpg"):
        assert f"'front/img/{name}'" in source
        assert (UI / "front" / "img" / name).exists()


def test_only_pinned_cdn_scripts(source):
    hosts = re.findall(r'<script src="https://([^/"]+)/', source)
    assert hosts == ["cdnjs.cloudflare.com"]


def test_every_tie_and_pin_points_at_a_known_node(site):
    ids = {n["id"] for n in site["nodes"]}
    assert len(ids) == len(site["nodes"])
    for link in site["links"]:
        assert link["s"] in ids and link["t"] in ids
    for story in site["signals"]:
        assert set(story["nodes"]) <= ids


def test_every_node_has_one_place(site):
    for n in site["nodes"]:
        placed = [k for k in ("ll", "district", "dock") if k in n]
        assert len(placed) == 1, n["id"]
        if "district" in n:
            assert n["district"] in {"1", "2", "3", "4"}


def test_stories_carry_run_tier_and_source(site):
    # Rule 4: every record traces to its run. Nothing on the wire is presented
    # as analysis: rule-based records are triage leads.
    for story in site["signals"]:
        assert story["url"].startswith("https://")
        assert story["src"] and story["date"]
        assert story["tier"] in {"rule_based", "not stamped"}
        if story["store"] == "github":
            assert story["run"].startswith("run-")


def test_wire_labels_rule_based_as_triage(source):
    assert "s.tier==='rule_based'?'triage lead':'not yet stamped'" in source
    assert "not yet checked by a model or an editor" in source


def test_ties_described_as_structure_not_findings(source):
    assert "A tie describes public structure, not a finding." in source
    assert "A tie on this map describes public structure, not wrongdoing." in source


def test_congress_reports_link_to_house_clerk(site):
    c = site["congress"]
    assert c["total"] == sum(m["n"] for m in c["members"])
    for m in c["members"]:
        assert m["dist"][:2] in {"OR", "WA"}
        assert len(m["reports"]) == m["n"]
        for r in m["reports"]:
            assert r["url"].startswith("https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/")


def test_geo_layers_present_and_attributed(geo):
    assert set(geo["layers"]) >= {"council", "hoods", "counties", "ugb", "city", "max", "streetcar"}
    assert sorted(f["properties"]["d"] for f in geo["layers"]["council"]) == ["1", "2", "3", "4"]
    assert "City of Portland" in geo["source"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", geo["fetched"])


def test_switchboard_mark_beside_title(source):
    """The masthead carries the [SWITCHBOARD] aperture mark in black and white."""
    assert 'class="sbmark"' in source
    assert "a [SWITCHBOARD] product" in source
    mark = source.split('class="sbmark"', 1)[1].split("</span></span>", 1)[0]
    assert "#E8833A" not in mark and "var(--hot)" not in mark
