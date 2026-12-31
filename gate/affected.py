#!/usr/bin/env python3
"""Print the ID of every app that the changes from one commit to another can affect, one on each line.

    gate/affected.py <base> [<head>]        head is HEAD unless it is given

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


def main():
    if len(sys.argv) not in (2, 3) or any(arg.startswith("-") or not arg for arg in sys.argv[1:]):
        sys.exit(__doc__)
    base, head = sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else "HEAD"
    changed = git("diff", "--name-only", "--no-renames", "-z", base, head, "--")
    files = git("ls-tree", "-r", "-z", "--name-only", "--full-tree", head)
    for app in affected(changed, files):
        print(app)


if __name__ == "__main__":
    main()
