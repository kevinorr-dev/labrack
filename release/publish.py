#!/usr/bin/env python3
"""Publish a release of this repository.

    release/publish.py rc
    release/publish.py plan [--candidate <rc-tag>] [--version <vX.Y.Z>]
    release/publish.py production [--candidate <rc-tag>] [--version <vX.Y.Z>] --tree <checkout of the candidate>

`rc` publishes this checkout's commit as the next release candidate, unless a published RC already exists for it.
`plan` resolves and validates the candidate RC and production version. `production` publishes the candidate's commit
checked out in --tree. The archive is built by that tree's own release/archive.py.

A release is made as a draft, gets every asset and is then published, because publishing locks its assets. A run that
failed before that leaves the draft, which the next run of the same tag takes over.
"""
import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from release import github, tags  # noqa: E402


def notes(repository, tag, prerelease):
    if not prerelease:
        return "Production release."
    url = f"https://github.com/{repository}/releases/download/{tag}/labrack"
    return (
        "Release candidate: a testing build of `main`. Don't use it for anything you want to keep.\n\n"
        "To install an app with this testing build:\n\n"
        "```bash\n"
        f'labrack_script=$(curl -fsSL {url}) && bash -c "$labrack_script" labrack up <app>\n'
        "```"
    )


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
              "name": f"{tag} (testing build)" if prerelease else tag,
              "body": notes(api.repository, tag, prerelease)}
    try:
        draft = next((release for release in releases if release["draft"] and release["tag_name"] == tag), None)
        if draft and (draft["target_commitish"] != commit or draft["prerelease"] != prerelease):
            raise ValueError(f"draft {tag} already targets {draft['target_commitish']} with different release inputs: "
                             "run again with the candidate of that commit, or delete the draft")
        if draft is None:
            draft = api.create({**fields, "draft": True})
        attach(api, draft, assets)
        api.update(draft, {"draft": False, "make_latest": "false" if prerelease else "true"})
    except github.Failure as problem:
        if "HTTP 403" in str(problem) or "HTTP 404" in str(problem):
            raise github.Failure(
                f"{problem}\nIf {commit} has other files in .github/workflows/ than main, GitHub doesn't let a "
                "workflow's token tag it. Release a commit whose workflows are those of main.") from None
        raise


def candidate(api, builder, tree, commit, target):
    releases = api.releases()
    if tags.rc_for_commit(commit, releases):
        return None
    reserved = [item["tag_name"] for item in releases if item["draft"]
                and (item["target_commitish"] != commit or not item["prerelease"])]
    tag = tags.next_rc(releases, [*api.tags(), *reserved])
    publish(api, releases, tag, commit, builder(tree, tag, target), prerelease=True)
    return tag


def plan(api, candidate_tag, version, branch):
    """Validate branch, candidate RC, and production version before checking out or creating anything."""
    if branch != "refs/heads/main":
        raise ValueError(f"start this workflow on main, not {branch}: only main can deploy the site")
    return tags.plan_production(candidate_tag, version, api.releases(), api.tags())


def production(api, builder, candidate_tag, version, tree, commit, target, branch):
    """`branch` is what the workflow was started on. Only main can deploy the site that has to follow."""
    if branch != "refs/heads/main":
        raise ValueError(f"start this workflow on main, not {branch}: only main can deploy the site")
    releases = api.releases()
    chosen, resolved = tags.plan_production(candidate_tag, version, releases, api.tags())
    target_commit = commit(chosen) if callable(commit) else commit
    publish(api, releases, resolved, target_commit, builder(tree, resolved, target), prerelease=False)
    return resolved


def resolve(tree, ref):
    return subprocess.run(["git", "-C", tree, "rev-parse", "--verify", f"{ref}^{{commit}}"], capture_output=True, text=True,
                          check=True).stdout.strip()


def checked_commit(tree, candidate_tag):
    commit = resolve(tree, "HEAD")
    if resolve(tree, f"refs/tags/{candidate_tag}") != commit:
        raise ValueError("the tested checkout is at a different commit from the candidate tag")
    return commit


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    kinds = parser.add_subparsers(dest="kind", required=True)
    kinds.add_parser("rc")
    planner = kinds.add_parser("plan")
    planner.add_argument("--candidate", default="")
    planner.add_argument("--version", default="")
    full = kinds.add_parser("production")
    full.add_argument("--candidate", default="")
    full.add_argument("--version", default="")
    full.add_argument("--tree", type=Path, required=True)
    args = parser.parse_args()
    try:
        api = github.GitHub(json.loads((ROOT / "ansible/engine.json").read_text())["repository"])
        branch = os.environ.get("GITHUB_REF", "")
        if args.kind == "plan":
            chosen, resolved = plan(api, args.candidate, args.version, branch)
            print(f"candidate={chosen}")
            print(f"version={resolved}")
            return
        with tempfile.TemporaryDirectory() as target:
            if args.kind == "rc":
                tag = candidate(api, build, ROOT, resolve(ROOT, "HEAD"), Path(target))
                if tag is None:
                    print("already published")
                    return
            else:
                tree = args.tree.resolve()
                tag = production(api, build, args.candidate, args.version, tree,
                                 lambda chosen: checked_commit(tree, chosen), Path(target), branch)
    except (ValueError, OSError, github.Failure, subprocess.CalledProcessError) as problem:
        sys.exit(f"publish.py: {problem}")
    print(f"published {tag}")


if __name__ == "__main__":
    main()
