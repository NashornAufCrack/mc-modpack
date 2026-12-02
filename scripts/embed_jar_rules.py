import json
import sys
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from scripts.mixin_scan import COOPERATING_PAIRS, _KNOWN_MOD_ID_ALIASES

APP_PATH = REPO_DIR / "data" / "app-data.json"
INSP_PATH = REPO_DIR / "data" / "jar-inspection.json"
FILES_PATH = REPO_DIR / "data" / "files.json"
MIXIN_CONFLICTS_PATH = REPO_DIR / "data" / "mixin-conflicts.json"
QUARANTINE_PATH = REPO_DIR / "data" / "quarantine.json"


def _load_mc_data(mc_data=None):
    if mc_data is not None:
        return mc_data
    if MIXIN_CONFLICTS_PATH.exists():
        try:
            with open(MIXIN_CONFLICTS_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def build_mixin_crashes(mc_data=None):
    """Extrahiert alle nicht-kooperierenden Bytecode-Mixin-Absturzpaare als sortierte Liste [[modA, modB], ...]."""
    mc_data = _load_mc_data(mc_data)
    pairs = set()
    for c in (mc_data or {}).get("kollisionen", []):
        if c.get("stufe") != "absturz":
            continue
        mods = c.get("mods", [])
        if len(mods) == 2:
            p = tuple(sorted(mods))
            if p not in COOPERATING_PAIRS:
                pairs.add(p)
    return [list(p) for p in sorted(pairs)]


def build_mixin_crash_reasons(mc_data=None):
    """Liefert für jedes Absturzpaar 'modA|modB' die Art ('redirect'|'overwrite'|'early-load') und Stelle."""
    mc_data = _load_mc_data(mc_data)
    reasons = {}
    for c in (mc_data or {}).get("kollisionen", []):
        if c.get("stufe") != "absturz":
            continue
        mods = c.get("mods", [])
        if len(mods) == 2:
            p = tuple(sorted(mods))
            if p not in COOPERATING_PAIRS:
                reasons[f"{p[0]}|{p[1]}"] = {
                    "art": str(c.get("art") or ""),
                    "wo": str(c.get("wo") or ""),
                }
    return reasons


def build_quarantine_sha1s(quarantine_data=None):
    """Kompaktes Mapping sha1 -> {slug, ver, reason} aus data/quarantine.json für Browser-Check & .mrpack-Import."""
    if quarantine_data is None:
        if QUARANTINE_PATH.exists():
            try:
                with open(QUARANTINE_PATH, "r", encoding="utf-8") as f:
                    quarantine_data = json.load(f)
            except Exception:
                quarantine_data = {}
        else:
            quarantine_data = {}
    out = {}
    for slug, entries in (quarantine_data or {}).items():
        if not isinstance(entries, dict):
            continue
        for sha1, info in entries.items():
            if not isinstance(info, dict) or not sha1:
                continue
            out[str(sha1).lower()] = {
                "slug": str(slug),
                "ver": str(info.get("version") or ""),
                "reason": str(info.get("reason") or ""),
            }
    return out


def build_jar_rules(app_data, insp, files, mc_data=None, quarantine_data=None):
    """Build jar_rules mapping for app-data.json from non-stale jar-inspection entries."""
    id_to_slug = {}
    for slug, item in files.items():
        if len(item) > 8 and item[8] != "m":
            continue
        id_to_slug[slug] = slug
        info = insp.get(slug, {})
        if info and (len(item) <= 2 or info.get("sha1") == item[2]) and info.get("mod_id"):
            id_to_slug[info["mod_id"]] = slug
    for mid, slug in _KNOWN_MOD_ID_ALIASES.items():
        if slug in files:
            id_to_slug.setdefault(mid, slug)

    jar_rules = {}
    for slug, item in files.items():
        if len(item) > 8 and item[8] != "m":
            continue
        info = insp.get(slug, {})
        if not info or (len(item) > 2 and info.get("sha1") != item[2]):
            continue
        breaks = info.get("breaks", {})
        conflicts = info.get("conflicts", {})
        raw_deps = info.get("depends") or {}
        mc = raw_deps.get("minecraft")
        mid = info.get("mod_id") or slug
        jar_ver = info.get("jar_version")

        deps = {}
        for dep_id, constraint in raw_deps.items():
            if dep_id in ("minecraft", "fabricloader", "fabric-loader", "java", "fabric"):
                continue
            if dep_id.startswith("fabric-") and dep_id != "fabric-api" and dep_id not in id_to_slug:
                continue
            target_slug = "fabric-api" if dep_id == "fabric-api" else id_to_slug.get(dep_id)
            if target_slug and target_slug in files and target_slug != slug and constraint and constraint != "*":
                deps[target_slug] = constraint

        if breaks or conflicts or mc or deps or (mid and mid != slug) or jar_ver:
            rule = {
                "id": mid,
                "mc": mc,
                "breaks": breaks,
                "conflicts": conflicts,
            }
            if jar_ver:
                rule["ver"] = jar_ver
            if deps:
                rule["deps"] = deps
            jar_rules[slug] = rule

    if isinstance(app_data, dict):
        app_data["mixin_crashes"] = build_mixin_crashes(mc_data)
        app_data["mixin_crash_reasons"] = build_mixin_crash_reasons(mc_data)
        app_data["quarantine_sha1s"] = build_quarantine_sha1s(quarantine_data)
    return jar_rules


def main():
    with open(APP_PATH, "r", encoding="utf-8") as f:
        app_data = json.load(f)

    with open(INSP_PATH, "r", encoding="utf-8") as f:
        insp = json.load(f)

    with open(FILES_PATH, "r", encoding="utf-8") as f:
        files = json.load(f)

    jar_rules = build_jar_rules(app_data, insp, files)
    app_data["jar_rules"] = jar_rules
    app_data["mixin_crashes"] = build_mixin_crashes()
    app_data["mixin_crash_reasons"] = build_mixin_crash_reasons()
    app_data["quarantine_sha1s"] = build_quarantine_sha1s()

    with open(APP_PATH, "w", encoding="utf-8", newline="\n") as f:
        json.dump(app_data, f, ensure_ascii=False, separators=(",", ":"))

    # Update daten-embed.js
    with open(REPO_DIR / "data" / "media.json", "r", encoding="utf-8") as f:
        media_d = json.load(f)

    with open(REPO_DIR / "pruefung" / "daten-embed.js", "w", encoding="utf-8", newline="\n") as f:
        f.write("window.CATALOG_EMBED = " + json.dumps({"appData": app_data, "mediaData": media_d}, ensure_ascii=False) + ";\n")

    print(
        f"Erfolgreich {len(jar_rules)} JAR-Kompatibilitätsregeln und {len(app_data['mixin_crashes'])} Mixin-Absturzpaare in app-data.json und daten-embed.js eingebettet!"
    )


if __name__ == "__main__":
    main()
