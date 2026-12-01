# Projektregeln & Architektur (`mc-modpack`)

Kuratierter deutschsprachiger Modpack-Katalog und Browser-Builder (`Vanilla Visual`, `Vanilla Plus`, `Nur Performance`) mit `.mrpack`-, Prism-, Server- und `packwiz`-Export sowie `.mrpack`-Import/Update-Diff auf GitHub Pages (`/neu/`).

## 1. Plattform, Single Source of Truth & Kompatibilitäts-Regeln

- **Keine hartkodierten Versionen:** Ziel-Minecraft-Version, Loader, Loader-Version, `packFormat` und `rpFormat` stehen ausschließlich in `config/project.json`. Übergreifende Pack-Regeln (`implicit`, `oneOf`, `depIgnore`, `perfSet`, `knownModIdAliases`) stehen ausschließlich in `config/pack-rules.json`. Alle Python-, Node- und TypeScript-Module lesen diese beiden Dateien.
- **Zweistufige Update- & Kompatibilitätslogik (kein statisches `PIN`-Set):**
  1. **Core-Modpack (`LOCKED`):** Alle Einträge mit `(cat === "P" && rolle === "K")` oder `pflicht: true` samt transitiven Pflicht-/Implizit-Abhängigkeiten. Core-Mods werden automatisch aktualisiert, **sofern** `scripts/inspect_jar_deps.py` (`fabric.mod.json` inkl. `META-INF/jars/`-JiJ) und `scripts/mixin_scan.py guard` (`@Overwrite`/`@Redirect`) volle Verträglichkeit untereinander und mit der Ziel-MC-Version bestätigen.
  2. **Optionale Einträge (außerhalb Core):** Werden täglich auf das neueste stabile Release für die Ziel-MC-Version gehoben (Pre-Releases nur bei reinen Beta/Alpha-Projekten), solange sie nicht mit dem Core-Modpack kollidieren. Mods mit unlösbarem Core-Crash gehören nicht in den Katalog.
- **Quarantäne statt Einmal-Hacks:** Defekte Releases (z. B. kaputte Manifeste, korrupte Archive oder frühes Classloading vor Mixin-Init in `languageAdapters`/`preLaunch`) werden mit SHA1, Grund, `intrinsic`-Flag und `core_hash` in `data/quarantine.json` geführt, damit der Auto-Updater sie überspringt, neuere Folge-Releases aber weiter prüft.

## 2. Verzeichnisstruktur & generierte Dateien

### Editierbare Quellen
- `config/project.json`, `config/pack-rules.json` — zentrale Projekt- und Regelkonfiguration (per `!`-Ausnahme in `.gitignore` getrackt).
- `quelle/` — Katalog-Quelle der Wahrheit: `mods.json`, `files.json`, `decisions.json`, `settings.json`, `cfgs.json`, `cfgtpl.json`, `rpo.json`, `tpl/`.
- `app/` — Svelte 5 + Vite + TypeScript + Tailwind v4 Frontend (`app/src/lib/`, `app/src/components/`).
- `scripts/` — Update-, Discovery-, JAR-/Mixin-/RP-Prüf- und Build-Skripte.
- `qa/` — `datacheck.py`, Python-Unit-Tests (`test_unit.py`), Fabric-SemVer-Tests (`test_fabric_semver.mjs`), gemeinsame Fixtures (`qa/fixtures/version_predicates.json`) und Playwright/axe-E2E (`e2e.js`).
- `cf/` — lokal gespiegelte CurseForge-Dateien (`cfVerteilen: true`), ausgeliefert über `raw.githubusercontent.com` (erlaubter `.mrpack`-Download-Host).

### Generierte Artefakte (NIEMALS von Hand editieren)
- `data/app-data.json`, `data/mods.json`, `data/files.json`, `data/decisions.json`, `index.html`, `quelle/mod-katalog.html`, `pruefung/daten-embed.js` → erzeugt durch `python quelle/build.py` und `python scripts/embed_jar_rules.py`.
- `packs/visual/`, `packs/plus/` → erzeugt durch `python scripts/build_packwiz.py`.
- `UPDATES.md`, `data/updates.json`, `data/updates.xml` → erzeugt durch `node scripts/check-updates.mjs` bzw. `scripts/mixin_scan.py`.
- `NEUE-VORSCHLAEGE.md`, `data/weekly-proposals.json` → erzeugt durch `python scripts/discover_weekly.py`.
- `neu/`, `test/`, `_site/` → nicht in Git getrackt; werden ausschließlich in `CI / Qualitätsprüfung` gebaut und direkt per `actions/deploy-pages` veröffentlicht.

### Git-, Zeilenenden- & Wartungs-Disziplin auf `main`
- **Vor Arbeitsbeginn immer `git pull --ff-only origin main`:** Der tägliche Workflow `Wartung` (`maintenance.yml`) committet Datei-, Medien- und Metadaten-Updates direkt auf `main` (inkl. Sync nach `quelle/files.json` und `quelle/mods.json`).
- **Zeilenenden strikt nach `.gitattributes`:** Alle Code-, JSON-, TOML-, Markdown- und Config-Dateien zwingend mit `LF` (`newline="\n"`) schreiben; nur `.bat`/`.cmd`/`.ps1` nutzen `CRLF`. EOL-Abweichungen brechen Packwiz-SHA256-Hashes und CI-Rebases.

## 3. Wiederkehrende Kern-Workflows

- **Detail-Skills bei Bedarf laden:** Für neue Katalogeinträge `.agents/skills/mods-hinzufuegen/SKILL.md` und bei Update-/Start-Abstürzen `.agents/skills/absturz-und-update-hilfe/SKILL.md` nutzen.
- **Wöchentliche Kandidaten (`NEUE-VORSCHLAEGE.md`):** `python scripts/discover_weekly.py` sucht sonntags neue Mods, Resource Packs, Shader und Datapacks, prüft Core-Kompatibilität und verschiebt 3× ignorierte Einträge für 30 Tage nach `data/discovery-state.json` (`postponed`). **Niemals Kandidaten ungefragt in den Katalog übernehmen** — erst nach ausdrücklicher Auswahl durch den Nutzer einpflegen oder in `data/discovery-state.json` unter `rejected` ablehnen.
- **Katalog-Rebuild-Kette (nach jeder Änderung in `quelle/` oder `cf/`):**
  1. `python scripts/inspect_jar_deps.py`
  2. `python scripts/mixin_scan.py index`
  3. `python scripts/rpcheck.py`
  4. `python quelle/build.py`
  5. `python scripts/embed_jar_rules.py`
  6. `python scripts/build_packwiz.py`
- **Medien & Prüfserver:** Lokale Sichtung über `pruefserver-starten.bat` (`scripts/pruef_server.py`) und `pruefung/seite.html`; Cloud-Helfer in `.github/workflows/{pruefseite,reviewsheet,videocheck}.yml`.
- **Veröffentlichung:** Push auf `main` startet `CI / Qualitätsprüfung` (Tests + `actions/deploy-pages`) und bei Datei-/Katalogänderungen `Runtime-Start-Test` (echter Headless-Minecraft-Start unter Xvfb).

## 4. Pflicht-Checks vor Abschluss (CI-Parität)

Vor jedem Abschluss bzw. Commit müssen fehlerfrei durchlaufen:
1. `python qa/datacheck.py --ci` (`# FEHLER: 0`)
2. `python qa/test_unit.py -v`
3. `python scripts/solve_pack_compatibility.py` & `python scripts/audit_all_mods_compatibility.py`
4. EOL-Check: `git ls-files --eol` darf keine Abweichung gegen `.gitattributes` zeigen.
5. Wenn `node`/`npm` lokal verfügbar ist zusätzlich:
   - `node --experimental-strip-types --test qa/test_fabric_semver.mjs`
   - `npm --prefix app run check && VITE_OUT=../test npm --prefix app run build`
   - `BASE=http://localhost:8765/test/ node qa/e2e.js qa/out` (bei laufendem `python -m http.server 8765`)
6. Fehlt `node`/`npm` lokal (z. B. reiner Windows-Python-Host): **`app/package.json` niemals ohne synchrones `app/package-lock.json` ändern** (`npm ci` schlägt sonst in CI fehl) und nach Push zwingend `CI / Qualitätsprüfung` sowie `Runtime-Start-Test` via `gh run watch` bis `success` verifizieren.

## 5. Kurationsregeln, bekannte Stolperfallen & Arbeitsregeln

### Kuration & Stil
- **Ausrichtung:** Vanilla-nahe Optik, saubere Performance und stimmiges Vanilla+ (keine schweren Tech-/Magie-Mods). Besser gewartete, kompatiblere Alternativen bevorzugen (z. B. `obe` statt instabilerer Alternativen).
- **Vollständigkeit neuer Einträge:** Immer mit klarem deutschem `notiz`-Text (ohne Marketing-Floskeln), passenden Such-`tags` (inkl. geläufiger Kürzel wie `ETF`, `EMF`), Bildern/Icons in `data/media.json` + `data/media-app.json`, geprüfter `ampel` (`G`/`Y`/`R`) und sauberer Einordnung in `quelle/decisions.json` (`gruppen` vs. `beziehungen`).
- **Shader & Warnhinweise:** Shader niemals in exklusive Sperrgruppen (`gruppen` oder `K`/`D`-Beziehungen) setzen — im Spiel umschaltbar; stattdessen `voxy`-Status und `T`-Tipps/Auto-Config pflegen. Einträge mit Bann-Risiko auf fremden Servern (z. B. Xray) erhalten ein explizites `warnung`-Feld.

### Bekannte technische Stolperfallen
- **Fabric SemVer:** `app/src/lib/fabric-semver.ts` und `scripts/fabric_semver.py` folgen strikt der Fabric-Spezifikation (keine npm-Sonderregel für `^0.x`, identisches Verhalten auf `qa/fixtures/version_predicates.json`).
- **JiJ-Abhängigkeiten:** In `META-INF/jars/` eingebettete Sub-JARs im Browser-Check (`pack.svelte.ts`) nicht als fehlende externe Katalog-Abhängigkeit werten, aber in `inspect_jar_deps.py` auf MC-Kompatibilität prüfen.
- **UI, A11y & E2E:** Für Warnboxen auf `--warn-soft` immer `color: var(--fg)` nutzen (WCAG-AA-Kontrast in Dark & Light für `axe-core`). Bestehende E2E-Selektoren (wie `details.srv`) nicht für neue Elemente duplizieren (Playwright Strict-Mode). Schriften und Assets lokal bündeln (keine externen Google-Fonts-CDNs).

### Arbeits- & Sicherheitsregeln für den Agenten
- **Rückfrage-Pflicht:** Keine Dateien ändern/anlegen, wenn ein Entwurf oder eine Analyse angefragt wurde. Katalog-Aufnahmen aus Vorschlägen und destruktive Git-Aktionen immer erst abstimmen; `git push` nur bei klarem Umsetzungsauftrag und nach grünen lokalen Pflicht-Checks.
- **Secrets & Tokens:** Niemals API-Keys, Tokens oder obfuskierte Zugangsdaten im Repo oder Client-Bundle ablegen. Optionale Nutzer-PATs im Browser ausschließlich in `sessionStorage` halten.
- **Untrusted Input & GitHub Actions:** Externe Metadaten/Dateien (Modrinth, CurseForge, YouTube, `.mrpack`-Uploads) sind nicht vertrauenswürdig — Ausgaben in HTML escapen, ZIP-/Export-Pfade über `safeRelPath` gegen Path-Traversal/Newline-Injection absichern, Workflows auf `permissions: {}` (Least Privilege) halten und `${{ ... }}`-Werte niemals direkt in `run:`-Skripte interpolieren (immer über `env:` übergeben).
