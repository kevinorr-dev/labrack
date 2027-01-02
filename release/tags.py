"""Which release is which, and what the next one is called.

`releases` are GitHub's, drafts included, and `tags` the names of the Git tags. A production release is `vX.Y.Z` and not
a prerelease. A release candidate is `vX.Y.Z-rc.<n>` and a prerelease. A draft is neither: it has published nothing.
All version ordering follows SemVer.
"""
import re

NUMBER = r"(?:0|[1-9][0-9]*)"
VERSION = rf"v({NUMBER})\.({NUMBER})\.({NUMBER})"
PRODUCTION = re.compile(VERSION)
RC = re.compile(rf"{VERSION}-rc\.([1-9][0-9]*)")
FIRST = "v0.1.0"


def _published(releases, pattern, prerelease):
    """(the numbers in its tag, the release) for each published release of one kind."""
    return [(tuple(map(int, match.groups())), release) for release in releases
            if not release["draft"] and release["prerelease"] == prerelease
            and (match := pattern.fullmatch(release["tag_name"]))]


def newest_production(releases):
    """The highest SemVer published production release, or None."""
    found = _published(releases, PRODUCTION, False)
    return max(found, key=lambda pair: pair[0])[1]["tag_name"] if found else None


def newest_rc(releases):
    """The highest SemVer published release candidate, or None."""
    found = _published(releases, RC, True)
    return max(found, key=lambda pair: pair[0])[1]["tag_name"] if found else None


def rc_for_commit(commit, releases):
    """The tag of a published release candidate for this commit, or None."""
    found = [(numbers, release) for numbers, release in _published(releases, RC, True)
             if release.get("target_commitish") == commit]
    return max(found, key=lambda pair: pair[0])[1]["tag_name"] if found else None


def next_rc(releases, tags):
    """The tag of the next release candidate: of the next version, and above every tag it has already."""
    highest = newest_production(releases)
    if highest:
        major, minor, _ = map(int, PRODUCTION.fullmatch(highest).groups())
        version = f"v{major}.{minor + 1}.0"
    else:
        version = FIRST
    taken = [*tags, *(release["tag_name"] for release in releases if not release["draft"])]
    numbers = [int(match[4]) for tag in taken
               if (match := RC.fullmatch(tag)) and tag.rsplit("-", 1)[0] == version]
    return f"{version}-rc.{max(numbers, default=0) + 1}"


def pick_candidate(candidate, releases):
    """The published RC tag to promote: the given one, or the newest published RC when empty."""
    published = {release["tag_name"] for _, release in _published(releases, RC, True)}
    if candidate:
        if candidate not in published:
            raise ValueError(f"{candidate!r} is not a published release candidate")
        return candidate
    chosen = newest_rc(releases)
    if not chosen:
        raise ValueError("there is no published release candidate")
    return chosen


def check_production(version, releases, tags):
    """Raise ValueError unless this can be published as a new production release above every existing one."""
    match = PRODUCTION.fullmatch(version)
    if not match:
        raise ValueError(f"{version!r} is not a production version such as v0.1.0")
    highest = newest_production(releases)
    if highest and tuple(map(int, match.groups())) <= tuple(map(int, PRODUCTION.fullmatch(highest).groups())):
        raise ValueError(f"{version} is not higher than published release {highest}")
    if any(release["tag_name"] == version and not release["draft"] for release in releases):
        raise ValueError(f"release {version} is already published")
    if version in tags:
        raise ValueError(f"the tag {version} already exists")


def plan_production(candidate, version, releases, tags):
    """Resolve and validate (candidate, version) for a production release."""
    chosen = pick_candidate(candidate, releases)
    resolved = version if version else chosen.rsplit("-rc.", 1)[0]
    check_production(resolved, releases, tags)
    return chosen, resolved
