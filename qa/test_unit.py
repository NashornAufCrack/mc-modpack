import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from scripts.fabric_semver import compare_sem_ver, matches_predicate, normalize_target_version, parse_sem_ver
from scripts.embed_jar_rules import build_jar_rules, build_mixin_crashes
from scripts.inspect_jar_deps import inspect_jar_bytes, run_inspection
from scripts.mixin_scan import (
    INDEX_VERSION,
    check_core_jar_compatibility,
    collisions,
    core_pack,
    guard_updates,
    is_quarantine_entry_active,
    scan_jar,
)
from scripts.discover_weekly import (
    check_core_compatibility,
    detect_group_overlaps,
    filter_candidates,
    is_library_only,
    rank_candidates,
    render_proposals_markdown,
    suggest_placement,
)


def load_json(rel_path):
    with open(os.path.join(ROOT, rel_path), encoding="utf-8") as fp:
        return json.load(fp)


def load_build_packwiz():
    path = os.path.join(ROOT, "scripts", "build_packwiz.py")
    spec = importlib.util.spec_from_file_location("build_packwiz", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestProjectConfig(unittest.TestCase):
    def test_project_json_schema_and_values(self):
        cfg = load_json("config/project.json")
        self.assertIsInstance(cfg, dict)
        required = {
            "minecraftVersion",
            "loader",
            "loaderVersion",
            "packFormat",
            "rpFormat",
        }
        self.assertTrue(required.issubset(cfg.keys()))
        for key in required:
            self.assertIsInstance(cfg[key], str, f"{key} must be a string")
            self.assertTrue(cfg[key].strip(), f"{key} must be non-empty")

        self.assertEqual(cfg["loader"], "fabric-loader")
        self.assertTrue(cfg["packFormat"].startswith("packwiz:"))
        self.assertRegex(cfg["minecraftVersion"], r"^\d+\.\d+(?:\.\d+)?$")
        self.assertRegex(cfg["loaderVersion"], r"^\d+\.\d+\.\d+$")
        self.assertRegex(cfg["rpFormat"], r"^\d+(?:\.\d+)?$")


class TestBuildPackwiz(unittest.TestCase):
    def test_build_visual_and_plus_outputs(self):
        bp = load_build_packwiz()
        cfg = load_json("config/project.json")
        self.assertEqual(bp.PROJECT["minecraftVersion"], cfg["minecraftVersion"])
        self.assertEqual(bp.PROJECT["loaderVersion"], cfg["loaderVersion"])
        self.assertEqual(bp.PROJECT["packFormat"], cfg["packFormat"])

        orig_root = bp.R
        with tempfile.TemporaryDirectory() as tmpdir:
            bp.R = tmpdir
            try:
                n_visual = bp.build("visual", False)
                n_plus = bp.build("plus", True)
            finally:
                bp.R = orig_root

            self.assertGreater(n_visual, 0)
            self.assertGreater(n_plus, n_visual)

            for pack_name, expected_title in [("visual", "Vanilla Visual"), ("plus", "Vanilla Plus")]:
                pack_dir = os.path.join(tmpdir, "packs", pack_name)
                pack_toml_path = os.path.join(pack_dir, "pack.toml")
                index_toml_path = os.path.join(pack_dir, "index.toml")
                self.assertTrue(os.path.isfile(pack_toml_path))
                self.assertTrue(os.path.isfile(index_toml_path))

                with open(pack_toml_path, "rb") as fp:
                    pack_raw = fp.read()
                with open(index_toml_path, "rb") as fp:
                    index_raw = fp.read()

                self.assertNotIn(b"\r\n", pack_raw, "pack.toml must use LF line endings")
                self.assertNotIn(b"\r\n", index_raw, "index.toml must use LF line endings")

                pack_meta = tomllib.loads(pack_raw.decode("utf-8"))
                self.assertEqual(pack_meta["name"], expected_title)
                self.assertEqual(pack_meta["pack-format"], cfg["packFormat"])
                self.assertEqual(pack_meta["versions"]["minecraft"], cfg["minecraftVersion"])
                self.assertEqual(pack_meta["versions"]["fabric"], cfg["loaderVersion"])
                self.assertEqual(
                    pack_meta["index"]["hash"],
                    hashlib.sha256(index_raw).hexdigest(),
                    f"{pack_name} pack.toml index hash mismatch",
                )

                index_meta = tomllib.loads(index_raw.decode("utf-8"))
                self.assertEqual(index_meta["hash-format"], "sha256")
                self.assertGreater(len(index_meta["files"]), 0)
                for entry in index_meta["files"]:
                    rel = entry["file"]
                    fpath = os.path.join(pack_dir, rel)
                    self.assertTrue(os.path.isfile(fpath), f"missing indexed file: {rel}")
                    with open(fpath, "rb") as fp:
                        actual_sha = hashlib.sha256(fp.read()).hexdigest()
                    self.assertEqual(entry["hash"], actual_sha, f"hash mismatch for {rel}")

                    if rel.endswith(".pw.toml") and (
                        rel.startswith("resourcepacks/") or rel.startswith("shaderpacks/")
                    ):
                        with open(fpath, "rb") as fp:
                            pw = tomllib.loads(fp.read().decode("utf-8"))
                        self.assertEqual(pw["side"], "client", f"{rel} must have client side")


class TestDataAndInvariants(unittest.TestCase):
    def test_locked_mods_and_catalog_invariants(self):
        data = load_json("data/app-data.json")
        for key in ("mods", "files", "dec", "x", "jar_rules"):
            self.assertIn(key, data)

        mods = data["mods"]
        files = data["files"]
        locked = [
            m["slug"]
            for m in mods
            if (m.get("cat") == "P" and m.get("rolle") == "K") or m.get("pflicht")
        ]
        self.assertGreater(len(locked), 0)
        for slug in locked:
            self.assertIn(slug, files, f"locked mod {slug} missing from files")
            entry = files[slug]
            self.assertGreaterEqual(len(entry), 9)
            self.assertTrue(str(entry[0]).startswith("https://"))
            self.assertRegex(str(entry[2]), r"^[0-9a-f]{40}$")
            self.assertRegex(str(entry[3]), r"^[0-9a-f]{128}$")
            self.assertGreater(int(entry[4]), 0)

    def test_datacheck_ci_passes(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "qa", "datacheck.py"), "--ci"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("# FEHLER: 0", proc.stdout)

    def test_version_predicate_fixtures_schema(self):
        fixtures = load_json("qa/fixtures/version_predicates.json")
        cases = fixtures.get("predicateCases", [])
        self.assertGreaterEqual(len(cases), 25)
        for case in cases:
            self.assertIsInstance(case["name"], str)
            self.assertIsInstance(case["version"], str)
            self.assertIn("predicate", case)
            self.assertIsInstance(case["expected"], bool)


class TestFabricSemverPython(unittest.TestCase):
    def test_predicate_fixtures(self):
        fixtures = load_json("qa/fixtures/version_predicates.json")
        for case in fixtures["predicateCases"]:
            with self.subTest(name=case["name"]):
                self.assertEqual(
                    matches_predicate(case["version"], case["predicate"]),
                    case["expected"],
                    f"version={case['version']!r} predicate={case['predicate']!r}",
                )

    def test_compare_fixtures(self):
        fixtures = load_json("qa/fixtures/version_predicates.json")
        for case in fixtures["compareCases"]:
            with self.subTest(name=case["name"]):
                a = parse_sem_ver(case["a"])
                b = parse_sem_ver(case["b"])
                self.assertIsNotNone(a, f"failed to parse {case['a']!r}")
                self.assertIsNotNone(b, f"failed to parse {case['b']!r}")
                self.assertEqual(compare_sem_ver(a, b), case["expected"])

    def test_normalize_target_version_and_guards(self):
        self.assertEqual(normalize_target_version("mc26.3-0.9.2-fabric"), "0.9.2")
        self.assertEqual(normalize_target_version("fabric-26.3-0.33.0"), "0.33.0")
        self.assertEqual(normalize_target_version("v2.2.3"), "2.2.3")
        self.assertEqual(normalize_target_version("0.166.0+26.3"), "0.166.0+26.3")
        self.assertIsNone(parse_sem_ver(""))
        self.assertIsNone(parse_sem_ver("1.2.3+"))
        self.assertIsNone(parse_sem_ver("01.2.3"))
        self.assertFalse(matches_predicate("26.3", ""))
        self.assertFalse(matches_predicate("26.3", []))
        self.assertTrue(matches_predicate("", "x"))
        self.assertTrue(matches_predicate("", "X"))


class TestCoreModpackGuardAndJijInspection(unittest.TestCase):
    @staticmethod
    def _build_jar(fmj: dict, nested_jars: dict | None = None) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("fabric.mod.json", json.dumps(fmj))
            for path, n_bytes in (nested_jars or {}).items():
                zf.writestr(path, n_bytes)
        return buf.getvalue()

    def test_nested_jij_jar_inspection_flags_incompatible_subjar(self):
        nested_bytes = self._build_jar(
            {
                "schemaVersion": 1,
                "id": "wanderingtraveler_sub",
                "version": "1.6.0",
                "depends": {"minecraft": ">=1.20 <1.20.2"},
            }
        )
        outer_bytes = self._build_jar(
            {
                "schemaVersion": 1,
                "id": "wandering_traveler",
                "version": "1.6.0+fabric",
                "depends": {"fabricloader": ">=0.15.0"},
                "jars": [{"file": "META-INF/monolith/jars/wanderingtraveler-fabric-1.20.1-1.6.0.jar"}],
            },
            {"META-INF/monolith/jars/wanderingtraveler-fabric-1.20.1-1.6.0.jar": nested_bytes},
        )
        sha1 = hashlib.sha1(outer_bytes).hexdigest()
        res = inspect_jar_bytes(outer_bytes, sha1, "1.6.0+fabric", mc_version="26.3")
        self.assertEqual(res["mod_id"], "wandering_traveler")
        self.assertEqual(res["depends"].get("minecraft"), ">=1.20 <1.20.2")
        self.assertEqual(res.get("broken_jij"), "META-INF/monolith/jars/wanderingtraveler-fabric-1.20.1-1.6.0.jar")

        files = {
            "wandering-traveler": [
                "https://cdn.modrinth.com/data/test/wandering-traveler.jar",
                "wandering-traveler.jar",
                sha1,
                "a" * 128,
                len(outer_bytes),
                [],
                "1.6.0+fabric",
                "Wandering Traveler",
                "m",
            ]
        }
        cache = run_inspection(files=files, cache={}, save=False, mc_version="26.3", fetcher=lambda _u, _s: outer_bytes)
        self.assertIn("wandering-traveler", cache)
        self.assertFalse(matches_predicate("26.3", cache["wandering-traveler"]["depends"]["minecraft"]))

    def test_optional_vs_optional_mixin_collision_is_not_held_back(self):
        old_files = {
            "sodium": ["https://cdn.modrinth.com/sodium.jar", "sodium.jar", "1" * 40, "1" * 128, 100, [], "0.9.2", "Sodium", "m"],
            "opt-a": ["https://cdn.modrinth.com/opt-a-1.jar", "opt-a.jar", "2" * 40, "2" * 128, 100, [], "1.0.0", "Opt A", "m"],
            "opt-b": ["https://cdn.modrinth.com/opt-b-1.jar", "opt-b.jar", "3" * 40, "3" * 128, 100, [], "1.0.0", "Opt B", "m"],
        }
        files = {
            **old_files,
            "opt-b": ["https://cdn.modrinth.com/opt-b-2.jar", "opt-b.jar", "4" * 40, "4" * 128, 100, [], "2.0.0", "Opt B", "m"],
        }
        app = {
            "mods": [
                {"slug": "sodium", "name": "Sodium", "cat": "P", "rolle": "K"},
                {"slug": "opt-a", "name": "Opt A", "cat": "V", "rolle": "O"},
                {"slug": "opt-b", "name": "Opt B", "cat": "V", "rolle": "O"},
            ],
            "files": dict(files),
            "dec": {"beziehungen": [], "gruppen": []},
        }
        redirect_hit = ["net/minecraft/client/Camera", "align", "(F)V", "Lnet/minecraft/client/Camera;move(FFF)V", 1]
        index = {
            "_v": INDEX_VERSION,
            "sodium": {"id": "sodium", "disabled_mixins": [], "redirects": [], "overwrites": [], "sha1": "1" * 40},
            "opt-a": {"id": "opta", "disabled_mixins": [], "redirects": [redirect_hit + ["opta/CameraMixin.class"]], "overwrites": [], "sha1": "2" * 40},
            "opt-b": {"id": "optb", "disabled_mixins": [], "redirects": [redirect_hit + ["optb/CameraMixin.class"]], "overwrites": [], "sha1": "4" * 40},
        }
        insp = {
            "sodium": {"sha1": "1" * 40, "mod_id": "sodium", "jar_version": "0.9.2", "depends": {"minecraft": "26.3"}},
            "opt-a": {"sha1": "2" * 40, "mod_id": "opta", "jar_version": "1.0.0", "depends": {"minecraft": "26.3"}},
            "opt-b": {"sha1": "4" * 40, "mod_id": "optb", "jar_version": "2.0.0", "depends": {"minecraft": "26.3"}},
        }
        upd = {"updates": [{"slug": "opt-b", "name": "Opt B", "von": "1.0.0", "auf": "2.0.0", "art": "release"}]}
        held, _, _, _ = guard_updates(files, old_files, app, app, index, insp=insp, upd=upd, proj={"minecraftVersion": "26.3"}, fetch_missing=False)
        self.assertEqual(held, [])
        self.assertEqual(files["opt-b"][6], "2.0.0")

    def test_core_vs_core_mixin_collision_is_held_back(self):
        old_files = {
            "core-a": ["https://cdn.modrinth.com/core-a.jar", "core-a.jar", "1" * 40, "1" * 128, 100, [], "1.0.0", "Core A", "m"],
            "core-b": ["https://cdn.modrinth.com/core-b-1.jar", "core-b.jar", "2" * 40, "2" * 128, 100, [], "1.0.0", "Core B", "m"],
        }
        files = {
            **old_files,
            "core-b": ["https://cdn.modrinth.com/core-b-2.jar", "core-b.jar", "3" * 40, "3" * 128, 100, [], "2.0.0", "Core B", "m"],
        }
        app = {
            "mods": [
                {"slug": "core-a", "name": "Core A", "cat": "P", "rolle": "K"},
                {"slug": "core-b", "name": "Core B", "cat": "P", "rolle": "K"},
            ],
            "files": dict(files),
            "dec": {"beziehungen": [], "gruppen": []},
        }
        ow_hit = ["net/minecraft/world/level/chunk/PalettedContainer", "acquire", "()V"]
        index = {
            "_v": INDEX_VERSION,
            "core-a": {"id": "corea", "disabled_mixins": [], "redirects": [], "overwrites": [ow_hit + ["corea/Mixin.class"]], "sha1": "1" * 40},
            "core-b": {"id": "coreb", "disabled_mixins": [], "redirects": [], "overwrites": [ow_hit + ["coreb/Mixin.class"]], "sha1": "3" * 40},
        }
        insp = {
            "core-a": {"sha1": "1" * 40, "mod_id": "corea", "jar_version": "1.0.0", "depends": {"minecraft": "26.3"}},
            "core-b": {"sha1": "3" * 40, "mod_id": "coreb", "jar_version": "2.0.0", "depends": {"minecraft": "26.3"}},
        }
        upd = {"updates": [{"slug": "core-b", "name": "Core B", "von": "1.0.0", "auf": "2.0.0", "art": "release"}], "verlauf": []}
        held, _, _, _ = guard_updates(files, old_files, app, app, index, insp=insp, upd=upd, proj={"minecraftVersion": "26.3"}, fetch_missing=False)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["slug"], "core-b")
        self.assertEqual(files["core-b"][6], "1.0.0")
        self.assertTrue(any(v["slug"] == "core-b" for v in upd.get("verfuegbar", [])))

    def test_core_vs_core_fabric_mod_json_depends_and_breaks_are_held_back(self):
        # Reverse dependency check: sodium updates to 0.10.0 while iris in CORE requires sodium ~0.9.0
        old_files = {
            "sodium": ["https://cdn.modrinth.com/sodium-092.jar", "sodium.jar", "1" * 40, "1" * 128, 100, [], "mc26.3-0.9.2-fabric", "Sodium", "m"],
            "iris": ["https://cdn.modrinth.com/iris.jar", "iris.jar", "2" * 40, "2" * 128, 100, ["sodium"], "1.11.4+26.3", "Iris", "m"],
        }
        files = {
            **old_files,
            "sodium": ["https://cdn.modrinth.com/sodium-010.jar", "sodium.jar", "9" * 40, "9" * 128, 100, [], "mc26.3-0.10.0-fabric", "Sodium", "m"],
        }
        app = {
            "mods": [
                {"slug": "sodium", "name": "Sodium", "cat": "P", "rolle": "K"},
                {"slug": "iris", "name": "Iris", "cat": "P", "rolle": "K"},
            ],
            "files": dict(files),
            "dec": {"beziehungen": [], "gruppen": []},
        }
        index = {
            "_v": INDEX_VERSION,
            "sodium": {"id": "sodium", "disabled_mixins": [], "redirects": [], "overwrites": [], "sha1": "9" * 40},
            "iris": {"id": "iris", "disabled_mixins": [], "redirects": [], "overwrites": [], "sha1": "2" * 40},
        }
        insp = {
            "sodium": {"sha1": "9" * 40, "mod_id": "sodium", "jar_version": "0.10.0", "depends": {"minecraft": "26.3"}, "breaks": {}},
            "iris": {"sha1": "2" * 40, "mod_id": "iris", "jar_version": "1.11.4", "depends": {"minecraft": "26.3", "sodium": "0.9.x"}, "breaks": {}},
        }
        upd = {"updates": [{"slug": "sodium", "name": "Sodium", "von": "mc26.3-0.9.2-fabric", "auf": "mc26.3-0.10.0-fabric", "art": "release"}], "verlauf": []}
        held, _, _, _ = guard_updates(files, old_files, app, app, index, insp=insp, upd=upd, proj={"minecraftVersion": "26.3"}, fetch_missing=False)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["slug"], "sodium")
        self.assertEqual(files["sodium"][6], "mc26.3-0.9.2-fabric")
        self.assertIn("iris erfordert sodium", held[0]["grund"])

        # Forward breaks check: core mod update adds breaks against another core mod
        files2 = {
            **old_files,
            "sodium": ["https://cdn.modrinth.com/sodium-093.jar", "sodium.jar", "8" * 40, "8" * 128, 100, [], "mc26.3-0.9.3-fabric", "Sodium", "m"],
        }
        app2 = {**app, "files": dict(files2)}
        insp2 = {
            "sodium": {"sha1": "8" * 40, "mod_id": "sodium", "jar_version": "0.9.3", "depends": {"minecraft": "26.3"}, "breaks": {"iris": "<=1.11.4"}},
            "iris": {"sha1": "2" * 40, "mod_id": "iris", "jar_version": "1.11.4", "depends": {"minecraft": "26.3", "sodium": "0.9.x"}, "breaks": {}},
        }
        index2 = {
            "_v": INDEX_VERSION,
            "sodium": {"id": "sodium", "disabled_mixins": [], "redirects": [], "overwrites": [], "sha1": "8" * 40},
            "iris": {"id": "iris", "disabled_mixins": [], "redirects": [], "overwrites": [], "sha1": "2" * 40},
        }
        upd2 = {"updates": [{"slug": "sodium", "name": "Sodium", "von": "mc26.3-0.9.2-fabric", "auf": "mc26.3-0.9.3-fabric", "art": "release"}], "verlauf": []}
        held2, _, _, _ = guard_updates(files2, old_files, app2, app2, index2, insp=insp2, upd=upd2, proj={"minecraftVersion": "26.3"}, fetch_missing=False)
        self.assertEqual(len(held2), 1)
        self.assertEqual(held2[0]["slug"], "sodium")
        self.assertEqual(files2["sodium"][6], "mc26.3-0.9.2-fabric")

    def test_optional_mod_with_broken_mc_version_is_held_back(self):
        old_files = {
            "wandering-traveler": ["https://cdn.modrinth.com/wt-1.jar", "wt.jar", "1" * 40, "1" * 128, 100, [], "1.5.0", "Wandering Traveler", "m"],
        }
        files = {
            "wandering-traveler": ["https://cdn.modrinth.com/wt-2.jar", "wt.jar", "2" * 40, "2" * 128, 100, [], "1.6.0+fabric", "Wandering Traveler", "m"],
        }
        app = {
            "mods": [{"slug": "wandering-traveler", "name": "Wandering Traveler", "cat": "G", "rolle": "O"}],
            "files": dict(files),
            "dec": {"beziehungen": [], "gruppen": []},
        }
        index = {
            "_v": INDEX_VERSION,
            "wandering-traveler": {"id": "wandering_traveler", "disabled_mixins": [], "redirects": [], "overwrites": [], "sha1": "2" * 40},
        }
        insp = {
            "wandering-traveler": {
                "sha1": "2" * 40,
                "mod_id": "wandering_traveler",
                "jar_version": "1.6.0+fabric",
                "depends": {"minecraft": ">=1.20 <1.20.2"},
                "broken_jij": "META-INF/monolith/jars/wanderingtraveler-fabric-1.20.1-1.6.0.jar",
            }
        }
        upd = {
            "updates": [{"slug": "wandering-traveler", "name": "Wandering Traveler", "von": "1.5.0", "auf": "1.6.0+fabric", "art": "release"}],
            "verlauf": [],
            "stand": {"wandering-traveler": {"version": "1.6.0+fabric", "seit": "2026-11-19"}},
        }
        held, _, _, _ = guard_updates(files, old_files, app, app, index, insp=insp, upd=upd, proj={"minecraftVersion": "26.3"}, fetch_missing=False)
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["slug"], "wandering-traveler")
        self.assertEqual(files["wandering-traveler"][6], "1.5.0")
        self.assertEqual(upd["stand"]["wandering-traveler"]["version"], "1.5.0")
        self.assertIn("inkompatibel mit Minecraft 26.3", held[0]["grund"])

    def test_pin_is_empty_in_update_scripts(self):
        with open(os.path.join(ROOT, "scripts", "check-updates.mjs"), encoding="utf-8") as fp:
            mjs_src = fp.read()
        self.assertIn("const PIN = new Set();", mjs_src)
        self.assertFalse(os.path.exists(os.path.join(ROOT, "scripts", "check_updates.py")))

    def test_gitattributes_eol_clean(self):
        proc = subprocess.run(
            ["git", "ls-files", "--eol"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        mismatches = []
        for line in proc.stdout.splitlines():
            if "\t" not in line:
                continue
            meta, path = line.split("\t", 1)
            parts = meta.split()
            i_eol, w_eol = parts[0], parts[1]
            attr = " ".join(parts[2:])
            if i_eol == "i/crlf":
                mismatches.append(f"{path}: index has CRLF ({meta})")
            elif "eol=crlf" in attr and w_eol == "w/lf":
                mismatches.append(f"{path}: eol=crlf file has LF in working tree ({meta})")
            elif "eol=lf" in attr and w_eol == "w/crlf":
                mismatches.append(f"{path}: eol=lf file has CRLF in working tree ({meta})")
        self.assertEqual(mismatches, [], "EOL mismatches found:\n" + "\n".join(mismatches[:20]))

    def test_jar_inspection_all_entries_have_jar_version(self):
        insp = load_json("data/jar-inspection.json")
        self.assertGreater(len(insp), 700)
        missing = [slug for slug, info in insp.items() if info.get("mod_id") and not info.get("jar_version")]
        self.assertEqual(missing, [], f"Entries missing jar_version: {missing[:20]}")

    def test_embed_jar_rules_embeds_mixin_crashes_and_deps(self):
        app_data = load_json("data/app-data.json")
        self.assertIn("mixin_crashes", app_data)
        self.assertIsInstance(app_data["mixin_crashes"], list)
        for pair in app_data["mixin_crashes"]:
            self.assertEqual(len(pair), 2)
            self.assertEqual(pair, sorted(pair))

        synth_app = {}
        synth_files = {
            "mod-a": ["https://cdn.modrinth.com/a.jar", "a.jar", "a" * 40, "a" * 128, 100, ["mod-b"], "1.0.0", "Mod A", "m"],
            "mod-b": ["https://cdn.modrinth.com/b.jar", "b.jar", "b" * 40, "b" * 128, 100, [], "2.0.0", "Mod B", "m"],
        }
        synth_insp = {
            "mod-a": {
                "sha1": "a" * 40,
                "mod_id": "moda",
                "jar_version": "1.0.0",
                "depends": {"minecraft": "26.3", "modb": ">=2.0.0"},
                "breaks": {},
                "conflicts": {},
            },
            "mod-b": {
                "sha1": "b" * 40,
                "mod_id": "modb",
                "jar_version": "2.0.0",
                "depends": {"minecraft": "26.3"},
                "breaks": {},
                "conflicts": {},
            },
        }
        synth_mc = {
            "kollisionen": [
                {"mods": ["mod-b", "mod-a"], "art": "redirect", "stufe": "absturz", "wo": "Test.foo"},
                {"mods": ["ferrite-core", "lithium"], "art": "overwrite", "stufe": "absturz", "wo": "Cooperating"},
            ]
        }
        jr = build_jar_rules(synth_app, synth_insp, synth_files, mc_data=synth_mc)
        self.assertEqual(jr["mod-a"].get("deps"), {"mod-b": ">=2.0.0"})
        self.assertEqual(synth_app.get("mixin_crashes"), [["mod-a", "mod-b"]])

    def test_discover_weekly_filtering_ranking_and_core_compat(self):
        existing_mods = [
            {"slug": "sodium", "name": "Sodium", "cat": "P", "rolle": "K", "pt": "m"},
            {"slug": "xaeros-minimap", "name": "Xaero's Minimap", "cat": "V", "rolle": "O", "pt": "m"},
        ]
        state = {"rejected": ["bad-rejected-mod"], "postponed": {}, "notes": {}}
        raw_candidates = [
            {"slug": "sodium", "name": "Sodium", "pt": "m", "cats": ["fabric", "optimization"], "dl": 900000, "follows": 5000},
            {"slug": "bad-rejected-mod", "name": "Bad Rejected", "pt": "m", "cats": ["fabric", "utility"], "dl": 50000, "follows": 500},
            {"slug": "some-kotlin-api-lib", "name": "Some Kotlin API Library", "pt": "m", "cats": ["fabric", "library"], "dl": 80000, "follows": 400},
            {"slug": "cool-ambient-birds", "name": "Cool Ambient Birds", "pt": "m", "cats": ["fabric", "atmosphere"], "dl": 120000, "follows": 2500, "desc": "Ambient bird sounds and particle effects"},
            {"slug": "cool-ambient-birds-dp", "name": "Cool Ambient Birds", "pt": "d", "cats": ["atmosphere"], "dl": 20000, "follows": 100},
            {"slug": "crisp-gui-pack", "name": "Crisp Dark GUI", "pt": "r", "cats": ["gui"], "dl": 45000, "follows": 900, "desc": "Dark UI resource pack"},
        ]
        self.assertTrue(is_library_only(raw_candidates[2]))
        filtered = filter_candidates(raw_candidates, existing_mods, discovery_state=state)
        filtered_slugs = [c["slug"] for c in filtered]
        self.assertEqual(filtered_slugs, ["cool-ambient-birds", "crisp-gui-pack"])

        cat, sub = suggest_placement(filtered[0])
        self.assertIn(cat, ("V", "G", "B", "P", "T", "S"))
        self.assertTrue(sub)

        ranked = rank_candidates(filtered, limits={"m": 2, "r": 2, "s": 1, "d": 1})
        self.assertEqual(len(ranked["m"]), 1)
        self.assertEqual(ranked["m"][0]["slug"], "cool-ambient-birds")
        self.assertEqual(len(ranked["r"]), 1)

        # Core compatibility check against a candidate JAR that breaks sodium
        bad_jar = self._build_jar(
            {
                "schemaVersion": 1,
                "id": "anti_sodium",
                "version": "1.0.0",
                "depends": {"minecraft": "26.3"},
                "breaks": {"sodium": "*"},
            }
        )
        core_files = {
            "sodium": ["https://cdn.modrinth.com/sodium.jar", "sodium.jar", "1" * 40, "1" * 128, 100, [], "0.9.2", "Sodium", "m"],
        }
        core_insp = {
            "sodium": {"sha1": "1" * 40, "mod_id": "sodium", "jar_version": "0.9.2", "depends": {"minecraft": "26.3"}, "breaks": {}},
        }
        compat = check_core_compatibility(
            {"slug": "anti-sodium", "name": "Anti Sodium", "pt": "m"},
            {"sodium"},
            core_files,
            core_insp,
            mc_version="26.3",
            jar_bytes=bad_jar,
        )
        self.assertFalse(compat["ok"])

        md = render_proposals_markdown("26.3", ranked)
        self.assertIn("Cool Ambient Birds", md)


class Wave1RulesAndQuarantineTests(unittest.TestCase):
    def test_pack_rules_ssot_consistency(self):
        rules = load_json("config/pack-rules.json")
        for key in ("implicit", "oneOf", "depIgnore", "perfSet", "knownModIdAliases"):
            self.assertIn(key, rules)
        self.assertEqual(len(rules["implicit"]), 32)
        self.assertIn("mr_lithosphere", rules["knownModIdAliases"])
        bp = load_build_packwiz()
        self.assertEqual(bp.IMPLICIT, rules["implicit"])
        self.assertEqual(bp.ONE_OF, rules["oneOf"])

    def test_quarantine_recording_helpers(self):
        from scripts.mixin_scan import compute_core_hash, record_quarantine_entries
        from scripts.rpcheck import record_rp_quarantine

        app = {
            "mods": [
                {"slug": "fabric-api", "k": "i"},
                {"slug": "bad-mod", "k": "b"},
                {"slug": "opt-mod", "k": "o"},
            ],
            "files": {
                "fabric-api": ["u1", "fabric-api.jar", "sha_fapi", "", "m", [], "1.0.0"],
                "bad-mod": ["u2", "bad-mod.jar", "sha_bad", "", "m", [], "2.0.0"],
                "opt-mod": ["u3", "opt-mod.jar", "sha_opt", "", "m", [], "3.0.0"],
            },
        }
        core_hash = compute_core_hash(app, app["files"])
        self.assertEqual(len(core_hash), 40)

        quarantine = {}
        record_quarantine_entries(
            quarantine,
            [
                {
                    "slug": "bad-mod",
                    "art": "mc-version",
                    "grund": "JAR inkompatibel",
                    "neu": "2.0.0",
                    "sha1": "sha_bad",
                },
                {
                    "slug": "opt-mod",
                    "art": "jar-manifest",
                    "grund": "Core-Kollision",
                    "neu": "3.0.0",
                    "sha1": "sha_opt",
                },
            ],
            core_hash,
            today="2026-12-01",
        )
        self.assertTrue(quarantine["bad-mod"]["sha_bad"]["intrinsic"])
        self.assertFalse(quarantine["opt-mod"]["sha_opt"]["intrinsic"])
        self.assertEqual(quarantine["opt-mod"]["sha_opt"]["core_hash"], core_hash)

        record_rp_quarantine(
            quarantine,
            "broken-rp",
            "sha_rp",
            "1.2.0",
            "pack.mcmeta fehlt",
            today="2026-12-01",
        )
        self.assertTrue(quarantine["broken-rp"]["sha_rp"]["intrinsic"])
        self.assertEqual(quarantine["broken-rp"]["sha_rp"]["core_hash"], "")

    def test_guard_updates_populates_quarantine(self):
        from scripts.mixin_scan import compute_core_hash

        old_files = {
            "fabric-api": ["u1", "fabric-api.jar", "sha_fapi", "", "m", [], "0.100.0"],
            "test-mod": ["u2", "test-mod-1.0.jar", "sha_old", "", "m", [], "1.0.0"],
        }
        new_files = {
            "fabric-api": ["u1", "fabric-api.jar", "sha_fapi", "", "m", [], "0.100.0"],
            "test-mod": ["u2", "test-mod-2.0.jar", "sha_new", "", "m", [], "2.0.0"],
        }
        old_app = {"mods": [{"slug": "fabric-api", "k": "i"}, {"slug": "test-mod", "k": "b"}], "files": dict(old_files)}
        new_app = {"mods": [{"slug": "fabric-api", "k": "i"}, {"slug": "test-mod", "k": "b"}], "files": dict(new_files)}
        insp = {
            "fabric-api": {"sha1": "sha_fapi", "mod_id": "fabric-api", "depends": {"minecraft": ">=1.21"}},
            "test-mod": {"sha1": "sha_new", "mod_id": "test-mod", "depends": {"minecraft": ">=99.0"}},
        }
        quarantine = {}
        upd = {"stand": {}, "updates": [], "verfuegbar": []}
        guard_updates(
            new_files,
            old_files,
            new_app,
            old_app,
            {},
            insp=insp,
            upd=upd,
            proj={"mc": "1.21.4", "loader_version": "0.16.10"},
            fetch_missing=False,
            quarantine=quarantine,
        )
        self.assertIn("test-mod", quarantine)
        self.assertIn("sha_new", quarantine["test-mod"])
        self.assertTrue(quarantine["test-mod"]["sha_new"]["intrinsic"])
        self.assertEqual(quarantine["test-mod"]["sha_new"]["core_hash"], compute_core_hash(new_app, old_files))

    def test_discover_weekly_3_strike_auto_snooze_and_expiry(self):
        from scripts.discover_weekly import prune_expired_postponed, record_weekly_appearances

        state = {"ignored": {}, "postponed": {}, "seen_counts": {}}
        record_weekly_appearances(state, ["cand-a"], today="2026-12-01")
        self.assertEqual(state["seen_counts"]["cand-a"], 1)
        record_weekly_appearances(state, ["cand-a"], today="2026-12-08")
        self.assertEqual(state["seen_counts"]["cand-a"], 2)
        record_weekly_appearances(state, ["cand-a"], today="2026-12-15")
        self.assertNotIn("cand-a", state["seen_counts"])
        self.assertEqual(state["postponed"]["cand-a"], "2027-01-14")

        cands = [{"slug": "cand-a", "categories": ["optimization"], "downloads": 1000}]
        self.assertEqual(filter_candidates(cands, [], {**state, "_today": "2027-01-13"}), [])
        self.assertEqual(len(filter_candidates(cands, [], {**state, "_today": "2027-01-14"})), 1)
        prune_expired_postponed(state, today="2027-01-14")
        self.assertNotIn("cand-a", state["postponed"])

    def test_sync_weekly_issue_body_builder(self):
        from scripts.sync_weekly_issue import ISSUE_MARKER, ISSUE_TITLE, build_issue_body

        self.assertIn("Mod-Katalog Scout", ISSUE_TITLE)
        body = build_issue_body(
            "# Vorschläge\n\n- Mod A",
            {
                "mc": "26.3",
                "proposals": {
                    "m": [
                        {
                            "slug": "mod-a",
                            "name": "Mod A",
                            "cat": "K",
                            "sub": "Komfort",
                            "version": "1.0.0",
                            "url": "https://modrinth.com/mod/mod-a",
                        }
                    ]
                },
            },
        )
        self.assertIn(ISSUE_MARKER, body)
        self.assertIn("- [ ] **[Mod A](https://modrinth.com/mod/mod-a)** (`mod-a`)", body)


class TestEarlyLoadAndPartnerQuarantine(unittest.TestCase):
    @staticmethod
    def _build_class(this_cls: str, extra_classes=(), mixin_targets=()) -> bytes:
        import struct

        cp = [None]

        def add_utf8(s: str) -> int:
            b = s.encode("utf-8")
            cp.append(b"\x01" + struct.pack(">H", len(b)) + b)
            return len(cp) - 1

        def add_class(name: str) -> int:
            uidx = add_utf8(name)
            cp.append(b"\x07" + struct.pack(">H", uidx))
            return len(cp) - 1

        this_idx = add_class(this_cls)
        super_idx = add_class("java/lang/Object")
        for ec in extra_classes:
            add_class(ec)

        class_attrs = b""
        if mixin_targets:
            rva_name_idx = add_utf8("RuntimeVisibleAnnotations")
            mixin_desc_idx = add_utf8("Lorg/spongepowered/asm/mixin/Mixin;")
            targets_key_idx = add_utf8("targets")
            vals = b"".join(b"s" + struct.pack(">H", add_utf8(t)) for t in mixin_targets)
            anno_body = (
                struct.pack(">HH", mixin_desc_idx, 1)
                + struct.pack(">H", targets_key_idx)
                + b"["
                + struct.pack(">H", len(mixin_targets))
                + vals
            )
            rva_payload = struct.pack(">H", 1) + anno_body
            class_attrs = struct.pack(">HI", rva_name_idx, len(rva_payload)) + rva_payload

        buf = bytearray(b"\xca\xfe\xba\xbe\x00\x00\x00\x41")  # Java 21 class
        buf += struct.pack(">H", len(cp))
        for entry in cp[1:]:
            buf += entry
        buf += struct.pack(">HHHH", 0x0021, this_idx, super_idx, 0)  # access, this, super, 0 ifaces
        buf += struct.pack(">HH", 0, 0)  # 0 fields, 0 methods
        buf += struct.pack(">H", 1 if mixin_targets else 0) + class_attrs
        return bytes(buf)

    def test_early_load_detection_jij_and_partner_quarantine(self):
        early_cls = self._build_class(
            "pkg/EarlyPatch",
            extra_classes=["it/unimi/dsi/fastutil/objects/Object2LongOpenHashMap"],
        )
        sub_buf = io.BytesIO()
        with zipfile.ZipFile(sub_buf, "w", zipfile.ZIP_DEFLATED) as sz:
            sz.writestr(
                "fabric.mod.json",
                json.dumps({"schemaVersion": 1, "id": "sub", "entrypoints": {"libjf:asm": ["pkg.EarlyPatch"]}}),
            )
            sz.writestr("pkg/EarlyPatch.class", early_cls)

        libjf_buf = io.BytesIO()
        with zipfile.ZipFile(libjf_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("fabric.mod.json", json.dumps({"schemaVersion": 1, "id": "libjf"}))
            zf.writestr("META-INF/jars/sub.jar", sub_buf.getvalue())

        async_mixin_cls = self._build_class(
            "pkg/FastUtilMixin",
            mixin_targets=["it.unimi.dsi.fastutil.objects.Object2LongOpenHashMap"],
        )
        async_buf = io.BytesIO()
        with zipfile.ZipFile(async_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "fabric.mod.json",
                json.dumps({"schemaVersion": 1, "id": "async", "mixins": ["async.mixins.json"]}),
            )
            zf.writestr(
                "async.mixins.json",
                json.dumps({"package": "pkg", "mixins": ["FastUtilMixin"]}),
            )
            zf.writestr("pkg/FastUtilMixin.class", async_mixin_cls)

        scan_libjf = scan_jar(libjf_buf.getvalue())
        scan_async = scan_jar(async_buf.getvalue())
        self.assertIn("it/unimi/dsi/fastutil/objects/Object2LongOpenHashMap", scan_libjf["early_loads"])
        self.assertIn("it/unimi/dsi/fastutil/objects/Object2LongOpenHashMap", scan_async["mixin_targets"])

        cols = collisions({"libjf": scan_libjf, "async": scan_async})
        self.assertTrue(any(c["art"] == "early-load" and c["stufe"] == "absturz" for c in cols))

        old_files = {
            "libjf": ["u1", "libjf-1.jar", "1" * 40, "1" * 128, 100, [], "26.3.1", "LibJF", "m"],
            "async": ["u2", "async.jar", "2" * 40, "2" * 128, 100, [], "0.2.5", "Async", "m"],
        }
        new_files = {
            **old_files,
            "libjf": ["u1", "libjf-2.jar", "9" * 40, "9" * 128, 100, [], "26.3.2", "LibJF", "m"],
        }
        app = {
            "mods": [
                {"slug": "libjf", "name": "LibJF", "cat": "P", "rolle": "K"},
                {"slug": "async", "name": "Async", "cat": "P", "rolle": "K"},
            ],
            "files": dict(new_files),
            "dec": {"beziehungen": [], "gruppen": []},
        }
        index = {
            "_v": INDEX_VERSION,
            "libjf": {**scan_libjf, "sha1": "9" * 40},
            "async": {**scan_async, "sha1": "2" * 40},
        }
        insp = {
            "libjf": {"sha1": "9" * 40, "mod_id": "libjf", "jar_version": "26.3.2", "depends": {"minecraft": "26.3"}},
            "async": {"sha1": "2" * 40, "mod_id": "async", "jar_version": "0.2.5", "depends": {"minecraft": "26.3"}},
        }
        quarantine = {}
        upd = {"updates": [{"slug": "libjf", "name": "LibJF", "von": "26.3.1", "auf": "26.3.2", "art": "release"}], "verlauf": []}
        held, _, _, _ = guard_updates(
            new_files,
            old_files,
            app,
            app,
            index,
            insp=insp,
            upd=upd,
            proj={"minecraftVersion": "26.3"},
            fetch_missing=False,
            quarantine=quarantine,
        )
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["slug"], "libjf")
        self.assertEqual(new_files["libjf"][6], "26.3.1")
        q_entry = quarantine["libjf"]["9" * 40]
        self.assertEqual(q_entry["partners"], {"async": "2" * 40})

        # Unrelated core_hash change does NOT invalidate partner-based quarantine
        self.assertTrue(is_quarantine_entry_active(q_entry, new_files, "other_core_hash"))
        # Partner update DOES allow re-checking
        changed_partner_files = {**new_files, "async": ["u2", "async-2.jar", "8" * 40, "8" * 128, 100, [], "0.2.6", "Async", "m"]}
        self.assertFalse(is_quarantine_entry_active(q_entry, changed_partner_files, q_entry["core_hash"]))

    def test_embed_jar_rules_embeds_crash_reasons_and_quarantine_sha1s(self):
        synth_app = {}
        synth_files = {
            "libjf": ["https://cdn.modrinth.com/l.jar", "l.jar", "a" * 40, "a" * 128, 100, [], "26.3.1", "LibJF", "m"],
            "async": ["https://cdn.modrinth.com/a.jar", "a.jar", "b" * 40, "b" * 128, 100, [], "0.2.5", "Async", "m"],
        }
        synth_mc = {
            "kollisionen": [
                {"mods": ["libjf", "async"], "art": "early-load", "stufe": "absturz", "wo": "Object2LongOpenHashMap wird vor Mixin-Init geladen"},
            ]
        }
        synth_q = {
            "libjf": {
                "ABCDEF0123456789ABCDEF0123456789ABCDEF01": {
                    "version": "26.3.2",
                    "reason": "Early FastUtil load",
                }
            }
        }
        build_jar_rules(synth_app, {}, synth_files, mc_data=synth_mc, quarantine_data=synth_q)
        self.assertEqual(
            synth_app["mixin_crash_reasons"]["async|libjf"]["art"],
            "early-load",
        )
        self.assertIn("abcdef0123456789abcdef0123456789abcdef01", synth_app["quarantine_sha1s"])


class GuardEngineTests(unittest.TestCase):
    def test_corrupt_jar_inspection_and_guard_rollback(self):
        from scripts.inspect_jar_deps import inspect_jar_bytes

        res = inspect_jar_bytes(b"not-a-zip-at-all", "b" * 40, "1.2.3", mc_version="26.3", slug="bad-mod")
        self.assertIsNone(res["mod_id"])
        self.assertIn("corrupt", res)
        self.assertIn("beschädigtes JAR/Manifest", res["corrupt"])

        sres = scan_jar(b"not-a-zip-at-all")
        self.assertTrue(sres.get("corrupt"))

        old_files = {"bad-mod": ["u1", "bad-1.jar", "a" * 40, "a" * 128, 100, [], "1.0.0", "BadMod", "m"]}
        new_files = {"bad-mod": ["u2", "bad-2.jar", "b" * 40, "b" * 128, 100, [], "1.2.3", "BadMod", "m"]}
        app = {
            "mods": [{"slug": "bad-mod", "name": "BadMod", "cat": "V", "rolle": "K", "vn": "1.2.3"}],
            "files": dict(new_files),
            "dec": {"beziehungen": [], "gruppen": []},
        }
        index = {"_v": INDEX_VERSION, "bad-mod": {**sres, "sha1": "b" * 40}}
        insp = {"bad-mod": res}
        quarantine = {}
        upd = {"updates": [{"slug": "bad-mod", "name": "BadMod", "von": "1.0.0", "auf": "1.2.3", "art": "release"}], "verlauf": []}
        held, _, _, _ = guard_updates(
            new_files, old_files, app, app, index,
            insp=insp, upd=upd, proj={"minecraftVersion": "26.3"},
            fetch_missing=False, quarantine=quarantine,
        )
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["art"], "corrupt")
        self.assertEqual(new_files["bad-mod"][2], "a" * 40)
        self.assertEqual(app["mods"][0]["vn"], "1.0.0")
        self.assertTrue(quarantine["bad-mod"]["b" * 40]["intrinsic"])

    def test_transient_fetch_failure_rolls_back_without_quarantine(self):
        from scripts.inspect_jar_deps import run_inspection

        cache = {"opt-mod": {"sha1": "a" * 40, "version": "1.0.0", "jar_version": "1.0.0", "mod_id": "opt"}}
        files_in = {"opt-mod": ["https://example.invalid/opt.jar", "opt-2.jar", "b" * 40, "b" * 128, 100, [], "2.0.0", "Opt", "m"]}

        def failing_fetcher(_url, _slug):
            raise TimeoutError("network timeout")

        out_cache = run_inspection(files=files_in, cache=cache, save=False, mc_version="26.3", fetcher=failing_fetcher)
        # Old valid SHA1 in cache must remain untouched
        self.assertEqual(out_cache["opt-mod"]["sha1"], "a" * 40)

        old_files = {"opt-mod": ["u1", "opt-1.jar", "a" * 40, "a" * 128, 100, [], "1.0.0", "Opt", "m"]}
        new_files = dict(files_in)
        app = {
            "mods": [{"slug": "opt-mod", "name": "Opt", "cat": "V", "rolle": "E", "vn": "2.0.0"}],
            "files": dict(new_files),
            "dec": {"beziehungen": [], "gruppen": []},
        }
        quarantine = {}
        upd = {"updates": [{"slug": "opt-mod", "name": "Opt", "von": "1.0.0", "auf": "2.0.0", "art": "release"}], "verlauf": []}
        from unittest import mock
        # Patch update_index so it doesn't hit network, leaving opt-mod missing from index & insp
        with mock.patch("scripts.mixin_scan.update_index", side_effect=lambda f, ix: ix):
            held, _, _, _ = guard_updates(
                new_files, old_files, app, app, {"_v": INDEX_VERSION},
                insp=out_cache, upd=upd, proj={"minecraftVersion": "26.3"},
                fetch_missing=True, quarantine=quarantine,
            )
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["art"], "transient-fetch")
        self.assertEqual(new_files["opt-mod"][2], "a" * 40)
        self.assertEqual(app["mods"][0]["vn"], "1.0.0")
        self.assertEqual(quarantine, {})

    def test_fabricloader_version_mismatch_is_held_back(self):
        old_files = {"loader-mod": ["u1", "lm-1.jar", "a" * 40, "a" * 128, 100, [], "1.0.0", "LoaderMod", "m"]}
        new_files = {"loader-mod": ["u2", "lm-2.jar", "b" * 40, "b" * 128, 100, [], "2.0.0", "LoaderMod", "m"]}
        app = {
            "mods": [{"slug": "loader-mod", "name": "LoaderMod", "cat": "V", "rolle": "E", "vn": "2.0.0"}],
            "files": dict(new_files),
            "dec": {"beziehungen": [], "gruppen": []},
        }
        insp = {
            "loader-mod": {
                "sha1": "b" * 40,
                "mod_id": "loader-mod",
                "jar_version": "2.0.0",
                "depends": {"minecraft": "26.3", "fabricloader": ">=0.20.0"},
            }
        }
        quarantine = {}
        held, _, _, _ = guard_updates(
            new_files, old_files, app, app, {"_v": INDEX_VERSION},
            insp=insp, upd={"updates": [], "verlauf": []},
            proj={"minecraftVersion": "26.3", "loaderVersion": "0.19.5"},
            fetch_missing=False, quarantine=quarantine,
        )
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["art"], "loader-version")
        self.assertEqual(new_files["loader-mod"][2], "a" * 40)
        self.assertTrue(quarantine["loader-mod"]["b" * 40]["intrinsic"])

    def test_optional_vs_core_ext_and_plus_preset_guard(self):
        # 1. Optional mod colliding with CORE_EXT (sodium)
        old_files = {
            "sodium": ["u0", "sodium.jar", "0" * 40, "0" * 128, 100, [], "0.10.0", "Sodium", "m"],
            "opt-ext": ["u1", "opt-1.jar", "1" * 40, "1" * 128, 100, [], "1.0.0", "OptExt", "m"],
        }
        new_files = {
            **old_files,
            "opt-ext": ["u2", "opt-2.jar", "2" * 40, "2" * 128, 100, [], "2.0.0", "OptExt", "m"],
        }
        app = {
            "mods": [
                {"slug": "sodium", "name": "Sodium", "cat": "P", "rolle": "E"},
                {"slug": "opt-ext", "name": "OptExt", "cat": "V", "rolle": "E", "vn": "2.0.0"},
            ],
            "files": dict(new_files),
            "dec": {"beziehungen": [], "gruppen": []},
        }
        insp = {
            "sodium": {"sha1": "0" * 40, "mod_id": "sodium", "jar_version": "0.10.0", "depends": {"minecraft": "26.3"}},
            "opt-ext": {
                "sha1": "2" * 40, "mod_id": "opt-ext", "jar_version": "2.0.0",
                "depends": {"minecraft": "26.3"}, "breaks": {"sodium": "*"},
            },
        }
        held, _, _, _ = guard_updates(
            new_files, old_files, app, app, {"_v": INDEX_VERSION},
            insp=insp, upd={"updates": [], "verlauf": []},
            proj={"minecraftVersion": "26.3"}, fetch_missing=False, quarantine={},
        )
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0]["art"], "core-compat")
        self.assertEqual(held[0]["partner"], ["sodium"])
        self.assertEqual(new_files["opt-ext"][2], "1" * 40)

        # 2. Vanilla Plus K-mod colliding with another Vanilla Plus K-mod via Mixin Overwrite
        old_plus = {
            "plus-a": ["ua", "pa.jar", "a" * 40, "a" * 128, 100, [], "1.0.0", "PlusA", "m"],
            "plus-b": ["ub", "pb-1.jar", "b" * 40, "b" * 128, 100, [], "1.0.0", "PlusB", "m"],
        }
        new_plus = {
            **old_plus,
            "plus-b": ["ub2", "pb-2.jar", "c" * 40, "c" * 128, 100, [], "2.0.0", "PlusB", "m"],
        }
        app_plus = {
            "mods": [
                {"slug": "plus-a", "name": "PlusA", "cat": "G", "rolle": "K"},
                {"slug": "plus-b", "name": "PlusB", "cat": "G", "rolle": "K", "vn": "2.0.0"},
            ],
            "files": dict(new_plus),
            "dec": {"beziehungen": [], "gruppen": []},
        }
        index_plus = {
            "_v": INDEX_VERSION,
            "plus-a": {"sha1": "a" * 40, "overwrites": [["net/minecraft/Foo", "bar", "()V", "a/M.class"]], "redirects": []},
            "plus-b": {"sha1": "c" * 40, "overwrites": [["net/minecraft/Foo", "bar", "()V", "b/M.class"]], "redirects": []},
        }
        held2, _, _, _ = guard_updates(
            new_plus, old_plus, app_plus, app_plus, index_plus,
            insp={}, upd={"updates": [], "verlauf": []},
            proj={"minecraftVersion": "26.3"}, fetch_missing=False, quarantine={},
        )
        self.assertEqual(len(held2), 1)
        self.assertEqual(held2[0]["slug"], "plus-b")
        self.assertEqual(held2[0]["art"], "preset-compat")
        self.assertEqual(held2[0]["partner"], ["plus-a"])
        self.assertEqual(new_plus["plus-b"][2], "b" * 40)

    def test_rpcheck_rollback_and_quarantine_preservation(self):
        from scripts.rpcheck import evaluate_rp_updates, parse_fmt

        def make_rp_zip(pack_format):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("pack.mcmeta", json.dumps({"pack": {"pack_format": pack_format, "description": "test"}}))
            return buf.getvalue()

        old_files = {
            "rp-bad": ["u1", "rp-1.zip", "1" * 40, "1" * 128, 100, [], "1.0.0", "RPBad", "r"],
            "rp-ok": ["u2", "rp-ok.zip", "2" * 40, "2" * 128, 100, [], "1.0.0", "RPOk", "r"],
        }
        files = {
            "rp-bad": ["u1b", "rp-2.zip", "9" * 40, "9" * 128, 100, [], "2.0.0", "RPBad", "r"],
            "rp-ok": ["u2", "rp-ok.zip", "2" * 40, "2" * 128, 100, [], "1.0.0", "RPOk", "r"],
        }
        old_rp = {
            "rp-bad": {"sha1": "1" * 40, "ok": True, "grund": ""},
        }
        app = {
            "mods": [
                {"slug": "rp-bad", "name": "RPBad", "vn": "2.0.0"},
                {"slug": "rp-ok", "name": "RPOk", "vn": "1.0.0"},
            ],
            "files": dict(files),
        }
        quarantine = {
            "rp-ok": {"deadbeef" * 5: {"version": "0.9.0", "reason": "old bad", "intrinsic": True}},
        }
        upd = {
            "updates": [{"slug": "rp-bad", "name": "RPBad", "von": "1.0.0", "auf": "2.0.0", "art": "release"}],
            "verlauf": [],
        }

        def fetcher(_url, slug):
            if slug == "rp-bad":
                return make_rp_zip(15)  # incompatible with 97.1
            return make_rp_zip(97.1)

        out, rolled = evaluate_rp_updates(
            files, old_files, old_rp, app, quarantine, parse_fmt("97.1"), "26.3",
            upd=upd, fetcher=fetcher,
        )
        self.assertEqual(rolled, ["rp-bad"])
        self.assertEqual(files["rp-bad"][2], "1" * 40)
        self.assertEqual(app["mods"][0]["vn"], "1.0.0")
        self.assertEqual(out["rp-bad"]["sha1"], "1" * 40)
        self.assertTrue(out["rp-bad"]["ok"])
        self.assertIn("9" * 40, quarantine["rp-bad"])
        # Unchanged rp-ok passing ok=True must NOT wipe its existing quarantine entry
        self.assertIn("deadbeef" * 5, quarantine["rp-ok"])

    def test_build_packwiz_filters_rpbad_and_basisfehlt(self):
        import scripts.build_packwiz as bp

        orig_app = bp.APP_DATA
        try:
            bp.APP_DATA = {
                "x": {
                    "rpbad": ["rp-test-bad"],
                    "basisfehlt": {"addon-missing-base": ["base-pack"]},
                }
            }
            orig_m = bp.M
            orig_f = bp.F
            bp.M = list(orig_m) + [
                {"slug": "rp-test-bad", "name": "RPBad", "cat": "V", "rolle": "K", "ampel": "G", "pt": "r"},
                {"slug": "addon-missing-base", "name": "Addon", "cat": "G", "rolle": "K", "ampel": "G", "pt": "r"},
            ]
            bp.F = dict(orig_f)
            bp.F["rp-test-bad"] = ["u", "f.zip", "1" * 40, "1" * 128, 10, [], "1.0", "RPBad", "r"]
            bp.F["addon-missing-base"] = ["u", "a.zip", "2" * 40, "2" * 128, 10, [], "1.0", "Addon", "r"]
            sel = bp.selection(True)
            self.assertNotIn("rp-test-bad", sel)
            self.assertNotIn("addon-missing-base", sel)
        finally:
            bp.APP_DATA = orig_app
            bp.M = orig_m
            bp.F = orig_f


if __name__ == "__main__":
    unittest.main()
