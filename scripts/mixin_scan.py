#!/usr/bin/env python3
"""
Mixin-Kollisionsscan auf Bytecode-Ebene & Core-Modpack-Schutzprüfung.

Liest aus jeder Mod-JAR die Mixin-Konfigurationen und die Annotationen der Mixin-Klassen und erkennt:
  * redirect  – zwei verschiedene Mods setzen @Redirect auf denselben Methodenaufruf (z. B. Krypton + e4mc)
  * overwrite – zwei verschiedene Mods ersetzen dieselbe Methode komplett (@Overwrite)

Ausgeschlossen werden:
  * Geshadete Bibliotheken (gleicher Mixin-Klassenpfad in mehreren JARs wie fabric-api / mixinextras)
  * Durch Mod-Optionen deaktivierte Mixins (z. B. "lithium:options" in fabric.mod.json)
  * Bekannte kooperierende Kern-Mods mit Mixin-Plugins (z. B. Lithium + FerriteCore)

Schutzregel für tägliche Updates (guard):
  * Core-Modpack (LOCKED + transitive Pflicht-Abhängigkeiten): Jedes Update eines Core-Mods wird gegen
    alle anderen Core-Mods auf fabric.mod.json-Kompatibilität (depends/breaks/conflicts vorwärts & rückwärts)
    sowie auf Mixin-Absturz-Kollisionen geprüft. Unverträgliche Core-Updates werden einzeln zurückgehalten.
  * Optionale Mods (außerhalb des Core-Modpacks): Werden immer auf die neueste stabile 26.3-Version
    aktualisiert und NICHT wegen Mod-gegen-Mod-Kollisionen zurückgehalten (nur wenn die JAR selbst laut
    fabric.mod.json / JiJ-Sub-JAR nicht mit Minecraft 26.3 kompatibel ist).

Aufrufe (im Repo-Ordner):
  python3 scripts/mixin_scan.py index            Index data/mixin-index.json für alle Mods aktualisieren
  python3 scripts/mixin_scan.py report [--ci]    Alle Kollisionen im Katalog; --ci: Exit 1 nur bei
                                                 Absturz-Kollision innerhalb des Core-Modpacks
  python3 scripts/mixin_scan.py guard            Nach dem Update-Check & JAR-Inspektion: Schutzprüfung
  python3 scripts/mixin_scan.py local <ordner>   Einen lokalen mods-Ordner prüfen (z. B. eine Modrinth-Instanz)
"""
import datetime, hashlib, html, io, json, os, struct, subprocess, sys, urllib.request, zipfile, zlib
from collections import defaultdict
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.fabric_semver import matches_predicate, normalize_target_version

INDEX_PATH = REPO / "data" / "mixin-index.json"
UA = {"User-Agent": "NashornAufCrack/mc-modpack mixin-scan (github.com/NashornAufCrack/mc-modpack)"}
INDEX_VERSION = 4

MIXIN = "Lorg/spongepowered/asm/mixin/Mixin;"
OVERWRITE = "Lorg/spongepowered/asm/mixin/Overwrite;"
REDIRECT = "Lorg/spongepowered/asm/mixin/injection/Redirect;"

_EARLY_SAFE_PREFIXES = (
    "java/",
    "javax/",
    "jdk/",
    "sun/",
    "org/slf4j/",
    "org/apache/logging/",
    "net/fabricmc/loader/",
    "org/spongepowered/asm/",
    "org/objectweb/asm/",
    "kotlin/",
)
_STANDARD_MIXIN_TARGET_PREFIXES = (
    "net/minecraft/",
    "com/mojang/",
    "net/fabricmc/fabric/",
)

COOPERATING_PAIRS = {
    tuple(sorted(("ferrite-core", "lithium"))),
    tuple(sorted(("ferrite-core", "vmp-fabric"))),
    tuple(sorted(("lithium", "vmp-fabric"))),
    tuple(sorted(("lithium", "modernfix-mvus"))),
    tuple(sorted(("sodium", "iris"))),
    tuple(sorted(("sodium", "sodium-extra"))),
    tuple(sorted(("lithium", "slabbed"))),
}

with open(REPO / "config" / "pack-rules.json", "r", encoding="utf-8") as _prf:
    _PACK_RULES = json.load(_prf)

IGNORE = set(_PACK_RULES["depIgnore"])

_KNOWN_MOD_ID_ALIASES = _PACK_RULES["knownModIdAliases"]


# ---------------------------------------------------------------- Class-Datei lesen
class ClassFile:
    def __init__(self, data: bytes):
        self.d, self.p, self.cp = data, 0, [None]
        if self.u4() != 0xCAFEBABE:
            raise ValueError("keine Class-Datei")
        self.u2(); self.u2()
        n = self.u2(); i = 1
        while i < n:
            t = self.u1()
            if t == 1:
                ln = self.u2(); self.cp.append(("utf8", self.d[self.p:self.p + ln].decode("utf-8", "replace"))); self.p += ln
            elif t == 3:
                self.cp.append(("int", struct.unpack_from(">i", self.d, self.p)[0])); self.p += 4
            elif t == 4:
                self.cp.append(("float", None)); self.p += 4
            elif t in (5, 6):
                self.cp.append(("wide", None)); self.cp.append(None); self.p += 8; i += 1
            elif t in (7, 8, 16, 19, 20):
                self.cp.append(("ref", t, self.u2()))
            elif t in (9, 10, 11, 12, 17, 18):
                self.cp.append(("ref2", t, self.u2(), self.u2()))
            elif t == 15:
                self.p += 3; self.cp.append(("mh", None))
            else:
                raise ValueError(f"unbekannter Konstanten-Typ {t}")
            i += 1

    def u1(self):
        v = self.d[self.p]; self.p += 1; return v

    def u2(self):
        v = struct.unpack_from(">H", self.d, self.p)[0]; self.p += 2; return v

    def u4(self):
        v = struct.unpack_from(">I", self.d, self.p)[0]; self.p += 4; return v

    def s(self, i):
        e = self.cp[i] if 0 < i < len(self.cp) else None
        if not e: return None
        if e[0] == "utf8": return e[1]
        if e[0] == "int": return e[1]
        if e[0] == "ref": return self.s(e[2])
        return None

    def value(self):
        t = chr(self.u1())
        if t in "BCDFIJSZs": return self.s(self.u2())
        if t == "e": self.u2(); return self.s(self.u2())
        if t == "c": return self.s(self.u2())
        if t == "@": return self.anno()
        if t == "[": return [self.value() for _ in range(self.u2())]
        raise ValueError("unbekannter Annotationswert " + t)

    def anno(self):
        typ = self.s(self.u2()); vals = {}
        for _ in range(self.u2()):
            k = self.s(self.u2()); vals[k] = self.value()
        return {"type": typ, "v": vals}

    def attrs(self):
        out = []
        for _ in range(self.u2()):
            name = self.s(self.u2()); ln = self.u4(); end = self.p + ln
            if name in ("RuntimeVisibleAnnotations", "RuntimeInvisibleAnnotations"):
                out += [self.anno() for _ in range(self.u2())]
            self.p = end
        return out

    def parse(self):
        self.u2(); self.u2(); self.u2()
        n_if = self.u2(); self.p += 2 * n_if
        for _ in range(self.u2()):
            self.p += 6; self.attrs()
        methods = []
        for _ in range(self.u2()):
            self.u2(); name = self.s(self.u2()); desc = self.s(self.u2())
            methods.append((name, desc, self.attrs()))
        return self.attrs(), methods


def as_list(x):
    if x is None: return []
    return x if isinstance(x, list) else [x]


def norm_cls(c):
    c = str(c).strip()
    if c.startswith("L") and c.endswith(";"): c = c[1:-1]
    return c.replace(".", "/")


def norm_method(m):
    """'Lnet/x/Y;foo(I)V' / 'foo(I)V' / 'foo' -> ('foo', '(I)V' oder '')"""
    m = str(m).strip()
    if m.startswith("L") and ";" in m and ("(" not in m or m.index(";") < m.index("(")):
        m = m.split(";", 1)[1]
    if "(" in m:
        i = m.index("("); return m[:i], m[i:]
    return m, ""


def cp_classes(data: bytes) -> set[str]:
    """Liest alle CONSTANT_Class-Einträge (Tag 7) aus dem Constant-Pool einer .class-Datei."""
    if len(data) < 10 or struct.unpack_from(">I", data, 0)[0] != 0xCAFEBABE:
        return set()
    p = 8
    n = struct.unpack_from(">H", data, p)[0]
    p += 2
    cp = [None]
    i = 1
    while i < n:
        if p >= len(data):
            return set()
        t = data[p]
        p += 1
        if t == 1:
            ln = struct.unpack_from(">H", data, p)[0]
            p += 2
            cp.append(("u", data[p:p + ln].decode("utf-8", "replace")))
            p += ln
        elif t in (3, 4):
            cp.append(None)
            p += 4
        elif t in (5, 6):
            cp.append(None)
            cp.append(None)
            p += 8
            i += 1
        elif t == 7:
            cp.append(("c", struct.unpack_from(">H", data, p)[0]))
            p += 2
        elif t in (8, 16, 19, 20):
            cp.append(None)
            p += 2
        elif t in (9, 10, 11, 12, 17, 18):
            cp.append(None)
            p += 4
        elif t == 15:
            cp.append(None)
            p += 3
        else:
            return set()
        i += 1
    out = set()
    for e in cp:
        if e and e[0] == "c":
            idx = e[1]
            u = cp[idx] if 0 < idx < len(cp) else None
            if u and u[0] == "u" and u[1] and not u[1].startswith("["):
                out.add(u[1])
    return out


def _collect_early_and_targets(zf, class_map, trans_roots, direct_roots, mixin_targets):
    """Sammelt rekursiv Klassen, frühe Einstiegspunkte und Nicht-MC-Mixin-Ziele (inkl. JiJ)."""
    names = set(zf.namelist())
    for n in names:
        if n.endswith(".class"):
            class_map[n[:-6]] = zf.read(n)
    fmj = {}
    if "fabric.mod.json" in names:
        try:
            fmj = json.loads(zf.read("fabric.mod.json").decode("utf-8", "replace"), strict=False)
        except Exception:
            fmj = {}
        for la_cls in (fmj.get("languageAdapters") or {}).values():
            if la_cls:
                trans_roots.append(str(la_cls).replace(".", "/"))
        for ep_key, ep_vals in (fmj.get("entrypoints") or {}).items():
            if ep_key in ("libjf:asm", "libjf:earlyInit"):
                for ep in as_list(ep_vals):
                    v = ep if isinstance(ep, str) else (ep.get("value", "") if isinstance(ep, dict) else "")
                    if v and "::" in v:
                        v = v.split("::", 1)[0]
                    if v:
                        trans_roots.append(str(v).replace(".", "/"))
        configs = [c if isinstance(c, str) else c.get("config") for c in as_list(fmj.get("mixins"))]
        for cfg_name in filter(None, configs):
            if cfg_name not in names:
                continue
            try:
                cfg = json.loads(zf.read(cfg_name).decode("utf-8", "replace"), strict=False)
            except Exception:
                continue
            if cfg.get("plugin"):
                direct_roots.append(str(cfg["plugin"]).replace(".", "/"))
            pkg = (cfg.get("package") or "").replace(".", "/")
            for cls in as_list(cfg.get("mixins")) + as_list(cfg.get("client")) + as_list(cfg.get("server")):
                c_clean = str(cls).replace(".", "/")
                path = f"{pkg}/{c_clean}.class" if pkg else f"{c_clean}.class"
                if path not in names:
                    continue
                try:
                    cannos, _ = ClassFile(zf.read(path)).parse()
                    for a in cannos:
                        if a["type"] == MIXIN:
                            for x in as_list(a["v"].get("value")) + as_list(a["v"].get("targets")):
                                if x:
                                    tc = norm_cls(x)
                                    if not tc.startswith(_STANDARD_MIXIN_TARGET_PREFIXES):
                                        mixin_targets.add(tc)
                except Exception:
                    pass
    for n in names:
        if n.endswith(".jar") and n.startswith("META-INF/"):
            try:
                with zipfile.ZipFile(io.BytesIO(zf.read(n))) as nz:
                    _collect_early_and_targets(nz, class_map, trans_roots, direct_roots, mixin_targets)
            except Exception:
                pass


# ---------------------------------------------------------------- JAR auswerten
def scan_jar(data: bytes):
    """-> {'id', 'disabled_mixins', 'redirects', 'overwrites', 'mixin_targets', 'early_loads', 'self_early_loads'}"""
    res = {
        "id": None,
        "disabled_mixins": [],
        "redirects": [],
        "overwrites": [],
        "mixin_targets": [],
        "early_loads": [],
        "self_early_loads": [],
    }
    if not data:
        res["corrupt"] = True
        return res
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
        names = set(z.namelist())
    except (zipfile.BadZipFile, zlib.error, EOFError):
        res["corrupt"] = True
        return res
    fmj = {}
    if "fabric.mod.json" in names:
        try:
            fmj = json.loads(z.read("fabric.mod.json").decode("utf-8", "replace"), strict=False)
        except Exception:
            fmj = {}
    res["id"] = fmj.get("id")

    custom = fmj.get("custom") or {}
    for k, v in custom.items():
        if isinstance(v, dict):
            for opt_k, opt_v in v.items():
                if opt_v is False:
                    clean_opt = opt_k.replace("mixin.", "").replace(".", "/")
                    res["disabled_mixins"].append(clean_opt)

    configs = [c if isinstance(c, str) else c.get("config") for c in as_list(fmj.get("mixins"))]
    for cfg_name in filter(None, configs):
        if cfg_name not in names: continue
        try:
            cfg = json.loads(z.read(cfg_name).decode("utf-8", "replace"), strict=False)
        except Exception:
            continue
        pkg = (cfg.get("package") or "").replace(".", "/")
        default_req = int((cfg.get("injectors") or {}).get("defaultRequire", 0) or 0)
        for cls in as_list(cfg.get("mixins")) + as_list(cfg.get("client")) + as_list(cfg.get("server")):
            c_clean = str(cls).replace(".", "/")
            path = f"{pkg}/{c_clean}.class" if pkg else f"{c_clean}.class"
            if path not in names: continue
            try:
                cf = ClassFile(z.read(path)); cannos, methods = cf.parse()
            except Exception:
                continue
            targets = []
            for a in cannos:
                if a["type"] == MIXIN:
                    targets += [norm_cls(x) for x in as_list(a["v"].get("value")) + as_list(a["v"].get("targets")) if x]
            if not targets: continue
            for mname, mdesc, annos in methods:
                for a in annos:
                    t = a["type"] or ""
                    if t == OVERWRITE:
                        for tc in targets:
                            res["overwrites"].append([tc, mname, mdesc, path])
                    elif t == REDIRECT:
                        at = as_list(a["v"].get("at"))
                        tgt = ""
                        if at and isinstance(at[0], dict):
                            tgt = str(at[0]["v"].get("target") or "")
                        if not tgt: continue
                        req = a["v"].get("require")
                        req = default_req if req is None else int(req)
                        for spec in as_list(a["v"].get("method")):
                            n, d = norm_method(spec)
                            for tc in targets:
                                res["redirects"].append([tc, n, d, tgt, req, path])

    class_map, trans_roots, direct_roots, mixin_targets = {}, [], [], set()
    _collect_early_and_targets(z, class_map, trans_roots, direct_roots, mixin_targets)

    early_loads = set()
    for root in trans_roots:
        seen_own = set()
        q = [root]
        while q:
            cur = q.pop()
            if cur in seen_own:
                continue
            seen_own.add(cur)
            if cur in class_map:
                for ref in cp_classes(class_map[cur]):
                    if ref in class_map:
                        if ref not in seen_own:
                            q.append(ref)
                    elif not ref.startswith(_EARLY_SAFE_PREFIXES):
                        early_loads.add(ref)
    for root in direct_roots:
        if root in class_map:
            for ref in cp_classes(class_map[root]):
                if ref not in class_map and not ref.startswith(_EARLY_SAFE_PREFIXES):
                    early_loads.add(ref)

    res["mixin_targets"] = sorted(mixin_targets)
    res["early_loads"] = sorted(early_loads)
    res["self_early_loads"] = sorted(early_loads & mixin_targets)

    for k in ("redirects", "overwrites"):
        res[k] = [list(x) for x in sorted({tuple(x) for x in res[k]})]
    return res


# ---------------------------------------------------------------- Kollisionen
def same_desc(a, b):
    return not a or not b or a == b


def is_mixin_disabled(cpath, disabled_list):
    for dis in disabled_list:
        if dis in cpath:
            return True
    return False


def collisions(index: dict, only=None):
    """index: slug -> scan; only: optional Menge von Slugs. -> Liste von fatalen Kollisionen."""
    slugs = [s for s in index if only is None or s in only]
    red = defaultdict(list)
    ow = defaultdict(list)

    all_disabled = []
    for s in slugs:
        all_disabled.extend(index[s].get("disabled_mixins", []))

    for s in slugs:
        e = index[s]
        for item in e.get("redirects", []):
            if len(item) == 6:
                cls, n, d, tgt, req, cpath = item
            else:
                cls, n, d, tgt, req = item[:5]; cpath = ""
            if is_mixin_disabled(cpath, all_disabled): continue
            red[(cls, n, tgt)].append((s, d, req, cpath))

        for item in e.get("overwrites", []):
            if len(item) == 4:
                cls, n, d, cpath = item
            else:
                cls, n, d = item[:3]; cpath = ""
            if is_mixin_disabled(cpath, all_disabled): continue
            ow[(cls, n)].append((s, d, cpath))

    out = {}

    def add(a, b, art, stufe, wo):
        if a == b: return
        k = tuple(sorted((a, b)))
        prev = out.get(k)
        if prev and (prev["stufe"] == "absturz" or stufe != "absturz"): return
        out[k] = {"mods": list(k), "art": art, "stufe": stufe, "wo": wo}

    # 1. Fataler Redirect-Konflikt: zwei verschiedene Mods auf denselben Aufruf
    for (cls, n, tgt), lst in red.items():
        for i in range(len(lst)):
            for j in range(i + 1, len(lst)):
                (a, da, ra, pa), (b, db, rb, pb) = lst[i], lst[j]
                if a == b or pa == pb or not same_desc(da, db): continue
                stufe = "absturz" if max(ra, rb) >= 1 else "warnung"
                add(a, b, "redirect", stufe,
                    f"{cls.split('/')[-1]}.{n} → {tgt.split(';')[-1] if tgt else '?'}")

    # 2. Fataler Overwrite-Konflikt: zwei verschiedene Mods überschreiben dieselbe Methode
    for (cls, n), lst in ow.items():
        for i in range(len(lst)):
            for j in range(i + 1, len(lst)):
                (a, da, pa), (b, db, pb) = lst[i], lst[j]
                if a == b or pa == pb or not same_desc(da, db): continue
                add(a, b, "overwrite", "absturz",
                    f"{cls.split('/')[-1]}.{n} (beide definieren @Overwrite)")

    # 3. Frühes Classloading vor Mixin-Init: Mod A lädt Nicht-MC-Klasse, die Mod B als @Mixin-Ziel nutzt
    tgt_by_cls = defaultdict(list)
    for s in slugs:
        for tc in index[s].get("mixin_targets", []):
            tgt_by_cls[tc].append(s)
    for s in slugs:
        for ec in index[s].get("early_loads", []):
            for other_s in tgt_by_cls.get(ec, ()):
                if other_s != s:
                    add(
                        s,
                        other_s,
                        "early-load",
                        "absturz",
                        f"{ec.split('/')[-1]} wird vor Mixin-Init geladen (MixinTargetAlreadyLoadedException)",
                    )

    return list(out.values())


# ---------------------------------------------------------------- Daten & Core-Modpack
def load(p, default=None):
    p = REPO / p
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default


def save(p, obj, compact=True):
    (REPO / p).write_text(json.dumps(obj, ensure_ascii=False, separators=(",", ":")) if compact else json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")


def mod_files(files):
    return {s: f for s, f in files.items() if (f[8] if len(f) > 8 else "m") == "m"}


def fetch(url):
    for attempt in range(3):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=120) as r:
                return r.read()
        except Exception:
            if attempt == 2: raise


def update_index(files, index):
    todo = [(s, f) for s, f in mod_files(files).items() if index.get(s, {}).get("sha1") != f[2]]
    print(f"Mixin-Index: {len(todo)} JARs neu zu prüfen (von {len(mod_files(files))}).")
    from concurrent.futures import ThreadPoolExecutor

    def work(item):
        s, f = item
        try:
            r = scan_jar(fetch(f[0])); r["sha1"] = f[2]; return s, r
        except Exception as e:
            print(f"  ! {s}: {e}"); return s, None

    if todo:
        with ThreadPoolExecutor(16) as ex:
            for n, (s, r) in enumerate(ex.map(work, todo), 1):
                if r: index[s] = r
                if n % 50 == 0: print(f"  {n}/{len(todo)}")
    for s in list(index):
        if s.startswith("_"): continue
        if s not in files: del index[s]
    index["_v"] = INDEX_VERSION
    return index


def registered_pairs(app):
    out = set(COOPERATING_PAIRS)
    for b in (app.get("dec") or {}).get("beziehungen", []):
        if not b.get("erledigt"):
            ms = b["mods"]
            for i in range(len(ms)):
                for j in range(i + 1, len(ms)):
                    out.add(tuple(sorted((ms[i], ms[j]))))
    for g in (app.get("dec") or {}).get("gruppen", []):
        ms = g.get("mods", [])
        for i in range(len(ms)):
            for j in range(i + 1, len(ms)):
                out.add(tuple(sorted((ms[i], ms[j]))))
    return out


def locked(app):
    return {m["slug"] for m in app.get("mods", []) if (m.get("cat") == "P" and m.get("rolle") == "K") or m.get("pflicht")}


def core_pack(app, files=None):
    """LOCKED plus alle transitiven Pflicht-Abhängigkeiten in files.json."""
    if files is None:
        files = app.get("files", {})
    out = set()
    st = [s for s in locked(app) if s in files]
    while st:
        y = st.pop()
        if y in out or y in IGNORE or y not in files:
            continue
        out.add(y)
        f = files[y]
        t = f[8] if len(f) > 8 else "m"
        deps = (f[5] if len(f) > 5 else []) or []
        st.extend(d for d in deps if d not in out and d not in IGNORE)
        if t == "s":
            st.append("iris")
        elif t == "d":
            st.append("globalpacks")
    return out


def compute_core_hash(app, files=None):
    """SHA1 über sortierte slug:sha1-Paare des aktuellen Core-Modpacks."""
    if files is None:
        files = app.get("files", {})
    core = core_pack(app, files)
    parts = [f"{s}:{files[s][2] if len(files[s]) > 2 else ''}" for s in sorted(core) if s in files]
    return hashlib.sha1("\n".join(parts).encode("utf-8")).hexdigest()


def is_quarantine_entry_active(q_entry: dict, files: dict, current_core_hash: str) -> bool:
    """Prüft, ob ein Quarantäne-Eintrag unter dem aktuellen Dateistand noch greift."""
    if not isinstance(q_entry, dict):
        return False
    if q_entry.get("intrinsic") is True:
        return True
    partners = q_entry.get("partners")
    if isinstance(partners, dict) and partners:
        return all(
            p in files and len(files[p]) > 2 and files[p][2] == sha
            for p, sha in partners.items()
        )
    return q_entry.get("core_hash") == current_core_hash


def record_quarantine_entries(quarantine, held, core_hash, today=None, files=None):
    """Protokolliert zurückgehaltene SHA1-Kandidaten in quarantine[slug][sha1]."""
    if quarantine is None or not held:
        return quarantine
    today = today or datetime.date.today().isoformat()
    for h in held:
        art = h.get("art") or ""
        if art == "transient-fetch":
            continue
        s = h["slug"]
        sha1 = h.get("sha1") or ""
        if not sha1:
            continue
        reason = h.get("grund") or ""
        is_intrinsic = (
            art in ("mc-version", "loader-version", "corrupt", "self-early-load")
            or "erfordert Minecraft" in reason
            or "erfordert Fabric Loader" in reason
            or "beschädigt" in reason
        )
        entry = {
            "version": h.get("neu"),
            "reason": reason,
            "date": today,
            "intrinsic": is_intrinsic,
            "core_hash": core_hash,
        }
        if not is_intrinsic and h.get("partner") and files:
            partners_map = {
                p: files[p][2]
                for p in sorted(set(h["partner"]))
                if p in files and len(files[p]) > 2 and files[p][2]
            }
            if partners_map:
                entry["partners"] = partners_map
        quarantine.setdefault(s, {})[sha1] = entry
    return quarantine


def _build_id_to_slug(files, insp):
    """Erstellt ein Mapping von Fabric-Mod-IDs (inkl. Aliase) auf Katalog-Slugs."""
    insp = insp or {}
    id_to_slug = {}
    for s, f in files.items():
        if len(f) > 8 and f[8] != "m":
            continue
        id_to_slug[s] = s
        info = insp.get(s, {})
        if info and len(f) > 2 and info.get("sha1") == f[2] and info.get("mod_id"):
            id_to_slug[info["mod_id"]] = s
    for mid, slug in _KNOWN_MOD_ID_ALIASES.items():
        if slug in files:
            id_to_slug.setdefault(mid, slug)
    return id_to_slug


def core_ext_pack(app, files=None):
    """Core-Modpack erweitert um perfSet und sodium (sofern im Katalog)."""
    if files is None:
        files = app.get("files", {})
    return core_pack(app, files) | (set(_PACK_RULES.get("perfSet", [])) & set(files)) | ({"sodium"} & set(files))


def plus_preset(app, files=None):
    """Vanilla-Plus-Preset: CORE_EXT + alle K-Mods (ohne Shader) samt transitiven Abhängigkeiten."""
    if files is None:
        files = app.get("files", {})
    base = core_ext_pack(app, files) | {
        m["slug"]
        for m in app.get("mods", [])
        if m.get("rolle") == "K" and m.get("cat") != "S" and (m.get("pt") or "m") == "m" and m["slug"] in files
    }
    out = set()
    st = [s for s in base if s in files]
    while st:
        y = st.pop()
        if y in out or y in IGNORE or y not in files:
            continue
        out.add(y)
        f = files[y]
        deps = (f[5] if len(f) > 5 else []) or []
        st.extend(d for d in deps if d not in out and d not in IGNORE)
    return out


def _check_group_jar_compat(group_slugs, files, insp, id_to_slug=None):
    """Prüft fabric.mod.json depends/breaks/conflicts innerhalb einer Mod-Menge (ohne mc/fabricloader)."""
    insp = insp or {}
    id_to_slug = id_to_slug if id_to_slug is not None else _build_id_to_slug(files, insp)
    issues = []
    for s in sorted(group_slugs):
        if s not in files:
            continue
        f = files[s]
        if (f[8] if len(f) > 8 else "m") != "m":
            continue
        info = insp.get(s, {})
        if not info or (len(f) > 2 and info.get("sha1") != f[2]):
            continue

        deps = info.get("depends") or {}
        for dep_id, constraint in deps.items():
            if dep_id in ("minecraft", "fabricloader", "fabric-loader", "java", "fabric"):
                continue
            if dep_id.startswith("fabric-") and dep_id != "fabric-api" and dep_id not in id_to_slug:
                continue
            target_slug = "fabric-api" if dep_id == "fabric-api" else id_to_slug.get(dep_id)
            if target_slug and target_slug in group_slugs and target_slug in files and target_slug != s:
                tf = files[target_slug]
                t_info = insp.get(target_slug, {})
                t_ver = (t_info.get("jar_version") if (t_info and len(tf) > 2 and t_info.get("sha1") == tf[2]) else None) or tf[6]
                if constraint != "*" and not matches_predicate(normalize_target_version(t_ver), constraint):
                    issues.append({
                        "mods": tuple(sorted((s, target_slug))),
                        "culprit_candidates": [s, target_slug],
                        "reason": f"{s} erfordert {target_slug} ({constraint}), im Katalog ist aber {t_ver}",
                    })

        for kind in ("breaks", "conflicts"):
            for target_id, constraint in (info.get(kind) or {}).items():
                target_slug = id_to_slug.get(target_id, target_id)
                if target_slug in group_slugs and target_slug in files and target_slug != s:
                    tf = files[target_slug]
                    t_info = insp.get(target_slug, {})
                    t_ver = (t_info.get("jar_version") if (t_info and len(tf) > 2 and t_info.get("sha1") == tf[2]) else None) or tf[6]
                    if constraint == "*" or matches_predicate(normalize_target_version(t_ver), constraint):
                        issues.append({
                            "mods": tuple(sorted((s, target_slug))),
                            "culprit_candidates": [s, target_slug],
                            "reason": f"{s} ({kind}) schließt {target_slug} {t_ver} ({constraint}) aus",
                        })
    return issues


def check_core_jar_compatibility(core_slugs, files, insp, mc_ver, loader_ver=None):
    """
    Prüft alle Mods im Core-Modpack gegeneinander (CORE vs. CORE) anhand von fabric.mod.json:
    - depends.minecraft & depends.fabricloader
    - depends auf andere Core-Mods (vorwärts & rückwärts)
    - breaks & conflicts gegen andere Core-Mods (vorwärts & rückwärts)
    """
    insp = insp or {}
    id_to_slug = _build_id_to_slug(files, insp)

    issues = []
    for s in sorted(core_slugs):
        if s not in files:
            continue
        f = files[s]
        if (f[8] if len(f) > 8 else "m") != "m":
            continue
        info = insp.get(s, {})
        if not info or (len(f) > 2 and info.get("sha1") != f[2]):
            continue

        deps = info.get("depends") or {}
        mc_req = deps.get("minecraft")
        if mc_req and not matches_predicate(mc_ver, mc_req):
            issues.append({
                "mods": (s,),
                "culprit_candidates": [s],
                "reason": f"{s} erfordert Minecraft {mc_req} (statt {mc_ver})",
            })

        fl_req = deps.get("fabricloader") or deps.get("fabric-loader")
        if fl_req and loader_ver and not matches_predicate(loader_ver, fl_req):
            issues.append({
                "mods": (s,),
                "culprit_candidates": [s],
                "reason": f"{s} erfordert Fabric Loader {fl_req} (statt {loader_ver})",
            })

        for dep_id, constraint in deps.items():
            if dep_id in ("minecraft", "fabricloader", "fabric-loader", "java", "fabric"):
                continue
            if dep_id.startswith("fabric-") and dep_id != "fabric-api" and dep_id not in id_to_slug:
                continue
            target_slug = "fabric-api" if dep_id == "fabric-api" else id_to_slug.get(dep_id)
            if target_slug and target_slug in core_slugs and target_slug in files and target_slug != s:
                tf = files[target_slug]
                t_info = insp.get(target_slug, {})
                t_ver = (t_info.get("jar_version") if (t_info and len(tf) > 2 and t_info.get("sha1") == tf[2]) else None) or tf[6]
                if constraint != "*" and not matches_predicate(normalize_target_version(t_ver), constraint):
                    issues.append({
                        "mods": tuple(sorted((s, target_slug))),
                        "culprit_candidates": [s, target_slug],
                        "reason": f"{s} erfordert {target_slug} ({constraint}), im Core-Modpack ist aber {t_ver}",
                    })

        for kind in ("breaks", "conflicts"):
            for target_id, constraint in (info.get(kind) or {}).items():
                target_slug = id_to_slug.get(target_id, target_id)
                if target_slug in core_slugs and target_slug in files and target_slug != s:
                    tf = files[target_slug]
                    t_info = insp.get(target_slug, {})
                    t_ver = (t_info.get("jar_version") if (t_info and len(tf) > 2 and t_info.get("sha1") == tf[2]) else None) or tf[6]
                    if constraint == "*" or matches_predicate(normalize_target_version(t_ver), constraint):
                        issues.append({
                            "mods": tuple(sorted((s, target_slug))),
                            "culprit_candidates": [s, target_slug],
                            "reason": f"{s} ({kind}) schließt Core-Mod {target_slug} {t_ver} ({constraint}) aus",
                        })

    return issues


def sync_updates_artifacts(upd, mods, repo: Path = REPO):
    """Synchronisiert UPDATES.md und data/updates.xml aus data/updates.json."""
    name_map = {m["slug"]: m.get("name", m["slug"]) for m in (mods or [])}
    mc = upd.get("mc", "26.3")
    now = datetime.datetime.now(datetime.timezone.utc)
    today = now.strftime("%Y-%m-%d")
    woche = (now - datetime.timedelta(days=7)).strftime("%Y-%m-%d")
    t_map = {"m": "Mod", "r": "Resource Pack", "s": "Shader", "d": "Datapack"}
    site = "https://nashornaufcrack.github.io/mc-modpack/neu/"
    self_url = "https://nashornaufcrack.github.io/mc-modpack/data/updates.xml"

    days = [v for v in upd.get("verlauf", []) if v.get("updates")]
    days.sort(key=lambda x: x["datum"], reverse=True)
    days = days[:30]
    items = []
    for v in days:
        n = len(v["updates"])
        parts = v["datum"].split("-")
        de = f"{parts[2]}.{parts[1]}.{parts[0]}" if len(parts) == 3 else v["datum"]
        t_label = "neue Version" if n == 1 else "neue Versionen"
        title = html.escape(f"{de}: {n} {t_label}")
        li_elems = []
        for x in v["updates"]:
            t_name = t_map.get(x.get("typ"), "Mod")
            art_str = f" ({html.escape(x['art'])})" if x.get("art") and x["art"] != "release" else ""
            li_elems.append(f"<li><b>{html.escape(x.get('name', ''))}</b> ({t_name}): {html.escape(str(x.get('von', 'neu')))} → {html.escape(str(x.get('auf', '')))}{art_str}</li>")
        desc = html.escape(f"<ul>{''.join(li_elems)}</ul>")
        dt_utc = f"{v['datum']}T12:00:00Z"
        items.append(
            f"  <item>\n"
            f"    <title>{title}</title>\n"
            f"    <link>{site}#updates</link>\n"
            f"    <guid isPermaLink=\"false\">mc-modpack-updates-{v['datum']}</guid>\n"
            f"    <pubDate>{dt_utc}</pubDate>\n"
            f"    <description>{desc}</description>\n"
            f"  </item>"
        )

    last_build = now.strftime("%a, %d %b %Y %H:%M:%S GMT")
    xml = (
        f"<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
        f"<rss version=\"2.0\" xmlns:atom=\"http://www.w3.org/2005/Atom\">\n"
        f"<channel>\n"
        f"  <title>Mod-Katalog {html.escape(mc)} – Updates</title>\n"
        f"  <link>{site}#updates</link>\n"
        f"  <atom:link href=\"{self_url}\" rel=\"self\" type=\"application/rss+xml\"/>\n"
        f"  <description>Neue Versionen der Mods, Shader, Resource Packs und Datapacks im Mod-Katalog (Minecraft {html.escape(mc)}, Fabric). Täglich geprüft.</description>\n"
        f"  <language>de-de</language>\n"
        f"  <lastBuildDate>{last_build}</lastBuildDate>\n"
        f"{chr(10).join(items)}\n"
        f"</channel>\n"
        f"</rss>\n"
    )
    (repo / "data" / "updates.xml").write_text(xml, encoding="utf-8", newline="\n")

    md_lines = [
        f"# Update-Stand ({mc})",
        "",
        f"Zuletzt geprüft: {today}",
        "",
        "## Neue Versionen in den letzten 7 Tagen (automatisch übernommen)",
        "",
    ]
    recents = [x for x in upd.get("verlauf", []) if x.get("datum", "") >= woche]
    has_recents = False
    for day in recents:
        for u in day.get("updates", []):
            has_recents = True
            art_s = f" ({u['art']})" if u.get("art") and u.get("art") != "release" else ""
            if u.get("von"):
                md_lines.append(f"- {day['datum']}: **{u['name']}** ({t_map.get(u.get('typ'), 'Mod')}) {u.get('von')} → {u.get('auf')}{art_s}")
            else:
                md_lines.append(f"- {day['datum']}: **{u['name']}** ({t_map.get(u.get('typ'), 'Mod')}) neu aufgenommen: {u.get('auf')}{art_s}")
    if not has_recents:
        md_lines.append("- keine")
    md_lines.append("")

    verf = upd.get("verfuegbar", [])
    md_lines.append(f"## Verfügbar, aber nicht automatisch übernommen ({len(verf)})")
    md_lines.append("")
    if verf:
        for v in verf:
            md_lines.append(f"- {v['name']}: {v['aktuell']} → {v['neu']} ({v['grund']})")
    else:
        md_lines.append("- keine")
    md_lines.append("")

    ohne_neue = upd.get("ohneNeue", [])
    md_lines.append(f"## Ohne neue Version seit über einer Woche ({len(ohne_neue)})")
    md_lines.append("")
    md_lines.append("Sortiert nach Alter der aktuellen Datei.")
    md_lines.append("")
    for o in ohne_neue:
        md_lines.append(f"- {o['name']}: {o['version']} (seit {o['seit']})")
    md_lines.append("")

    next_mc = upd.get("next")
    if next_mc:
        md_lines.append(f"## Nächste Minecraft-Version {next_mc['version']}")
        md_lines.append("")
        md_lines.append(f"{next_mc['ready']} von {next_mc['total']} empfohlenen Inhalten sind bereit.")
        md_lines.append("")
        for s in next_mc.get("missing", []):
            md_lines.append(f"- fehlt noch: {name_map.get(s, s)}")

    (repo / "UPDATES.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8", newline="\n")


def guard_updates(files, old_files, app, old_app, index, insp=None, upd=None, proj=None, fetch_missing=True, quarantine=None):
    """
    Prüft geänderte/neue Mods in files gegenüber old_files:
      Step A: Minecraft-Kompatibilität (depends.minecraft inkl. JiJ) für alle aktualisierten/neuen Mods
      Step B: Core-Modpack fabric.mod.json-Kompatibilität (CORE vs. CORE: depends, breaks, conflicts)
      Step C: Core-Modpack Mixin-Kollisionen (CORE vs. CORE: @Redirect / @Overwrite)
    Gibt (held, index, changed, added) zurück und aktualisiert files, app, index und upd in-place.
    """
    insp = insp if insp is not None else {}
    upd = upd if upd is not None else {}
    proj = proj or {}
    mc_ver = proj.get("minecraftVersion") or proj.get("mc") or "26.3"
    loader_ver = proj.get("loaderVersion") or proj.get("loader_version")

    if index.get("_v") != INDEX_VERSION:
        index = {k: v for k, v in index.items() if not k.startswith("_")}
        index["_v"] = INDEX_VERSION

    old_index = {s: dict(e) for s, e in index.items() if not s.startswith("_")}
    if fetch_missing:
        index = update_index(files, index)
    else:
        for s in list(index):
            if not s.startswith("_") and s not in files:
                del index[s]
        index["_v"] = INDEX_VERSION

    changed = [s for s in mod_files(files) if s in old_files and old_files[s][2] != files[s][2]]
    added = [s for s in mod_files(files) if s not in old_files]
    idx = {s: e for s, e in index.items() if not s.startswith("_")}
    held = []

    def rollback(s, entry):
        rejected_sha1 = files[s][2] if s in files and len(files[s]) > 2 else ""
        entry["sha1"] = rejected_sha1
        if s in changed:
            files[s] = old_files[s]
            if s in old_index and old_index[s].get("sha1") == old_files[s][2]:
                idx[s] = old_index[s]
            else:
                idx.pop(s, None)
        else:
            files.pop(s, None)
            idx.pop(s, None)
        held.append(entry)

    # Step A: Corrupt-JAR, Transient-Fetch, MC/Loader-JAR-Manifest & Self-Early-Load für alle aktualisierten/neuen Mods
    for s in list(changed + added):
        if any(h["slug"] == s for h in held) or s not in files:
            continue
        info = insp.get(s, {})
        idx_entry = idx.get(s) or {}
        if (info.get("sha1") == files[s][2] and info.get("corrupt")) or idx_entry.get("corrupt"):
            new_ver = files[s][6] if len(files[s]) > 6 else None
            corrupt_detail = info.get("corrupt") or "ungültiges JAR-Archiv"
            grund = f"zurückgehalten: beschädigtes JAR/Manifest ({corrupt_detail}) – wird täglich neu geprüft"
            rollback(s, {
                "slug": s,
                "partner": [],
                "wo": "JAR/Manifest",
                "art": "corrupt",
                "grund": grund,
                "neu": new_ver,
                "aktuell": old_files.get(s, [None] * 7)[6],
            })
            print(f"ZURÜCKGEHALTEN: {s} – {corrupt_detail}")
            continue
        if fetch_missing and (s not in insp or insp[s].get("sha1") != files[s][2] or s not in idx):
            new_ver = files[s][6] if len(files[s]) > 6 else None
            grund = "zurückgehalten: Download/Prüfung vorübergehend fehlgeschlagen – wird beim nächsten Lauf erneut versucht"
            rollback(s, {
                "slug": s,
                "partner": [],
                "wo": "Download/Prüfung",
                "art": "transient-fetch",
                "grund": grund,
                "neu": new_ver,
                "aktuell": old_files.get(s, [None] * 7)[6],
            })
            print(f"ZURÜCKGEHALTEN: {s} – Download/Prüfung vorübergehend fehlgeschlagen")
            continue
        if info and len(files[s]) > 2 and info.get("sha1") == files[s][2]:
            deps = info.get("depends") or {}
            mc_req = deps.get("minecraft")
            if mc_req and not matches_predicate(mc_ver, mc_req):
                new_ver = files[s][6] if len(files[s]) > 6 else None
                grund = f"zurückgehalten: JAR inkompatibel mit Minecraft {mc_ver} (erfordert {mc_req}) – wird täglich neu geprüft"
                rollback(s, {
                    "slug": s,
                    "partner": [],
                    "wo": f"Minecraft {mc_req}",
                    "art": "mc-version",
                    "grund": grund,
                    "neu": new_ver,
                    "aktuell": old_files.get(s, [None] * 7)[6],
                })
                print(f"ZURÜCKGEHALTEN: {s} – JAR inkompatibel mit Minecraft {mc_ver} (erfordert {mc_req})")
                continue
            fl_req = deps.get("fabricloader") or deps.get("fabric-loader")
            if fl_req and loader_ver and not matches_predicate(loader_ver, fl_req):
                new_ver = files[s][6] if len(files[s]) > 6 else None
                grund = f"zurückgehalten: JAR inkompatibel mit Fabric Loader {loader_ver} (erfordert {fl_req}) – wird täglich neu geprüft"
                rollback(s, {
                    "slug": s,
                    "partner": [],
                    "wo": f"Fabric Loader {fl_req}",
                    "art": "loader-version",
                    "grund": grund,
                    "neu": new_ver,
                    "aktuell": old_files.get(s, [None] * 7)[6],
                })
                print(f"ZURÜCKGEHALTEN: {s} – JAR inkompatibel mit Fabric Loader {loader_ver} (erfordert {fl_req})")
                continue
        self_early = idx_entry.get("self_early_loads") or []
        if self_early:
            new_ver = files[s][6] if len(files[s]) > 6 else None
            grund = f"zurückgehalten: Mod lädt eigenes Mixin-Ziel ({self_early[0].split('/')[-1]}) vor Mixin-Init – wird täglich neu geprüft"
            rollback(s, {
                "slug": s,
                "partner": [],
                "wo": self_early[0],
                "art": "self-early-load",
                "grund": grund,
                "neu": new_ver,
                "aktuell": old_files.get(s, [None] * 7)[6],
            })
            print(f"ZURÜCKGEHALTEN: {s} – lädt eigenes Mixin-Ziel ({self_early[0]}) vor Mixin-Init")

    # Step B: Core-Modpack fabric.mod.json-Kompatibilitätsprüfung (CORE vs. CORE)
    for _ in range(len(changed) + len(added) + 1):
        CORE = core_pack(app, files)
        issues = check_core_jar_compatibility(CORE, files, insp, mc_ver, loader_ver)
        held_slugs = {h["slug"] for h in held}
        actionable = []
        for iss in issues:
            cands = [c for c in iss["culprit_candidates"] if c in (changed + added) and c not in held_slugs]
            if cands:
                actionable.append((cands[0], iss))
        if not actionable:
            break
        s, iss = actionable[0]
        partner = [m for m in iss["mods"] if m != s]
        new_ver = files.get(s, [None] * 7)[6]
        grund = f"zurückgehalten: Core-Modpack-Inkompatibilität ({iss['reason']}) – wird täglich neu geprüft"
        rollback(s, {
            "slug": s,
            "partner": partner,
            "wo": iss["reason"],
            "art": "jar-manifest",
            "grund": grund,
            "neu": new_ver,
            "aktuell": old_files.get(s, [None] * 7)[6],
        })
        print(f"ZURÜCKGEHALTEN: {s} – Core-Modpack-Inkompatibilität ({iss['reason']})")

    # Step C: Core-Modpack Mixin-Kollisionsprüfung (CORE vs. CORE ONLY; optionale Mods werden NICHT zurückgehalten!)
    old_CORE = core_pack(old_app or app, old_files)

    def crash_pairs(ix, core_set):
        return {
            tuple(c["mods"]): c
            for c in collisions(ix, only=core_set)
            if c["stufe"] == "absturz" and tuple(sorted(c["mods"])) not in COOPERATING_PAIRS
        }

    before_ix = dict(idx)
    for s in changed:
        if s in old_index and old_index[s].get("sha1") == old_files[s][2]:
            before_ix[s] = old_index[s]
        else:
            before_ix.pop(s, None)
    for s in added:
        before_ix.pop(s, None)
    before = set(crash_pairs(before_ix, old_CORE))

    for _ in range(len(changed) + len(added) + 1):
        CORE = core_pack(app, files)
        now = crash_pairs(idx, CORE)
        new = {k: c for k, c in now.items() if k not in before}
        held_slugs = {h["slug"] for h in held}
        culprits = [s for s in changed + added if s not in held_slugs and any(s in k for k in new)]
        if not culprits:
            break
        s = culprits[0]
        partner = [m for k, c in new.items() if s in k for m in k if m != s]
        info = next(c for k, c in new.items() if s in k)
        new_ver = files.get(s, [None] * 7)[6]
        grund = f"zurückgehalten: Mixin-Kollision im Core-Modpack mit {', '.join(partner)} ({info['wo']}) – wird täglich neu geprüft"
        rollback(s, {
            "slug": s,
            "partner": partner,
            "wo": info["wo"],
            "art": info["art"],
            "grund": grund,
            "neu": new_ver,
            "aktuell": old_files.get(s, [None] * 7)[6],
        })
        print(f"ZURÜCKGEHALTEN: {s} – neue Core-Modpack-Absturz-Kollision mit {', '.join(partner)} ({info['art']}: {info['wo']})")

    # Step D: Optional vs. CORE_EXT & Vanilla-Plus Preset Guard
    old_CORE_EXT = core_ext_pack(old_app or app, old_files)
    before_ext_crashes = {
        k for k in crash_pairs(before_ix, old_CORE_EXT | (set(changed) & set(old_files)))
        if any(m in old_CORE_EXT for m in k)
    }
    for _ in range(len(changed) + len(added) + 1):
        CORE = core_pack(app, files)
        CORE_EXT = core_ext_pack(app, files)
        held_slugs = {h["slug"] for h in held}
        rolled = False
        for s in changed + added:
            if s in held_slugs or s in CORE or s not in files:
                continue
            ext_issues = [
                iss for iss in _check_group_jar_compat(CORE_EXT | {s}, files, insp)
                if s in iss["mods"] and any(m != s and m in CORE_EXT for m in iss["mods"])
            ]
            if ext_issues:
                iss = ext_issues[0]
                partner = [m for m in iss["mods"] if m != s]
                new_ver = files.get(s, [None] * 7)[6]
                grund = f"zurückgehalten: inkompatibel mit Core-Modpack ({iss['reason']}) – wird täglich neu geprüft"
                rollback(s, {
                    "slug": s,
                    "partner": partner,
                    "wo": iss["reason"],
                    "art": "core-compat",
                    "grund": grund,
                    "neu": new_ver,
                    "aktuell": old_files.get(s, [None] * 7)[6],
                })
                print(f"ZURÜCKGEHALTEN: {s} – inkompatibel mit Core-Modpack ({iss['reason']})")
                rolled = True
                break
            now_ext = crash_pairs(idx, CORE_EXT | {s})
            new_ext = {
                k: c for k, c in now_ext.items()
                if s in k and any(m != s and m in CORE_EXT for m in k) and k not in before_ext_crashes
            }
            if new_ext:
                k, info = next(iter(new_ext.items()))
                partner = [m for m in k if m != s]
                new_ver = files.get(s, [None] * 7)[6]
                grund = f"zurückgehalten: Mixin-Kollision mit Core-Mod {', '.join(partner)} ({info['wo']}) – wird täglich neu geprüft"
                rollback(s, {
                    "slug": s,
                    "partner": partner,
                    "wo": info["wo"],
                    "art": "core-compat",
                    "grund": grund,
                    "neu": new_ver,
                    "aktuell": old_files.get(s, [None] * 7)[6],
                })
                print(f"ZURÜCKGEHALTEN: {s} – Mixin-Kollision mit Core-Mod {', '.join(partner)} ({info['art']}: {info['wo']})")
                rolled = True
                break
        if not rolled:
            break

    old_PLUS = plus_preset(old_app or app, old_files)
    before_plus_crashes = set(crash_pairs(before_ix, old_PLUS))
    for _ in range(len(changed) + len(added) + 1):
        PLUS = plus_preset(app, files)
        held_slugs = {h["slug"] for h in held}
        plus_issues = _check_group_jar_compat(PLUS, files, insp)
        actionable_plus = []
        for iss in plus_issues:
            cands = [c for c in iss["culprit_candidates"] if c in (changed + added) and c not in held_slugs]
            if cands:
                actionable_plus.append((cands[0], iss))
        if actionable_plus:
            s, iss = actionable_plus[0]
            partner = [m for m in iss["mods"] if m != s]
            new_ver = files.get(s, [None] * 7)[6]
            grund = f"zurückgehalten: Vanilla-Plus-Inkompatibilität ({iss['reason']}) – wird täglich neu geprüft"
            rollback(s, {
                "slug": s,
                "partner": partner,
                "wo": iss["reason"],
                "art": "preset-compat",
                "grund": grund,
                "neu": new_ver,
                "aktuell": old_files.get(s, [None] * 7)[6],
            })
            print(f"ZURÜCKGEHALTEN: {s} – Vanilla-Plus-Inkompatibilität ({iss['reason']})")
            continue
        now_plus = crash_pairs(idx, PLUS)
        new_plus = {k: c for k, c in now_plus.items() if k not in before_plus_crashes}
        culprits_plus = [s for s in changed + added if s not in held_slugs and any(s in k for k in new_plus)]
        if not culprits_plus:
            break
        s = culprits_plus[0]
        partner = sorted({m for k in new_plus if s in k for m in k if m != s})
        info = next(c for k, c in new_plus.items() if s in k)
        new_ver = files.get(s, [None] * 7)[6]
        grund = f"zurückgehalten: Vanilla-Plus-Mixin-Kollision mit {', '.join(partner)} ({info['wo']}) – wird täglich neu geprüft"
        rollback(s, {
            "slug": s,
            "partner": partner,
            "wo": info["wo"],
            "art": "preset-compat",
            "grund": grund,
            "neu": new_ver,
            "aktuell": old_files.get(s, [None] * 7)[6],
        })
        print(f"ZURÜCKGEHALTEN: {s} – Vanilla-Plus-Mixin-Kollision mit {', '.join(partner)} ({info['art']}: {info['wo']})")

    if held:
        app_files = app.get("files", {})
        by_name = {m["slug"]: m.get("name", m["slug"]) for m in app.get("mods", [])}
        held_old_slugs = {h["slug"] for h in held if h["slug"] in old_files}
        for m in app.get("mods", []):
            if m.get("slug") in held_old_slugs:
                m["vn"] = old_files[m["slug"]][6]
        for h in held:
            s = h["slug"]
            if s in old_files:
                app_files[s] = old_files[s]
                if isinstance(upd.get("stand"), dict) and s in upd["stand"] and isinstance(upd["stand"][s], dict):
                    upd["stand"][s]["version"] = old_files[s][6]
            else:
                app_files.pop(s, None)
                if isinstance(upd.get("stand"), dict):
                    upd["stand"].pop(s, None)
            u = next((u for u in upd.get("updates", []) if u["slug"] == s), None)
            if u and u.get("auf"):
                h["neu"] = u["auf"]
            upd["updates"] = [u for u in upd.get("updates", []) if u["slug"] != s]
            for v in upd.get("verlauf", []):
                v["updates"] = [u for u in v["updates"] if u["slug"] != s]
            upd["verlauf"] = [v for v in upd.get("verlauf", []) if v["updates"]]
            upd.setdefault("verfuegbar", []).append({
                "slug": s,
                "name": (u or {}).get("name") or by_name.get(s, s),
                "typ": "m",
                "aktuell": h["aktuell"],
                "neu": h["neu"],
                "art": (u or {}).get("art", "release"),
                "grund": h["grund"],
            })
        app["files"] = app_files
        if quarantine is not None:
            record_quarantine_entries(quarantine, held, compute_core_hash(app, files), files=files)

    for s in list(idx):
        index[s] = idx[s]
    for s in [k for k in index if not k.startswith("_") and k not in idx]:
        del index[s]
    index["_v"] = INDEX_VERSION
    return held, index, changed, added


# ---------------------------------------------------------------- Befehle
def cmd_index():
    files = load("data/files.json")
    index = load("data/mixin-index.json", {}) or {}
    if index.get("_v") != INDEX_VERSION: index = {}
    save("data/mixin-index.json", update_index(files, index))
    print("data/mixin-index.json gespeichert.")


def cmd_report(ci):
    app = load("data/app-data.json"); index = load("data/mixin-index.json", {})
    idx = {s: e for s, e in index.items() if not s.startswith("_")}
    cols = collisions(idx)
    reg = registered_pairs(app)
    CORE = core_pack(app, app.get("files", {}))
    crash = [c for c in cols if c["stufe"] == "absturz"]
    open_ = [c for c in crash if tuple(c["mods"]) not in reg]
    print(f"Mixin-Kollisionen im Katalog: {len(crash)} Absturz, {len(cols) - len(crash)} Warnung; "
          f"{len(open_)} Absturz-Kollisionen noch nicht als Konflikt eingetragen.")
    for c in sorted(cols, key=lambda c: (c["stufe"] != "absturz", c["mods"])):
        flag = "EINGETRAGEN" if tuple(c["mods"]) in reg else ("OFFEN" if c["stufe"] == "absturz" else "info")
        lk = " [CORE: " + ", ".join(m for m in c["mods"] if m in CORE) + "]" if any(m in CORE for m in c["mods"]) else ""
        print(f"  [{c['stufe']}] [{flag}] {c['mods'][0]} + {c['mods'][1]} ({c['art']}: {c['wo']}){lk}")
    save("data/mixin-conflicts.json", {"kollisionen": cols}, compact=False)
    both_locked = [c for c in crash if all(m in CORE for m in c["mods"]) and tuple(sorted(c["mods"])) not in COOPERATING_PAIRS]
    if ci and both_locked:
        print("FEHLER: Absturz-Kollision innerhalb des Core-Modpacks!")
        sys.exit(1)


def git_show(path, repo: Path = REPO):
    try:
        return json.loads(subprocess.run(["git", "show", f"HEAD:{path}"], cwd=repo, capture_output=True, check=True).stdout.decode("utf-8"))
    except Exception:
        return None


def _sync_mods_vn(mods_list, old_files, slugs):
    """Setzt m['vn'] für zurückgerollte Slugs auf die Version aus old_files zurück."""
    if not isinstance(mods_list, list):
        return False
    changed = False
    target = {s for s in slugs if s in old_files and len(old_files[s]) > 6}
    for m in mods_list:
        s = m.get("slug")
        if s in target:
            old_vn = old_files[s][6]
            if m.get("vn") != old_vn:
                m["vn"] = old_vn
                changed = True
    return changed


def apply_catalog_rollback(slug_reasons: list[dict], repo: Path = REPO, quarantine_mode: str = "core_hash"):
    """
    Rollt gegebene Slugs atomar gegen `git show HEAD:...` über alle Katalog-Artefakte zurück:
    data/files.json, quelle/files.json, data/mods.json, quelle/mods.json, data/app-data.json,
    data/jar-inspection.json, data/mixin-index.json, data/rp-check.json, data/updates.json,
    UPDATES.md, data/updates.xml sowie optional data/quarantine.json
    (quarantine_mode: 'none', 'core_hash' oder 'intrinsic').
    """
    if not slug_reasons:
        return []

    def rload(rel, default=None):
        p = repo / rel
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

    def rsave(rel, obj, compact=True):
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        txt = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) if compact else json.dumps(obj, ensure_ascii=False, indent=2)
        p.write_text(txt, encoding="utf-8", newline="\n")

    files = rload("data/files.json", {}) or {}
    old_files = git_show("data/files.json", repo=repo) or {}
    app = rload("data/app-data.json")
    data_mods = rload("data/mods.json")
    quelle_mods = rload("quelle/mods.json")
    insp = rload("data/jar-inspection.json")
    old_insp = git_show("data/jar-inspection.json", repo=repo) or {}
    index = rload("data/mixin-index.json")
    old_index = git_show("data/mixin-index.json", repo=repo) or {}
    rp = rload("data/rp-check.json")
    old_rp = git_show("data/rp-check.json", repo=repo) or {}
    upd = rload("data/updates.json")
    quarantine = rload("data/quarantine.json", {}) if quarantine_mode != "none" else None

    mods_ref = (app or {}).get("mods") or data_mods or quelle_mods or []
    by_name = {m["slug"]: m.get("name", m["slug"]) for m in mods_ref if isinstance(m, dict) and m.get("slug")}
    today = datetime.date.today().isoformat()
    rolled_entries = []
    q_entries = []

    for item in slug_reasons:
        s = item["slug"]
        reason = item.get("grund") or item.get("reason") or ""
        cur_f = files.get(s)
        old_f = old_files.get(s)
        rejected_sha1 = cur_f[2] if cur_f and len(cur_f) > 2 else item.get("sha1", "")
        rejected_ver = cur_f[6] if cur_f and len(cur_f) > 6 else item.get("neu")
        aktuell_ver = old_f[6] if old_f and len(old_f) > 6 else item.get("aktuell")
        typ = (cur_f[8] if cur_f and len(cur_f) > 8 else None) or (old_f[8] if old_f and len(old_f) > 8 else "m")

        if s in old_files:
            files[s] = old_files[s]
            if app is not None:
                app.setdefault("files", {})[s] = old_files[s]
        else:
            files.pop(s, None)
            if app is not None and isinstance(app.get("files"), dict):
                app["files"].pop(s, None)

        if insp is not None:
            if s in old_insp:
                insp[s] = old_insp[s]
            else:
                insp.pop(s, None)
        if index is not None:
            if s in old_index:
                index[s] = old_index[s]
            else:
                index.pop(s, None)
        if rp is not None:
            if s in old_rp:
                rp[s] = old_rp[s]
            else:
                rp.pop(s, None)

        if upd is not None:
            if isinstance(upd.get("stand"), dict):
                if s in old_files and s in upd["stand"] and isinstance(upd["stand"][s], dict):
                    upd["stand"][s]["version"] = aktuell_ver
                elif s not in old_files:
                    upd["stand"].pop(s, None)
            u = next((u for u in upd.get("updates", []) if u.get("slug") == s), None)
            upd["updates"] = [u_item for u_item in upd.get("updates", []) if u_item.get("slug") != s]
            for v in upd.get("verlauf", []):
                v["updates"] = [u_item for u_item in v.get("updates", []) if u_item.get("slug") != s]
            upd["verlauf"] = [v for v in upd.get("verlauf", []) if v.get("updates")]
            neu_ver = (u or {}).get("auf") or rejected_ver
            upd.setdefault("verfuegbar", []).append({
                "slug": s,
                "name": (u or {}).get("name") or by_name.get(s, s),
                "typ": typ,
                "aktuell": aktuell_ver,
                "neu": neu_ver,
                "art": (u or {}).get("art", "release"),
                "grund": reason,
            })

        rolled_entries.append({
            "slug": s,
            "sha1": rejected_sha1,
            "neu": rejected_ver,
            "aktuell": aktuell_ver,
            "grund": reason,
            "art": item.get("art", ""),
            "partner": item.get("partner", []),
        })
        if quarantine_mode != "none" and rejected_sha1:
            q_entries.append({
                "slug": s,
                "sha1": rejected_sha1,
                "neu": rejected_ver,
                "grund": reason,
                "art": item.get("art", ""),
                "partner": item.get("partner", []),
            })

    rolled_slugs = [item["slug"] for item in slug_reasons]
    if app is not None:
        _sync_mods_vn(app.get("mods", []), old_files, rolled_slugs)
        rsave("data/app-data.json", app)
    if data_mods is not None:
        _sync_mods_vn(data_mods, old_files, rolled_slugs)
        rsave("data/mods.json", data_mods)
    if quelle_mods is not None:
        _sync_mods_vn(quelle_mods, old_files, rolled_slugs)
        rsave("quelle/mods.json", quelle_mods)

    rsave("data/files.json", files)
    if (repo / "quelle" / "files.json").exists():
        rsave("quelle/files.json", files)
    if insp is not None:
        rsave("data/jar-inspection.json", insp, compact=False)
    if index is not None:
        rsave("data/mixin-index.json", index)
    if rp is not None:
        rsave("data/rp-check.json", rp, compact=False)
    if upd is not None:
        rsave("data/updates.json", upd)
        sync_updates_artifacts(upd, mods_ref, repo=repo)

    if quarantine_mode != "none" and q_entries and quarantine is not None:
        core_hash = compute_core_hash(app or {"mods": mods_ref, "files": files}, files)
        if quarantine_mode == "intrinsic":
            for qe in q_entries:
                quarantine.setdefault(qe["slug"], {})[qe["sha1"]] = {
                    "version": qe.get("neu"),
                    "reason": qe.get("grund") or "",
                    "date": today,
                    "intrinsic": True,
                    "core_hash": core_hash,
                }
        else:
            record_quarantine_entries(quarantine, q_entries, core_hash, today=today, files=files)
        rsave("data/quarantine.json", quarantine, compact=False)

    return rolled_entries


def cmd_guard():
    """Läuft nach check-updates.mjs und inspect_jar_deps.py. Schützt das Core-Modpack und prüft MC 26.3 Kompatibilität."""
    files = load("data/files.json"); old_files = git_show("data/files.json")
    app = load("data/app-data.json"); old_app = git_show("data/app-data.json") or app
    if old_files is None:
        print("Kein git-Stand zum Vergleichen – übersprungen."); return
    index = load("data/mixin-index.json", {}) or {}
    insp = load("data/jar-inspection.json", {}) or {}
    upd = load("data/updates.json", {}) or {}
    proj = load("config/project.json", {}) or {}
    quarantine = load("data/quarantine.json", {}) or {}

    held, index, changed, added = guard_updates(files, old_files, app, old_app, index, insp=insp, upd=upd, proj=proj, fetch_missing=True, quarantine=quarantine)

    held_slugs = {h["slug"] for h in held}
    quarantine_changed = any(h.get("art") != "transient-fetch" and h.get("sha1") for h in held)
    for s in changed:
        if s not in held_slugs and s in quarantine:
            quarantine.pop(s, None)
            quarantine_changed = True
    for s in list(quarantine.keys()):
        if s not in files or not isinstance(quarantine[s], dict) or not quarantine[s]:
            quarantine.pop(s, None)
            quarantine_changed = True

    if quarantine_changed:
        save("data/quarantine.json", quarantine, compact=False)

    if held:
        old_insp = git_show("data/jar-inspection.json") or {}
        for h in held:
            s = h["slug"]
            if s in old_insp:
                insp[s] = old_insp[s]
            else:
                insp.pop(s, None)
        save("data/jar-inspection.json", insp, compact=False)
        save("data/files.json", files)
        if (REPO / "quelle/files.json").exists():
            save("quelle/files.json", files)
        for mods_rel in ("data/mods.json", "quelle/mods.json"):
            if (REPO / mods_rel).exists():
                mods_data = load(mods_rel)
                if _sync_mods_vn(mods_data, old_files, held_slugs):
                    save(mods_rel, mods_data)
        save("data/app-data.json", app)
        save("data/updates.json", upd)
        sync_updates_artifacts(upd, app.get("mods", []))

    idx = {s: e for s, e in index.items() if not s.startswith("_")}
    save("data/mixin-index.json", index)
    save("data/mixin-conflicts.json", {"kollisionen": collisions(idx)}, compact=False)
    save("data/mixin-held.json", {"datum": datetime.date.today().isoformat(), "zurueckgehalten": held}, compact=False)
    print(f"Mixin-Guard: {len(changed)} aktualisierte und {len(added)} neue Mods geprüft, {len(held)} zurückgehalten.")


def cmd_local(folder):
    folder = Path(folder); idx = {}
    jars = sorted(folder.glob("*.jar"))
    for j in jars:
        idx[j.name] = scan_jar(j.read_bytes())
    cols = collisions(idx)
    n_red = sum(len(e["redirects"]) for e in idx.values()); n_ow = sum(len(e["overwrites"]) for e in idx.values())
    print(f"{len(jars)} JARs, {n_red} @Redirect, {n_ow} @Overwrite ausgewertet.")
    for c in sorted(cols, key=lambda c: (c["stufe"] != "absturz", c["mods"])):
        print(f"  [{c['stufe']}] {c['mods'][0]} + {c['mods'][1]} ({c['art']}: {c['wo']})")


if __name__ == "__main__":
    a = sys.argv[1:] or ["report"]
    if a[0] == "index": cmd_index()
    elif a[0] == "report": cmd_report("--ci" in a)
    elif a[0] == "guard": cmd_guard()
    elif a[0] == "local": cmd_local(a[1])
    else: print(__doc__)
