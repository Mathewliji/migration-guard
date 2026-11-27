"""Build dist/migration-guard.zip, the package uploaded to skill marketplaces (e.g. Agensi).

    python3 tools/build_skill.py

Contains only what an agent needs at run time: SKILL.md, the checker and the reference docs.
"""

import re
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = ["SKILL.md", "scripts/migration_guard.py", "reference/rules.md", "reference/safe-patterns.md"]


def main() -> int:
    skill = (ROOT / "SKILL.md").read_text()
    fm = re.match(r"---\n(.*?)\n---\n", skill, re.DOTALL)
    if not fm or not re.search(r"^name: [a-z0-9-]{1,64}$", fm.group(1), re.MULTILINE) \
            or not re.search(r"^description: .{20,1024}$", fm.group(1), re.MULTILINE):
        print("SKILL.md frontmatter is missing or invalid (name / description)", file=sys.stderr)
        return 1
    out = ROOT / "dist" / "migration-guard.zip"
    out.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in FILES:
            z.write(ROOT / rel, f"migration-guard/{rel}")
    print(f"wrote {out.relative_to(ROOT)} ({out.stat().st_size // 1024} KB, {len(FILES)} files)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
