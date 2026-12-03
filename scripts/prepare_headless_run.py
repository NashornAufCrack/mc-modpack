#!/usr/bin/env python3
"""
scripts/prepare_headless_run.py
Staging-Skript für den Headless-Runtime- und Stresstest.
Lädt Mods und Resource Packs herunter, erzeugt options.txt,
packed_packs.folderpack.json und injiziert das Stress-Test-Datapack.
"""
import sys
import os
import json
import time
import urllib.request
import hashlib
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = BASE_DIR
DATA_DIR = BASE_DIR / "data"
RUN_DIR = BASE_DIR / "run"

# Mods, die im Headless-Cloud-Runner übersprungen werden müssen:
# 1. GPU-/Hardware-spezifisch (Vulkan, NVIDIA-Mesh-Shader, SDL3)
# 2. CI-inkompatibel (NotEnoughCrashes fängt Shutdown-Hooks ab; FastQuit trennt Welt-Threads asynchron)
HEADLESS_EXCLUDED = {
    "voxy",
    "voxy-server-side",
    "voxy-seam-fix",
    "voxy-extra",
    "voxy-worldgen",
    "nvidium",
    "ixeris",
    "notenoughcrashes",
    "fastquit",
}

def load_data():
    with open(DATA_DIR / "files.json", "r", encoding="utf-8") as f:
        files = json.load(f)
    with open(DATA_DIR / "mods.json", "r", encoding="utf-8") as f:
        mods_list = json.load(f)
    mods_by_slug = {m["slug"]: m for m in mods_list}
    return files, mods_by_slug

def sanitize_filename(name: str) -> str:
    import re
    # Entfernt §-Farbcodes und Nicht-ASCII
    clean = re.sub(r'§[0-9a-fk-or]', '', name, flags=re.IGNORECASE)
    clean = re.sub(r'[^\x20-\x7E]', '', clean)
    clean = clean.replace('\\', '_').replace('/', '_').replace(':', '_').replace('*', '_')
    clean = clean.replace('?', '_').replace('"', '_').replace('<', '_').replace('>', '_').replace('|', '_')
    return clean.strip() or "unnamed_pack.zip"

def download_file(url: str, dest: Path, expected_sha1: str = None) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists() and expected_sha1:
        with open(dest, "rb") as f:
            if hashlib.sha1(f.read()).hexdigest() == expected_sha1:
                return True # Bereits aktuell im Cache
    encoded_url = url.replace(" ", "%20")
    backoffs = [2, 4, 8]
    tmp_dest = dest.with_suffix(dest.suffix + ".tmp")
    for attempt in range(4):
        if attempt == 0:
            print(f"  📥 Lade herunter: {dest.name} ...")
        else:
            print(f"  🔁 Wiederhole Download ({attempt + 1}/4): {dest.name} ...")
        try:
            req = urllib.request.Request(
                encoded_url,
                headers={"User-Agent": "NashornAufCrack-Modpack-CI/1.0"}
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read()
            if len(data) == 0:
                raise ValueError("Leere Antwort (0 Bytes)")
            if expected_sha1:
                actual_sha1 = hashlib.sha1(data).hexdigest()
                if actual_sha1 != expected_sha1:
                    raise ValueError(f"SHA1-Abweichung ({actual_sha1} != {expected_sha1})")
            with open(tmp_dest, "wb") as out_file:
                out_file.write(data)
            os.replace(tmp_dest, dest)
            return True
        except Exception as e:
            if tmp_dest.exists():
                try:
                    tmp_dest.unlink()
                except OSError:
                    pass
            print(f"  ❌ FEHLER beim Download von {dest.name} (Versuch {attempt + 1}/4): {e}")
            if attempt < 3:
                time.sleep(backoffs[attempt])
    return False

def resolve_dependencies(selected_slugs: list[str], files: dict) -> list[str]:
    """Sammelt alle transitiven Abhängigkeiten aus files[slug][5] rekursiv ein."""
    resolved = set()
    queue = list(selected_slugs)
    while queue:
        slug = queue.pop(0)
        if slug in resolved or slug not in files:
            continue
        resolved.add(slug)
        entry = files[slug]
        deps = entry[5] if len(entry) > 5 and isinstance(entry[5], list) else []
        for d in deps:
            if d not in resolved and d in files:
                queue.append(d)
    return list(resolved)

def setup_stress_test_datapack(world_dir: Path):
    """Erzeugt das In-Game Stresstest-Datapack in der Testwelt."""
    dp_dir = world_dir / "datapacks" / "modpack_stress_test"
    dp_dir.mkdir(parents=True, exist_ok=True)

    mcmeta = {
        "pack": {
            "pack_format": 55,
            "min_format": 15,
            "max_format": [97, 1],
            "supported_formats": [15, 97],
            "description": "Headless Client Stress Test Datapack"
        }
    }
    with open(dp_dir / "pack.mcmeta", "w", encoding="utf-8", newline="\n") as f:
        json.dump(mcmeta, f, indent=2)

    func_dir = dp_dir / "data" / "modpack_stress" / "function"
    func_dir.mkdir(parents=True, exist_ok=True)

    # load.mcfunction: Gamerules & Scoreboard initialisieren
    load_mc = """# Initialisierung des Stress-Tests
gamerule doDaylightCycle false
gamerule doWeatherCycle false
gamerule doMobSpawning false
gamerule commandBlockOutput false
scoreboard objectives add stress_timer dummy
scoreboard players set @a stress_timer 0
gamemode creative @a
say [Stress-Test] Welt betreten - Starte Chunk-, Entity- und 3D-Model-Test!
"""
    with open(func_dir / "load.mcfunction", "w", encoding="utf-8", newline="\n") as f:
        f.write(load_mc)

    # tick.mcfunction: Chunk-Teleports, Mob-Spawns, 3D-Items (komprimiert auf die ersten 50 Ticks)
    tick_mc = """# Stress-Test Tick-Steuerung
scoreboard players add @a stress_timer 1

# Tick 5: Erster Teleport (Chunk-Laden forcieren) & Entity-Modelle (Fresh Animations)
execute as @a[scores={stress_timer=5}] at @s run tp @s ~25 90 ~25
execute as @a[scores={stress_timer=5}] at @s run summon zombie ~2 ~ ~2
execute as @a[scores={stress_timer=5}] at @s run summon skeleton ~-2 ~ ~2
execute as @a[scores={stress_timer=5}] at @s run summon pig ~2 ~ ~-2
execute as @a[scores={stress_timer=5}] at @s run summon villager ~-2 ~ ~-2

# Tick 15: 3D-Items in Haupthand & Nebenhand geben (3D-Model- & Texture-Overrides)
execute as @a[scores={stress_timer=15}] at @s run item replace entity @s weapon.mainhand with minecraft:diamond_sword
execute as @a[scores={stress_timer=15}] at @s run item replace entity @s weapon.offhand with minecraft:shield

# Tick 25: 3D-Bogen und Feuerzeug
execute as @a[scores={stress_timer=25}] at @s run item replace entity @s weapon.mainhand with minecraft:bow
execute as @a[scores={stress_timer=30}] at @s run item replace entity @s weapon.mainhand with minecraft:flint_and_steel

# Tick 35: Zweiter Teleport (Chunk-Mesh-Pipeline)
execute as @a[scores={stress_timer=35}] at @s run tp @s ~-35 85 ~35

# Tick 45: Erfolgreich abgeschlossen! (Ticks 45-60 lassen GL-Fences & Worker-Threads vollständig abklingen)
execute as @a[scores={stress_timer=45}] at @s run say [Stress-Test] ERFOLG! Alle Chunks, Animationen und 3D-Modelle ohne Crash geladen!
"""
    with open(func_dir / "tick.mcfunction", "w", encoding="utf-8", newline="\n") as f:
        f.write(tick_mc)

    # Tags registrieren
    tags_dir = dp_dir / "data" / "minecraft" / "tags" / "function"
    tags_dir.mkdir(parents=True, exist_ok=True)
    with open(tags_dir / "load.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump({"values": ["modpack_stress:load"]}, f, indent=2)
    with open(tags_dir / "tick.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump({"values": ["modpack_stress:tick"]}, f, indent=2)

    print("  ✅ Stress-Test-Datapack erfolgreich generiert.")

def setup_sodium_configs(run_dir: Path, repo_root: Path):
    import time
    
    salt_hex = "12121212121212121212121212121212"
    salt_bytes = bytes.fromhex(salt_hex)
    game_path = str(run_dir.resolve())
    
    path_hash = hashlib.sha512(salt_bytes + game_path.encode("utf-8")).hexdigest()
    uuid_hash = hashlib.sha512(salt_bytes + "c06f8906-4c8a-3911-9c65-8b1b22e1ffb1".encode("utf-8")).hexdigest()
    
    fingerprint = {
        "v": 1,
        "s": salt_hex,
        "u": uuid_hash,
        "p": path_hash,
        "t": int(time.time() * 1000)
    }
    
    sodium_opts = {
        "notifications": {
            "has_edited_fullscreen_option": True,
            "has_seen_donation_prompt": True,
            "has_cleared_donation_button": True
        },
        "advanced": {
            "exclusive_fullscreen": False
        }
    }
    
    # 1. In run/config
    config_dir = run_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    with open(config_dir / "sodium-fingerprint.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(fingerprint, f, indent=2)
    with open(config_dir / "sodium-options.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(sodium_opts, f, indent=2)
        
    # 2. In run/config/sodium/ (Fallback)
    (config_dir / "sodium").mkdir(parents=True, exist_ok=True)
    with open(config_dir / "sodium" / "fingerprint.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(fingerprint, f, indent=2)
        
    # 3. In repo_root/config (falls Root als Game-Dir agiert)
    repo_cfg = repo_root / "config"
    repo_cfg.mkdir(parents=True, exist_ok=True)
    repo_path_hash = hashlib.sha512(salt_bytes + str(repo_root.resolve()).encode("utf-8")).hexdigest()
    repo_fingerprint = dict(fingerprint, p=repo_path_hash)
    with open(repo_cfg / "sodium-fingerprint.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(repo_fingerprint, f, indent=2)
    with open(repo_cfg / "sodium-options.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(sodium_opts, f, indent=2)

    # 4. In ~/.minecraft/config falls vorhanden
    try:
        home_mc = Path.home() / ".minecraft"
        if home_mc.exists():
            home_cfg = home_mc / "config"
            home_cfg.mkdir(parents=True, exist_ok=True)
            with open(home_cfg / "sodium-fingerprint.json", "w", encoding="utf-8", newline="\n") as f:
                json.dump(fingerprint, f, indent=2)
            with open(home_cfg / "sodium-options.json", "w", encoding="utf-8", newline="\n") as f:
                json.dump(sodium_opts, f, indent=2)
    except Exception:
        pass

    print("  ✅ Sodium Fingerprint & Optionen geschrieben (Fenster-Modus fixiert).")

def setup_mod_first_run_configs(run_dir: Path, repo_root: Path):
    """
    Unterdrückt mod-spezifische Ersteinrichtungs- und Tutorial-Screens (wie Punchy Moves TutorialScreen),
    die sonst im Headless-Modus das Spiel pausieren und in Endlosschleifen laufen lassen.
    """
    targets = [run_dir, repo_root]
    try:
        home_mc = Path.home() / ".minecraft"
        if home_mc.exists():
            targets.append(home_mc)
    except Exception:
        pass

    for base in targets:
        # 1. Punchy Moves Tutorial-Marker
        p_dir = base / "config" / "punchy_moves"
        p_dir.mkdir(parents=True, exist_ok=True)
        with open(p_dir / "tutorial_seen_v1", "w", encoding="utf-8", newline="\n") as f:
            f.write("seen\n")

    print("  ✅ Mod First-Run Marker geschrieben (Punchy Moves TutorialScreen unterdrückt).")

def main():
    import argparse
    parser = argparse.ArgumentParser(description="Bereitet Headless-Run vor.")
    parser.add_argument("--preset", choices=["perf", "visual", "plus"], default=None, help="Preset-Name")
    parser.add_argument("--mods", type=str, default="", help="Kommagetrennte Liste oder JSON-Array von Mod-Slugs")
    parser.add_argument("--resourcepacks", type=str, default="", help="Kommagetrennte Liste oder JSON-Array von Resource-Pack-Slugs")
    args = parser.parse_args()

    files, mods_by_slug = load_data()

    selected_mods = []
    selected_rps = []

    if args.preset:
        print(f"📦 Verwende Standard-Preset: {args.preset}")
        with open(DATA_DIR / "mods.json", "r", encoding="utf-8") as f:
            all_mods = json.load(f)

        LOCKED = {m["slug"] for m in all_mods if (m.get("cat") == "P" and m.get("rolle") == "K") or m.get("pflicht")}
        with open(BASE_DIR / "config" / "pack-rules.json", "r", encoding="utf-8") as f:
            _pack_rules = json.load(f)
        PERF_SET = list(_pack_rules["perfSet"]) + ["sodium"]

        if args.preset == "perf":
            selected_mods = list(LOCKED | set(PERF_SET))
        elif args.preset == "visual":
            vis = set(LOCKED | set(PERF_SET))
            for m in all_mods:
                if m.get("rolle") == "K" and m.get("cat") not in ("S", "G", "T") and m.get("ampel") != "R":
                    if m.get("pt", "m") == "m":
                        vis.add(m["slug"])
                    elif m.get("pt") == "r":
                        selected_rps.append(m["slug"])
            selected_mods = list(vis)
        elif args.preset == "plus":
            plus = set(LOCKED | set(PERF_SET))
            for m in all_mods:
                if m.get("rolle") == "K" and m.get("cat") != "S":
                    if m.get("pt", "m") == "m":
                        plus.add(m["slug"])
                    elif m.get("pt") == "r":
                        selected_rps.append(m["slug"])
            selected_mods = list(plus)
    else:
        # Benutzerdefinierte Liste
        if args.mods:
            try:
                selected_mods = json.loads(args.mods)
            except Exception:
                selected_mods = [s.strip() for s in args.mods.split(",") if s.strip()]
        if args.resourcepacks:
            try:
                selected_rps = json.loads(args.resourcepacks)
            except Exception:
                selected_rps = [s.strip() for s in args.resourcepacks.split(",") if s.strip()]

    # Zwingend packed-packs mitnehmen
    if "packed-packs" not in selected_mods and "packed-packs" in files:
        selected_mods.append("packed-packs")

    # Transitive Abhängigkeiten rekursiv auflösen
    all_mod_slugs = resolve_dependencies(selected_mods, files)
    print(f"🔍 Aufgelöste Mods ({len(all_mod_slugs)} Stück inkl. transitive Libraries)")
    print(f"🎨 Ausgewählte Resource Packs ({len(selected_rps)} Stück)")

    # 1. Mods herunterladen & Cache bereinigen
    mods_run_dir = RUN_DIR / "mods"
    mods_run_dir.mkdir(parents=True, exist_ok=True)

    expected_mod_files = set()
    for slug in all_mod_slugs:
        if slug in HEADLESS_EXCLUDED:
            continue
        entry = files.get(slug)
        if entry and entry[1].endswith(".jar"):
            expected_mod_files.add(sanitize_filename(entry[1]))

    # Bereinige verwaiste JARs aus dem GitHub-Actions-Cache
    for existing_file in mods_run_dir.glob("*.jar"):
        if existing_file.name not in expected_mod_files:
            print(f"  🧹 Entferne inaktive/alte Mod aus run/mods/: {existing_file.name}")
            existing_file.unlink()

    failed_downloads = []

    for slug in all_mod_slugs:
        if slug in HEADLESS_EXCLUDED:
            print(f"  ⏭️ Überspringe im Headless-Runner ausgeschlossene Mod: {slug}")
            continue
        entry = files.get(slug)
        if not entry:
            print(f"  ⚠️ Warnung: Slug '{slug}' nicht in files.json gefunden!")
            continue
        url, raw_fname, sha1 = entry[0], entry[1], entry[2]
        if not raw_fname.endswith(".jar"):
            continue
        safe_fname = sanitize_filename(raw_fname)
        dest = mods_run_dir / safe_fname
        if not download_file(url, dest, sha1):
            failed_downloads.append(f"mod:{slug} ({safe_fname})")

    # 2. Resource Packs herunterladen & Cache bereinigen
    rp_folder = RUN_DIR / "resourcepacks" / "Modpack"
    rp_folder.mkdir(parents=True, exist_ok=True)

    expected_rp_files = set()
    for slug in selected_rps:
        entry = files.get(slug)
        if entry:
            expected_rp_files.add(sanitize_filename(entry[1]))

    for existing_file in rp_folder.glob("*.zip"):
        if existing_file.name not in expected_rp_files:
            print(f"  🧹 Entferne inaktives Resource Pack aus run/resourcepacks/Modpack/: {existing_file.name}")
            existing_file.unlink()

    rp_filenames = []
    for slug in selected_rps:
        entry = files.get(slug)
        if not entry:
            continue
        url, raw_fname, sha1 = entry[0], entry[1], entry[2]
        safe_fname = sanitize_filename(raw_fname)
        dest = rp_folder / safe_fname
        if download_file(url, dest, sha1):
            rp_filenames.append(safe_fname)
        else:
            failed_downloads.append(f"resourcepack:{slug} ({safe_fname})")

    # 3. packed_packs.folderpack.json anlegen
    folderpack_json = {
        "module": True,
        "packIds": [f"file/Modpack/{fname}" for fname in rp_filenames]
    }
    with open(rp_folder / "packed_packs.folderpack.json", "w", encoding="utf-8", newline="\n") as f:
        json.dump(folderpack_json, f, indent=2)
    print("  ✅ packed_packs.folderpack.json erstellt.")

    # 4. options.txt schreiben
    # Wenn packed-packs aktiv ist, wird der Ordner als ein kompaktes Modul ("file/Modpack") registriert
    if "packed-packs" in selected_mods and rp_filenames:
        rp_options_order = ["vanilla", "file/Modpack"]
    elif rp_filenames:
        rp_options_order = ["vanilla"] + [f"file/Modpack/{fn}" for fn in reversed(rp_filenames)]
    else:
        rp_options_order = ["vanilla"]
    options_lines = [
        "fullscreen:false",
        "exclusiveFullscreen:false",
        "renderDistance:8",
        "simulationDistance:6",
        "maxFps:60",
        "enableVsync:false",
        "mipmapLevels:4",
        "biomeBlendRadius:2",
        f"resourcePacks:{json.dumps(rp_options_order)}"
    ]
    options_text = "\n".join(options_lines) + "\n"
    with open(RUN_DIR / "options.txt", "w", encoding="utf-8", newline="\n") as f:
        f.write(options_text)
    with open(REPO_ROOT / "options.txt", "w", encoding="utf-8", newline="\n") as f:
        f.write(options_text)
    try:
        home_mc = Path.home() / ".minecraft"
        if home_mc.exists():
            with open(home_mc / "options.txt", "w", encoding="utf-8", newline="\n") as f:
                f.write(options_text)
    except Exception:
        pass
    print("  ✅ options.txt erstellt (Fenster-Modus & Resource-Packs fixiert).")

    # 4b. Sodium-Fingerprint & Optionen schreiben (verhindert Vollbild-Zwang unter Linux/Xvfb)
    setup_sodium_configs(RUN_DIR, REPO_ROOT)
    setup_mod_first_run_configs(RUN_DIR, REPO_ROOT)

    # 5. Stresstest-Datapack in Saves & Default-Pfade injizieren
    setup_stress_test_datapack(RUN_DIR / "saves" / "test_world")
    setup_stress_test_datapack(RUN_DIR / "saves" / "New World")
    setup_stress_test_datapack(RUN_DIR / "saves" / "world")
    setup_stress_test_datapack(RUN_DIR)

    if failed_downloads:
        print(f"\n❌ FEHLER: {len(failed_downloads)} Download(s) nach 4 Versuchen fehlgeschlagen (EX_TEMPFAIL):", file=sys.stderr)
        for item in failed_downloads:
            print(f"  - {item}", file=sys.stderr)
        sys.exit(75)

    print("\n🚀 Headless-Vorbereitung erfolgreich abgeschlossen!")

if __name__ == "__main__":
    main()
