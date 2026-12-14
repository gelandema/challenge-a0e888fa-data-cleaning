#!/usr/bin/env python3
"""Static packaging checks: UTF-8 text, limits, frontmatter, paths, no links."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
files = sorted(p for p in ROOT.rglob("*") if p.is_file())
assert len(files) <= 50, f"too many files: {len(files)}"
allowed = {".md", ".py", ".json", ".csv", ".txt"}
total = 0
personal = re.compile(r"(?:[A-Za-z]:[\\/]+Users[\\/]+|/home/|/Users/)", re.I)
for path in files:
    assert not path.is_symlink(), f"symlink: {path}"
    assert path.suffix.lower() in allowed, f"non-text/generated artifact: {path.relative_to(ROOT)}"
    size = path.stat().st_size
    assert size <= 500 * 1024, f"over 500KB: {path.relative_to(ROOT)}"
    total += size
    text = path.read_text(encoding="utf-8")
    assert path == Path(__file__) or not personal.search(text), f"personal absolute path: {path.relative_to(ROOT)}"
assert total <= 2 * 1024 * 1024, f"over 2MB: {total}"
for path in ROOT.rglob("*"):
    assert not path.is_symlink(), f"symlink: {path}"
skill = (ROOT / "SKILL.md").read_text(encoding="utf-8").splitlines()
assert len(skill) <= 180, f"SKILL.md has {len(skill)} lines"
assert skill[0] == "---" and "---" in skill[1:]
end = skill[1:].index("---") + 1
keys = [line.split(":", 1)[0].strip() for line in skill[1:end] if line.strip()]
assert keys == ["name", "description"], keys
assert skill[1].split(":", 1)[1].strip() == "weekly-skill"
command_lines = []
in_shell = False
for line in skill:
    if line.strip() == "```sh":
        in_shell = True
    elif in_shell and line.strip() == "```":
        in_shell = False
    elif in_shell and line.strip() and not line.lstrip().startswith("#"):
        command_lines.append(line)
assert len(command_lines) <= 4, f"normal command count: {len(command_lines)}"
print(f"SUBMISSION CHECK PASS: {len(files)} UTF-8 text files, {total} bytes, SKILL.md {len(skill)} lines, {len(command_lines)} commands, no symlinks/personal paths")
