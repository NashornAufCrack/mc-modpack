#!/usr/bin/env python3
"""
scripts/headless_gate.py
Steuert das Headless-Start-Gate in der täglichen Wartung:
- check-needed: Ermittelt, ob sich Mods/ResourcePacks des 'plus'-Presets geändert haben.
- recover: Analysiert Fehler/Crashes, rollt betroffene Slugs zurück und triggert ggf. Nachtest.
- fallback-rollback: Rollt verbleibende Slugs nach fehlgeschlagenem Nachtest ohne Quarantäne zurück.
- cleanup: Bereinigt temporäre Headless-Dateien im Repo (beendet sich immer mit Exit-Code 0).
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.prepare_headless_run import HEADLESS_EXCLUDED, resolve_dependencies, sanitize_filename

STATE_REL_PATH = Path("run") / "headless-gate-state.json"

CRASH_LOG_RE = re.compile(
    r"(---- Minecraft Crash Report ----"
    r"|Incompatible mod set!"
    r"|Incompatible mods found"
    r"|MixinApplyError"
    r"|MixinTransformerError"
    r"|ModResolutionException"
    r"|Uncaught exception"
    r"|Exception in thread"
    r"|net\.fabricmc\.loader\.impl\.FormattedException"
    r"|Failed to launch"
    r"|A fatal error has been detected"
    r"|Minecraft has crashed)",
    re.IGNORECASE,
)

GENERIC_PKG_PREFIXES = (
    "META-INF/",
    "net/minecraft/",
    "net/fabricmc/",
    "com/mojang/",
    "org/lwjgl/",
    "org/slf4j/",
    "org/apache/",
    "com/google/",
    "io/netty/",
    "it/unimi/",
    "java/",
    "javax/",
    "sun/",
)


def _load_json(path: Path, default=None):
    if not path.exists():
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def _write_github_output(outputs: dict[str, str]) -> None:
    out_path = os.environ.get("GITHUB_OUTPUT")
    if not out_path:
        return
    with open(out_path, "a", encoding="utf-8", newline="\n") as f:
        for k, v in outputs.items():
            f.write(f"{k}={v}\n")


def _append_step_summary(text: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8", newline="\n") as f:
        f.write(text.rstrip("\n") + "\n")


def _git_show_json(repo: Path, rel_path: str):
    try:
        res = subprocess.run(
            ["git", "show", f"HEAD:{rel_path}"],
            cwd=repo,
            capture_output=True,
            check=True,
        )
        return json.loads(res.stdout.decode("utf-8"))
    except Exception:
        return None


def _resolve_plus_runtime_slugs(repo: Path, files: dict) -> set[str]:
    all_mods = _load_json(repo / "data" / "mods.json", []) or []
    pack_rules = _load_json(repo / "config" / "pack-rules.json", {}) or {}
    locked = {
        m["slug"]
        for m in all_mods
        if (m.get("cat") == "P" and m.get("rolle") == "K") or m.get("pflicht")
    }
    perf_set = list(pack_rules.get("perfSet", [])) + ["sodium"]
    plus_mods = set(locked | set(perf_set))
    plus_rps = set()
    for m in all_mods:
        if m.get("rolle") == "K" and m.get("cat") != "S":
            if m.get("pt", "m") == "m":
                plus_mods.add(m["slug"])
            elif m.get("pt") == "r":
                plus_rps.add(m["slug"])
    if "packed-packs" in files:
        plus_mods.add("packed-packs")
    resolved_mods = resolve_dependencies(list(plus_mods), files)
    runtime_mods = {s for s in resolved_mods if s not in HEADLESS_EXCLUDED}
    return runtime_mods | plus_rps


def _rebuild_catalog(repo: Path) -> None:
    steps = [
        repo / "quelle" / "build.py",
        repo / "scripts" / "embed_jar_rules.py",
        repo / "scripts" / "build_packwiz.py",
    ]
    for script in steps:
        if script.exists():
            subprocess.run([sys.executable, str(script)], cwd=repo, check=True)
    datacheck = repo / "qa" / "datacheck.py"
    if datacheck.exists():
        subprocess.run([sys.executable, str(datacheck), "--ci"], cwd=repo, check=True)


def _do_rollback(slug_reasons: dict[str, str], repo: Path, quarantine_mode: str) -> None:
    from scripts.mixin_scan import apply_catalog_rollback

    items = [
        {"slug": slug, "grund": reason, "art": "runtime-crash"}
        for slug, reason in slug_reasons.items()
    ]
    q_mode = "core_hash" if quarantine_mode == "runtime" else quarantine_mode
    apply_catalog_rollback(items, repo=repo, quarantine_mode=q_mode)


def cmd_check_needed(repo: Path = REPO) -> int:
    files = _load_json(repo / "data" / "files.json", {}) or {}
    old_files = _git_show_json(repo, "data/files.json")
    proj = _load_json(repo / "config" / "project.json", {}) or {}
    mc_version = str(proj.get("minecraftVersion") or proj.get("mc") or "26.3")

    if old_files is None:
        changed_plus_slugs = []
    else:
        runtime_slugs = _resolve_plus_runtime_slugs(repo, files)
        changed_plus_slugs = sorted(
            s
            for s in runtime_slugs
            if s in files and (s not in old_files or files[s] != old_files[s])
        )

    _write_json(repo / STATE_REL_PATH, {"changed_plus_slugs": changed_plus_slugs})
    needed = "true" if changed_plus_slugs else "false"
    _write_github_output(
        {
            "needed": needed,
            "changed_count": str(len(changed_plus_slugs)),
            "mc_version": mc_version,
        }
    )
    print(f"Headless-Gate check-needed: needed={needed}, changed_count={len(changed_plus_slugs)}, mc_version={mc_version}")
    return 0


def _collect_crash_evidence(repo: Path, prep_code: int) -> tuple[bool, str]:
    chunks = []
    has_crash_report = False

    crash_dir = repo / "run" / "crash-reports"
    if crash_dir.is_dir():
        for p in sorted(crash_dir.glob("*.txt")):
            has_crash_report = True
            try:
                chunks.append(p.read_text(encoding="utf-8", errors="replace"))
            except OSError:
                pass

    latest_log = repo / "run" / "logs" / "latest.log"
    latest_text = ""
    if latest_log.is_file():
        try:
            latest_text = latest_log.read_text(encoding="utf-8", errors="replace")
            chunks.append(latest_text)
        except OSError:
            pass

    hmc_texts = []
    for hmc_dir in (repo / "HeadlessMC", repo / "run" / "HeadlessMC"):
        if hmc_dir.is_dir():
            for p in sorted(hmc_dir.glob("*.log")):
                try:
                    t = p.read_text(encoding="utf-8", errors="replace")
                    hmc_texts.append(t)
                    chunks.append(t)
                except OSError:
                    pass

    combined_log = "\n".join(chunks)
    log_has_crash = bool(CRASH_LOG_RE.search(latest_text)) or any(
        bool(CRASH_LOG_RE.search(t)) for t in hmc_texts
    )
    has_mc_crash = (prep_code == 0) and (has_crash_report or log_has_crash)
    return has_mc_crash, combined_log


def _build_fingerprints(repo: Path, slugs: list[str], files: dict, insp: dict) -> dict[str, set[str]]:
    fp_map: dict[str, set[str]] = {}
    for s in slugs:
        fps = set()
        if len(s) >= 3:
            fps.add(s)
        mod_id = (insp.get(s) or {}).get("mod_id")
        if mod_id and len(str(mod_id)) >= 3:
            fps.add(str(mod_id))
        entry = files.get(s)
        if entry and len(entry) > 1 and entry[1]:
            raw_name = str(entry[1])
            safe_name = sanitize_filename(raw_name)
            for stem in (Path(raw_name).stem, Path(safe_name).stem):
                if len(stem) >= 3:
                    fps.add(stem)
            jar_path = repo / "run" / "mods" / safe_name
            if jar_path.is_file() and jar_path.suffix == ".jar":
                try:
                    with zipfile.ZipFile(jar_path, "r") as zf:
                        names = zf.namelist()
                        if "fabric.mod.json" in names:
                            try:
                                fmj = json.loads(zf.read("fabric.mod.json").decode("utf-8", errors="replace"))
                                if fmj.get("id"):
                                    fps.add(str(fmj["id"]))
                                for mx in fmj.get("mixins") or []:
                                    if isinstance(mx, str) and mx:
                                        fps.add(mx)
                                    elif isinstance(mx, dict) and mx.get("config"):
                                        fps.add(str(mx["config"]))
                            except Exception:
                                pass
                        for name in names:
                            if name.endswith(".json") and "mixin" in name.lower():
                                fps.add(Path(name).name)
                            elif name.endswith(".class") and not name.startswith(GENERIC_PKG_PREFIXES):
                                parts = name[:-6].split("/")
                                if len(parts) >= 3:
                                    pkg_slash = "/".join(parts[:3])
                                    pkg_dot = ".".join(parts[:3])
                                    fps.add(pkg_slash)
                                    fps.add(pkg_dot)
                except Exception:
                    pass
        fp_map[s] = fps
    return fp_map


def cmd_recover(repo: Path = REPO, prep_code: int = 0, gate_outcome: str = "failure") -> int:
    state = _load_json(repo / STATE_REL_PATH, {}) or {}
    changed_plus_slugs = list(state.get("changed_plus_slugs") or [])
    if not changed_plus_slugs:
        _write_github_output({"retest": "false"})
        return 0

    has_mc_crash, combined_log = _collect_crash_evidence(repo, prep_code)

    if not has_mc_crash:
        reason = f"Vorübergehender Infrastruktur-/Download-Fehler (prep_code={prep_code}, outcome={gate_outcome})"
        slug_reasons = {s: reason for s in changed_plus_slugs}
        _do_rollback(slug_reasons, repo=repo, quarantine_mode="none")
        _rebuild_catalog(repo)
        _append_step_summary(
            f"### Headless-Gate: Vorübergehender Fehler (keine Quarantäne)\n"
            f"- Ursache: `{reason}`\n"
            f"- Zurückgerollte Slugs ({len(changed_plus_slugs)}): {', '.join(changed_plus_slugs)}\n"
        )
        _write_github_output({"retest": "false"})
        return 0

    files = _load_json(repo / "data" / "files.json", {}) or {}
    insp = _load_json(repo / "data" / "jar-inspection.json", {}) or {}
    fp_map = _build_fingerprints(repo, changed_plus_slugs, files, insp)

    if len(changed_plus_slugs) == 1:
        suspects = list(changed_plus_slugs)
    else:
        suspects = [
            s
            for s in changed_plus_slugs
            if any(fp in combined_log for fp in fp_map.get(s, ()) if fp)
        ]

    if suspects and len(suspects) < len(changed_plus_slugs):
        slug_reasons = {
            s: "Headless-Start-Gate Crash-Verdacht (Log/Crash-Report-Treffer)"
            for s in suspects
        }
        _do_rollback(slug_reasons, repo=repo, quarantine_mode="runtime")
        _rebuild_catalog(repo)
        remaining = [s for s in changed_plus_slugs if s not in suspects]
        _write_json(
            repo / STATE_REL_PATH,
            {"changed_plus_slugs": changed_plus_slugs, "remaining_slugs": remaining},
        )
        _append_step_summary(
            f"### Headless-Gate: Verdächtige Mod(s) isoliert & quarantänisiert\n"
            f"- Quarantänisiert ({len(suspects)}): {', '.join(suspects)}\n"
            f"- Verbleibend für Nachtest ({len(remaining)}): {', '.join(remaining)}\n"
        )
        _write_github_output({"retest": "true"})
        return 0

    if suspects:
        slug_reasons = {
            s: "Headless-Start-Gate Crash (Update nicht startfähig)"
            for s in suspects
        }
        _do_rollback(slug_reasons, repo=repo, quarantine_mode="runtime")
        _rebuild_catalog(repo)
        _append_step_summary(
            f"### Headless-Gate: Crash beim Start-Test (Quarantäne)\n"
            f"- Zurückgerollt & quarantänisiert ({len(suspects)}): {', '.join(suspects)}\n"
        )
        _write_github_output({"retest": "false"})
        return 0

    slug_reasons = {
        s: "Headless-Start-Gate Crash ohne eindeutigen Verursacher (Rollback ohne Quarantäne)"
        for s in changed_plus_slugs
    }
    _do_rollback(slug_reasons, repo=repo, quarantine_mode="none")
    _rebuild_catalog(repo)
    _append_step_summary(
        f"### Headless-Gate: Crash ohne eindeutige Zuordnung (keine Quarantäne)\n"
        f"- Zurückgerollt ({len(changed_plus_slugs)}): {', '.join(changed_plus_slugs)}\n"
    )
    _write_github_output({"retest": "false"})
    return 0


def cmd_fallback_rollback(repo: Path = REPO) -> int:
    state = _load_json(repo / STATE_REL_PATH, {}) or {}
    remaining = list(state.get("remaining_slugs") or state.get("changed_plus_slugs") or [])
    if not remaining:
        return 0
    slug_reasons = {
        s: "Headless-Start-Gate Nachtest fehlgeschlagen (Fallback-Rollback ohne Quarantäne)"
        for s in remaining
    }
    _do_rollback(slug_reasons, repo=repo, quarantine_mode="none")
    _rebuild_catalog(repo)
    _append_step_summary(
        f"### Headless-Gate: Nachtest fehlgeschlagen – Fallback-Rollback ohne Quarantäne\n"
        f"- Zurückgerollt ({len(remaining)}): {', '.join(remaining)}\n"
    )
    return 0


def cmd_cleanup(repo: Path = REPO) -> int:
    try:
        opts = repo / "options.txt"
        if opts.exists():
            is_tracked = False
            if (repo / ".git").exists():
                try:
                    res = subprocess.run(
                        ["git", "ls-files", "--error-unmatch", "options.txt"],
                        cwd=repo,
                        capture_output=True,
                    )
                    is_tracked = res.returncode == 0
                except Exception:
                    is_tracked = False
            if not is_tracked:
                opts.unlink(missing_ok=True)
    except Exception:
        pass

    try:
        cfg_dir = repo / "config"
        if cfg_dir.is_dir():
            keep = {"project.json", "pack-rules.json"}
            for item in cfg_dir.iterdir():
                if item.name in keep:
                    continue
                if item.is_dir() and not item.is_symlink():
                    shutil.rmtree(item, ignore_errors=True)
                else:
                    item.unlink(missing_ok=True)
    except Exception:
        pass

    try:
        hmc_dir = repo / "HeadlessMC"
        if hmc_dir.exists():
            if hmc_dir.is_dir() and not hmc_dir.is_symlink():
                shutil.rmtree(hmc_dir, ignore_errors=True)
            else:
                hmc_dir.unlink(missing_ok=True)
    except Exception:
        pass

    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Headless-Start-Gate Steuerung")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("check-needed")

    p_rec = sub.add_parser("recover")
    p_rec.add_argument("--prep-code", type=int, default=0)
    p_rec.add_argument("--gate-outcome", type=str, default="failure")

    sub.add_parser("fallback-rollback")
    sub.add_parser("cleanup")

    args = parser.parse_args(argv)
    if args.cmd == "check-needed":
        return cmd_check_needed(REPO)
    if args.cmd == "recover":
        return cmd_recover(REPO, prep_code=args.prep_code, gate_outcome=args.gate_outcome)
    if args.cmd == "fallback-rollback":
        return cmd_fallback_rollback(REPO)
    if args.cmd == "cleanup":
        return cmd_cleanup(REPO)
    return 0


if __name__ == "__main__":
    sys.exit(main())
