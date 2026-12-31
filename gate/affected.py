#!/usr/bin/env python3
"""Print the ID of every app that the changes from one commit to another can affect, one on each line.

    gate/affected.py <base> [<head>]        head is HEAD unless it is given
    gate/affected.py <base>..[<head>]       or <base>...[<head>]

A manifest affects its own app. Any other file of a role affects every app of that role. The engine affects every app:
bin/, node/, and all of ansible/ outside roles/. Anything else, such as documentation or gate/, affects none. Apps are
those that head has, so a deleted manifest names no app.
"""
import re
import subprocess
import sys

MANIFEST = re.compile(r"(ansible/roles/[^/]+/[^/]+)/apps/([^/]+)\.yml")
ROLE = re.compile(r"(ansible/roles/[^/]+/[^/]+)/.+", re.DOTALL)
CORE = ("bin/", "node/", "ansible/")


def git(*args):
    done = subprocess.run(["git", *args], capture_output=True, text=True, errors="surrogateescape")
    if done.returncode:
        sys.exit(f"affected.py: git {args[0]}: {done.stderr.strip()}")
    return [path for path in done.stdout.split("\0") if path]


def affected(changed, files):
    """The apps in files, all paths of the new tree, that the changed paths affect."""
    apps = {path: match.groups() for path in files if (match := MANIFEST.fullmatch(path))}
    found = set()
    for path in changed:
        if MANIFEST.fullmatch(path):
            found |= {apps[path][1]} if path in apps else set()
        elif match := ROLE.fullmatch(path):
            found |= {app for role, app in apps.values() if role == match[1]}
        elif path.startswith(CORE):
            found |= {app for _, app in apps.values()}
    return sorted(found)


def parse_range(args):
    if len(args) == 1 and ".." in args[0]:
        sep = "..." if "..." in args[0] else ".."
        base, _, head = args[0].partition(sep)
        if not base:
            sys.exit(__doc__)
        head = head or "HEAD"
        return [f"{base}{sep}{head}"], head
    if len(args) in (1, 2) and not any(".." in arg for arg in args):
        base, head = args[0], args[1] if len(args) == 2 else "HEAD"
        return [base, head], head
    sys.exit(__doc__)


def main():
    args = sys.argv[1:]
    if not args or any(arg.startswith("-") or not arg for arg in args):
        sys.exit(__doc__)
    diff_range, head = parse_range(args)
    changed = git("diff", "--name-only", "--no-renames", "-z", *diff_range, "--")
    files = git("ls-tree", "-r", "-z", "--name-only", "--full-tree", head)
    for app in affected(changed, files):
        print(app)


if __name__ == "__main__":
    main()
