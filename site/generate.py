#!/usr/bin/env python3
"""Write the catalog site from the apps of this checkout and the releases that are published.

    site/generate.py <directory>

It writes index.html, catalog.json and channels/{rc,stable}.json, which `labrack --channel` reads. An app's install
command is that of the production release, or, while no production release has the app, that of the newest release
candidate, marked as a testing build. It needs PyYAML, the releases through `gh`, and the Git tags of the releases.
"""
import html
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[1:1] = [str(ROOT), str(ROOT / "ansible/plugins/module_utils")]
from labrack import Failure, manifest  # noqa: E402

from release import github, tags  # noqa: E402

CHANNELS = ("stable", "rc")
MANIFESTS = "ansible/roles/*/*/apps/*.yml"
PAGE = """<!doctype html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Labrack catalog</title>
<style>
body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 46rem; margin: 2rem auto; padding: 0 1rem; }}
pre {{ background: #8882; padding: .75rem; white-space: pre-wrap; overflow-wrap: anywhere; }}
.testing {{ font-weight: bold; }}
</style>
<h1>Labrack catalog</h1>
<p>Self-hosted apps on Proxmox. Run an install command on a Proxmox node.
<a href="https://github.com/{repository}">Source and documentation</a></p>
{notice}
{apps}
</html>
"""


def apps(root):
    """Each app of a checkout, by ID."""
    found = []
    for path in sorted(root.glob(MANIFESTS), key=lambda path: path.stem):
        data, role = manifest.load(root, path.stem)
        found.append({"id": path.stem, "name": data["name"], "summary": data["summary"], "homepage": data["homepage"],
                      "category": role.parent.name,
                      "ports": {name: data["settings"][port["setting"]]["default"]
                                for name, port in data["ports"].items()}})
    return found


def released(root, tag):
    """The IDs of the apps that the release of a tag has."""
    ref = f"refs/tags/{tag}"
    git = ["git", "-C", root]
    found = subprocess.run([*git, "show-ref", "--verify", "--quiet", ref])
    if found.returncode == 1:  # a release may have been published after checkout
        subprocess.run([*git, "fetch", "--no-tags", "--depth=1", "origin", f"{ref}:{ref}"], check=True)
    else:
        found.check_returncode()
    listed = subprocess.run([*git, "ls-tree", "-r", "--name-only", "-z", ref, "--",
                             "ansible/roles"], capture_output=True, text=True, check=True).stdout
    return {path.stem for name in listed.split("\0") if (path := Path(name)).full_match(MANIFESTS)}


def command(repository, tag, app):
    url = f"https://github.com/{repository}/releases/download/{tag}/labrack"
    return f'labrack_script=$(curl -fsSL {url}) && bash -c "$labrack_script" labrack up {app}'


def section(app):
    text = {key: html.escape(str(value)) for key, value in app.items() if key != "install"}
    lines = [f'<section id="{text["id"]}">', f'<h2>{text["name"]}</h2>', f'<p>{text["summary"]}</p>',
             f'<p><a href="{text["homepage"]}">Homepage</a> · {text["category"]} · ports: '
             + html.escape(", ".join(f"{name} {port}" for name, port in app["ports"].items())) + "</p>"]
    install = app["install"]
    if not install:
        lines.append("<p>No release has this app yet.</p>")
    else:
        if install["channel"] == "rc":
            lines.append(f'<p class="testing">Testing build: release candidate {html.escape(install["tag"])}.</p>')
        else:
            lines.append(f'<p>Release {html.escape(install["tag"])}</p>')
        lines.append(f'<pre><code>{html.escape(install["command"])}</code></pre>')
    return "\n".join([*lines, "</section>"])


def files(repository, catalog, releases, stable, apps_of):
    """The content of every file of the site, by name. `apps_of` gives the app IDs of a release."""
    channels = {"stable": stable, "rc": tags.newest_rc(releases)}
    has = {channel: apps_of(tag) if tag else set() for channel, tag in channels.items()}
    for app in catalog:
        channel = next((channel for channel in CHANNELS if app["id"] in has[channel]), None)
        app["install"] = channel and {"channel": channel, "tag": channels[channel],
                                      "command": command(repository, channels[channel], app["id"])}
    notice = "" if channels["stable"] else '<p class="testing">There is no production release yet.</p>'
    made = {f"channels/{channel}.json": {"channel": channel, "tag": tag} for channel, tag in channels.items()}
    made["catalog.json"] = {"channels": channels, "apps": catalog}
    made = {name: json.dumps(value, indent=2) + "\n" for name, value in made.items()}
    made["index.html"] = PAGE.format(repository=repository, notice=notice, apps="\n".join(map(section, catalog)))
    return made


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    target = Path(sys.argv[1])
    repository = json.loads((ROOT / "ansible/engine.json").read_text())["repository"]
    try:
        api = github.GitHub(repository)
        releases = api.releases()
        stable = tags.latest_production(api, releases)
        made = files(repository, apps(ROOT), releases, stable, lambda tag: released(ROOT, tag))
        for name, content in made.items():
            path = target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            print(path)
    except (Failure, OSError, ValueError, github.Failure, subprocess.CalledProcessError) as problem:
        sys.exit(f"generate.py: {problem}")


if __name__ == "__main__":
    main()
