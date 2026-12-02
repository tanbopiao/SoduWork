"""Reject new mypy diagnostics relative to a Git revision."""

import json
import os
import subprocess
import sys
import tarfile
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from tempfile import TemporaryDirectory

from .check_changed_lint import changed_files, git


def diagnostics(directory):
    result = subprocess.run(
        [sys.executable, "-m", "mypy", "--output", "json", "--cache-dir", os.devnull, "app"],
        cwd=directory, stdout=subprocess.PIPE, encoding="utf-8",
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    if result.returncode not in (0, 1):
        raise subprocess.CalledProcessError(result.returncode, result.args)
    items = [
        item for line in result.stdout.splitlines() if line
        if (item := json.loads(line))["severity"] == "error"
    ]
    if result.returncode == 1 and not items:
        raise RuntimeError("mypy reported failure without JSON diagnostics")
    return items


def normalized(path):
    return Path(path).as_posix()


def signature(item, path, line):
    return (path, line, item["column"], item["code"], item["message"])


def add_source_mapping(previous, old_path, new_path, before, after):
    if old_path is None:
        return
    for old, new, length in SequenceMatcher(
        None, before.splitlines(), after.splitlines(), autojunk=False,
    ).get_matching_blocks():
        for offset in range(1, length + 1):
            previous[new_path, new + offset] = (old_path, old + offset)


def new_diagnostics(before, after, changes):
    previous = {}
    changed = set()
    for old_path, new_path, old_source, new_source in changes:
        changed.add(new_path)
        add_source_mapping(previous, old_path, new_path, old_source, new_source)
    baseline = Counter(signature(item, normalized(item["file"]), item["line"]) for item in before)
    for item in after:
        path, line = normalized(item["file"]), item["line"]
        key = signature(item, *previous.get((path, line), (path, line)))
        if (path not in changed or (path, line) in previous) and baseline[key]:
            baseline[key] -= 1
        else:
            yield item


def main(base):
    root = Path.cwd()
    repo = Path(os.fsdecode(git("rev-parse", "--show-toplevel").strip()))
    if root != repo / "hub-backend":
        raise ValueError("Run the mypy comparison from hub-backend")
    changes = [
        (old, new, git("show", f"{base}:./{old}") if old else b"", Path(new).read_bytes())
        for old, new in changed_files(base)
    ]
    tracked_changes = git("diff", "--name-only", base, "--", "*.py", "pyproject.toml")
    if not changes and not tracked_changes:
        print("No Hub application or mypy configuration changes")
        return 0

    with TemporaryDirectory(prefix="soduwork-mypy-base-") as folder:
        directory = Path(folder)
        archive = directory / "baseline.tar"
        subprocess.run([
            "git", "archive", "--format=tar", f"--output={archive}", base,
            "hub-backend",
        ], cwd=repo, check=True)
        with tarfile.open(archive) as source:
            source.extractall(directory, filter="data")
        before = diagnostics(directory / "hub-backend")
        after = diagnostics(root)
    added = list(new_diagnostics(before, after, changes))
    for item in added:
        print(f"{item['file']}:{item['line']}:{item['column']}: [{item['code']}] {item['message']}")
    print(f"mypy diagnostics: baseline {len(before)}, current {len(after)}, new {len(added)}")
    return int(bool(added))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage from hub-backend: python -m scripts.check_changed_types <base-revision>")
    sys.exit(main(sys.argv[1]))
