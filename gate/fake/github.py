"""release/github.py's GitHub without a network. Publishing a release makes its tag, as GitHub does."""
import copy
import hashlib

from release.github import Failure


class GitHub:
    def __init__(self):
        self.made, self.git_tags, self.fails, self.number = [], {}, {}, 0

    def releases(self):
        return copy.deepcopy(self.made)

    def latest_release(self):
        self._fail("latest")
        return next(item for item in reversed(self.releases()) if item.get("make_latest") == "true")

    def tags(self):
        return list(self.git_tags)

    def _next(self):
        self.number += 1
        return self.number

    def _fail(self, call):
        if call in self.fails:
            raise Failure(self.fails[call])

    def _find(self, release):
        [found] = [item for item in self.made if item["id"] == release["id"]]
        if not found["draft"]:
            raise Failure("HTTP 422: the release is immutable")
        return found

    def create(self, fields):
        self._fail("create")
        release = {"id": self._next(), "published_at": None, "assets": [], **fields}
        self.made.append(release)
        return copy.deepcopy(release)

    def update(self, release, fields):
        self._fail("publish" if fields.get("draft") is False else "update")
        found = self._find(release)
        found.update(fields)
        if not found["draft"]:
            found["published_at"] = f"2026-01-01T00:00:{self._next():02}Z"
            self.git_tags.setdefault(found["tag_name"], found["target_commitish"])
        return copy.deepcopy(found)

    def delete_asset(self, asset):
        for release in self.made:
            release["assets"] = [item for item in release["assets"] if item["id"] != asset["id"]]

    def upload(self, release, path):
        self._fail(f"upload {path.name}")
        found = self._find(release)
        if any(asset["name"] == path.name for asset in found["assets"]):
            raise Failure("HTTP 422: already_exists")
        asset = {"id": self._next(), "name": path.name, "state": "uploaded",
                 "digest": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()}
        found["assets"].append(asset)
        return copy.deepcopy(asset)

    def published(self, tag, prerelease=False):
        """A release that was there before the test."""
        self.update(self.create({"tag_name": tag, "target_commitish": "0" * 40, "draft": True,
                                 "prerelease": prerelease}), {"draft": False})
