"""Which release is which, and what the next one is called.

`releases` are GitHub's, drafts included, and `tags` the names of the Git tags. A production release is `vX.Y.Z` and not
a prerelease. A release candidate is `vX.Y.Z-rc.<n>` and a prerelease. A draft is neither: it has published nothing.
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


def latest_production(api, releases):
    """GitHub's Latest release, or None when no production release has been published."""
    if not _published(releases, PRODUCTION, False):
        return None
    latest = api.latest_release()
    if not _published([latest], PRODUCTION, False):
        raise ValueError("GitHub's Latest release does not have a production version")
    return latest["tag_name"]


def newest_rc(releases):
    """The tag of the release candidate that was published last, or None."""
    found = _published(releases, RC, True)
    return max(found, key=lambda pair: (pair[1]["published_at"], pair[0]))[1]["tag_name"] if found else None


def next_rc(latest, releases, tags):
    """The tag of the next release candidate: of the next version, and above every tag it has already."""
    if latest:
        major, minor, _ = map(int, PRODUCTION.fullmatch(latest).groups())
        version = f"v{major}.{minor + 1}.0"
    else:
        version = FIRST
    taken = [*tags, *(release["tag_name"] for release in releases if not release["draft"])]
    numbers = [int(match[4]) for tag in taken
               if (match := RC.fullmatch(tag)) and tag.rsplit("-", 1)[0] == version]
    return f"{version}-rc.{max(numbers, default=0) + 1}"


def check_production(version, releases, tags):
    """Raise ValueError unless this can be published as a new production release."""
    if not PRODUCTION.fullmatch(version):
        raise ValueError(f"{version!r} is not a production version such as v0.1.0")
    if any(release["tag_name"] == version and not release["draft"] for release in releases):
        raise ValueError(f"release {version} is already published")
    if version in tags:
        raise ValueError(f"the tag {version} already exists")
