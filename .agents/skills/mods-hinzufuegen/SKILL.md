---
name: mods-hinzufuegen
description: >-
  Guides adding new mods, resource packs, shaders, or datapacks to the
  mc-modpack catalog. Use when adding entries requested by the user or approved
  from NEUE-VORSCHLAEGE.md, mirroring CurseForge files to cf/, updating tags,
  warnings, media, and groupings, or running the full catalog rebuild chain.
---

# Mods, Resource Packs, Shader & Datapacks hinzufügen

Verbindlicher Ablauf für jede Neuaufnahme in `mc-modpack`, damit Versionen, Hashes, Medien, Gruppierungen und Exports auf Anhieb konsistent sind.

## Schritte

1. **Repo synchronisieren & Zielversionen laden**
   - Vor Änderungen `git pull --ff-only origin main` ausführen.
   - `minecraftVersion` und `rpFormat` aus `config/project.json` sowie `depIgnore` und `knownModIdAliases` aus `config/pack-rules.json` lesen.

2. **Quelle & Kompatibilität vorab prüfen**
   - **Modrinth:** `/v2/project/<slug>` und `/v2/project/<slug>/version` auf echte Unterstützung der Ziel-MC-Version prüfen (bei Mods Loader `fabric`). Bietet ein Worldgen-Projekt sowohl Fabric-JAR als auch Datapack-ZIP (z. B. `terralith`, `tectonic`, `lithosphere`), bevorzugt die **Fabric-JAR** (`pt: "m"`) aufnehmen.
   - **Manifest-Check:**
     - Bei Mods `fabric.mod.json` (inkl. `META-INF/jars/*.jar`) auf `id`, `version`, `depends`, `breaks`, `conflicts` sowie mögliche `languageAdapters`/`preLaunch`-Fallen prüfen.
     - Bei Resource Packs `pack.mcmeta` (`min_format`/`max_format`/`supported_formats` und `overlays`) gegen `rpFormat` aus `config/project.json` prüfen.
   - **CurseForge:**
     - Weiterverbreitung prüfen (`allowModDistribution` bzw. CDN-Download).
     - **Falls erlaubt (`cfVerteilen: true`):** Datei nach `cf/<sicherer-dateiname>` herunterladen, exaktes `sha1`, `sha512` und `size` berechnen und in `quelle/files.json` als `https://raw.githubusercontent.com/NashornAufCrack/mc-modpack/main/cf/<urlencoded-dateiname>` eintragen (`.mrpack` erlaubt nur `cdn.modrinth.com`, `github.com`, `raw.githubusercontent.com`, `gitlab.com`).
     - **Falls verboten (`cfVerteilen: false`):** Keinen `files.json`-Download-Eintrag anlegen, sondern `cf`-Projekt-URL + `cfVerteilen: false` in `quelle/mods.json` setzen (Browser zeigt dann die manuelle Download-Erinnerung).
   - **Abhängigkeiten & Mod-ID-Aliase:** Fehlende benötigte Fabric-Bibliotheken direkt in `quelle/files.json` ergänzen (`depIgnore` aus `config/pack-rules.json` überspringen). Weicht die interne `fabric.mod.json`-`id` vom `slug` ab, Mapping unter `knownModIdAliases` in `config/pack-rules.json` eintragen.

3. **Katalog- & Mediendaten vollständig pflegen**
   - Eintrag in `quelle/mods.json` (LF-Zeilenenden!) anlegen:
     - `slug`, `name`, `cat` (`P`/`V`/`B`/`G`/`T`/`S`), `sub`, `pt` (`m`/`r`/`s`/`d`), `loader` (`"fabric"` bei Mods, `""` bei RP/Shader/DP), `mc`, `vn`, `downloadsK`, `quellen`, `neu: true`.
     - Klare deutsche `notiz` (ohne Marketing-Floskeln), passende Such-`tags` (inkl. gängiger Abkürzungen wie `ETF`, `EMF`), geprüfte `ampel` (`G` = Client-only, `Y` = Server optional, `R` = Server nötig) und `rolle` (`O` Standard; `K` nur nach ausdrücklicher Freigabe).
     - Bei Shadern (`pt: "s"`): `voxy: { "s": "ja" | "nein" | "?", "t": "..." }` pflegen.
     - Bei Server-Bann- oder Nutzungsrisiken (z. B. Xray): Feld `warnung` mit klarem Hinweis setzen.
   - `img` (Galerie) und `gal` in `quelle/mods.json` setzen sowie passendes `icon`, `bilder` und `hq` in `data/media.json` und `data/media-app.json` ergänzen.

4. **Gruppen & Beziehungen in `quelle/decisions.json` prüfen**
   - Gegenseitig exklusive Mods/Packs oder doppelte Texturen in die passende Gruppe (`gruppen`) bzw. `beziehungen` (`art: "K"` oder `"D"`) aufnehmen — **ausgenommen Shader** (niemals in Sperrgruppen oder `K`/`D` setzen).
   - Sinnvolle Praxis-Tipps (z. B. Sodium-Optionen) als `art: "T"`, Synergien als `art: "S"` und zwingende Addon-Paare unter `implicit` / `oneOf` in `config/pack-rules.json` ergänzen.

5. **Rebuild-Kette & Verification ausführen**
   ```bash
   python scripts/inspect_jar_deps.py
   python scripts/mixin_scan.py index
   python scripts/rpcheck.py
   python quelle/build.py
   python scripts/embed_jar_rules.py
   python scripts/build_packwiz.py
   python scripts/discover_weekly.py
   ```
   - Prüfen, dass `data/rp-check.json` für neue Packs `ok: true` meldet und neu aufgenommene Slugs nicht mehr in `NEUE-VORSCHLAEGE.md` stehen.
   - Abschließend Pflicht-Checks (`qa/datacheck.py --ci` mit `# FEHLER: 0`, `scripts/solve_pack_compatibility.py`, `scripts/audit_all_mods_compatibility.py`, `qa/test_unit.py -v`, `git ls-files --eol`) fehlerfrei abschließen.
