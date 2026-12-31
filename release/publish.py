#!/usr/bin/env python3
"""Publish a release of this repository.

    release/publish.py rc
    release/publish.py production --version vX.Y.Z --ref <ref> --tree <checkout of the ref>

`rc` publishes this checkout's commit as the next release candidate. `production` publishes the commit that is checked
out in --tree. The archive is built by that tree's own release/archive.py.

A release is made as a draft, gets every asset and is then published, because publishing locks its assets. A run that
failed before that leaves the draft, which the next run of the same tag takes over.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from release import github, tags  # noqa: E402

NOTES = {True: "Release candidate: a testing build of `main`. Don't use it for anything you want to keep.",
         False: "Production release."}


def build(tree, tag, target):
    """The assets of a release of a checkout. Its code gets no token."""
    env = {name: value for name, value in os.environ.items() if name not in ("GH_TOKEN", "GITHUB_TOKEN")}
    subprocess.run([sys.executable, "-B", tree / "release/archive.py", tag, target], env=env, check=True)
    return [target / name for name in (f"labrack-{tag}.tar.gz", "labrack", "SHA256SUMS")]


def attach(api, draft, assets):
    """Keep complete, matching uploads and retry only missing or failed uploads."""
    local = {}
    for path in assets:
        with path.open("rb") as stream:
            local[path.name] = (path, "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest())
    failed = []
    for asset in draft["assets"]:
        name = asset["name"]
        if name not in local:
            raise ValueError(f"draft {draft['tag_name']} has an unexpected asset: {name}")
        if asset["state"] == "starter" and asset["size"] == 0:
            failed.append(asset)
        elif asset["state"] == "uploaded" and asset["digest"] == local[name][1]:
            del local[name]
        else:
            raise ValueError(f"draft {draft['tag_name']} has different contents for {name}")
    for asset in failed:
        api.delete_asset(asset)
    for path, digest in local.values():
        uploaded = api.upload(draft, path)
        if uploaded["state"] != "uploaded" or uploaded["digest"] != digest:
            raise github.Failure(f"GitHub did not confirm the upload of {path.name}")


def publish(api, releases, tag, commit, assets, prerelease):
    """Publish these files as the release of a new tag on a commit."""
    fields = {"tag_name": tag, "target_commitish": commit, "prerelease": prerelease,
              "name": f"{tag} (testing build)" if prerelease else tag, "body": NOTES[prerelease]}
    try:
        draft = next((release for release in releases if release["draft"] and release["tag_name"] == tag), None)
        if draft and (draft["target_commitish"] != commit or draft["prerelease"] != prerelease):
            raise ValueError(f"draft {tag} already targets {draft['target_commitish']} with different release inputs")
        if draft is None:
            draft = api.create({**fields, "draft": True})
        attach(api, draft, assets)
        api.update(draft, {**fields, "draft": False, "make_latest": "false" if prerelease else "true"})
    except github.Failure as problem:
        if "HTTP 403" in str(problem) or "HTTP 404" in str(problem):
            raise github.Failure(
                f"{problem}\nIf {commit} has other files in .github/workflows/ than main, GitHub doesn't let a "
                "workflow's token tag it. Release a commit whose workflows are those of main.") from None
        raise


def candidate(api, builder, tree, commit, target):
    releases = api.releases()
    reserved = [item["tag_name"] for item in releases if item["draft"]
                and (item["target_commitish"] != commit or not item["prerelease"])]
    tag = tags.next_rc(tags.latest_production(api, releases), releases, [*api.tags(), *reserved])
    publish(api, releases, tag, commit, builder(tree, tag, target), prerelease=True)
    return tag


def tested_ref(ref):
    """An exact checkout input. A branch with the same name as an RC tag cannot shadow the tag."""
    if re.fullmatch(r"[0-9a-fA-F]{40}", ref):
        return ref.lower()
    if tags.RC.fullmatch(ref):
        return f"refs/tags/{ref}"
    raise ValueError("give the tested commit (whole ID) or release candidate tag as the ref")


def production(api, builder, version, ref, tree, commit, target, branch):
    """`branch` is what the workflow was started on. Only main can deploy the site that has to follow."""
    if branch != "refs/heads/main":
        raise ValueError(f"start this workflow on main, not {branch}: only main can deploy the site")
    tested_ref(ref)
    releases = api.releases()
    tags.check_production(version, releases, api.tags())
    publish(api, releases, version, commit, builder(tree, version, target), prerelease=False)
    return version


def resolve(tree, ref):
    return subprocess.run(["git", "-C", tree, "rev-parse", "--verify", f"{ref}^{{commit}}"], capture_output=True, text=True,
                          check=True).stdout.strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    kinds = parser.add_subparsers(dest="kind", required=True)
    kinds.add_parser("rc")
    checkout = kinds.add_parser("tested-ref")
    checkout.add_argument("--ref", required=True)
    full = kinds.add_parser("production")
    full.add_argument("--version", required=True)
    full.add_argument("--ref", required=True)
    full.add_argument("--tree", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.kind == "tested-ref":
            print(tested_ref(args.ref))
            return
        api = github.GitHub(json.loads((ROOT / "ansible/engine.json").read_text())["repository"])
        with tempfile.TemporaryDirectory() as target:
            if args.kind == "rc":
                tag = candidate(api, build, ROOT, resolve(ROOT, "HEAD"), Path(target))
            else:
                tree = args.tree.resolve()
                ref = tested_ref(args.ref)
                commit = resolve(tree, "HEAD")
                if resolve(tree, ref) != commit:
                    raise ValueError("the tested checkout is at a different commit from the requested ref")
                tag = production(api, build, args.version, args.ref, tree, commit, Path(target),
                                 os.environ.get("GITHUB_REF", ""))
    except (ValueError, OSError, github.Failure, subprocess.CalledProcessError) as problem:
        sys.exit(f"publish.py: {problem}")
    print(f"published {tag}")


if __name__ == "__main__":
    main()
