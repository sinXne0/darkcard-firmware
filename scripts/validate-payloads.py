#!/usr/bin/env python3
"""Validate PR-contributed payloads and generate the OTA payload index.

Usage:
    python3 scripts/validate-payloads.py
    python3 scripts/validate-payloads.py --write-index
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD_DIR = ROOT / "payloads"
INDEX = PAYLOAD_DIR / "index.json"
RAW_BASE = (
    "https://raw.githubusercontent.com/sinXne0/darkcard-firmware/main/payloads"
)
REQUIRED = ("id", "name", "version", "author", "description", "entry")
CATEGORIES = ("recon", "wireless", "ethernet", "bluetooth", "pentest",
              "utility", "terminal")
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")
FORBIDDEN_CALLS = {"eval", "exec", "__import__", "compile"}
FORBIDDEN_MODULES = {"subprocess", "pty", "ctypes"}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_source(path: Path) -> None:
    tree = ast.parse(path.read_text(), filename=str(path))
    has_run = False
    has_title = False
    for node in tree.body:
        if isinstance(node, (ast.While, ast.For)):
            raise ValueError(f"{path.name}: top-level loops are not allowed")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in FORBIDDEN_CALLS:
                raise ValueError(f"{path.name}: forbidden call {node.func.id}()")
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in FORBIDDEN_MODULES:
                    raise ValueError(f"{path.name}: forbidden import {alias.name}")
        if isinstance(node, ast.ImportFrom) and node.module:
            if node.module.split(".")[0] in FORBIDDEN_MODULES:
                raise ValueError(f"{path.name}: forbidden import {node.module}")
        if isinstance(node, ast.FunctionDef) and node.name == "run":
            has_run = True
            if not node.args.args:
                raise ValueError(f"{path.name}: run() must accept api")
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "TITLE":
                    has_title = True
    if not has_run:
        raise ValueError(f"{path.name}: must define run(api)")
    if not has_title:
        raise ValueError(f"{path.name}: must define TITLE")


class PayloadDidNotStop(Exception):
    pass


class SmokeAPI:
    """Record-only payload API used to prove run() starts and returns."""

    def __init__(self) -> None:
        self.frames = 0
        self._keys = iter(("esc", "ok", "esc"))

    def _tick(self) -> None:
        self.frames += 1
        if self.frames > 40:
            raise PayloadDidNotStop("run() did not return after 40 frames")

    def screen(self, title, lines, footer="") -> None:
        self._tick()

    def message(self, lines, seconds=3.0) -> None:
        self._tick()

    def read_key(self, timeout=0.15):
        self._tick()
        return next(self._keys, "esc")

    def log(self, text) -> None:
        self._tick()

    def terminal(self, name: str = "main", prefill: str = "") -> None:
        # Never start a real shell during validation.
        self._tick()


def smoke_test(folder: Path, manifest: dict) -> None:
    """Import a payload and exercise run(api) with a harmless fake API."""
    entry = folder / manifest["entry"]
    module_name = f"_darkcard_smoke_{manifest['id'].replace('-', '_')}"
    spec = importlib.util.spec_from_file_location(module_name, entry)
    if spec is None or spec.loader is None:
        raise ValueError("cannot load payload module")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not isinstance(getattr(module, "TITLE", None), str):
        raise ValueError("TITLE must be a string")
    if not callable(getattr(module, "run", None)):
        raise ValueError("run(api) is not callable")

    api = SmokeAPI()
    try:
        module.run(api)
    except PayloadDidNotStop as exc:
        raise ValueError(str(exc)) from None
    except Exception as exc:
        raise ValueError(f"run() crashed: {type(exc).__name__}: {exc}") from None
    if api.frames == 0:
        raise ValueError("run() produced no screen output")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write-index", action="store_true")
    args = parser.parse_args()

    if not PAYLOAD_DIR.exists():
        raise SystemExit("payloads/ directory missing")

    entries = []
    manifests = sorted(
        (path for path in PAYLOAD_DIR.rglob("payload.json")
         if "__pycache__" not in path.parts and not path.name.startswith(".")),
        key=lambda path: path.relative_to(PAYLOAD_DIR).as_posix(),
    )
    for manifest_path in manifests:
        folder = manifest_path.parent
        manifest = json.loads(manifest_path.read_text())
        for field in REQUIRED:
            if field not in manifest:
                raise SystemExit(f"{folder.name}: missing {field}")
        if manifest["id"] != folder.name:
            raise SystemExit(f"{folder.name}: id must match directory name")
        if not SEMVER.match(str(manifest["version"])):
            raise SystemExit(f"{folder.name}: version must be X.Y.Z")
        source_path = folder.relative_to(PAYLOAD_DIR).as_posix()
        category = str(manifest.get("category", folder.parent.name))
        if category not in CATEGORIES:
            raise SystemExit(f"{folder.name}: invalid category {category}")
        entry_path = folder / manifest["entry"]
        if not entry_path.is_file():
            raise SystemExit(f"{folder.name}: entry {manifest['entry']} missing")
        if entry_path.suffix != ".py":
            raise SystemExit(f"{folder.name}: entry must be a .py file")
        try:
            check_source(entry_path)
            smoke_test(folder, manifest)
        except ValueError as exc:
            raise SystemExit(f"{folder.name}: {exc}")
        print(f"ok  {manifest['id']} smoke test")

        files = {}
        for path in sorted(folder.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts:
                # Keys stay relative to the payload directory: install()
                # creates LOCAL_ROOT/<id>/ before extracting the files.
                relative = path.relative_to(folder).as_posix()
                files[relative] = {
                    "url": f"{RAW_BASE}/{source_path}/{relative}",
                    "sha256": sha256(path),
                }
        entries.append({
            "id": manifest["id"],
            "name": manifest["name"],
            "version": manifest["version"],
            "author": manifest["author"],
            "description": manifest["description"],
            "category": category,
            "path": source_path,
            "entry": manifest["entry"],
            "files": files,
        })
        print(f"ok  {manifest['id']} {category} {manifest['version']}")

    index = {"schema": 1, "payloads": entries}
    if args.write_index:
        INDEX.write_text(json.dumps(index, indent=2) + "\n")
        print(f"wrote {INDEX.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
