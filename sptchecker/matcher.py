import difflib
import re
import time

from .config import FUZZY_MATCH_THRESHOLD, LOCAL_MATCH_MISS_RETRY_DAYS
from .feed import (
    ForgeRateLimited, lookup_addons_by_name, lookup_addons_by_query, lookup_by_guid,
    lookup_by_name, lookup_by_query, lookup_listings_by_id, lookup_updates,
)
# Version comparison lives in utils -- the app's own update check needs the
# same "is this actually newer" rule this does. Why it matters here: a matched
# mod's Forge listing can be an older re-upload or fork than what's installed,
# so a plain string inequality would flag a downgrade as an update.
from .utils import is_newer, pad_versions, parse_version, spt_version_satisfies

# Bump whenever a change to matching could give a different answer for a mod
# already matched: saved matches from an older version are all thrown away, so
# a matching fix reaches users on their next scan instead of never.
MATCH_CACHE_VERSION = 2


def _normalize_name(name):
    return re.sub(r"[^a-z0-9]+", "", name.lower()) if name else ""


def _versions_equal(v1, v2):
    """Numeric equality, so '1.0.2' and '1.0.2.0' are recognized as the same
    version instead of looking like a client/server version drift."""
    a, c = parse_version(v1), parse_version(v2)
    if a is None or c is None:
        return v1 == v2
    a, c = pad_versions(a, c)
    return a == c


_CLIENT_SERVER_SUFFIX_RE = re.compile(r"[\s._-]*(client|server)$", re.IGNORECASE)
# Two word-boundary shapes: lowercase/digit -> uppercase ("TaskAutomation" ->
# "Task Automation") and the tail of an acronym run -> the word that follows
# it ("UIFixes" -> "UI Fixes", "HTTPServer" -> "HTTP Server"). A run of
# capitals directly followed by an all-lowercase continuation with no further
# capital ("SICCcase") has no casing signal marking the boundary at all --
# genuinely undecidable without knowing the acronym, so that case is left as
# a known gap rather than guessed at.
_CAMEL_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_DOTTED_PREFIX_RE = re.compile(r"^[A-Za-z0-9]+[._-]")


def _guid_derived_name(guid):
    """The last reverse-domain segment of a GUID is often the mod's actual
    name with the author's own prefix already stripped off for free (e.g.
    'com.kipperworks.gunsmithbarters' -> 'gunsmithbarters') -- worth trying
    as its own search term."""
    if not guid or "." not in guid:
        return None
    return guid.rsplit(".", 1)[-1]


def _search_terms(name, guid=None):
    """Query variants to try against Forge's name search, in order, stopping
    at the first that returns any hits.

    Forge's filter[name] only matches when the search term is a literal
    substring of the stored title -- but the name embedded in a mod's own
    files often isn't written the way its Forge listing is: a local
    'TaskAutomation' won't match a Forge title of 'Task Automation', and a
    local 'Modern Weapon Mods (MWM) Client' won't match a Forge title of
    'Modern Weapon Mods (MWM)' (the search term must fit *inside* the title,
    not the other way around). Confirmed against the live API -- suffix
    stripping, camelCase splitting, and a GUID-derived name variant all help
    bridge that gap; the author-prefix strip below handles names like
    'Kipperworks.GunsmithBarters' where the author's own name is prepended
    ahead of the actual mod name.
    """
    terms = []
    if name:
        terms.append(name)
        stripped = _CLIENT_SERVER_SUFFIX_RE.sub("", name).strip()
        if stripped and stripped not in terms:
            terms.append(stripped)
        unprefixed = _DOTTED_PREFIX_RE.sub("", stripped or name).strip()
        if unprefixed and unprefixed not in terms:
            terms.append(unprefixed)
        for base in (stripped or name, unprefixed):
            spaced = _CAMEL_BOUNDARY_RE.sub(" ", base).strip()
            if spaced and spaced not in terms:
                terms.append(spaced)

    guid_name = _guid_derived_name(guid)
    if guid_name and guid_name not in terms:
        terms.append(guid_name)
        spaced_guid = _CAMEL_BOUNDARY_RE.sub(" ", guid_name).strip()
        if spaced_guid and spaced_guid not in terms:
            terms.append(spaced_guid)

    return terms


def _extends(a, b):
    """True when one normalized name is the other with more text after it.

    That is how add-ons are named after the mod they extend -- 'Door
    Randomizer' + 'Sync', 'Configuration Manager' + 'Input Fix' -- and the
    shared prefix makes the pair score well above FUZZY_MATCH_THRESHOLD
    (0.875 and 0.83). Both of those matched live and were wrong: the add-on
    inherited its parent's listing, merged into the parent's entry, and its
    own lower version was flagged as an update.
    """
    return bool(a and b and a != b and (a.startswith(b) or b.startswith(a)))


def _search_by_name(name, guid=None, lookup=None):
    """Returns (candidates, term) -- term is whichever search-term variant
    actually produced hits, since that's what ranking should compare
    against next, not necessarily the raw original name (e.g. a search for
    'Tyfon.UIFixes' only finds anything once split down to 'UI Fixes', so
    that's the form worth ranking candidates against too)."""
    lookup = lookup or lookup_by_name
    for term in _search_terms(name, guid):
        candidates = lookup(term)
        if candidates:
            return candidates, term
    return [], None


def _rank_candidates(candidates, name, author=None, original_name=None):
    """Cascade: exact normalized name/slug -> author+name -> fuzzy similarity
    above threshold. Returns (forge_mod, match_method), or (None, None) if
    nothing is confident enough -- an unmatched mod is reported as
    unmatched, never guessed.

    Forge's display title and its URL slug are both fair game to compare
    against -- the slug is already normalized (lowercase, hyphenated, no
    punctuation), so it often lines up with a camelCase/dotted local name
    far better than the display title does, so the ranking takes the max
    of a name-score and a slug-score.

    original_name, if given, is the mod's real unstripped name -- name may
    already be a suffix-stripped/author-prefix-stripped/camelCase-split
    search-term variant (see _search_terms), and the fuzzy tier specifically
    re-checks against the original too. Confirmed live: a local
    'Realism-CommonLib' had 'Realism-' wrongly stripped as if it were an
    author prefix, leaving the dangerously generic term 'CommonLib', which
    then fuzzy-matched an unrelated 'WTT - CommonLib' listing at a
    comfortable 0.857 -- comparing against the *original* name instead
    scores only 0.643, correctly well below threshold. name_exact and
    author_name are unaffected since they aren't fooled by an over-stripped
    term the same way -- this check only guards the last-resort tier."""
    if not candidates:
        return None, None
    target_name = _normalize_name(name)
    if not target_name:
        return None, None
    target_author = _normalize_name(author)
    original_name_n = _normalize_name(original_name) if original_name else target_name

    normed = [(c, _normalize_name(c.get("title")), _normalize_name(c.get("slug")))
              for c in candidates]

    for c, title_n, slug_n in normed:
        if target_name in (title_n, slug_n):
            return c, "name_exact"

    if target_author:
        for c, title_n, slug_n in normed:
            if (_normalize_name(c.get("author")) == target_author
                    and (target_name in title_n or target_name in slug_n)):
                return c, "author_name"

    # difflib caches preprocessing for the second sequence, so keep the
    # shared target there and swap only the candidate side per comparison.
    matcher = difflib.SequenceMatcher(None, "", target_name)
    best, best_ratio, best_title_n, best_slug_n = None, 0.0, "", ""
    for c, title_n, slug_n in normed:
        # An add-on and the mod it extends are different listings, however
        # similar their names. Skipping the parent lets the add-on search find
        # the add-on's own listing; a wrong match here would invent an update.
        if any(_extends(n, t) for n in (title_n, slug_n)
               for t in (target_name, original_name_n)):
            continue
        matcher.set_seq1(title_n)
        ratio = matcher.ratio()
        matcher.set_seq1(slug_n)
        ratio = max(ratio, matcher.ratio())
        if ratio > best_ratio:
            best, best_ratio, best_title_n, best_slug_n = c, ratio, title_n, slug_n
    if best and best_ratio >= FUZZY_MATCH_THRESHOLD:
        orig_matcher = difflib.SequenceMatcher(None, best_title_n, original_name_n)
        orig_ratio = orig_matcher.ratio()
        orig_matcher.set_seq1(best_slug_n)
        orig_ratio = max(orig_ratio, orig_matcher.ratio())
        if orig_ratio >= FUZZY_MATCH_THRESHOLD:
            return best, "fuzzy"
    return None, None


def match_one(local_mod):
    """Match a single locally-scanned mod against the Forge. GUID lookup is
    tried first (exact, cheap); falls back to a name search + ranking cascade
    only when there's no clean GUID or the GUID lookup missed.

    Sets lookup_failed when the Forge rate-limited us rather than answering.
    That case has to stay distinct from an honest miss: every lookup here
    returns "no match" on failure, so without it a throttled scan would
    quietly report a wall of perfectly ordinary installed mods as missing
    from the Forge, blaming the mods for the app's own request rate.
    """
    guid = local_mod.get("guid")
    try:
        forge = lookup_by_guid(guid) if guid else None
        match_method = "guid" if forge else None

        if not forge:
            candidates, matched_term = _search_by_name(local_mod.get("name"), guid)
            forge, match_method = _rank_candidates(
                candidates, matched_term, local_mod.get("author"),
                original_name=local_mod.get("name"))

        if not forge:
            # filter[name] only matches a literal substring of the stored
            # title, which structurally can't bridge every gap between a
            # mod's internal name and its Forge listing. query= is a
            # separate, undocumented parameter that does real fuzzy/full-text
            # search -- last resort since it returns looser candidates, still
            # filtered through the same ranking cascade so a weak match still
            # can't slip through as a false positive.
            candidates = lookup_by_query(local_mod.get("name"))
            forge, match_method = _rank_candidates(
                candidates, local_mod.get("name"), local_mod.get("author"))
            if forge:
                match_method = f"query_{match_method}"

        if not forge:
            forge, match_method = _match_addon(local_mod)
    except ForgeRateLimited:
        return _result(local_mod, None, None, lookup_failed=True)

    return _result(local_mod, forge, match_method)


def _match_addon(local_mod):
    """Look for the mod among the Forge's add-ons, after every mod search missed.

    Add-ons are separate listings (sp-mod.com/addon/<id>) that the mod searches
    never return, so before this an add-on was at best "not on Forge" and at
    worst fuzzy-matched to the parent mod it is named after. They carry no
    GUID, so this is name search only, through the same ranking cascade as
    mods. Tried last because most installed mods are mods: searching add-ons
    first would spend requests on every one of them.
    """
    name = local_mod.get("name")
    candidates, matched_term = _search_by_name(
        name, local_mod.get("guid"), lookup=lookup_addons_by_name)
    forge, method = _rank_candidates(candidates, matched_term, local_mod.get("author"),
                                     original_name=name)
    if not forge:
        forge, method = _rank_candidates(lookup_addons_by_query(name), name,
                                         local_mod.get("author"))
        if forge:
            method = f"query_{method}"
    return (forge, f"addon_{method}") if forge else (None, None)


def _result(local_mod, forge, match_method, lookup_failed=False):
    """One scan result. Shared by fresh matches and saved ones, so a repeat
    scan produces exactly what a full one would from the same listing."""
    current_version = local_mod.get("version")
    available_version = forge.get("version") if forge else None
    return {
        "local": local_mod,
        "forge": forge,
        "match_method": match_method,
        "current_version": current_version,
        "available_version": available_version,
        "update_available": bool(
            forge and available_version and current_version
            and is_newer(available_version, current_version)),
        "lookup_failed": lookup_failed,
    }


def _release(version):
    """A version as the X.Y.Z that spt_version_satisfies reads, or None.
    Plugin versions are often four parts ("1.8.0.0"); constraints never are."""
    parts = parse_version(version)
    if not parts:
        return None
    return ".".join(str(p) for p in (tuple(parts) + (0, 0))[:3])


def _resolve_addon_versions(results):
    """Point each add-on at the newest version that fits the parent installed.

    An add-on's versions are constrained by its parent mod's version (Fika
    Sync 1.1.0 wants Door Randomizer ~1.8.0), so the newest release can need a
    parent newer than the one installed. Offering it would be an update the
    user cannot install without updating the parent too -- so when the parent
    is installed and matched, the add-on is held to the versions that parent
    allows. With no parent found, or no version fitting it, the newest stands.
    """
    parents = {}
    for r in results:
        forge = r.get("forge")
        if forge and forge.get("kind") == "mod" and forge.get("id") is not None:
            release = _release(r.get("current_version"))
            if release:
                parents.setdefault(int(forge["id"]), []).append(release)

    for r in results:
        forge = r.get("forge")
        if not forge or forge.get("kind") != "addon":
            continue
        installed = parents.get(int(forge.get("parent_mod_id") or -1))
        if not installed:
            continue
        fitting = next((v["version"] for v in forge.get("versions", [])
                        if any(spt_version_satisfies(p, v["constraint"]) for p in installed)),
                       None)
        if fitting:
            r["available_version"] = fitting
            r["update_available"] = bool(
                r["current_version"] and is_newer(fitting, r["current_version"]))


def _merge_group(group):
    """Combine several scan results that all resolved to the same Forge mod
    into one. forge is identical across the group by construction (that's
    the grouping key); only the local side differs.

    The common case is that every component is at the same installed
    version -- show that one version, same as an unmerged entry would. It's
    also possible for a mod's client and server halves to drift out of sync
    with each other (one updated, one not), in which case an unlabeled
    "1.4.0 / 1.5.0" is ambiguous about which is which -- label each by its
    source instead. Versions are compared numerically (via _versions_equal),
    not as raw strings -- otherwise '1.0.2' and '1.0.2.0' (the same version,
    just with a trailing zero segment) would look like a drift that isn't
    real.
    """
    versions = [r["current_version"] for r in group if r["current_version"]]
    first = versions[0] if versions else None
    if versions and any(not _versions_equal(v, first) for v in versions):
        current_version = ", ".join(
            f"{r['local'].get('source', '?')} {r['current_version']}"
            for r in group if r["current_version"]
        )
    else:
        current_version = first
    return {
        **group[0],
        "current_version": current_version,
        "update_available": any(r["update_available"] for r in group),
    }


def _apply_authoritative_updates(results, spt_version):
    """Override each match's update_available/available_version with
    Forge's own mods/updates verdict where one exists. Confirmed live
    against a real install: a local numeric version comparison alone
    produces false "update available" flags that Forge's own version
    history doesn't back up, and can't know whether a newer version is
    actually compatible with the user's installed SPT build or blocked by
    another mod's dependency constraint. Looked up by the *Forge-matched*
    guid, not the mod's own locally-declared one -- the two can legitimately
    differ (e.g. a mod re-registered under a new author/guid on Forge while
    keeping its old local plugin GUID), and Forge's own guid is what its API
    actually recognizes.

    A pair Forge doesn't recognize at all (identifier unknown, or this exact
    installed version was never one it tracked) is left untouched -- no
    verdict isn't the same as "up to date", so those results keep whatever
    match_one already computed locally as a fallback rather than being
    silently cleared. Keyed by (guid, installed version) together, not guid
    alone -- the same guid can appear twice with different local versions
    (e.g. a stale duplicate DLL left behind after an update), and keying on
    guid alone would let one component's verdict overwrite the other's.
    """
    if not spt_version:
        return
    by_key = {}
    pairs = []
    for r in results:
        forge = r.get("forge")
        guid = forge.get("guid") if forge else None
        version = r.get("current_version")
        if guid and version and parse_version(version):
            pairs.append((guid, version))
            by_key.setdefault((guid.lower(), version), []).append(r)
    if not pairs:
        return

    data = lookup_updates(pairs, spt_version)

    def field(entry, key):
        return entry.get(key) if isinstance(entry, dict) else None

    def matches(entry):
        """The results an entry is a verdict on. An entry missing its guid or
        version is a verdict on nothing -- indexing it directly raised KeyError
        out of the whole scan over one malformed item, when "no verdict" is
        exactly what this function already knows how to handle."""
        guid, version = field(entry, "guid"), field(entry, "version")
        if not isinstance(guid, str) or not version:
            return []
        return by_key.get((guid.lower(), version), [])

    for entry in data["updates"]:
        recommended = field(field(entry, "recommended_version"), "version")
        if not recommended:
            continue
        for r in matches(field(entry, "current_version")):
            r["update_available"] = True
            r["available_version"] = recommended

    for entry in data["blocked_updates"]:
        for r in matches(field(entry, "current_version")):
            r["update_available"] = False

    for entry in data["up_to_date"] + data["incompatible_with_spt"]:
        for r in matches(entry):
            r["update_available"] = False


def merge_duplicate_matches(results):
    """A single logical mod is sometimes split across multiple installed
    files that each declare their own GUID -- a BepInEx client plugin and a
    separate SPT server-side DLL are scanned and matched independently, but
    if they both resolve to the same Forge listing they're one mod to the
    user, not two separate "update available" entries."""
    groups, order = {}, []
    for r in results:
        # Unmatched entries have no forge.link to group by -- key each on its
        # own identity so they never merge with one another.
        key = r["forge"]["link"] if r["forge"] else id(r)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(r)

    return [group[0] if len(group) == 1 else _merge_group(group)
            for group in (groups[key] for key in order)]


def cache_key(local_mod):
    """What identifies one installed mod between scans.

    The file and what it declares itself to be -- never its version, so
    updating a mod in place keeps its saved match (its listing is refreshed
    every scan anyway). Swapping a different mod into the same path changes
    the GUID or name, and so the key, and it is matched afresh.
    """
    return "|".join(str(local_mod.get(k) or "") for k in ("source", "path", "guid", "name"))


def _usable_entries(cache, now):
    """The saved matches still worth trusting: from this matcher version, and
    for a miss, recent enough that the Forge is unlikely to have gained the
    mod since."""
    if not isinstance(cache, dict) or cache.get("version") != MATCH_CACHE_VERSION:
        return {}
    retry_after = LOCAL_MATCH_MISS_RETRY_DAYS * 86400
    entries = cache.get("entries")
    return {key: e for key, e in (entries.items() if isinstance(entries, dict) else ())
            if isinstance(e, dict)
            and ((e.get("kind") in ("mod", "addon") and e.get("id") is not None)
                 or (e.get("miss") and now - e.get("at", 0) < retry_after))}


def _cache_entry(result, now):
    """How a fresh result is remembered; None when it shouldn't be. A rate-
    limited lookup is not an answer, so it is asked again next scan."""
    if result.get("lookup_failed"):
        return None
    forge = result.get("forge")
    if not forge:
        return {"miss": True, "at": now}
    if forge.get("id") is None or forge.get("kind") not in ("mod", "addon"):
        return None
    return {"kind": forge["kind"], "id": int(forge["id"]),
            "method": result.get("match_method")}


def match_local_mods(local_mods, spt_version=None, on_progress=None, cache=None,
                     on_status=None, now=None):
    """Match every locally-scanned mod against the Forge.

    Returns (results, cache). cache is the saved-matches dict a previous call
    returned, or None to match everything from scratch (Re-match all). Each
    mod with a saved match only has its listing refreshed, in batches -- a
    handful of requests for a whole install, where matching a mod from
    scratch costs one to a dozen each, and was most of every scan's time. Only
    mods new since the last scan go through match_one. The returned cache
    holds exactly the mods scanned now, so removed mods drop out of it.

    Request pacing and rate-limit retry live in feed.py's request layer, not
    here. on_progress(done, total) is called after each mod matched from
    scratch, the slow part; on_status(text) names the quicker phases.
    spt_version, if known, is passed straight through to Forge's own
    mods/updates endpoint to double-check each match's update status --
    skipped entirely (falling back to the plain local version comparison
    from match_one) when it couldn't be detected, e.g. a client-only
    install with no SPT.Server.exe.
    """
    now = time.time() if now is None else now
    saved = _usable_entries(cache, now)
    keys = [cache_key(mod) for mod in local_mods]
    results = [None] * len(local_mods)
    entries = {}

    known = [i for i, key in enumerate(keys) if saved.get(key, {}).get("id") is not None]
    if known:
        if on_status:
            on_status("Refreshing saved matches…")
        found, failed = lookup_listings_by_id(
            mod_ids=[saved[keys[i]]["id"] for i in known if saved[keys[i]]["kind"] == "mod"],
            addon_ids=[saved[keys[i]]["id"] for i in known if saved[keys[i]]["kind"] == "addon"])
        for i in known:
            entry = saved[keys[i]]
            listing_key = (entry["kind"], int(entry["id"]))
            if listing_key in found:
                results[i] = _result(local_mods[i], found[listing_key], entry.get("method"))
                entries[keys[i]] = entry
            elif listing_key in failed:
                # Unknown, not gone: keep the match for next time.
                results[i] = _result(local_mods[i], None, None, lookup_failed=True)
                entries[keys[i]] = entry
            # Otherwise the listing is gone from the Forge: matched afresh below.

    for i, key in enumerate(keys):
        if results[i] is None and saved.get(key, {}).get("miss"):
            results[i] = _result(local_mods[i], None, None)
            entries[key] = saved[key]

    todo = [i for i in range(len(local_mods)) if results[i] is None]
    for n, i in enumerate(todo, 1):
        results[i] = match_one(local_mods[i])
        entry = _cache_entry(results[i], now)
        if entry:
            entries[keys[i]] = entry
        if on_progress:
            on_progress(n, len(todo))

    if on_status:
        on_status("Checking for updates…")
    _resolve_addon_versions(results)
    _apply_authoritative_updates(results, spt_version)
    return (merge_duplicate_matches(results),
            {"version": MATCH_CACHE_VERSION, "entries": entries})


def is_update_ignored(result, ignored):
    """Whether the user has hidden this result's update.

    ignored maps a Forge link to {"version": v}: v is the version they chose
    to skip, and the update comes back once the Forge offers anything newer;
    None skips every update to that mod until they undo it. Keyed by link
    rather than GUID because add-ons have no GUID, and a merged client/server
    pair shares one link.
    """
    forge = result.get("forge")
    if not result.get("update_available") or not forge or not ignored:
        return False
    entry = ignored.get(forge.get("link"))
    if not isinstance(entry, dict):
        return False
    skipped = entry.get("version")
    if skipped is None:
        return True
    available = result.get("available_version")
    return bool(available) and not is_newer(available, skipped)
