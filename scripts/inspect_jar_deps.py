#!/usr/bin/env python3
"""
Tiefen-Abhängigkeitsprüfung direkt aus den JAR-Dateien:
Liest 'fabric.mod.json' (inkl. aller verschachtelten JiJ-'jars') aus jeder Mod-JAR aus,
extrahiert 'jar_version', 'depends', 'breaks', 'recommends', 'suggests' und 'conflicts'
und gleicht diese mit dem Katalog und der Ziel-Minecraft-Version ab.
Ergebnis wird in data/jar-inspection.json gespeichert und verhindert
Abstürze durch Mixin-Kollisionen und inkompatible Versionen.
"""

from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from pathlib import Path

# Sofortiges Flushen der Ausgaben
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from scripts.fabric_semver import matches_predicate

FILES_PATH = REPO_DIR / "data" / "files.json"
CACHE_PATH = REPO_DIR / "data" / "jar-inspection.json"
PROJ_PATH = REPO_DIR / "config" / "project.json"

with open(PROJ_PATH, "r", encoding="utf-8") as _pf:
    MC_VERSION = json.load(_pf)["minecraftVersion"]

# Bekannte Bytecode-Mixin-Absturzpaare, die zusätzlich in breaks gespiegelt werden
SYNTHETIC_BREAKS = {
    "pixelshot": {"last-world-panorama": "*"},
    "last-world-panorama": {"pixelshot": "*"},
    "krypton": {"e4mc": "*"},
    "e4mc": {"krypton": "*"},
    "vmp-fabric": {"voxyworldgenv3": "*", "voxy-worldgen": "*"},
    "voxy-worldgen": {"vmp": "*", "vmp-fabric": "*"},
    "punchymoves": {"bettercapes": "*", "better-capes": "*"},
    "better-capes": {"punchy_moves": "*", "punchymoves": "*"},
}


def inspect_jar_bytes(data: bytes, sha1: str, ver: str, mc_version: str = MC_VERSION, slug: str | None = None) -> dict:
    """Liest fabric.mod.json sowie alle verschachtelten JiJ-JARs ('jars') aus einem JAR-Byte-Stream."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            fmj_content = None
            namelist = set(zf.namelist())

            if "fabric.mod.json" in namelist:
                raw_text = zf.read("fabric.mod.json").decode("utf-8-sig", errors="ignore")
                fmj_content = json.loads(raw_text, strict=False)

            if not fmj_content:
                return {
                    "sha1": sha1,
                    "version": ver,
                    "jar_version": ver,
                    "mod_id": None,
                    "note": "Keine fabric.mod.json gefunden",
                }

            mod_id = fmj_content.get("id")
            raw_jv = fmj_content.get("version")
            jar_version = (
                raw_jv.strip()
                if (isinstance(raw_jv, str) and raw_jv.strip() and not raw_jv.strip().startswith("${"))
                else ver
            )
            depends = dict(fmj_content.get("depends") or {})
            breaks = dict(fmj_content.get("breaks") or {})
            if slug and slug in SYNTHETIC_BREAKS:
                for k, v in SYNTHETIC_BREAKS[slug].items():
                    breaks.setdefault(k, v)
            recommends = dict(fmj_content.get("recommends") or {})
            suggests = dict(fmj_content.get("suggests") or {})
            conflicts = dict(fmj_content.get("conflicts") or {})
            broken_jij_list = []
            has_compatible_jij = False

            for j in fmj_content.get("jars") or []:
                nested_file = j.get("file") if isinstance(j, dict) else None
                if not nested_file or nested_file not in namelist:
                    continue
                try:
                    with zipfile.ZipFile(io.BytesIO(zf.read(nested_file))) as nzf:
                        if "fabric.mod.json" in nzf.namelist():
                            nested_raw = nzf.read("fabric.mod.json").decode("utf-8-sig", errors="ignore")
                            nested_fmj = json.loads(nested_raw, strict=False)
                            nested_deps = nested_fmj.get("depends") or {}
                            nested_mc = nested_deps.get("minecraft") if isinstance(nested_deps, dict) else None
                            if nested_mc:
                                if matches_predicate(mc_version, nested_mc):
                                    has_compatible_jij = True
                                else:
                                    broken_jij_list.append((nested_file, nested_mc))
                except Exception:
                    continue
    except (zipfile.BadZipFile, zlib.error, EOFError, json.JSONDecodeError) as err:
        return {
            "sha1": sha1,
            "version": ver,
            "jar_version": ver,
            "mod_id": None,
            "corrupt": f"beschädigtes JAR/Manifest: {err}",
        }

    if broken_jij_list and not has_compatible_jij:
        depends["minecraft"] = broken_jij_list[0][1]

    entry = {
        "sha1": sha1,
        "version": ver,
        "jar_version": jar_version,
        "mod_id": mod_id,
        "depends": depends,
        "breaks": breaks,
        "recommends": recommends,
        "suggests": suggests,
        "conflicts": conflicts,
    }
    if broken_jij_list and not has_compatible_jij:
        entry["broken_jij"] = broken_jij_list[0][0]
    return entry


def run_inspection(files=None, cache=None, save=True, mc_version: str = MC_VERSION, fetcher=None):
    full_catalog = files is None
    if files is None:
        if not FILES_PATH.exists():
            print("data/files.json nicht gefunden.")
            sys.exit(1)
        with open(FILES_PATH, "r", encoding="utf-8") as f:
            files = json.load(f)

    if cache is None:
        cache = {}
        if CACHE_PATH.exists():
            try:
                with open(CACHE_PATH, "r", encoding="utf-8") as f:
                    cache = json.load(f)
            except Exception:
                cache = {}

    if full_catalog:
        for stale_slug in [k for k in list(cache.keys()) if k not in files]:
            del cache[stale_slug]

    print("=== JAR-Inspektion (fabric.mod.json) ===")
    print(f"Prüfe {len(files)} Dateien... ({len(cache)} bereits im Cache)")

    mods_to_inspect = []
    for slug, f in files.items():
        typ = f[8] if len(f) > 8 else "m"
        url = f[0]
        sha1 = f[2]
        if typ == "m" and url.endswith(".jar"):
            cached = cache.get(slug)
            needs_inspect = (
                not cached
                or cached.get("sha1") != sha1
                or (cached.get("mod_id") and not cached.get("jar_version"))
            )
            if needs_inspect:
                mods_to_inspect.append((slug, f))
            elif slug in SYNTHETIC_BREAKS:
                b = cached.setdefault("breaks", {})
                for k, v in SYNTHETIC_BREAKS[slug].items():
                    b.setdefault(k, v)

    print(f"Neu zu analysierende JARs: {len(mods_to_inspect)}")

    inspected = 0
    errors = 0

    def save_cache():
        if save:
            with open(CACHE_PATH, "w", encoding="utf-8", newline="\n") as f:
                json.dump(cache, f, ensure_ascii=False, indent=2)

    def fetch_and_inspect(item):
        slug, f = item
        url, sha1, ver = f[0], f[2], f[6]
        if fetcher is not None:
            data = fetcher(url, slug)
        else:
            last_err = None
            for attempt in range(4):
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "mc-modpack-jar-inspector"})
                    with urllib.request.urlopen(req, timeout=20) as resp:
                        data = resp.read()
                    break
                except urllib.error.HTTPError as e:
                    last_err = e
                    if (e.code == 429 or 500 <= e.code < 600) and attempt < 3:
                        time.sleep(2 * (2 ** attempt))
                        continue
                    raise
                except (urllib.error.URLError, TimeoutError) as e:
                    last_err = e
                    if attempt < 3:
                        time.sleep(2 * (2 ** attempt))
                        continue
                    raise
            else:
                raise last_err
        return slug, inspect_jar_bytes(data, sha1, ver, mc_version=mc_version, slug=slug)

    if fetcher is not None or len(mods_to_inspect) <= 4:
        for item in mods_to_inspect:
            slug, f = item
            try:
                _, res = fetch_and_inspect(item)
                cache[slug] = res
                inspected += 1
            except Exception as e:
                errors += 1
                print(f"  [Fehler] {slug}: {e}")
    else:
        with ThreadPoolExecutor(16) as ex:
            futures = {ex.submit(fetch_and_inspect, item): item for item in mods_to_inspect}
            from concurrent.futures import as_completed
            for fut in as_completed(futures):
                slug, f = futures[fut]
                try:
                    _, res = fut.result()
                    cache[slug] = res
                    inspected += 1
                    if inspected % 50 == 0:
                        save_cache()
                        print(f"  [{inspected}/{len(mods_to_inspect)}] Gespeichert ({slug})...")
                except Exception as e:
                    errors += 1
                    print(f"  [Fehler] {slug}: {e}")

    save_cache()
    print("\nJAR-Inspektion abgeschlossen!")
    print(f"- Neu analysiert: {inspected}")
    print(f"- Fehler: {errors}")
    print(f"- Gesamtergebnisse im Cache: {len(cache)}")
    return cache


if __name__ == "__main__":
    run_inspection()
