#!/usr/bin/env python3
"""
Opt-in GitHub Issue Sync für wöchentliche Katalog-Vorschläge.
Liest NEUE-VORSCHLAEGE.md / data/weekly-proposals.json und erzeugt oder aktualisiert
ein einzelnes GitHub Issue („Wöchentliche Mod-Vorschläge (Mod-Katalog Scout)“) mit Checkboxen.
Standardmäßig Dry-Run; echte Änderungen nur mit --apply.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)

REPO_DIR = Path(__file__).resolve().parent.parent
MD_PATH = REPO_DIR / "NEUE-VORSCHLAEGE.md"
PROPOSALS_PATH = REPO_DIR / "data" / "weekly-proposals.json"

ISSUE_TITLE = "Wöchentliche Mod-Vorschläge (Mod-Katalog Scout)"
ISSUE_MARKER = "<!-- weekly-scout-digest -->"


def build_issue_body(md_text: str, proposals_data: dict | None = None) -> str:
    """Build GitHub Issue body with marker and checklist checkboxes from weekly proposals."""
    lines = [ISSUE_MARKER, ""]
    if proposals_data and isinstance(proposals_data.get("proposals"), dict):
        mc = proposals_data.get("mc", "")
        lines.append(f"## Checkliste für Minecraft {mc}")
        lines.append("")
        pt_labels = {"m": "Mod", "r": "Resource Pack", "s": "Shader", "d": "Datapack"}
        any_item = False
        for pt in ("m", "r", "s", "d"):
            for item in proposals_data["proposals"].get(pt) or []:
                any_item = True
                slug = item.get("slug", "")
                name = item.get("name") or slug
                cat = item.get("cat") or "V"
                sub = item.get("sub") or ""
                ver = item.get("version") or "–"
                url = item.get("url") or ""
                link = f"[{name}]({url})" if url else name
                lines.append(f"- [ ] **{link}** (`{slug}`) · {pt_labels.get(pt, pt)} `{cat}/{sub}` · `{ver}`")
        if not any_item:
            lines.append("- _Keine neuen Vorschläge._")
        lines.append("")
        lines.append("---")
        lines.append("")
    lines.append(md_text.strip())
    return "\n".join(lines).rstrip() + "\n"


def find_existing_issue(cwd: Path = REPO_DIR) -> int | None:
    """Find open weekly scout issue via gh CLI, or return None."""
    proc = subprocess.run(
        ["gh", "issue", "list", "--state", "open", "--search", f"in:title {ISSUE_TITLE}", "--json", "number,title,body"],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.strip() or "gh issue list failed")
    issues = json.loads(proc.stdout or "[]")
    for iss in issues:
        if iss.get("title") == ISSUE_TITLE or ISSUE_MARKER in (iss.get("body") or ""):
            return int(iss["number"])
    return None


def sync_issue(apply: bool = False, label: str | None = None, cwd: Path = REPO_DIR) -> int:
    if not MD_PATH.exists():
        print(f"Fehler: {MD_PATH} existiert nicht.", file=sys.stderr)
        return 1
    md_text = MD_PATH.read_text(encoding="utf-8")
    proposals_data = None
    if PROPOSALS_PATH.exists():
        try:
            proposals_data = json.loads(PROPOSALS_PATH.read_text(encoding="utf-8"))
        except Exception:
            proposals_data = None

    body = build_issue_body(md_text, proposals_data)

    if not apply:
        print(f"[DRY-RUN] Titel: {ISSUE_TITLE}")
        print(f"[DRY-RUN] Marker: {ISSUE_MARKER}")
        print(f"[DRY-RUN] Checkboxen: {body.count('- [ ] ')}")
        print(f"[DRY-RUN] Länge: {len(body)} Zeichen (mit --apply wird das Issue erstellt/aktualisiert)")
        return 0

    existing = find_existing_issue(cwd=cwd)
    if existing is not None:
        cmd = ["gh", "issue", "edit", str(existing), "--title", ISSUE_TITLE, "--body-file", "-"]
        action = f"aktualisiert (#{existing})"
    else:
        cmd = ["gh", "issue", "create", "--title", ISSUE_TITLE, "--body-file", "-"]
        if label:
            cmd.extend(["--label", label])
        action = "erstellt"

    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        input=body,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        print(f"Fehler beim Synchronisieren: {proc.stderr.strip()}", file=sys.stderr)
        return proc.returncode or 1
    print(f"Issue {action}: {proc.stdout.strip()}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Opt-in GitHub Issue Sync für NEUE-VORSCHLAEGE.md")
    parser.add_argument("--apply", action="store_true", help="Issue tatsächlich über gh CLI erstellen/aktualisieren")
    parser.add_argument("--label", type=str, default=None, help="Optionales Label beim Erstellen setzen")
    args = parser.parse_args()
    return sync_issue(apply=args.apply, label=args.label)


if __name__ == "__main__":
    sys.exit(main())
