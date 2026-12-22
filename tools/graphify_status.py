"""Check Graphify 0.9.132's AST manifest against this worktree, including local edits."""

import hashlib
import json
from pathlib import Path
import subprocess


root = Path(__file__).resolve().parents[1]
out = root / "graphify-out"


def current():
    if not (out / "graph.json").is_file():
        return False
    manifest = json.loads((out / "manifest.json").read_bytes())
    # Mirror .graphifyignore. Git supplies tracked and non-ignored untracked paths.
    paths = subprocess.check_output(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard",
         "--", "backend", "scripts", "tests", "frontend/src", "frontend/e2e"],
        cwd=root,
    ).decode().split("\0")
    sources = set()
    for path in filter(None, paths):
        file = root / path
        suffixes = (".ts", ".tsx") if path.startswith("frontend/src/") else (
            (".mjs",) if path.startswith("frontend/e2e/") else (".py",)
        )
        if not path.endswith(suffixes) or path.endswith(".d.ts"):
            continue
        if {"node_modules", "__pycache__", "dist", "build", "generated"} & set(Path(path).parts):
            continue
        if file.name.startswith(".env") or any(
            token in file.name for token in (".generated.", "credentials", "secrets")
        ):
            continue
        if file.is_file() and file.resolve().is_relative_to(root):
            sources.add(path)
    return sources == manifest.keys() and all(
        hashlib.md5((root / path).read_bytes(), usedforsecurity=False).hexdigest()
        == manifest[path]["ast_hash"] for path in sources
    )


if __name__ == "__main__":
    try:
        fresh = current()
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError):
        fresh = False
    if not fresh:
        raise SystemExit("Missing or stale graph. Run graphify update . and recheck.")
    print("Graphify current")
