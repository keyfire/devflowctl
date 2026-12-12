#!/usr/bin/env python
"""Render docs/*.svg into dark/light PNGs for GitHub README embeds."""

from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"

BROWSER_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
]

_DARK_BLOCK = re.compile(r"@media \(prefers-color-scheme: dark\) \{\s*(:root \{.*?\})\s*\}", re.S)
_SIZE = re.compile(r'<svg[^>]*?width="(\d+)"[^>]*?height="(\d+)"')


def find_browser(explicit: str | None) -> str:
    if explicit:
        return explicit
    for candidate in BROWSER_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    found = shutil.which("chrome") or shutil.which("chromium") or shutil.which("google-chrome")
    if found:
        return found
    raise SystemExit("no Chrome/Edge found - pass the path with --chrome")


def force_theme(svg: str, theme: str) -> str:
    dark = _DARK_BLOCK.search(svg)
    if not dark:
        raise SystemExit("the diagram carries no @media (prefers-color-scheme: dark) block")
    if theme == "light":
        return _DARK_BLOCK.sub("", svg)
    return _DARK_BLOCK.sub("", svg).replace("</style>", dark.group(1) + "\n  </style>", 1)


def render(browser: str, svg_path: Path, theme: str) -> Path:
    svg = svg_path.read_text(encoding="utf-8")
    size = _SIZE.search(svg)
    if not size:
        raise SystemExit(f"{svg_path.name}: cannot read width/height")
    width, height = size.group(1), size.group(2)
    out = svg_path.with_suffix(".png")
    with tempfile.TemporaryDirectory() as tmp:
        staged = Path(tmp) / svg_path.name
        staged.write_text(force_theme(svg, theme), encoding="utf-8", newline="")
        subprocess.run(
            [
                browser,
                "--headless=new",
                "--disable-gpu",
                "--force-device-scale-factor=2",
                f"--window-size={width},{height}",
                "--default-background-color=00000000",
                f"--screenshot={out}",
                staged.as_uri(),
            ],
            stdin=subprocess.DEVNULL,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=120,
        )
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--theme", choices=("dark", "light"), default="dark")
    parser.add_argument("--only", help="a single .svg file name in docs/")
    parser.add_argument("--chrome", help="path to Chrome/Chromium/Edge")
    args = parser.parse_args()

    browser = find_browser(args.chrome)
    sources = [DOCS / args.only] if args.only else sorted(
        p for p in DOCS.glob("*.svg") if _DARK_BLOCK.search(p.read_text(encoding="utf-8"))
    )
    if not sources:
        print("nothing to render: no themed SVG found in docs/")
        return 0
    for source in sources:
        out = render(browser, source, args.theme)
        print(f"{source.name} -> {out.name} ({out.stat().st_size // 1024} KB, {args.theme})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
