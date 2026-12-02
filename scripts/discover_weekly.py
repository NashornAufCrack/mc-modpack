#!/usr/bin/env python3
"""
Wöchentlicher Kandidaten- & Trend-Scout (Modrinth, CurseForge, Social Hype):
- Durchsucht Modrinth (index=follows, newest, downloads) für die aktuelle Minecraft-Version
  aus config/project.json über Mods (Fabric), Resource Packs, Shader und Datapacks.
- Bezieht optional CurseForge (classId 6=Mods, 12=Resource Packs, 6552=Shaders) sowie
  data/social-hype.json mit ein.
- Filtert reine Bibliotheken (library), Datapack-Duplikate bestehender Mods, bereits im
  Katalog vorhandene Einträge und bereits entschiedene Einträge aus data/discovery-state.json.
- Prüft Top-Kandidaten vorab auf Kompatibilität mit dem Core-Modpack (Modrinth-Dependencies +
  fabric.mod.json depends/breaks/conflicts inkl. JiJ-Prüfung) sowie auf Überschneidungen mit
  bestehenden Entscheidungsgruppen (decisions.json).
- Schreibt data/discovery-state.json, data/weekly-proposals.json und NEUE-VORSCHLAEGE.md
  (ohne unbestätigte JARs nach cf/ zu spiegeln).
"""

from __future__ import annotations

import datetime
import io
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from scripts.fabric_semver import matches_predicate, normalize_target_version
from scripts.inspect_jar_deps import inspect_jar_bytes

PROJ_PATH = REPO_DIR / "config" / "project.json"
RULES_PATH = REPO_DIR / "config" / "pack-rules.json"
MODS_PATH = REPO_DIR / "data" / "mods.json"
FILES_PATH = REPO_DIR / "data" / "files.json"
DEC_PATH = REPO_DIR / "data" / "decisions.json"
INSP_PATH = REPO_DIR / "data" / "jar-inspection.json"
SOCIAL_PATH = REPO_DIR / "data" / "social-hype.json"
STATE_PATH = REPO_DIR / "data" / "discovery-state.json"
PROPOSALS_PATH = REPO_DIR / "data" / "weekly-proposals.json"
MD_PATH = REPO_DIR / "NEUE-VORSCHLAEGE.md"

MR_API = "https://api.modrinth.com/v2"
CF_API = "https://api.curseforge.com"
UA = {"User-Agent": "NashornAufCrack/mc-modpack discover-weekly (github.com/NashornAufCrack/mc-modpack)"}

PT_MAP = {"mod": "m", "resourcepack": "r", "shader": "s", "datapack": "d", "m": "m", "r": "r", "s": "s", "d": "d"}
PT_LABEL = {"m": "Mod", "r": "Resource Pack", "s": "Shader", "d": "Datapack"}
DEFAULT_LIMITS = {"m": 8, "r": 6, "s": 4, "d": 3}

with open(RULES_PATH, "r", encoding="utf-8") as _prf:
    _PACK_RULES = json.load(_prf)

DEP_IGNORE = set(_PACK_RULES["depIgnore"])
SYSTEM_DEP_IDS = {"minecraft", "fabricloader", "fabric-loader", "java", "fabric", "fabric-api"}
KNOWN_MOD_ID_ALIASES = _PACK_RULES["knownModIdAliases"]

LIBRARY_SLUG_RE = re.compile(
    r"(?:^|[-_])(api|lib|library|core|config|kotlin|scala|mixin|loader|hooks|wrapper|commons|framework)(?:$|[-_])",
    re.IGNORECASE,
)


def norm_name(s: str) -> str:
    """Normalize a mod/pack title or slug for duplicate detection."""
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


def load_discovery_state(path: Path = STATE_PATH) -> dict:
    """Load or initialize data/discovery-state.json."""
    default_state = {"rejected": [], "postponed": {}, "seen_counts": {}, "notes": {}}
    if path.exists():
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, v in default_state.items():
                    data.setdefault(k, type(v)())
                return data
        except Exception:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(default_state, f, ensure_ascii=False, indent=2)
    return default_state


def prune_expired_postponed(discovery_state: dict, today: str | None = None) -> dict:
    """Remove postponed entries whose snooze date <= today so they re-enter the candidate pool."""
    today_str = today or datetime.date.today().isoformat()
    postponed_raw = discovery_state.get("postponed")
    if isinstance(postponed_raw, dict):
        for slug in [k for k, until in postponed_raw.items() if until and str(until) <= today_str]:
            postponed_raw.pop(slug, None)
    return discovery_state


def record_weekly_appearances(
    discovery_state: dict,
    presented_slugs: list[str],
    today: str | None = None,
    max_seen: int = 3,
    snooze_days: int = 30,
) -> dict:
    """
    Increment seen_counts[slug] for presented candidates; once a candidate reaches max_seen (3)
    weekly appearances without being added/rejected, move it to postponed[slug] = today + 30 days.
    """
    today_dt = datetime.date.fromisoformat(today) if today else datetime.date.today()
    today_str = today_dt.isoformat()
    prune_expired_postponed(discovery_state, today=today_str)

    rejected = set(discovery_state.get("rejected") or []) | set(discovery_state.get("added") or [])
    postponed = discovery_state.setdefault("postponed", {})
    seen_counts = discovery_state.setdefault("seen_counts", {})

    for slug in dict.fromkeys(presented_slugs):
        if not slug or slug in rejected or slug in postponed:
            continue
        count = int(seen_counts.get(slug, 0)) + 1
        if count >= max_seen:
            postponed[slug] = (today_dt + datetime.timedelta(days=snooze_days)).isoformat()
            seen_counts.pop(slug, None)
        else:
            seen_counts[slug] = count
    return discovery_state


def is_library_only(candidate: dict) -> bool:
    """Return True if candidate is a pure technical library/API mod rather than user-facing content."""
    pt = PT_MAP.get(candidate.get("pt", "m"), "m")
    if pt != "m":
        return False
    cats = {str(c).lower() for c in (candidate.get("cats") or [])}
    slug = str(candidate.get("slug") or "")
    name = str(candidate.get("name") or "")
    desc = str(candidate.get("desc") or "")
    non_lib_cats = cats - {"library", "fabric", "quilt", "forge", "neoforge", "minecraft"}
    if "library" in cats and not non_lib_cats:
        return True
    if "library" in cats and LIBRARY_SLUG_RE.search(f"{slug} {name}"):
        return True
    if re.search(r"\b(library mod|core library|shared library|api for developers|dependency for)\b", desc, re.IGNORECASE):
        if "library" in cats or len(non_lib_cats) <= 1:
            return True
    return False


def suggest_placement(candidate: dict) -> tuple[str, str]:
    """Suggest (cat, sub) in catalog conventions based on project type, categories, and sides."""
    pt = PT_MAP.get(candidate.get("pt", "m"), "m")
    cats = {str(c).lower() for c in (candidate.get("cats") or [])}
    text = f"{candidate.get('name', '')} {candidate.get('desc', '')}".lower()
    client_only = candidate.get("server") in ("unsupported", "optional") and candidate.get("client") != "unsupported"

    if pt == "r":
        return ("V", "Resource Packs")
    if pt == "s":
        return ("V", "Shader")
    if pt == "d":
        if "worldgen" in cats or re.search(r"\b(biome|terrain|worldgen|structure|dungeon|village|tower|cave)\b", text):
            sub = "Strukturen" if re.search(r"\b(struct|village|dungeon|tower|ruin|fortress|temple)\b", text) else "Terrain"
            return ("T", sub)
        return ("G", "Neue Inhalte")

    if "optimization" in cats or re.search(r"\b(fps|performance|optimiz|cull|memory|tick|fast)\b", text):
        return ("P", "Performance")
    if "worldgen" in cats:
        sub = "Strukturen" if re.search(r"\b(struct|village|dungeon|tower|ruin|fortress|temple)\b", text) else "Terrain"
        return ("T", sub)
    if client_only:
        if re.search(r"\b(sound|audio|music|ambient|footstep|echo|reverb|voice)\b", text):
            return ("V", "Sound")
        if "decoration" in cats or "cursed" in cats or re.search(r"\b(animat|3d|model|particle|entity|render)\b", text):
            return ("V", "Animation & Modelle")
        if cats & {"gui", "utility", "management", "social", "storage"} or re.search(r"\b(hud|gui|menu|tooltip|inventory|keybind|map|chat)\b", text):
            return ("B", "Anzeigen & Menüs")
        return ("V", "Welt & Licht")
    if cats & {"utility", "transportation", "management", "storage", "game-mechanics"}:
        return ("G", "Komfort (QoL)")
    return ("G", "Neue Inhalte")


def filter_candidates(
    candidates: list[dict],
    existing_mods: list[dict],
    discovery_state: dict | None = None,
    existing_files: dict | None = None,
) -> list[dict]:
    """Filter out existing catalog items, rejected/postponed items, pure libraries, and datapack duplicates of mods."""
    discovery_state = discovery_state or {}
    existing_files = existing_files or {}

    have_slugs = {m["slug"] for m in existing_mods if "slug" in m} | set(existing_files.keys())
    have_names = {norm_name(m.get("name")) for m in existing_mods if m.get("name")}
    existing_mod_names = {
        norm_name(m.get("name"))
        for m in existing_mods
        if PT_MAP.get(m.get("pt", "m"), "m") == "m" and m.get("name")
    } | {
        norm_name(m.get("slug"))
        for m in existing_mods
        if PT_MAP.get(m.get("pt", "m"), "m") == "m" and m.get("slug")
    }

    rejected = set(discovery_state.get("rejected") or []) | set(discovery_state.get("added") or [])
    postponed_raw = discovery_state.get("postponed") or {}
    today = str(discovery_state.get("_today") or datetime.date.today().isoformat())
    postponed = {
        slug
        for slug, until in (postponed_raw.items() if isinstance(postponed_raw, dict) else [(x, "9999-12-31") for x in postponed_raw])
        if not until or str(until) > today
    }
    blocked_slugs = have_slugs | rejected | postponed

    # Also collect normalized names of mod candidates so a datapack duplicate of a mod candidate is dropped
    candidate_mod_names = set(existing_mod_names)
    for c in candidates:
        pt = PT_MAP.get(c.get("pt", "m"), "m")
        if pt == "m":
            if c.get("name"):
                candidate_mod_names.add(norm_name(c["name"]))
            if c.get("slug"):
                candidate_mod_names.add(norm_name(c["slug"]))

    by_slug: dict[str, dict] = {}
    seen_names: set[str] = set(have_names)

    for raw in candidates:
        slug = str(raw.get("slug") or "").strip()
        name = str(raw.get("name") or slug).strip()
        if not slug or slug in blocked_slugs:
            continue
        n_name = norm_name(name)
        n_slug = norm_name(slug)
        if not n_name or n_name in have_names:
            continue

        pt = PT_MAP.get(raw.get("pt", "m"), "m")
        if pt == "m" and is_library_only(raw):
            continue
        if pt == "d" and (n_name in candidate_mod_names or n_slug in candidate_mod_names):
            continue
        if raw.get("verteilen") is False and raw.get("source") == "curseforge" and not raw.get("url"):
            continue

        if slug in by_slug:
            prev = by_slug[slug]
            srcs = list(dict.fromkeys((prev.get("sources") or []) + (raw.get("sources") or ([raw["source"]] if raw.get("source") else []))))
            prev["sources"] = srcs
            prev["dl"] = max(int(prev.get("dl") or 0), int(raw.get("dl") or 0))
            prev["follows"] = max(int(prev.get("follows") or 0), int(raw.get("follows") or 0))
            if raw.get("source_video") and not prev.get("source_video"):
                prev["source_video"] = raw["source_video"]
            continue

        if n_name in seen_names:
            continue
        seen_names.add(n_name)

        item = dict(raw)
        item["pt"] = pt
        item["sources"] = list(dict.fromkeys(raw.get("sources") or ([raw["source"]] if raw.get("source") else ["modrinth"])))
        cat, sub = suggest_placement(item)
        item.setdefault("cat", cat)
        item.setdefault("sub", sub)
        by_slug[slug] = item

    return list(by_slug.values())


def score_candidate(candidate: dict) -> float:
    """Compute relevance score combining downloads, followers, trending signals, and media completeness."""
    dl = max(0, int(candidate.get("dl") or 0))
    follows = max(0, int(candidate.get("follows") or 0))
    sources = set(candidate.get("sources") or [])

    dl_score = math.log10(dl + 10) * 18.0
    follow_score = math.log10(follows + 5) * 22.0
    trend_bonus = 0.0
    if any(s == "newest" or s.endswith(":newest") for s in sources):
        trend_bonus += 12.0
    if any(s == "follows" or s.endswith(":follows") for s in sources):
        trend_bonus += 10.0
    if any(s == "social" or s.startswith("social") for s in sources) or candidate.get("source_video"):
        trend_bonus += 18.0
    if candidate.get("icon"):
        trend_bonus += 3.0
    if candidate.get("gallery"):
        trend_bonus += min(8.0, len(candidate["gallery"]) * 2.0)
    if candidate.get("verteilen") is False:
        trend_bonus -= 8.0

    return round(dl_score + follow_score + trend_bonus, 3)


def rank_candidates(candidates: list[dict], limits: dict | None = None) -> dict[str, list[dict]]:
    """Rank and slice top candidates per project type ('m', 'r', 's', 'd')."""
    eff_limits = dict(DEFAULT_LIMITS)
    if limits:
        for k, v in limits.items():
            eff_limits[PT_MAP.get(k, k)] = int(v)

    grouped: dict[str, list[dict]] = {"m": [], "r": [], "s": [], "d": []}
    for c in candidates:
        pt = PT_MAP.get(c.get("pt", "m"), "m")
        item = dict(c)
        item["pt"] = pt
        item["score"] = score_candidate(item)
        grouped.setdefault(pt, []).append(item)

    for pt, items in grouped.items():
        items.sort(key=lambda x: (-x["score"], -int(x.get("dl") or 0), -int(x.get("follows") or 0), x.get("slug", "")))
        grouped[pt] = items[: eff_limits.get(pt, 5)]

    return grouped


def compute_core_slugs(mods: list[dict], files: dict) -> set[str]:
    """Return LOCKED Core Modpack slugs plus all their transitive required dependencies."""
    locked = {m["slug"] for m in mods if (m.get("cat") == "P" and m.get("rolle") == "K") or m.get("pflicht")}
    core = set()
    stack = list(locked)
    while stack:
        s = stack.pop()
        if s in core or s in DEP_IGNORE or s not in files:
            continue
        core.add(s)
        entry = files[s]
        for dep in (entry[5] if len(entry) > 5 and isinstance(entry[5], list) else []):
            if dep not in core and dep not in DEP_IGNORE:
                stack.append(dep)
    return core


def check_core_compatibility(
    candidate: dict,
    core_slugs: set[str],
    files: dict,
    insp: dict,
    mc_version: str = "26.3",
    jar_bytes: bytes | None = None,
    core_mixin_index: dict | None = None,
) -> dict:
    """
    Pre-check candidate compatibility against MC version and the Core Modpack:
    - Inspects jar_bytes (including nested JiJ JARs) if provided, or uses candidate.get('fmj').
    - Verifies depends.minecraft against mc_version.
    - Verifies breaks/conflicts (forward & reverse) and depends against core_slugs.
    """
    pt = PT_MAP.get(candidate.get("pt", "m"), "m")
    if pt != "m":
        return {"ok": True, "status": "kompatibel", "badge": "✅ Core-kompatibel", "reasons": []}

    reasons: list[str] = []
    fmj = candidate.get("fmj")
    if jar_bytes is not None:
        fmj = inspect_jar_bytes(jar_bytes, sha1=candidate.get("sha1", ""), ver=candidate.get("version", ""), mc_version=mc_version)

    id_to_slug: dict[str, str] = {}
    for s, f in files.items():
        if len(f) > 8 and f[8] != "m":
            continue
        id_to_slug[s] = s
        info = insp.get(s, {})
        if info and (len(f) <= 2 or info.get("sha1") == f[2]) and info.get("mod_id"):
            id_to_slug[info["mod_id"]] = s
    for mid, slug in KNOWN_MOD_ID_ALIASES.items():
        if slug in files:
            id_to_slug.setdefault(mid, slug)

    # Check Modrinth-level negative/missing required dependencies if provided
    for dep_slug in (candidate.get("missing_deps") or []):
        reasons.append(f"Pflicht-Abhängigkeit '{dep_slug}' nicht für {mc_version} verfügbar")

    if isinstance(fmj, dict) and fmj:
        cand_mid = fmj.get("mod_id") or candidate.get("slug") or ""
        cand_ver = fmj.get("jar_version") or candidate.get("version") or ""
        depends = fmj.get("depends") or {}
        breaks = fmj.get("breaks") or {}
        conflicts = fmj.get("conflicts") or {}

        mc_req = depends.get("minecraft")
        if mc_req and not matches_predicate(mc_version, mc_req):
            jij_note = f" (JiJ: {fmj['broken_jij']})" if fmj.get("broken_jij") else ""
            reasons.append(f"Inkompatibel mit Minecraft {mc_version}: erfordert {mc_req}{jij_note}")

        # Forward breaks/conflicts against CORE
        for kind, label in ((breaks, "breaks"), (conflicts, "conflicts")):
            if not isinstance(kind, dict):
                continue
            for target_id, constraint in kind.items():
                t_slug = id_to_slug.get(target_id, target_id)
                if t_slug in core_slugs and t_slug in files:
                    t_info = insp.get(t_slug, {})
                    t_ver = (t_info.get("jar_version") if t_info.get("sha1") == files[t_slug][2] else None) or files[t_slug][6]
                    if constraint == "*" or matches_predicate(normalize_target_version(t_ver), constraint):
                        reasons.append(f"Kollidiert mit Core-Mod '{t_slug}' ({label}: {target_id} {constraint})")

        # Forward depends on CORE mods with version mismatch
        if isinstance(depends, dict):
            for dep_id, constraint in depends.items():
                if dep_id in SYSTEM_DEP_IDS or dep_id.startswith("fabric-"):
                    continue
                d_slug = id_to_slug.get(dep_id, dep_id)
                if d_slug in core_slugs and d_slug in files:
                    d_info = insp.get(d_slug, {})
                    d_ver = (d_info.get("jar_version") if d_info.get("sha1") == files[d_slug][2] else None) or files[d_slug][6]
                    if constraint != "*" and not matches_predicate(normalize_target_version(d_ver), constraint):
                        reasons.append(f"Erfordert '{d_slug}' ({constraint}), im Core-Pack ist {d_ver}")

        # Reverse breaks/conflicts from CORE mods against candidate
        cand_keys = {k for k in (cand_mid, candidate.get("slug", "")) if k}
        for c_slug in core_slugs:
            c_info = insp.get(c_slug, {})
            if not c_info:
                continue
            for kind_name in ("breaks", "conflicts"):
                c_map = c_info.get(kind_name) or {}
                for t_id, constraint in c_map.items():
                    if t_id in cand_keys or id_to_slug.get(t_id) in cand_keys:
                        if constraint == "*" or (cand_ver and matches_predicate(normalize_target_version(cand_ver), constraint)):
                            reasons.append(f"Core-Mod '{c_slug}' schließt '{cand_mid}' ({constraint}) aus")

        if jar_bytes is not None:
            from scripts.mixin_scan import COOPERATING_PAIRS, collisions, scan_jar

            scan_res = scan_jar(jar_bytes)
            if scan_res.get("self_early_loads"):
                reasons.append(f"Frühes Classloading auf eigenes Mixin-Ziel: {scan_res['self_early_loads'][0]}")
            if core_mixin_index:
                cand_slug = candidate.get("slug") or cand_mid or "__cand__"
                sub_index = {s: core_mixin_index[s] for s in core_slugs if s in core_mixin_index}
                sub_index[cand_slug] = scan_res
                for c in collisions(sub_index):
                    if c.get("stufe") == "absturz" and cand_slug in c.get("mods", []) and tuple(sorted(c["mods"])) not in COOPERATING_PAIRS:
                        other = [m for m in c["mods"] if m != cand_slug]
                        reasons.append(f"Mixin-/Early-Load-Kollision mit Core-Mod '{', '.join(other)}': {c.get('wo')}")

        if reasons:
            return {"ok": False, "status": "inkompatibel", "badge": "❌ Inkompatibel", "reasons": reasons}
        return {"ok": True, "status": "kompatibel", "badge": "✅ Core-kompatibel (JAR geprüft)", "reasons": []}

    if reasons:
        return {"ok": False, "status": "inkompatibel", "badge": "❌ Inkompatibel", "reasons": reasons}
    if PT_MAP.get(candidate.get("pt", "m"), "m") == "m":
        is_cf = any(str(s).startswith("curseforge") for s in (candidate.get("sources") or []))
        badge = "⚠️ Ungeprüft (CurseForge)" if is_cf else "⚠️ Ungeprüft (ohne JAR-Scan)"
        return {"ok": True, "status": "ungeprüft", "badge": badge, "reasons": []}
    return {"ok": True, "status": "kompatibel", "badge": "✅ Kompatibel (Metadaten)", "reasons": []}


def detect_group_overlaps(candidate: dict, decisions: dict, existing_mods: list[dict] | None = None) -> list[dict]:
    """Detect potential functional overlaps with existing groups in decisions.json."""
    grupos = (decisions or {}).get("gruppen") or []
    if not grupos:
        return []
    by_slug = {m["slug"]: m for m in (existing_mods or []) if "slug" in m}
    c_pt = PT_MAP.get(candidate.get("pt", "m"), "m")
    c_text = f"{candidate.get('slug', '')} {candidate.get('name', '')} {candidate.get('desc', '')}".lower()
    c_words = {w for w in re.findall(r"[a-z0-9]{4,}", c_text) if w not in {"minecraft", "fabric", "modpack", "pack", "with", "that", "adds", "more", "better", "vanilla"}}

    overlaps = []
    for g in grupos:
        g_mods = g.get("mods") or []
        g_pts = {PT_MAP.get(by_slug.get(s, {}).get("pt", "m"), "m") for s in g_mods if s in by_slug}
        if g_pts and c_pt not in g_pts:
            continue
        g_text = f"{g.get('id', '')} {g.get('titel', '')} {' '.join(g_mods)}".lower()
        g_words = {w for w in re.findall(r"[a-z0-9]{4,}", g_text) if w not in {"oder", "stat", "nur", "eins", "beide"}}
        shared = c_words & g_words
        if len(shared) >= 2 or (g.get("id", "").lower() in c_words and len(g.get("id", "")) >= 5):
            overlaps.append({"id": g["id"], "titel": g.get("titel", g["id"])})
    return overlaps[:2]


def _http_get_json(url: str, headers: dict | None = None, timeout: int = 20) -> dict | list | None:
    hdrs = {**UA, **(headers or {})}
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep((attempt + 1) * 2)
                continue
            return None
        except Exception:
            if attempt < 2:
                time.sleep((attempt + 1) * 2)
                continue
            return None
    return None


def _http_get_bytes(url: str, max_bytes: int = 15_000_000, timeout: int = 20) -> bytes | None:
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                cl = resp.headers.get("Content-Length") if resp.headers else None
                if cl and cl.isdigit() and int(cl) > max_bytes:
                    return None
                data = resp.read(max_bytes + 1)
                if len(data) > max_bytes:
                    return None
                return data
        except Exception:
            if attempt == 0:
                time.sleep(1)
    return None


def render_proposals_markdown(mc_version: str, proposals_by_pt: dict[str, list[dict]], excluded: list[dict] | None = None) -> str:
    """Render structured German Markdown digest NEUE-VORSCHLAEGE.md."""
    today = datetime.date.today().isoformat()
    total = sum(len(v) for v in proposals_by_pt.values())
    lines = [
        f"# Neue Katalog-Vorschläge (Minecraft {mc_version})",
        "",
        f"Stand: **{today}** · Geprüfte kompatible Vorschläge: **{total}**",
        "",
        "> Diese Übersicht wird automatisch von `scripts/discover_weekly.py` erzeugt.",
        "> Es werden **keine** Dateien ungeprüft in `cf/` oder den Katalog übernommen.",
        "",
    ]

    sections = [
        ("m", "Mods (Fabric)"),
        ("r", "Resource Packs"),
        ("s", "Shader"),
        ("d", "Datapacks"),
    ]

    for pt, title in sections:
        items = proposals_by_pt.get(pt) or []
        lines.append(f"## {title} ({len(items)})")
        lines.append("")
        if not items:
            lines.append("- _Keine neuen Vorschläge in dieser Kategorie._")
            lines.append("")
            continue
        for item in items:
            slug = item["slug"]
            name = item.get("name") or slug
            dl = int(item.get("dl") or 0)
            follows = int(item.get("follows") or 0)
            cat = item.get("cat") or "V"
            sub = item.get("sub") or ""
            ver = item.get("version") or "–"
            compat = item.get("compat") or {}
            badge = compat.get("badge") or "✅ Core-kompatibel"
            url = item.get("url") or f"https://modrinth.com/{ {'m': 'mod', 'r': 'resourcepack', 's': 'shader', 'd': 'datapack'}[pt] }/{slug}"
            srcs = ", ".join(item.get("sources") or ["modrinth"])
            overlaps = item.get("overlaps") or []
            ov_str = ", ".join(f"`{o['id']}` ({o['titel']})" for o in overlaps) if overlaps else "keine"
            dist_note = " · ⚠️ _CurseForge: nur manueller Download (verteilen=false)_" if item.get("verteilen") is False else ""

            lines.append(f"### [{name}]({url}) (`{slug}`)")
            if item.get("icon"):
                lines.append(f"<img src=\"{item['icon']}\" alt=\"{name}\" width=\"48\" height=\"48\" />")
            lines.append("")
            lines.append(f"- **Typ & Einordnung:** {PT_LABEL[pt]} → `{cat}` / _{sub}_ · **Version ({mc_version}):** `{ver}`")
            lines.append(f"- **Beliebtheit:** {dl:,} Downloads · {follows:,} Follower · **Quellen:** {srcs}{dist_note}")
            lines.append(f"- **Core-Modpack-Check:** {badge} · **Gruppen-Überschneidung:** {ov_str}")
            if item.get("desc"):
                lines.append(f"- **Kurzbeschreibung:** {item['desc'].strip()}")
            if item.get("source_video"):
                sv = item["source_video"]
                lines.append(f"- **Social/Video-Showcase:** [{sv.get('title', sv.get('id', 'Video'))}]({sv.get('url', '')})")
            lines.append(f"- **Aktion:**")
            lines.append(f"  - Übernehmen: `python scripts/add_candidate.py {slug}`")
            lines.append(f"  - Ablehnen: In `data/discovery-state.json` unter `\"rejected\"` eintragen (`\"{slug}\"`).")
            lines.append("")

    if excluded:
        lines.append(f"## Ausgeschlossene inkompatible Kandidaten ({len(excluded)})")
        lines.append("")
        for ex in excluded:
            reasons = "; ".join((ex.get("compat") or {}).get("reasons") or ["inkompatibel"])
            lines.append(f"- **{ex.get('name', ex['slug'])}** (`{ex['slug']}`): {reasons}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def main() -> int:
    with open(PROJ_PATH, "r", encoding="utf-8") as f:
        proj = json.load(f)
    mc_version = proj["minecraftVersion"]

    with open(MODS_PATH, "r", encoding="utf-8") as f:
        existing_mods = json.load(f)
    with open(FILES_PATH, "r", encoding="utf-8") as f:
        existing_files = json.load(f)
    with open(DEC_PATH, "r", encoding="utf-8") as f:
        decisions = json.load(f)
    insp = {}
    if INSP_PATH.exists():
        with open(INSP_PATH, "r", encoding="utf-8") as f:
            insp = json.load(f)

    discovery_state = load_discovery_state(STATE_PATH)
    prune_expired_postponed(discovery_state)
    core_slugs = compute_core_slugs(existing_mods, existing_files)

    print(f"=== Wöchentlicher Kandidaten-Scout (Minecraft {mc_version}) ===")
    raw_candidates: list[dict] = []

    # 1. Modrinth (follows, newest, downloads)
    mr_Specs = [
        ("mod", "m", ["categories:fabric"], ("follows", "newest", "downloads")),
        ("resourcepack", "r", [], ("follows", "newest", "downloads")),
        ("shader", "s", [], ("follows", "downloads")),
        ("datapack", "d", [], ("follows", "downloads")),
    ]
    for mr_type, pt, extra_facets, indices in mr_Specs:
        for idx_name in indices:
            facets = [[f"versions:{mc_version}"], [f"project_type:{mr_type}"]]
            if extra_facets:
                facets.append(extra_facets)
            q_facets = urllib.parse.quote(json.dumps(facets))
            url = f"{MR_API}/search?index={idx_name}&limit=45&facets={q_facets}"
            data = _http_get_json(url)
            hits = (data or {}).get("hits") or []
            for h in hits:
                raw_candidates.append({
                    "slug": h.get("slug"),
                    "name": h.get("title"),
                    "pt": pt,
                    "desc": h.get("description") or "",
                    "dl": h.get("downloads") or 0,
                    "follows": h.get("follows") or 0,
                    "cats": h.get("categories") or [],
                    "client": h.get("client_side"),
                    "server": h.get("server_side"),
                    "icon": h.get("icon_url"),
                    "gallery": (h.get("gallery") or [])[:4],
                    "updated": h.get("date_modified"),
                    "sources": [f"modrinth:{idx_name}"],
                    "url": f"https://modrinth.com/{mr_type}/{h.get('slug')}",
                })

    # 2. Optional CurseForge
    cf_key = os.environ.get("CURSEFORGE_API_KEY")
    if cf_key:
        cf_headers = {"x-api-key": cf_key, "Accept": "application/json"}
        for class_id, pt, loader_q in ((6, "m", "&modLoaderType=4"), (12, "r", ""), (6552, "s", "")):
            cf_url = f"{CF_API}/v1/mods/search?gameId=432&classId={class_id}&gameVersion={urllib.parse.quote(mc_version)}{loader_q}&sortField=2&sortOrder=desc&pageSize=35"
            cf_data = _http_get_json(cf_url, headers=cf_headers)
            for m in (cf_data or {}).get("data") or []:
                raw_candidates.append({
                    "slug": m.get("slug"),
                    "name": m.get("name"),
                    "pt": pt,
                    "desc": m.get("summary") or "",
                    "dl": m.get("downloadCount") or 0,
                    "follows": m.get("thumbsUpCount") or 0,
                    "cats": [c.get("slug", "") for c in (m.get("categories") or []) if c.get("slug")],
                    "client": "required",
                    "server": "optional",
                    "icon": (m.get("logo") or {}).get("url"),
                    "gallery": [s.get("url") for s in (m.get("screenshots") or [])[:4] if s.get("url")],
                    "sources": ["curseforge"],
                    "source": "curseforge",
                    "verteilen": m.get("allowModDistribution") is not False,
                    "url": (m.get("links") or {}).get("websiteUrl"),
                })

    # 3. Social Hype
    if SOCIAL_PATH.exists():
        try:
            with open(SOCIAL_PATH, "r", encoding="utf-8") as f:
                social_items = json.load(f)
            if isinstance(social_items, list):
                for s_item in social_items:
                    c = dict(s_item)
                    c["pt"] = PT_MAP.get(c.get("pt", "m"), "m")
                    c["sources"] = ["social"]
                    raw_candidates.append(c)
        except Exception:
            pass

    filtered = filter_candidates(raw_candidates, existing_mods, discovery_state, existing_files)
    print(f"Roh-Treffer: {len(raw_candidates)} -> Nach Vorfilter: {len(filtered)} neue Kandidaten.")

    # Pre-rank a slightly wider pool so if any mod fails the Core-Modpack JAR check, the next candidate fills in
    wide_ranked = rank_candidates(filtered, limits={"m": 14, "r": 8, "s": 6, "d": 5})

    final_by_pt: dict[str, list[dict]] = {"m": [], "r": [], "s": [], "d": []}
    excluded_incompatible: list[dict] = []
    mixin_index_path = DATA_DIR / "mixin-index.json"
    core_mixin_index = _load_json(mixin_index_path, {}) if mixin_index_path.exists() else {}

    for pt, pool in wide_ranked.items():
        target_count = DEFAULT_LIMITS[pt]
        for cand in pool:
            if len(final_by_pt[pt]) >= target_count:
                break
            slug = cand["slug"]
            jar_bytes = None
            if not any(s.startswith("curseforge") for s in cand.get("sources", [])):
                loaders = ["fabric"] if pt == "m" else ["datapack"] if pt == "d" else []
                l_param = f"&loaders={urllib.parse.quote(json.dumps(loaders))}" if loaders else ""
                v_url = f"{MR_API}/project/{urllib.parse.quote(slug)}/version?game_versions={urllib.parse.quote(json.dumps([mc_version]))}{l_param}"
                vs = _http_get_json(v_url)
                if not isinstance(vs, list) or not vs:
                    continue
                v = next((x for x in vs if x.get("version_type") == "release"), vs[0])
                files_list = v.get("files") or []
                if not files_list:
                    continue
                f_prim = next((x for x in files_list if x.get("primary")), files_list[0])
                cand["version"] = v.get("version_number") or ""
                cand["download_url"] = f_prim.get("url") or ""
                cand["filename"] = f_prim.get("filename") or ""
                cand["sha1"] = (f_prim.get("hashes") or {}).get("sha1") or ""
                if pt == "m" and cand["download_url"].endswith(".jar"):
                    jar_bytes = _http_get_bytes(cand["download_url"], max_bytes=12_000_000)

            compat = check_core_compatibility(
                cand,
                core_slugs=core_slugs,
                files=existing_files,
                insp=insp,
                mc_version=mc_version,
                jar_bytes=jar_bytes,
                core_mixin_index=core_mixin_index,
            )
            cand["compat"] = compat
            cand["overlaps"] = detect_group_overlaps(cand, decisions, existing_mods)

            if not compat["ok"]:
                excluded_incompatible.append(cand)
                print(f"  [INKOMPATIBEL] {slug}: {'; '.join(compat['reasons'])}")
                continue

            final_by_pt[pt].append(cand)

    payload = {
        "generated": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "mc": mc_version,
        "counts": {k: len(v) for k, v in final_by_pt.items()},
        "proposals": final_by_pt,
        "excluded_incompatible": excluded_incompatible,
    }
    with open(PROPOSALS_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    md_text = render_proposals_markdown(mc_version, final_by_pt, excluded_incompatible)
    with open(MD_PATH, "w", encoding="utf-8", newline="\n") as f:
        f.write(md_text)

    presented_slugs = [c["slug"] for items in final_by_pt.values() for c in items]
    record_weekly_appearances(discovery_state, presented_slugs)
    with open(STATE_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(discovery_state, f, ensure_ascii=False, indent=2)

    total_sel = sum(len(v) for v in final_by_pt.values())
    print(f"Fertig: {total_sel} geprüfte Vorschläge in {PROPOSALS_PATH.name} und {MD_PATH.name} gespeichert.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
