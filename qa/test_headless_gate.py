#!/usr/bin/env python3
"""Unit-Tests für scripts/headless_gate.py und die GitHub-Workflows."""
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import headless_gate


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, indent=2)


def _extract_run_blocks(yml_text: str) -> list[str]:
    """Extrahiert alle `run:`-Blöcke (einzeilig & mehrzeilig) aus einer Workflow-YAML."""
    lines = yml_text.splitlines()
    blocks = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = re.match(r"^(\s*)(?:-\s+)?run:\s*(.*)$", line)
        if not m:
            i += 1
            continue
        base_indent = len(m.group(1))
        rest = m.group(2).strip()
        if rest in ("|", "|-", "|+", ">", ">-", ">+"):
            buf = []
            i += 1
            block_indent = None
            while i < len(lines):
                nxt = lines[i]
                if not nxt.strip():
                    buf.append("")
                    i += 1
                    continue
                cur_indent = len(nxt) - len(nxt.lstrip(" "))
                if block_indent is None:
                    if cur_indent <= base_indent:
                        break
                    block_indent = cur_indent
                elif cur_indent < block_indent:
                    break
                buf.append(nxt)
                i += 1
            blocks.append("\n".join(buf))
        else:
            blocks.append(rest)
            i += 1
    return blocks


class TestHeadlessGate(unittest.TestCase):
    def test_cleanup_removes_temp_and_preserves_config_files(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            (repo / "options.txt").write_text("fullscreen:false\n", encoding="utf-8", newline="\n")
            _write_json(repo / "config" / "project.json", {"minecraftVersion": "26.3"})
            _write_json(repo / "config" / "pack-rules.json", {"perfSet": []})
            _write_json(repo / "config" / "sodium-options.json", {"advanced": {}})
            (repo / "config" / "punchy_moves").mkdir(parents=True)
            (repo / "config" / "punchy_moves" / "tutorial_seen_v1").write_text("seen\n", encoding="utf-8", newline="\n")
            (repo / "HeadlessMC").mkdir(parents=True)
            (repo / "HeadlessMC" / "hmc.log").write_text("log\n", encoding="utf-8", newline="\n")

            rc = headless_gate.cmd_cleanup(repo)
            self.assertEqual(rc, 0)
            self.assertFalse((repo / "options.txt").exists())
            self.assertFalse((repo / "HeadlessMC").exists())
            self.assertFalse((repo / "config" / "sodium-options.json").exists())
            self.assertFalse((repo / "config" / "punchy_moves").exists())
            self.assertTrue((repo / "config" / "project.json").exists())
            self.assertTrue((repo / "config" / "pack-rules.json").exists())

    def test_check_needed_filters_excluded_and_non_plus(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_json(repo / "config" / "project.json", {"minecraftVersion": "26.3"})
            _write_json(repo / "config" / "pack-rules.json", {"perfSet": ["lithium"]})
            _write_json(
                repo / "data" / "mods.json",
                [
                    {"slug": "lithium", "cat": "P", "rolle": "K", "pflicht": True, "pt": "m"},
                    {"slug": "voxy", "cat": "G", "rolle": "K", "pt": "m"},
                    {"slug": "optional-mod", "cat": "G", "rolle": "O", "pt": "m"},
                ],
            )
            new_files = {
                "lithium": ["https://u/lithium.jar", "lithium.jar", "sha_new", "", 100, [], "1.1", "Lithium", "m"],
                "voxy": ["https://u/voxy.jar", "voxy.jar", "sha_voxy_new", "", 100, [], "1.1", "Voxy", "m"],
                "optional-mod": ["https://u/opt.jar", "opt.jar", "sha_opt_new", "", 100, [], "1.1", "Opt", "m"],
            }
            old_files = {
                "lithium": ["https://u/lithium.jar", "lithium.jar", "sha_old", "", 100, [], "1.0", "Lithium", "m"],
                "voxy": ["https://u/voxy.jar", "voxy.jar", "sha_voxy_old", "", 100, [], "1.0", "Voxy", "m"],
                "optional-mod": ["https://u/opt.jar", "opt.jar", "sha_opt_old", "", 100, [], "1.0", "Opt", "m"],
            }
            _write_json(repo / "data" / "files.json", new_files)
            gh_out = repo / "gh_out.txt"

            with mock.patch.object(headless_gate, "_git_show_json", return_value=old_files), \
                 mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_out)}):
                rc = headless_gate.cmd_check_needed(repo)

            self.assertEqual(rc, 0)
            out_text = gh_out.read_text(encoding="utf-8")
            self.assertIn("needed=true\n", out_text)
            self.assertIn("changed_count=1\n", out_text)
            self.assertIn("mc_version=26.3\n", out_text)
            state = json.loads((repo / "run" / "headless-gate-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["changed_plus_slugs"], ["lithium"])

            # Nur ausgeschlossene Mod geändert -> needed=false
            old_files_only_voxy = dict(new_files)
            old_files_only_voxy["voxy"] = old_files["voxy"]
            gh_out2 = repo / "gh_out2.txt"
            with mock.patch.object(headless_gate, "_git_show_json", return_value=old_files_only_voxy), \
                 mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_out2)}):
                rc2 = headless_gate.cmd_check_needed(repo)
            self.assertEqual(rc2, 0)
            self.assertIn("needed=false\n", gh_out2.read_text(encoding="utf-8"))

    def test_recover_transient_error_no_quarantine(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_json(repo / "run" / "headless-gate-state.json", {"changed_plus_slugs": ["mod-a", "mod-b"]})
            gh_out = repo / "gh_out.txt"
            gh_sum = repo / "gh_sum.md"

            with mock.patch.object(headless_gate, "_do_rollback") as m_rb, \
                 mock.patch.object(headless_gate, "_rebuild_catalog") as m_build, \
                 mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_out), "GITHUB_STEP_SUMMARY": str(gh_sum)}):
                rc = headless_gate.cmd_recover(repo, prep_code=75, gate_outcome="skipped")

            self.assertEqual(rc, 0)
            m_rb.assert_called_once()
            self.assertEqual(set(m_rb.call_args.args[0].keys()), {"mod-a", "mod-b"})
            self.assertEqual(m_rb.call_args.kwargs["quarantine_mode"], "none")
            m_build.assert_called_once_with(repo)
            self.assertIn("retest=false\n", gh_out.read_text(encoding="utf-8"))

    def test_recover_single_mod_crash_quarantines(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_json(repo / "run" / "headless-gate-state.json", {"changed_plus_slugs": ["mod-a"]})
            _write_json(repo / "data" / "files.json", {"mod-a": ["https://u/a.jar", "mod-a.jar", "sha", "", 10, [], "1.0", "A", "m"]})
            (repo / "run" / "crash-reports").mkdir(parents=True)
            (repo / "run" / "crash-reports" / "crash-1.txt").write_text("---- Minecraft Crash Report ----\n", encoding="utf-8")
            gh_out = repo / "gh_out.txt"

            with mock.patch.object(headless_gate, "_do_rollback") as m_rb, \
                 mock.patch.object(headless_gate, "_rebuild_catalog") as m_build, \
                 mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_out)}):
                rc = headless_gate.cmd_recover(repo, prep_code=0, gate_outcome="failure")

            self.assertEqual(rc, 0)
            m_rb.assert_called_once()
            self.assertEqual(list(m_rb.call_args.args[0].keys()), ["mod-a"])
            self.assertEqual(m_rb.call_args.kwargs["quarantine_mode"], "runtime")
            m_build.assert_called_once_with(repo)
            self.assertIn("retest=false\n", gh_out.read_text(encoding="utf-8"))

    def test_recover_multi_mod_crash_isolates_culprit_and_retests(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_json(repo / "run" / "headless-gate-state.json", {"changed_plus_slugs": ["mod-a", "mod-b"]})
            _write_json(
                repo / "data" / "files.json",
                {
                    "mod-a": ["https://u/a.jar", "mod-a.jar", "sha_a", "", 10, [], "1.0", "A", "m"],
                    "mod-b": ["https://u/b.jar", "mod-b.jar", "sha_b", "", 10, [], "1.0", "B", "m"],
                },
            )
            _write_json(repo / "data" / "jar-inspection.json", {"mod-a": {"mod_id": "moda_unique_id"}, "mod-b": {"mod_id": "modb_unique_id"}})
            (repo / "run" / "logs").mkdir(parents=True)
            (repo / "run" / "logs" / "latest.log").write_text(
                "[main/ERROR]: MixinApplyError from mod moda_unique_id\n",
                encoding="utf-8",
            )
            gh_out = repo / "gh_out.txt"

            with mock.patch.object(headless_gate, "_do_rollback") as m_rb, \
                 mock.patch.object(headless_gate, "_rebuild_catalog") as m_build, \
                 mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_out)}):
                rc = headless_gate.cmd_recover(repo, prep_code=0, gate_outcome="failure")

            self.assertEqual(rc, 0)
            m_rb.assert_called_once()
            self.assertEqual(list(m_rb.call_args.args[0].keys()), ["mod-a"])
            self.assertEqual(m_rb.call_args.kwargs["quarantine_mode"], "runtime")
            m_build.assert_called_once_with(repo)
            self.assertIn("retest=true\n", gh_out.read_text(encoding="utf-8"))
            state = json.loads((repo / "run" / "headless-gate-state.json").read_text(encoding="utf-8"))
            self.assertEqual(state["remaining_slugs"], ["mod-b"])

    def test_recover_multi_mod_crash_no_match_rolls_back_without_quarantine(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_json(repo / "run" / "headless-gate-state.json", {"changed_plus_slugs": ["mod-a", "mod-b"]})
            _write_json(
                repo / "data" / "files.json",
                {
                    "mod-a": ["https://u/a.jar", "mod-a.jar", "sha_a", "", 10, [], "1.0", "A", "m"],
                    "mod-b": ["https://u/b.jar", "mod-b.jar", "sha_b", "", 10, [], "1.0", "B", "m"],
                },
            )
            (repo / "run" / "logs").mkdir(parents=True)
            (repo / "run" / "logs" / "latest.log").write_text(
                "[main/ERROR]: Uncaught exception in thread Render thread\n",
                encoding="utf-8",
            )
            gh_out = repo / "gh_out.txt"

            with mock.patch.object(headless_gate, "_do_rollback") as m_rb, \
                 mock.patch.object(headless_gate, "_rebuild_catalog") as m_build, \
                 mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_out)}):
                rc = headless_gate.cmd_recover(repo, prep_code=0, gate_outcome="failure")

            self.assertEqual(rc, 0)
            m_rb.assert_called_once()
            self.assertEqual(set(m_rb.call_args.args[0].keys()), {"mod-a", "mod-b"})
            self.assertEqual(m_rb.call_args.kwargs["quarantine_mode"], "none")
            m_build.assert_called_once_with(repo)
            self.assertIn("retest=false\n", gh_out.read_text(encoding="utf-8"))

    def test_fallback_rollback_uses_remaining_slugs_without_quarantine(self):
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            _write_json(
                repo / "run" / "headless-gate-state.json",
                {"changed_plus_slugs": ["mod-a", "mod-b"], "remaining_slugs": ["mod-b"]},
            )
            with mock.patch.object(headless_gate, "_do_rollback") as m_rb, \
                 mock.patch.object(headless_gate, "_rebuild_catalog") as m_build:
                rc = headless_gate.cmd_fallback_rollback(repo)
            self.assertEqual(rc, 0)
            m_rb.assert_called_once()
            self.assertEqual(list(m_rb.call_args.args[0].keys()), ["mod-b"])
            self.assertEqual(m_rb.call_args.kwargs["quarantine_mode"], "none")
            m_build.assert_called_once_with(repo)

    def test_workflows_valid_and_no_template_injection_in_run(self):
        wf_dir = REPO / ".github" / "workflows"
        yml_files = sorted(wf_dir.glob("*.yml"))
        self.assertGreaterEqual(len(yml_files), 7)

        try:
            import yaml  # type: ignore
        except ImportError:
            yaml = None

        for yml_path in yml_files:
            raw = yml_path.read_bytes()
            self.assertNotIn(b"\r", raw, f"CRLF gefunden in {yml_path.name}")
            text = raw.decode("utf-8")
            self.assertRegex(text, r"(?m)^permissions:\s*\{\s*\}\s*$", f"Top-level permissions: {{}} fehlt in {yml_path.name}")
            self.assertRegex(text, r"(?m)^name:\s*\S+", f"name: fehlt in {yml_path.name}")
            self.assertRegex(text, r"(?m)^jobs:\s*$", f"jobs: fehlt in {yml_path.name}")
            for line_no, line in enumerate(text.splitlines(), 1):
                self.assertFalse(line.startswith("\t"), f"Tab-Einrückung in {yml_path.name}:{line_no}")
            if yaml is not None:
                parsed = yaml.safe_load(text)
                self.assertIsInstance(parsed, dict, f"Ungültiges YAML in {yml_path.name}")
            for block in _extract_run_blocks(text):
                self.assertNotIn("${{", block, f"Verbotene ${{{{ ... }}}}-Interpolation in run:-Block von {yml_path.name}")

    def test_do_rollback_integrates_with_apply_catalog_rollback(self):
        from scripts import mixin_scan

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td)
            old_entry = ["https://u/a-old.jar", "a-1.0.jar", "sha_old", "", 10, [], "1.0", "A", "m"]
            new_entry = ["https://u/a-new.jar", "a-2.0.jar", "sha_new", "", 10, [], "2.0", "A", "m"]
            _write_json(repo / "data" / "files.json", {"mod-a": new_entry})
            _write_json(repo / "quelle" / "files.json", {"mod-a": new_entry})
            _write_json(repo / "data" / "mods.json", [{"slug": "mod-a", "name": "Mod A", "vn": "2.0"}])
            _write_json(repo / "quelle" / "mods.json", [{"slug": "mod-a", "name": "Mod A", "vn": "2.0"}])
            _write_json(
                repo / "data" / "app-data.json",
                {"mods": [{"slug": "mod-a", "name": "Mod A", "vn": "2.0"}], "files": {"mod-a": new_entry}},
            )
            _write_json(repo / "data" / "quarantine.json", {})

            def fake_git_show(rel, repo=None):
                if rel == "data/files.json":
                    return {"mod-a": old_entry}
                return {}

            with mock.patch.object(mixin_scan, "git_show", side_effect=fake_git_show):
                headless_gate._do_rollback({"mod-a": "Crash beim Start"}, repo=repo, quarantine_mode="runtime")

            files = json.loads((repo / "data" / "files.json").read_text(encoding="utf-8"))
            self.assertEqual(files["mod-a"][2], "sha_old")
            mods = json.loads((repo / "quelle" / "mods.json").read_text(encoding="utf-8"))
            self.assertEqual(mods[0]["vn"], "1.0")
            quarantine = json.loads((repo / "data" / "quarantine.json").read_text(encoding="utf-8"))
            self.assertIn("sha_new", quarantine.get("mod-a", {}))
            self.assertFalse(quarantine["mod-a"]["sha_new"]["intrinsic"])


if __name__ == "__main__":
    unittest.main()
