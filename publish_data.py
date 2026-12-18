#!/usr/bin/env python3
"""Publish a complete fare snapshot to the data branch through GitHub's API."""

import argparse
import json
import os
from pathlib import Path
import subprocess

TREE_BATCH_SIZE = 4 * 1024 * 1024


def api(path, payload=None, method="POST"):
    command = ["gh", "api", path]
    data = None
    if payload is not None:
        command += ["--method", method, "--input", "-"]
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    response = subprocess.run(command, input=data, check=True, stdout=subprocess.PIPE)
    return json.loads(response.stdout)


def create_fares_tree(repo, directory):
    entries, size, base = [], 0, None

    def commit_batch():
        request = {"tree": entries}
        if base:
            request["base_tree"] = base
        return api(f"{repo}/git/trees", request)["sha"]

    for path in sorted(directory.glob("*/*.json")):
        content = path.read_text(encoding="utf-8")
        entry = {"path": path.relative_to(directory).as_posix(), "mode": "100644",
                 "type": "blob", "content": content}
        entry_size = len(json.dumps(entry, ensure_ascii=False).encode("utf-8")) + 2
        if entries and size + entry_size > TREE_BATCH_SIZE:
            base = commit_batch()
            entries, size = [], 0
        entries.append(entry)
        size += entry_size

    if not entries:
        raise SystemExit("No fare files to publish")
    return commit_batch()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory containing the generated operator folders")
    args = parser.parse_args()
    repo = f"repos/{os.environ['GITHUB_REPOSITORY']}"
    ref = f"{repo}/git/ref/heads/data"
    parent = api(ref)["object"]["sha"]
    old_tree = api(f"{repo}/git/commits/{parent}")["tree"]["sha"]
    fares_tree = create_fares_tree(repo, args.directory)
    tree = api(f"{repo}/git/trees", {
        "base_tree": old_tree,
        "tree": [{"path": "fares", "mode": "040000", "type": "tree", "sha": fares_tree}],
    })["sha"]
    if tree == old_tree:
        print("Fare data is up to date")
        return

    commit = api(f"{repo}/git/commits", {
        "message": "Update bus fare data",
        "tree": tree,
        "parents": [parent],
    })["sha"]
    api(f"{repo}/git/refs/heads/data", {"sha": commit, "force": False}, method="PATCH")
    print(f"Published fare data to data at {commit}")


if __name__ == "__main__":
    main()
