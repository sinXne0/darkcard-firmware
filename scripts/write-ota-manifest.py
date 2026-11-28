#!/usr/bin/env python3
"""Write an OTA manifest from a built release package."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("version")
    parser.add_argument("package")
    parser.add_argument("notes")
    parser.add_argument("--repo", default="sinXne0/darkcard-firmware")
    parser.add_argument("--output", default="ota/manifest.json")
    args = parser.parse_args()

    deb = Path(args.package)
    sha = hashlib.sha256(deb.read_bytes()).hexdigest()
    url = (f"https://github.com/{args.repo}/releases/download/"
           f"v{args.version}/{deb.name}")
    manifest = {
        "schema": 1,
        "version": args.version,
        "package": deb.name,
        "url": url,
        "sha256": sha,
        "notes": args.notes,
    }
    path = Path(args.output)
    if not path.is_absolute():
        path = ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    print(f"{path}: {sha}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
