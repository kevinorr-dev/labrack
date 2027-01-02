#!/usr/bin/env python3
"""Write the catalog site from the newest production release.

    site/generate.py <directory>

It writes index.html and catalog.json from the apps in the newest production release's tag, each with that release's
install command. It needs PyYAML, the releases through `gh`, and the Git tag of that release.
"""
import html
import io
import json
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[1:1] = [str(ROOT), str(ROOT / "ansible/plugins/module_utils")]
from labrack import Failure, manifest  # noqa: E402

from release import github, tags  # noqa: E402

MANIFESTS = "ansible/roles/*/*/apps/*.yml"
PAGE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Labrack catalog</title>
<style>
body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 46rem; margin: 2rem auto; padding: 0 1rem; }}
pre {{ background: #8882; padding: .75rem; white-space: pre-wrap; overflow-wrap: anywhere; }}
</style>
<h1>Labrack catalog</h1>
<p>Self-hosted apps on Proxmox. Run an install command on a Proxmox node.
<a href="https://github.com/{repository}">Source and documentation</a></p>
{notice}
{apps}
</html>
"""


def apps(root):
    """Each app of a checkout, by ID.

    A release's manifests are not validated again: this checkout's rules can be newer than theirs.
    """
    found = []
    for path in sorted(root.glob(MANIFESTS), key=lambda path: path.stem):
        data, role = manifest.load_yaml(path), path.parent.parent
        found.append({"id": path.stem, "name": data["name"], "summary": data["summary"], "homepage": data["homepage"],
                      "category": role.parent.name,
                      "ports": {name: data["settings"][port["setting"]]["default"]
                                for name, port in data["ports"].items()}})
    return found


def apps_of(root, tag):
    """Each app of the release at this tag, read from Git rather than the working tree."""
    ref = f"refs/tags/{tag}"
    git = ["git", "-C", root]
    found = subprocess.run([*git, "show-ref", "--verify", "--quiet", ref])
    if found.returncode == 1:  # a release may have been published after checkout
        shallow = subprocess.run([*git, "rev-parse", "--is-shallow-repository"], capture_output=True, text=True,
                                 check=True).stdout.strip() == "true"
        depth = ["--depth=1"] if shallow else []  # a depth would cut the history of a full clone
        subprocess.run([*git, "fetch", "--no-tags", *depth, "origin", f"{ref}:{ref}"], check=True)
    else:
        found.check_returncode()
    archived = subprocess.run([*git, "archive", "--format=tar", ref, "ansible/roles"],
                              capture_output=True, check=True).stdout
    with tempfile.TemporaryDirectory() as work:
        with tarfile.open(fileobj=io.BytesIO(archived)) as tar:
            tar.extractall(work, filter="data")
        return apps(Path(work))


def command(repository, tag, app):
    url = f"https://github.com/{repository}/releases/download/{tag}/labrack"
    return f'labrack_script=$(curl -fsSL {url}) && bash -c "$labrack_script" labrack up {app}'


def section(app):
    text = {key: html.escape(str(value)) for key, value in app.items() if key != "install"}
    lines = [f'<section id="{text["id"]}">', f'<h2>{text["name"]}</h2>', f'<p>{text["summary"]}</p>',
             f'<p><a href="{text["homepage"]}">Homepage</a> · {text["category"]} · ports: '
             + html.escape(", ".join(f"{name} {port}" for name, port in app["ports"].items())) + "</p>"]
    install = app["install"]
    if install:
        lines.append(f'<p>Release {html.escape(install["tag"])}</p>')
        lines.append(f'<pre><code>{html.escape(install["command"])}</code></pre>')
    return "\n".join([*lines, "</section>"])


def files(repository, releases, read_apps):
    """The content of every file of the site, by name. `read_apps` returns the apps of a release tag."""
    release = tags.newest_production(releases)
    catalog = [dict(app) for app in read_apps(release)] if release else []
    for app in catalog:
        app["install"] = {"tag": release, "command": command(repository, release, app["id"])}
    notice = "" if release else "<p>There is no production release yet.</p>"
    return {
        "catalog.json": json.dumps({"release": release, "apps": catalog}, indent=2) + "\n",
        "index.html": PAGE.format(repository=repository, notice=notice, apps="\n".join(map(section, catalog))),
    }


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    target = Path(sys.argv[1])
    repository = json.loads((ROOT / "ansible/engine.json").read_text())["repository"]
    try:
        api = github.GitHub(repository)
        made = files(repository, api.releases(), lambda tag: apps_of(ROOT, tag))
        for name, content in made.items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            print(path)
    except (Failure, OSError, ValueError, github.Failure, subprocess.CalledProcessError) as problem:
        sys.exit(f"generate.py: {problem}")


if __name__ == "__main__":
    main()
