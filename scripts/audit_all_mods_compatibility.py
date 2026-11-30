import io
import json
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from scripts.fabric_semver import matches_predicate, normalize_target_version
from scripts.mixin_scan import COOPERATING_PAIRS, _KNOWN_MOD_ID_ALIASES, registered_pairs
from scripts.solve_pack_compatibility import app_data, files, insp, mixin_collisions, test_mod_set

with open(REPO_DIR / "config" / "project.json", "r", encoding="utf-8") as _pf:
    MC_VERSION = json.load(_pf)["minecraftVersion"]

LOCKED = [m["slug"] for m in app_data["mods"] if (m["cat"] == "P" and m.get("rolle") == "K") or m.get("pflicht")]
PERF_EXTRAS = [
    "moreculling",
    "entityculling",
    "immediatelyfast",
    "modernfix-mvus",
    "badoptimizations",
    "c2me-fabric",
    "scalablelux",
    "sodium-extra",
    "reeses-sodium-options",
    "sodium",
    "lithium",
    "ferrite-core",
]
BASE_SET = set(LOCKED + PERF_EXTRAS)
CATALOG_MODS = {m["slug"]: m for m in app_data["mods"] if (m.get("pt") or "m") == "m" and m["slug"] in files}

print(f"Prüfe alle {len(CATALOG_MODS)} Katalog-Mods (Minecraft {MC_VERSION}) einzeln gegen das Basis-Leistungspaket ({len(BASE_SET)} Mods)...")

broken_mods = []
for slug, m in CATALOG_MODS.items():
    test_set = list(BASE_SET | {slug})
    old_stdout = sys.stdout
    sys.stdout = io.StringIO()
    ok = test_mod_set(test_set, slug)
    out_log = sys.stdout.getvalue()
    sys.stdout = old_stdout

    if not ok:
        broken_mods.append((slug, m["name"], out_log.strip()))

# Prüfe alle optionalen Mod-Paare im Katalog auf nicht eingetragene breaks/conflicts und Mixin-Abstürze
reg_pairs = registered_pairs(app_data)
id_to_slug = {}
for s, item in files.items():
    if len(item) > 8 and item[8] != "m":
        continue
    id_to_slug[s] = s
    info = insp.get(s, {})
    if info and (len(item) <= 2 or info.get("sha1") == item[2]) and info.get("mod_id"):
        id_to_slug[info["mod_id"]] = s
for mid, slug in _KNOWN_MOD_ID_ALIASES.items():
    if slug in files:
        id_to_slug.setdefault(mid, slug)

unrecorded_pairs = []
seen_unrec = set()

for s in sorted(CATALOG_MODS):
    f = files[s]
    info = insp.get(s, {})
    if not info or (len(f) > 2 and info.get("sha1") != f[2]):
        continue
    for kind in ("breaks", "conflicts"):
        for target_id, constraint in (info.get(kind) or {}).items():
            target_slug = id_to_slug.get(target_id, target_id)
            if target_slug in CATALOG_MODS and target_slug != s:
                tf = files[target_slug]
                t_info = insp.get(target_slug, {})
                t_ver = (t_info.get("jar_version") if (t_info and len(tf) > 2 and t_info.get("sha1") == tf[2]) else None) or tf[6]
                if constraint == "*" or matches_predicate(normalize_target_version(t_ver), constraint):
                    pair = tuple(sorted((s, target_slug)))
                    if pair not in reg_pairs and pair not in seen_unrec:
                        seen_unrec.add(pair)
                        unrecorded_pairs.append((pair[0], pair[1], f"fabric.mod.json {kind}: {s} -> {target_slug} ({constraint}, vorhanden {t_ver})"))

for c in mixin_collisions:
    if c.get("stufe") != "absturz":
        continue
    mods = c.get("mods", [])
    if len(mods) == 2 and all(m in CATALOG_MODS for m in mods):
        pair = tuple(sorted(mods))
        if pair not in reg_pairs and pair not in COOPERATING_PAIRS and pair not in seen_unrec:
            seen_unrec.add(pair)
            unrecorded_pairs.append((pair[0], pair[1], f"Mixin-{c.get('art')}: {c.get('wo')}"))

if broken_mods:
    print(f"\n❌ GEFUNDENE CORE-INKOMPATIBILITÄTEN: {len(broken_mods)}")
    for slug, name, log in broken_mods:
        print(f"\n--- {name} ({slug}) ---")
        for line in log.split("\n"):
            if "❌" in line:
                print(f"  {line}")
else:
    print(f"\n🎉 PERFEKT: Ausnahmslos JEDER einzelne Mod im Katalog ist 100% kompatibel mit dem Basis-Leistungspaket!")

if unrecorded_pairs:
    print(f"\n⚠️ Noch nicht in decisions.json eingetragene Mod-gegen-Mod-Konflikte ({len(unrecorded_pairs)}):")
    for a, b, reason in unrecorded_pairs:
        print(f"  - {a} + {b}: {reason}")
else:
    print("✅ Alle technischen Mod-gegen-Mod-Konflikte (fabric.mod.json & Mixin) sind in decisions.json abgedeckt.")
