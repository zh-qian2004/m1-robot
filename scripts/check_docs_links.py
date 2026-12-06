"""Check local Markdown file links in project documentation and reports."""

from pathlib import Path
import re
import sys
from urllib.parse import unquote


ROOT = Path(__file__).resolve().parents[1]
LINK = re.compile(r"(?<!!)\[[^]]*\]\(([^)]+)\)")
SKIP_PREFIXES = ("http:", "https:", "mailto:", "#", "D:", "/")


def markdown_files() -> list[Path]:
    files = list(ROOT.glob("*.md"))
    for directory in ("audio_service", "dashboard", "vision_service", "deploy/audio-agent-edge"):
        files.extend((ROOT / directory).glob("*.md"))
    for directory in ("docs", "artifacts"):
        files.extend((ROOT / directory).rglob("*.md"))
    return sorted(set(files))


def main() -> int:
    files = markdown_files()
    missing = []
    for source in files:
        content = source.read_text(encoding="utf-8-sig", errors="replace")
        for raw in LINK.findall(content):
            target = raw.strip().strip("<>")
            if target.startswith(SKIP_PREFIXES):
                continue
            path = unquote(target.split("#", 1)[0].split("?", 1)[0])
            if path and not (source.parent / path).exists():
                missing.append((source.relative_to(ROOT).as_posix(), target))
    for source, target in missing:
        print(f"{source}: missing {target}", file=sys.stderr)
    print(f"Checked {len(files)} Markdown files; missing local links: {len(missing)}")
    return 1 if missing else 0


if __name__ == "__main__":
    raise SystemExit(main())
