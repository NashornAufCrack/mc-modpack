# Datenprüfung für den Mod-Katalog (läuft lokal und in der Prüfung auf GitHub).
# Aufruf im Repo-Ordner: python3 qa/datacheck.py [--ci]
# FEHLER (Exit-Code 1 mit --ci) machen Exporte kaputt; HINWEISE sind Pflege-Aufgaben.
import json, re, sys, collections, os
base_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(base_dir)
if base_dir not in sys.path:
    sys.path.insert(0, base_dir)
from scripts.fabric_semver import matches_predicate, normalize_target_version
from scripts.mixin_scan import COOPERATING_PAIRS, compute_core_hash, is_quarantine_entry_active
with open('config/project.json', encoding='utf-8') as f_proj:
    MC_VERSION = json.load(f_proj)['minecraftVersion']
A = json.load(open('data/app-data.json', encoding='utf-8')); F = A['files']; M = A['mods']; D = A['dec']; BY = {m['slug']: m for m in M}
Me = json.load(open('data/media.json', encoding='utf-8')) if os.path.exists('data/media.json') else {}
S = json.load(open('data/sounds.json', encoding='utf-8')) if os.path.exists('data/sounds.json') else {}
x = A.get('x', {}); rpbad = set(x.get('rpbad', [])); basis = set((x.get('basisfehlt') or {}).keys())
with open('config/pack-rules.json', encoding='utf-8') as f_rules:
    _PACK_RULES = json.load(f_rules)
IGNORE = set(_PACK_RULES['depIgnore'])
ALLOWED = {'cdn.modrinth.com', 'github.com', 'raw.githubusercontent.com', 'gitlab.com'}
ALLOWED_MR_GROUPS = {'playeranim', 'guitex', 'bettergrass', 'grasslook'}
err, note = collections.defaultdict(list), collections.defaultdict(list)
LOCKED = {m['slug'] for m in M if (m['cat'] == 'P' and m.get('rolle') == 'K') or m.get('pflicht')}
CORE = set()
_st = [s for s in LOCKED if s in F]
while _st:
    _y = _st.pop()
    if _y in CORE or _y in IGNORE or _y not in F: continue
    CORE.add(_y)
    _t = F[_y][8] if len(F[_y]) > 8 else 'm'
    _st += F[_y][5] + (['iris'] if _t == 's' else []) + (['globalpacks'] if _t == 'd' else [])
vis = [m for m in M if (m['slug'] in F or m.get('cf')) and m['slug'] not in rpbad and m['slug'] not in basis]

def missing(s):
    out, seen, st = [], set(), [s]
    while st:
        y = st.pop()
        if y in seen or y in IGNORE: continue
        seen.add(y)
        if y not in F: out.append(y); continue
        t = F[y][8] if len(F[y]) > 8 else 'm'
        st += F[y][5] + (['iris'] if t == 's' else []) + (['globalpacks'] if t == 'd' else [])
    return out

# 1 Dateien
for s, f in F.items():
    if len(f) < 9: err['Dateieintrag unvollständig'].append(s); continue
    url, fn, sha1, sha512, size, deps, ver, title, t = f[:9]
    h = re.sub(r'^https?://([^/]+).*', r'\1', url or '')
    if h not in ALLOWED: err['Download-Host nicht erlaubt (.mrpack)'].append(f'{s}: {h}')
    if not re.fullmatch(r'[0-9a-f]{40}', sha1 or ''): err['sha1 fehlt/ungültig'].append(s)
    if not re.fullmatch(r'[0-9a-f]{128}', sha512 or ''): err['sha512 fehlt/ungültig'].append(s)
    if not size or size <= 0: err['Größe 0'].append(s)
    if s in BY and (BY[s].get('pt') or 'm') != t: err['Typ Katalog ≠ Datei'].append(f"{s}: {BY[s].get('pt')} vs {t}")
    for d in deps:
        if re.fullmatch(r'[A-Za-z0-9]{8}', d) and d not in F and any(c.isupper() for c in d): note['Abhängigkeit als Projekt-ID statt Slug'].append(f'{s} → {d}')
# 1b Quarantäne-Prüfung
if os.path.exists('data/quarantine.json'):
    with open('data/quarantine.json', encoding='utf-8') as f_q:
        QUAR = json.load(f_q)
    _core_hash = compute_core_hash(A, F)
    for s, f in F.items():
        if len(f) < 3 or not f[2]: continue
        q_entry = (QUAR.get(s) or {}).get(f[2])
        if q_entry and is_quarantine_entry_active(q_entry, F, _core_hash):
            err['Aktive Datei steht in Quarantäne (data/quarantine.json)'].append(f"{s} ({f[6]}): {q_entry.get('reason', '')}")
# 2 Abhängigkeiten
for m in M:
    if m['slug'] in F:
        mi = missing(m['slug'])
        if mi and m['slug'] in LOCKED: err['Fest eingebaut, aber Abhängigkeit fehlt'].append(f"{m['slug']} → {', '.join(mi)}")
        elif mi and m['slug'] not in basis: note['Abhängigkeit fehlt (Website blendet aus)'].append(f"{m['slug']} → {', '.join(mi)}")
for m in M:
    if m['slug'] in LOCKED and m['slug'] not in F: err['Fest eingebaut, aber ohne Datei'].append(m['slug'])
# 2b Doppelungen/Konflikte mit dem festen Leistungspaket (Entscheidung 08.11.: solche Einträge gehören nicht in den Katalog)
for b in D['beziehungen']:
    if b['art'] in ('K', 'D') and any(s in LOCKED for s in b['mods']) and any(s not in LOCKED for s in b['mods']):
        err['Konflikt mit festem Leistungspaket (Eintrag entfernen)'].append(' + '.join(b['mods']))

# 2c JAR-Inspektion: Breaks gegen das feste Leistungspaket und Minecraft Kompatibilität
_KNOWN_MOD_ID_ALIASES = _PACK_RULES['knownModIdAliases']
if os.path.exists('data/jar-inspection.json'):
    with open('data/jar-inspection.json', encoding='utf-8') as f_insp:
        INSP = json.load(f_insp)
    id_to_slug = {}
    for s, f in F.items():
        if len(f) > 8 and f[8] != 'm': continue
        id_to_slug[s] = s
        info = INSP.get(s, {})
        if info.get('sha1') == f[2] and info.get('mod_id'):
            id_to_slug[info['mod_id']] = s
    for mid, slug in _KNOWN_MOD_ID_ALIASES.items():
        if slug in F:
            id_to_slug.setdefault(mid, slug)
    for s, f in F.items():
        if len(f) > 8 and f[8] != 'm': continue
        info = INSP.get(s, {})
        if not info or info.get('sha1') != f[2]: continue
        mc = info.get('depends', {}).get('minecraft')
        if mc and not matches_predicate(MC_VERSION, mc):
            err[f'Mod inkompatibel mit Minecraft {MC_VERSION} (fabric.mod.json)'].append(f"{s}: erfordert {mc}")
        if s in CORE:
            for dep_id, constraint in (info.get('depends') or {}).items():
                if dep_id in ('minecraft', 'fabricloader', 'fabric-loader', 'java', 'fabric'): continue
                if dep_id.startswith('fabric-') and dep_id != 'fabric-api' and dep_id not in id_to_slug: continue
                target_slug = 'fabric-api' if dep_id == 'fabric-api' else id_to_slug.get(dep_id)
                if target_slug and target_slug in CORE and target_slug in F and target_slug != s:
                    t_info = INSP.get(target_slug, {})
                    t_ver = (t_info.get('jar_version') if t_info.get('sha1') == F[target_slug][2] else None) or F[target_slug][6]
                    if constraint != '*' and not matches_predicate(normalize_target_version(t_ver), constraint):
                        err['Core-Modpack-Abhängigkeit inkompatibel (depends in JAR)'].append(f"{s} erfordert {target_slug} ({constraint}), vorhanden ist {t_ver}")
        for kind, err_title in (('breaks', 'Mod kollidiert mit festem Leistungspaket (breaks in JAR)'),
                                ('conflicts', 'Mod kollidiert mit festem Leistungspaket (conflicts in JAR)')):
            for target, constraint in (info.get(kind) or {}).items():
                target_slug = id_to_slug.get(target, target)
                if target_slug in CORE and target_slug in F and target_slug != s:
                    t_info = INSP.get(target_slug, {})
                    t_ver = (t_info.get('jar_version') if t_info.get('sha1') == F[target_slug][2] else None) or F[target_slug][6]
                    if constraint == '*' or matches_predicate(normalize_target_version(t_ver), constraint):
                        bag = err if s in CORE else note
                        bag[err_title].append(f"{s} schließt {target_slug} ({constraint}) aus")
# 2d Core-Mixin-/Early-Load-Kollisionen
if os.path.exists('data/mixin-conflicts.json'):
    with open('data/mixin-conflicts.json', encoding='utf-8') as f_mc:
        MC_DATA = json.load(f_mc)
    for c in MC_DATA.get('kollisionen', []):
        if c.get('stufe') != 'absturz': continue
        mods_pair = c.get('mods', [])
        if len(mods_pair) == 2 and all(m in CORE for m in mods_pair) and tuple(sorted(mods_pair)) not in COOPERATING_PAIRS:
            err['Mixin-/Early-Load-Absturz im Core-Modpack'].append(f"{mods_pair[0]} + {mods_pair[1]} ({c.get('art')}: {c.get('wo')})")
# 3 Gruppen und Beziehungen
for g in D['gruppen']:
    for s in g['mods']:
        if s not in BY: err['Gruppe verweist auf fehlenden Eintrag'].append(f"{g['id']}: {s}")
    if any(s in LOCKED for s in g['mods']): note['Gruppe mit fest eingebautem Mitglied (andere nicht wählbar)'].append(f"{g['id']}: {g['mods']}")
    pts = {(BY.get(s, {}).get('pt') or 'm') for s in g['mods'] if s in BY}
    if 's' in pts: err['Shader darf nicht in einer Sperr-Gruppe stehen (im Spiel abschaltbar)'].append(f"{g['id']}: {g['mods']}")
    if {'m', 'r'}.issubset(pts) and g['id'] not in ALLOWED_MR_GROUPS: err['Ungenehmigte Mod+ResourcePack-Sperrgruppe (besser per Auto-Config lösen)'].append(f"{g['id']}: {g['mods']}")
for b in D['beziehungen']:
    for s in b['mods']:
        if s not in BY: err['Beziehung verweist auf fehlenden Eintrag'].append(f"{b['art']} {b['mods']}")
    if b.get('erledigt'): note['Beziehung „erledigt“ ohne Wirkung'].append(f"{' + '.join(b['mods'])}")
    if b['art'] in ('K', 'D') and any((BY.get(s, {}).get('pt') or 'm') == 's' for s in b['mods']): err['Shader darf nicht per K/D gesperrt werden (im Spiel abschaltbar, Hinweis T oder Auto-Config nutzen)'].append(' + '.join(b['mods']))
# 4 Katalogtexte
EN = set('''a an the of to in for on with as by at from it its is are be been was were this that these those your you we our us can will would more most all
any some no not but or and if so than then when while because into out up down over under just only also very much many new adds add makes make allows allow
lets let shows show improves improve better fixes fix changes change removes remove take takes get gets give gives use uses using which what who how they their
there here like way everything anything something nothing simple simply easy easily small little big large lightweight fully fast faster'''.split())
DE = set('der die das und mit für ein eine einen einem eines ist nicht auf im in zu den dem des sich bei wird werden oder auch nur aus wie läuft macht zeigt dass beim vom zum zur kein keine mehr als sie es du dein deine dich dir wenn noch schon sehr ohne über unter'.split())
for m in vis:
    w = re.findall(r"[a-zäöüß']+", (m.get('notiz') or '').lower()); e = sum(t in EN for t in w); d = sum(t in DE for t in w) + (2 if re.search('[äöüß]', m.get('notiz') or '') else 0)
    if not m.get('notiz'): note['Beschreibung fehlt'].append(m['slug'])
    elif e > d: note['Beschreibung noch englisch'].append(f"{m['slug']}: {m['notiz'][:70]}")
    if m['cat'] not in ('P', 'V', 'B', 'G', 'T', 'S'): err['Unbekannte Kategorie'].append(f"{m['slug']}: {m['cat']}")
    if (m.get('pt') or 'm') == 's' and (m.get('voxy') or {}).get('s') not in ('ja', 'nein', '?'): note['Shader ohne Voxy-Angabe (Feld voxy, siehe quelle/tools/datafix_2026_11_08c.py)'].append(m['slug'])
# 5 Medien
def ok(s):
    e = Me.get(s, {}); return any(v.get('status') in ('auto', 'ok') for v in e.get('videos', [])) or (e.get('breite') or 0) >= 1280 or bool(S.get(s, {}).get('proben'))
for m in vis:
    if not ok(m['slug']) and m['slug'] not in LOCKED: note['Medien: ohne HD-Bild/Video/Hörprobe'].append(m['slug'])
pend = sum(1 for e in Me.values() if isinstance(e, dict) for v in e.get('videos', []) if v.get('status') == 'review')
note['_Zahlen'].append(f"sichtbar {len(vis)}, Dateien {len(F)}, Gruppen {len(D['gruppen'])}, Beziehungen {len(D['beziehungen'])}, ausgeblendet {len(rpbad) + len(basis)}, Videos zur Prüfung offen {pend}")

for title, bag in (('FEHLER', err), ('HINWEISE', note)):
    print(f'# {title}: {sum(len(v) for v in bag.values())}')
    for k, v in bag.items(): print(f'\n## {k} ({len(v)})'); [print(' -', y) for y in v[:20]]
    print()
if '--ci' in sys.argv and err: sys.exit(1)
