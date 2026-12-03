# Resource Packs: pack.mcmeta jeder Datei prüfen, ob sie 26.3 (Pack-Format 97.1) wirklich unterstützt.
# Ergebnis data/rp-check.json {slug: {sha1, ok, grund}}; die Website blendet nicht passende Packs aus (app-data.x.rpbad).
import datetime, json, io, math, subprocess, sys, zipfile, urllib.request, re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def parse_fmt(v, is_max=False):
    """Parse pack format (int, float, string, or [major, minor] list) into a comparable (major, minor) tuple."""
    if v is None or isinstance(v, bool):
        return (0, 0)
    if isinstance(v, (list, tuple)):
        if not v:
            return (0, 0)
        try:
            maj = int(v[0])
        except (TypeError, ValueError):
            return (0, 0)
        if len(v) > 1 and v[1] is not None:
            try:
                min_v = int(v[1])
            except (TypeError, ValueError):
                min_v = 999999 if is_max else 0
        else:
            min_v = 999999 if is_max else 0
        return (maj, min_v)
    if isinstance(v, int):
        return (v, 999999 if is_max else 0)
    if isinstance(v, float):
        if not math.isfinite(v):
            return (0, 0)
        if v.is_integer():
            return (int(v), 999999 if is_max else 0)
        s = str(v)
        if "." in s:
            maj_s, min_s = s.split(".", 1)
            if maj_s.isdigit() and min_s.isdigit():
                return (int(maj_s), int(min_s))
        return (int(v), 0)
    if isinstance(v, str):  # z. B. "97.1.x" in manchen pack.mcmeta
        m = re.match(r"(\d+)(?:\.(\d+))?", v.strip())
        if m:
            maj = int(m.group(1))
            min_v = int(m.group(2)) if m.group(2) is not None else (999999 if is_max else 0)
            return (maj, min_v)
        return (0, 0)
    return (0, 0)


def fmt_str(t):
    return str(t[0]) if t[1] >= 999999 else f"{t[0]}.{t[1]}"


def _section_range(p):
    if not isinstance(p, dict):
        return (0, 0), (0, 0)
    min_fmt = p.get("min_format")
    max_fmt = p.get("max_format")
    pf = p.get("pack_format")
    if min_fmt is not None or max_fmt is not None:
        lo_val = min_fmt if min_fmt is not None else (pf if pf is not None else 0)
        hi_val = max_fmt if max_fmt is not None else lo_val
        return parse_fmt(lo_val, is_max=False), parse_fmt(hi_val, is_max=True)
    sf = p.get("supported_formats") if p.get("supported_formats") is not None else p.get("formats")
    if isinstance(sf, list):
        if len(sf) >= 2:
            return parse_fmt(sf[0], is_max=False), parse_fmt(sf[1], is_max=True)
        if len(sf) == 1:
            return parse_fmt(sf[0], is_max=False), parse_fmt(sf[0], is_max=True)
        return (0, 0), (0, 0)
    if isinstance(sf, dict):
        return parse_fmt(sf.get("min_inclusive", 0), is_max=False), parse_fmt(sf.get("max_inclusive", 0), is_max=True)
    if isinstance(sf, (int, float)) and not isinstance(sf, bool):
        return parse_fmt(sf, is_max=False), parse_fmt(sf, is_max=True)
    if pf is not None:
        return parse_fmt(pf, is_max=False), parse_fmt(pf, is_max=True)
    return (0, 0), (0, 0)


def rng(m, include_overlays=True):
    """Return (min_tuple, max_tuple) pack format range from parsed pack.mcmeta, including overlays."""
    lo, hi = _section_range(m.get("pack", {}) if isinstance(m, dict) else {})
    if include_overlays and isinstance(m, dict):
        overlays = m.get("overlays")
        entries = overlays.get("entries", []) if isinstance(overlays, dict) else []
        if isinstance(entries, list):
            for e in entries:
                if not isinstance(e, dict):
                    continue
                sec = (
                    e.get("pack")
                    if isinstance(e.get("pack"), dict)
                    and not any(k in e for k in ("min_format", "max_format", "supported_formats", "formats", "pack_format"))
                    else e
                )
                try:
                    _, h2 = _section_range(sec)
                    if h2 > hi:
                        hi = h2
                except Exception:
                    pass
    return lo, hi


def _download_with_retry(url, retries=3):
    import time, urllib.error
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "mc-modpack rpcheck"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429 or e.code >= 500:
                time.sleep((attempt + 1) * 2)
                continue
            raise
        except Exception as e:
            last_err = e
            if attempt < retries - 1:
                time.sleep((attempt + 1) * 2)
    raise last_err


def record_rp_quarantine(quarantine, slug, sha1, version, reason, today=None):
    """Record an intrinsically broken/incompatible resource pack SHA1 in data/quarantine.json."""
    if quarantine is None or not sha1:
        return quarantine
    today = today or datetime.date.today().isoformat()
    quarantine.setdefault(slug, {})[sha1] = {
        "version": version or "",
        "reason": reason,
        "date": today,
        "intrinsic": True,
        "core_hash": "",
    }
    return quarantine


def _git_show_json(rel_path):
    try:
        out = subprocess.run(["git", "show", f"HEAD:{rel_path}"], cwd=REPO, capture_output=True, check=True).stdout
        return json.loads(out.decode("utf-8"))
    except Exception:
        return None


def _sync_rp_mods_vn(mods_list, slug, old_vn):
    if not isinstance(mods_list, list):
        return
    for m in mods_list:
        if isinstance(m, dict) and m.get("slug") == slug:
            m["vn"] = old_vn


def _rollback_rp_slug(s, f, old_files, old_rp, app, upd, data_mods, quelle_mods, files, out, grund):
    old_f = old_files[s]
    old_ver = old_f[6] if len(old_f) > 6 else ""
    new_ver = f[6] if len(f) > 6 else ""
    files[s] = old_f
    if app is not None:
        app.setdefault("files", {})[s] = old_f
        _sync_rp_mods_vn(app.get("mods", []), s, old_ver)
    _sync_rp_mods_vn(data_mods, s, old_ver)
    _sync_rp_mods_vn(quelle_mods, s, old_ver)
    if upd is not None:
        if isinstance(upd.get("stand"), dict) and s in upd["stand"] and isinstance(upd["stand"][s], dict):
            upd["stand"][s]["version"] = old_ver
        u = next((u for u in upd.get("updates", []) if u.get("slug") == s), None)
        upd["updates"] = [u_item for u_item in upd.get("updates", []) if u_item.get("slug") != s]
        for v in upd.get("verlauf", []):
            v["updates"] = [u_item for u_item in v.get("updates", []) if u_item.get("slug") != s]
        upd["verlauf"] = [v for v in upd.get("verlauf", []) if v.get("updates")]
        by_name = {m["slug"]: m.get("name", m["slug"]) for m in (app or {}).get("mods", []) if isinstance(m, dict) and m.get("slug")}
        upd.setdefault("verfuegbar", []).append({
            "slug": s,
            "name": (u or {}).get("name") or by_name.get(s, s),
            "typ": "r",
            "aktuell": old_ver,
            "neu": (u or {}).get("auf") or new_ver,
            "art": (u or {}).get("art", "release"),
            "grund": grund,
        })
    if isinstance(old_rp, dict) and old_rp.get(s, {}).get("sha1") == old_f[2]:
        out[s] = old_rp[s]
    else:
        out[s] = {"sha1": old_f[2], "ok": True, "grund": ""}


def evaluate_rp_updates(
    files,
    old_files,
    old_rp,
    app,
    quarantine,
    fmt,
    mc_version,
    upd=None,
    data_mods=None,
    quelle_mods=None,
    fetcher=None,
):
    """Prüft alle Resource Packs in files; rollt defekte/inkompatible RP-Updates gegen old_files zurück."""
    out = {}
    rolled_back = []
    old_rp = old_rp or {}
    for s, f in list(files.items()):
        if (f[8] if len(f) > 8 else "m") != "r":
            continue
        ver = f[6] if len(f) > 6 else ""
        cand_sha1 = f[2]
        # gespeichertes Ergebnis wiederverwenden; „nicht prüfbar“ höchstens 3 Läufe lang (vorübergehende Fehler)
        if s in old_rp and old_rp[s].get("sha1") == cand_sha1 and (not old_rp[s].get("grund", "").startswith("nicht prüfbar") or old_rp[s].get("versuche", 1) >= 3):
            out[s] = old_rp[s]
            continue
        try:
            data = fetcher(f[0], s) if fetcher is not None else _download_with_retry(f[0], retries=3)
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                name = next((n for n in z.namelist() if n.rsplit("/", 1)[-1] == "pack.mcmeta" and n.count("/") <= 1), None)
                if not name:
                    grund = "pack.mcmeta fehlt im Resource-Pack-ZIP"
                    record_rp_quarantine(quarantine, s, cand_sha1, ver, grund)
                    if old_files and s in old_files and old_files[s][2] != cand_sha1:
                        _rollback_rp_slug(s, f, old_files, old_rp, app, upd, data_mods, quelle_mods, files, out, grund)
                        rolled_back.append(s)
                    else:
                        out[s] = {"sha1": cand_sha1, "ok": False, "grund": grund}
                    continue
                m = json.loads(re.sub(r"^\ufeff", "", z.read(name).decode("utf-8", "replace")))
            lo, hi = rng(m)
            ok = lo <= fmt <= hi
            grund = "" if ok else f"Pack-Format {fmt_str(lo)}–{fmt_str(hi)}, {mc_version} braucht {fmt_str(fmt)}"
            if ok:
                out[s] = {"sha1": cand_sha1, "ok": True, "von": fmt_str(lo), "bis": fmt_str(hi), "grund": ""}
                if old_files and s in old_files and old_files[s][2] != cand_sha1:
                    quarantine.pop(s, None)
            else:
                record_rp_quarantine(quarantine, s, cand_sha1, ver, grund)
                if old_files and s in old_files and old_files[s][2] != cand_sha1:
                    _rollback_rp_slug(s, f, old_files, old_rp, app, upd, data_mods, quelle_mods, files, out, grund)
                    rolled_back.append(s)
                else:
                    out[s] = {"sha1": cand_sha1, "ok": False, "von": fmt_str(lo), "bis": fmt_str(hi), "grund": grund}
        except zipfile.BadZipFile as e:
            grund = "beschädigtes ZIP: " + str(e)[:80]
            record_rp_quarantine(quarantine, s, cand_sha1, ver, grund)
            if old_files and s in old_files and old_files[s][2] != cand_sha1:
                _rollback_rp_slug(s, f, old_files, old_rp, app, upd, data_mods, quelle_mods, files, out, grund)
                rolled_back.append(s)
            else:
                out[s] = {"sha1": cand_sha1, "ok": False, "grund": grund}
        except Exception as e:
            n = old_rp.get(s, {}).get("versuche", 0) + 1 if old_rp.get(s, {}).get("sha1") == cand_sha1 else 1
            out[s] = {"sha1": cand_sha1, "ok": True, "grund": "nicht prüfbar: " + str(e)[:80], "versuche": n}
    for s in list(quarantine.keys()):
        if s not in files or not isinstance(quarantine[s], dict) or not quarantine[s]:
            quarantine.pop(s, None)
    return out, rolled_back


def main():
    with open("config/project.json", encoding="utf-8") as _pf:
        _proj = json.load(_pf)
    FMT = parse_fmt(_proj["rpFormat"], is_max=False)
    MC_VERSION = _proj["minecraftVersion"]
    with open("data/files.json", encoding="utf-8") as _ff:
        files = json.load(_ff)
    old_files = _git_show_json("data/files.json")
    with open("data/app-data.json", encoding="utf-8") as _af:
        app = json.load(_af)
    try:
        with open("data/rp-check.json", encoding="utf-8") as _rf:
            old = json.load(_rf)
    except Exception:
        old = {}
    q_path = Path("data/quarantine.json")
    try:
        with open(q_path, encoding="utf-8") as _qf:
            quarantine = json.load(_qf)
        if not isinstance(quarantine, dict):
            quarantine = {}
    except Exception:
        quarantine = {}

    upd = json.loads(Path("data/updates.json").read_text(encoding="utf-8")) if Path("data/updates.json").exists() else None
    data_mods = json.loads(Path("data/mods.json").read_text(encoding="utf-8")) if Path("data/mods.json").exists() else None
    quelle_mods = json.loads(Path("quelle/mods.json").read_text(encoding="utf-8")) if Path("quelle/mods.json").exists() else None

    out, rolled_back = evaluate_rp_updates(
        files, old_files, old, app, quarantine, FMT, MC_VERSION,
        upd=upd, data_mods=data_mods, quelle_mods=quelle_mods,
    )

    if rolled_back:
        with open("data/files.json", "w", encoding="utf-8", newline="\n") as _ff:
            json.dump(files, _ff, ensure_ascii=False, separators=(",", ":"))
        if Path("quelle/files.json").exists():
            with open("quelle/files.json", "w", encoding="utf-8", newline="\n") as _qff:
                json.dump(files, _qff, ensure_ascii=False, separators=(",", ":"))
        if data_mods is not None:
            with open("data/mods.json", "w", encoding="utf-8", newline="\n") as _dmf:
                json.dump(data_mods, _dmf, ensure_ascii=False, separators=(",", ":"))
        if quelle_mods is not None:
            with open("quelle/mods.json", "w", encoding="utf-8", newline="\n") as _qmf:
                json.dump(quelle_mods, _qmf, ensure_ascii=False, separators=(",", ":"))
        if upd is not None:
            with open("data/updates.json", "w", encoding="utf-8", newline="\n") as _uf:
                json.dump(upd, _uf, ensure_ascii=False, separators=(",", ":"))
            from scripts.mixin_scan import sync_updates_artifacts
            sync_updates_artifacts(upd, app.get("mods", []))

    with open("data/rp-check.json", "w", encoding="utf-8", newline="\n") as _rf:
        json.dump(out, _rf, ensure_ascii=False, indent=0)
    with open(q_path, "w", encoding="utf-8", newline="\n") as _qf:
        json.dump(quarantine, _qf, ensure_ascii=False, indent=2)
    app.setdefault("x", {})["rpbad"] = sorted(s for s, v in out.items() if not v["ok"])
    with open("data/app-data.json", "w", encoding="utf-8", newline="\n") as _af:
        json.dump(app, _af, ensure_ascii=False, separators=(",", ":"))
    bad = app["x"]["rpbad"]
    print(len(out), "Packs geprüft,", len(bad), "veraltet:", ", ".join(bad), f"({len(rolled_back)} zurückgehalten)")


if __name__ == "__main__":
    main()
