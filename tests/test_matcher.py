"""Offline tests for matching installed mods to Forge listings.

The Forge lookups are stubbed, so these need no network. The cases are taken from a real
SPT 4.1.6 install, where an add-on matched the listing of the mod it extends.

Run:  python -m pytest tests -v
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sptchecker import matcher  # noqa: E402

DOOR_RANDOMIZER = {
    "title": "Door Randomizer", "slug": "door-randomizer", "author": "DrakiaXYZ",
    "guid": "xyz.drakia.doorrandomizer", "version": "1.8.0",
    "link": "https://sp-mod.com/mod/820/door-randomizer",
}
INPUT_FIX = {
    "title": "Configuration Manager Input Fix", "slug": "configuration-manager-input-fix",
    "author": "cj", "guid": "com.cj.configurationmanagerinputfix", "version": "1.0.0",
    "link": "https://sp-mod.com/mod/1/configuration-manager-input-fix",
}


FIKA_SYNC = {
    "kind": "addon", "id": 3, "parent_mod_id": 820,
    "title": "Door Randomizer - Fika Sync", "slug": "door-randomizer-fika-sync",
    "author": "ozen", "guid": "", "version": "1.1.0",
    "link": "https://sp-mod.com/addon/3/door-randomizer-fika-sync",
    "versions": [{"version": "1.1.0", "constraint": "~1.8.0"},
                 {"version": "1.0.2", "constraint": "~1.7.0"}],
}
SYNC_LOCAL = {"source": "client", "guid": "com.ozen.doorrandomizer.sync",
              "name": "DoorRandomizer.Sync", "version": "1.1.0",
              "path": "BepInEx/plugins/ozen.DoorRandomizer.Sync/ozen.DoorRandomizer.Sync.dll"}
DRAKIA_LOCAL = {"source": "client", "guid": "xyz.drakia.doorrandomizer",
                "name": "DrakiaXYZ-DoorRandomizer", "version": "1.8.0",
                "path": "BepInEx/plugins/DrakiaXYZ-DoorRandomizer.dll"}


@pytest.fixture
def forge(monkeypatch):
    """Stub the Forge. Each search returns what a test sets; guid maps GUIDs to listings,
    listings maps (kind, id) to what a by-id refresh returns, and calls counts requests."""
    results = {"name": [], "query": [], "addon_name": [], "addon_query": [],
               "guid": {}, "listings": {}, "failed": set(), "calls": []}

    def stub(name, key):
        def lookup(term):
            results["calls"].append(name)
            return list(results[key])
        return lookup

    def by_guid(guid):
        results["calls"].append("guid")
        return results["guid"].get(guid)

    def by_id(mod_ids=(), addon_ids=()):
        results["calls"].append("by_id")
        asked = [("mod", int(i)) for i in mod_ids] + [("addon", int(i)) for i in addon_ids]
        return ({k: results["listings"][k] for k in asked if k in results["listings"]},
                {k for k in asked if k in results["failed"]})

    monkeypatch.setattr(matcher, "lookup_by_guid", by_guid)
    monkeypatch.setattr(matcher, "lookup_by_name", stub("name", "name"))
    monkeypatch.setattr(matcher, "lookup_by_query", stub("query", "query"))
    monkeypatch.setattr(matcher, "lookup_addons_by_name", stub("addon_name", "addon_name"))
    monkeypatch.setattr(matcher, "lookup_addons_by_query", stub("addon_query", "addon_query"))
    monkeypatch.setattr(matcher, "lookup_listings_by_id", by_id)
    # The authoritative update check is the Forge's own; these tests are about matching.
    monkeypatch.setattr(matcher, "_apply_authoritative_updates", lambda results, v: None)
    return results


def test_an_addon_does_not_match_the_mod_it_extends(forge):
    """The live bug: Door Randomizer's Fika sync add-on found Drakia's listing through
    full-text search, merged into it, and its 1.1.0 was flagged as needing 1.8.0."""
    forge["query"] = [DOOR_RANDOMIZER]
    sync = {"source": "client", "guid": "com.ozen.doorrandomizer.sync",
            "name": "DoorRandomizer.Sync", "version": "1.1.0"}

    result = matcher.match_one(sync)

    assert result["forge"] is None
    assert result["update_available"] is False


def test_a_mod_does_not_match_an_addon_named_after_it(forge):
    """The reverse: BepInEx's Configuration Manager matched a separate Input Fix add-on."""
    forge["name"] = [INPUT_FIX]
    config_manager = {"source": "client", "guid": "com.bepis.bepinex.configurationmanager",
                      "name": "Configuration Manager", "version": "18.4.1"}

    assert matcher.match_one(config_manager)["forge"] is None


def test_the_addon_rule_does_not_hide_a_better_candidate(forge):
    """Skipping the parent listing must leave the add-on free to match its own."""
    own = {**DOOR_RANDOMIZER, "title": "Door Randomiser Sync", "slug": "door-randomiser-sync",
           "guid": "com.ozen.doorrandomizer.sync", "link": "https://sp-mod.com/mod/2/sync"}
    forge["query"] = [DOOR_RANDOMIZER, own]
    sync = {"source": "client", "guid": "com.ozen.doorrandomizer.sync.client",
            "name": "DoorRandomizer.Sync", "version": "1.1.0"}

    result = matcher.match_one(sync)

    assert result["forge"] is own
    assert result["match_method"] == "query_fuzzy"


def test_a_close_spelling_still_matches_fuzzily(forge):
    """The fuzzy tier exists for names that differ by a letter or two; keep that working."""
    listing = {**DOOR_RANDOMIZER, "title": "Weapons Customizer", "slug": "weapons-customizer"}
    forge["name"] = [listing]
    local = {"source": "client", "guid": "com.example.weaponcustomizer",
             "name": "Weapon Customizer", "version": "1.0.0"}

    result = matcher.match_one(local)

    assert result["forge"] is listing
    assert result["match_method"] == "fuzzy"


def test_an_exact_name_still_matches_an_extended_guid(forge):
    """The rule is for the fuzzy tier only: an exact title match is trusted as before."""
    forge["name"] = [DOOR_RANDOMIZER]
    local = {"source": "client", "guid": "com.someone.doorrandomizer",
             "name": "Door Randomizer", "version": "1.8.0"}

    assert matcher.match_one(local)["match_method"] == "name_exact"


# ── Add-ons ────────────────────────────────────────────────────────────

def test_an_addon_matches_its_own_addon_listing(forge):
    """The Fika sync plugin is on the Forge as an add-on, which mod searches never return."""
    forge["query"] = [DOOR_RANDOMIZER]
    forge["addon_query"] = [FIKA_SYNC]

    result = matcher.match_one(SYNC_LOCAL)

    assert result["forge"] is FIKA_SYNC
    assert result["match_method"] == "addon_query_fuzzy"
    assert result["update_available"] is False


def test_addons_are_only_searched_after_every_mod_search_misses(forge):
    forge["guid"] = {DRAKIA_LOCAL["guid"]: {**DOOR_RANDOMIZER, "kind": "mod", "id": 820}}

    matcher.match_one(DRAKIA_LOCAL)

    assert not {"addon_name", "addon_query"} & set(forge["calls"])


def test_an_addon_is_held_to_the_versions_its_installed_parent_allows():
    """A newer add-on release that needs a newer parent is not an update yet."""
    addon = {**FIKA_SYNC, "versions": [{"version": "1.2.0", "constraint": "~1.9.0"},
                                       *FIKA_SYNC["versions"]], "version": "1.2.0"}
    results = [
        matcher._result(DRAKIA_LOCAL, {**DOOR_RANDOMIZER, "kind": "mod", "id": 820}, "guid"),
        matcher._result(SYNC_LOCAL, addon, "addon_query_fuzzy"),
    ]
    assert results[1]["update_available"] is True  # 1.2.0 > 1.1.0, before resolving

    matcher._resolve_addon_versions(results)

    assert results[1]["available_version"] == "1.1.0"
    assert results[1]["update_available"] is False


def test_an_addon_without_its_parent_installed_offers_the_newest():
    addon = {**FIKA_SYNC, "versions": [{"version": "1.2.0", "constraint": "~1.9.0"}],
             "version": "1.2.0"}
    results = [matcher._result(SYNC_LOCAL, addon, "addon_query_fuzzy")]

    matcher._resolve_addon_versions(results)

    assert results[0]["available_version"] == "1.2.0"
    assert results[0]["update_available"] is True


# ── Saved matches ──────────────────────────────────────────────────────

WEIGHT = {**DOOR_RANDOMIZER, "kind": "mod", "id": 2961, "title": "Weight Leveling",
          "guid": "com.sometransgirl.weightleveling", "version": "4.1.3",
          "link": "https://sp-mod.com/mod/2961/weight-leveling"}
WEIGHT_LOCAL = {"source": "client", "guid": "Com.SomeTransGirl.WeightLeveling",
                "name": "WeightLeveling", "version": "1.0.0",
                "path": "BepInEx/plugins/WeightLeveling.dll"}


def test_a_repeat_scan_refreshes_saved_matches_without_searching(forge):
    forge["guid"] = {WEIGHT_LOCAL["guid"]: WEIGHT}
    _, cache = matcher.match_local_mods([WEIGHT_LOCAL], now=0)
    assert cache["entries"][matcher.cache_key(WEIGHT_LOCAL)]["id"] == 2961

    forge["calls"].clear()
    forge["listings"] = {("mod", 2961): {**WEIGHT, "version": "4.1.4"}}
    results, _ = matcher.match_local_mods([WEIGHT_LOCAL], cache=cache, now=60)

    assert forge["calls"] == ["by_id"]
    assert results[0]["available_version"] == "4.1.4"  # the listing, not the saved copy
    assert results[0]["match_method"] == "guid"


def test_only_newly_installed_mods_are_looked_up(forge):
    forge["guid"] = {WEIGHT_LOCAL["guid"]: WEIGHT}
    _, cache = matcher.match_local_mods([WEIGHT_LOCAL], now=0)
    forge["listings"] = {("mod", 2961): WEIGHT}
    forge["addon_query"] = [FIKA_SYNC]
    forge["calls"].clear()

    results, cache = matcher.match_local_mods([WEIGHT_LOCAL, SYNC_LOCAL], cache=cache, now=60)

    assert forge["calls"].count("guid") == 1  # Sync's own lookup, not Weight Leveling's
    assert {r["forge"]["title"] for r in results} == {"Weight Leveling", FIKA_SYNC["title"]}
    assert len(cache["entries"]) == 2


def test_a_removed_mod_is_forgotten(forge):
    forge["guid"] = {WEIGHT_LOCAL["guid"]: WEIGHT}
    _, cache = matcher.match_local_mods([WEIGHT_LOCAL, SYNC_LOCAL], now=0)

    _, cache = matcher.match_local_mods([SYNC_LOCAL], cache=cache, now=60)

    assert list(cache["entries"]) == [matcher.cache_key(SYNC_LOCAL)]


def test_a_mod_updated_in_place_keeps_its_match(forge):
    forge["guid"] = {WEIGHT_LOCAL["guid"]: WEIGHT}
    _, cache = matcher.match_local_mods([WEIGHT_LOCAL], now=0)
    forge["listings"] = {("mod", 2961): WEIGHT}
    forge["calls"].clear()

    results, _ = matcher.match_local_mods([{**WEIGHT_LOCAL, "version": "4.1.3"}],
                                          cache=cache, now=60)

    assert "guid" not in forge["calls"]
    assert results[0]["update_available"] is False


def test_a_miss_is_retried_once_it_is_old_enough(forge):
    _, cache = matcher.match_local_mods([SYNC_LOCAL], now=0)
    assert cache["entries"][matcher.cache_key(SYNC_LOCAL)]["miss"]

    forge["calls"].clear()
    matcher.match_local_mods([SYNC_LOCAL], cache=cache, now=86400)
    assert forge["calls"] == []  # a day later: still trusted

    forge["addon_query"] = [FIKA_SYNC]
    week = matcher.LOCAL_MATCH_MISS_RETRY_DAYS * 86400
    results, _ = matcher.match_local_mods([SYNC_LOCAL], cache=cache, now=week + 1)
    assert results[0]["forge"] is FIKA_SYNC


def test_a_listing_gone_from_the_forge_is_matched_again(forge):
    forge["guid"] = {WEIGHT_LOCAL["guid"]: WEIGHT}
    _, cache = matcher.match_local_mods([WEIGHT_LOCAL], now=0)
    forge["calls"].clear()  # listings is empty: 2961 was asked about and not returned

    matcher.match_local_mods([WEIGHT_LOCAL], cache=cache, now=60)

    assert forge["calls"] == ["by_id", "guid"]


def test_a_failed_refresh_reports_unchecked_and_keeps_the_match(forge):
    forge["guid"] = {WEIGHT_LOCAL["guid"]: WEIGHT}
    _, cache = matcher.match_local_mods([WEIGHT_LOCAL], now=0)
    forge["failed"] = {("mod", 2961)}

    results, cache = matcher.match_local_mods([WEIGHT_LOCAL], cache=cache, now=60)

    assert results[0]["lookup_failed"] is True
    assert matcher.cache_key(WEIGHT_LOCAL) in cache["entries"]


def test_a_rate_limited_lookup_is_not_remembered(forge, monkeypatch):
    def limited(guid):
        raise matcher.ForgeRateLimited()
    monkeypatch.setattr(matcher, "lookup_by_guid", limited)

    results, cache = matcher.match_local_mods([WEIGHT_LOCAL], now=0)

    assert results[0]["lookup_failed"] is True
    assert cache["entries"] == {}


@pytest.mark.parametrize("cache", [
    None, {}, {"version": matcher.MATCH_CACHE_VERSION - 1, "entries": {}}, "garbage",
    {"version": matcher.MATCH_CACHE_VERSION, "entries": {"k": "not a dict"}},
])
def test_an_old_or_damaged_cache_means_a_full_scan(forge, cache):
    forge["guid"] = {WEIGHT_LOCAL["guid"]: WEIGHT}

    results, new_cache = matcher.match_local_mods([WEIGHT_LOCAL], cache=cache, now=0)

    assert results[0]["forge"] is WEIGHT
    assert new_cache["version"] == matcher.MATCH_CACHE_VERSION


# ── Ignoring updates ───────────────────────────────────────────────────

def _update(available="4.1.3"):
    return {"forge": WEIGHT, "update_available": True, "current_version": "1.0.0",
            "available_version": available}


@pytest.mark.parametrize("ignored, available, expected", [
    ({}, "4.1.3", False),
    ({WEIGHT["link"]: {"version": "4.1.3"}}, "4.1.3", True),
    ({WEIGHT["link"]: {"version": "4.1.3"}}, "4.1.4", False),   # a newer one comes back
    ({WEIGHT["link"]: {"version": "4.1.3"}}, "4.1.3.0", True),  # same version, padded
    ({WEIGHT["link"]: {"version": None}}, "9.9.9", True),       # ignored for good
    ({"https://sp-mod.com/mod/1/other": {"version": None}}, "4.1.3", False),
])
def test_is_update_ignored(ignored, available, expected):
    assert matcher.is_update_ignored(_update(available), ignored) is expected


def test_an_up_to_date_mod_is_never_counted_as_ignored():
    result = {**_update(), "update_available": False}
    assert matcher.is_update_ignored(result, {WEIGHT["link"]: {"version": None}}) is False


@pytest.mark.parametrize("a, b, expected", [
    ("doorrandomizersync", "doorrandomizer", True),
    ("doorrandomizer", "doorrandomizersync", True),
    ("doorrandomizer", "doorrandomizer", False),
    ("weaponcustomizer", "weaponscustomizer", False),
    ("", "doorrandomizer", False),
])
def test_extends(a, b, expected):
    assert matcher._extends(a, b) is expected
