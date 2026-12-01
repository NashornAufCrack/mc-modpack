---
name: absturz-und-update-hilfe
description: >-
  Diagnoses and resolves failed Wartung, CI, or Runtime-Start-Test workflow
  runs, Fabric Mixin or early-classloading startup crashes, and broken mod
  updates. Use when GitHub Actions fails, a modpack crashes at launch, or
  broken releases must be rolled back and recorded in data/quarantine.json.
---

# Absturz- & Auto-Updater-Diagnose (`Wartung`, `CI`, `Runtime-Start-Test`)

Strukturierte Fehleranalyse und sichere Wiederherstellung bei fehlgeschlagenen Workflows, defekten Mod-Updates oder Start-Abstürzen.

## Schritte

1. **Fehlerbericht & Log abrufen**
   - Letzte Läufe prüfen: `gh run list -R NashornAufCrack/mc-modpack -L 10`
   - Konkreten Fehlerlog laden: `gh run view <run-id> -R NashornAufCrack/mc-modpack --log-failed`

2. **Auslöser nach Fehlerbild eingrenzen**
   - **Git-Push / Rebase in `Wartung`:** `git ls-files --eol` gegen `.gitattributes` prüfen (häufigste Ursache waren CRLF/LF-Abweichungen).
   - **Fehlschlag im `Runtime-Start-Test` (nach kürzlichen Updates):**
     - Alle seit dem letzten grünen `Runtime-Start-Test` geänderten Einträge vergleichen: `git diff <letzter-gruener-sha> HEAD -- data/files.json`.
     - **Manifest-/Abhängigkeits-Fehler:** `python scripts/inspect_jar_deps.py` und `python scripts/solve_pack_compatibility.py` ausführen.
     - **Mixin-Kollision (`@Overwrite`/`@Redirect`):** `python scripts/mixin_scan.py report --ci` ausführen.
     - **`MixinTargetAlreadyLoadedException` („target ... was loaded too early“):** Alle geänderten JARs (inkl. `META-INF/jars/*.jar`) in `fabric.mod.json` auf `languageAdapters` oder `preLaunch`-Entrypoints sowie deren Klassen-Bytecode auf frühe Referenzen zur genannten Klasse (z. B. `it/unimi/dsi/fastutil/...`) durchsuchen.
   - **Kaputtes Resource Pack:** `python scripts/rpcheck.py` ausführen und `data/rp-check.json` kontrollieren.
   - **Frontend-/E2E-/Pages-Fehler in `CI`:** Auf TypeScript-/Svelte-Buildfehler, `axe-core`-Kontrastprobleme (`--warn-soft` mit `color: var(--fg)`), Playwright Strict-Mode-Mehrfachtreffer oder fehlende Assets vor `actions/upload-pages-artifact` prüfen.

3. **Sauber zurückrollen & in `data/quarantine.json` sperren**
   - Den betroffenen Eintrag in `quelle/files.json` (und `vn` in `quelle/mods.json`, falls sichtbar) auf die letzte funktionierende Version zurücksetzen (LF-Zeilenenden bewahren).
   - Den fehlerhaften SHA1 in `data/quarantine.json` unter `quarantine[slug][bad_sha1]` mit `version`, `reason` und `date` erfassen:
     - **`"intrinsic": true`, `"core_hash": ""`**: Datei ist unabhängig vom Core-Modpack kaputt (falsche MC-Version, korruptes ZIP, eigener `preLaunch`/Init-Absturz).
     - **`"intrinsic": false`, `"core_hash": "<aktueller Core-Hash aus mixin_scan.compute_core_hash>"`**: Release kollidiert nur mit der aktuellen Core-Kombination und wird automatisch neu geprüft, sobald sich Core-Mods ändern.

4. **Neu bauen, prüfen & live verifizieren**
   - Rebuild-Kette und Pflicht-Checks ausführen:
     ```bash
     python scripts/inspect_jar_deps.py
     python scripts/mixin_scan.py index
     python quelle/build.py
     python scripts/embed_jar_rules.py
     python scripts/build_packwiz.py
     python scripts/solve_pack_compatibility.py
     python scripts/audit_all_mods_compatibility.py
     python qa/datacheck.py --ci
     python qa/test_unit.py -v
     ```
   - Nach Push zwingend `CI / Qualitätsprüfung` und `Runtime-Start-Test` (plus bei Updater-Änderungen einen manuellen `Wartung`-Lauf) via `gh run watch <run-id> -R NashornAufCrack/mc-modpack --exit-status` bis `success` abwarten.
