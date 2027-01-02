"""Upstream resolution: which version is newest, and that anything less than a complete answer is an error."""
import contextlib
import gzip
import hashlib
import json
import random
import re
import tempfile
import unittest
from unittest.mock import patch

from fake.web import Web
from labrack import Failure, fetch, resolve, versions

MAILPIT = {"mailpit": {"type": "oci", "image": "docker.io/axllent/mailpit", "tag": "{version}"}}


class Resolve(unittest.TestCase):
    def setUp(self):
        self.web = Web()
        self.enterContext(patch.multiple(resolve, GITHUB_API=self.web.url, DOCKER_HUB=self.web.url))
        self.enterContext(patch.object(fetch, "ATTEMPTS", 1))

    def app(self, upstream="axllent/mailpit", components=MAILPIT, arch="amd64"):
        return resolve.app(self.web, upstream, components, arch)

    def refuses(self, *texts, **options):
        with self.assertRaises(Failure) as caught:
            self.app(**options)
        for text in texts:
            self.assertIn(text, str(caught.exception))

    def test_newest_stable_from_shuffled_pages(self):
        releases = ["v1.9.9", "v1.10.0", "v1.35.1", "v2.0.0", "v2.0.10", "v2.0.9", "v0.99.0",
                    {"tag_name": "v3.0.0", "prerelease": True}, {"tag_name": "v4.0.0", "draft": True}, "v3.0.0-rc.1"]
        digest = self.web.image("v2.0.10", size=5000)
        for seed in range(20):
            random.Random(seed).shuffle(releases)
            self.web.releases("axllent/mailpit", releases[:3], releases[3:7], releases[7:])
            found = self.app()
            self.assertEqual(found["app_version"], "v2.0.10", releases)
        self.assertEqual(found["artifacts"], {"mailpit": {
            "type": "oci", "image": "docker.io/axllent/mailpit", "tag": "v2.0.10", "digest": digest}})
        self.assertEqual((found["download_size"], found["ignored_tags"]),
                         (5000 + self.web.config_size("v2.0.10"), []))

    def test_a_tag_that_is_no_version_is_reported(self):
        self.web.releases("axllent/mailpit", ["v1.0.0", "nightly"])
        self.web.image("v1.0.0")
        self.assertEqual(self.app()["ignored_tags"], ["nightly"])

    def test_only_semver_numbers_make_a_version(self):
        invalid = ["v09.0.0", "v9.01.0", "v9.0.00", "v\u0669.0.0", "v9.0.0-01", "v9.0", "v9.0.0.1", "v9.0.0-", "V9.0.0"]
        self.assertEqual(resolve.newest(["v1.0.0", *invalid, "v0.10.0"], "probe"), ("v1.0.0", sorted(invalid)))
        for tag in ("v0.0.0", "10.20.30", "v1.0.0+001", "v1.0.0-0", "v1.0.0-0a.x-y.10+b.01"):
            self.assertIsNotNone(versions.semver(tag), tag)
        self.web.releases("axllent/mailpit", ["v1.0.0", "v09.0.0"])
        self.web.image("v1.0.0")
        self.assertEqual((self.app()["app_version"], self.app()["ignored_tags"]), ("v1.0.0", ["v09.0.0"]))
        self.web.releases("axllent/mailpit", ["v09.0.0"])
        self.refuses("has no stable release")

    def test_never_falls_back_to_an_older_version(self):
        self.web.releases("axllent/mailpit", ["v1.0.0", "v2.0.0"])
        self.web.image("v1.0.0")
        self.refuses("docker.io/axllent/mailpit has no tag v2.0.0")
        self.web.image("v2.0.0", platforms=("linux/arm64", "windows/amd64"))
        self.refuses("docker.io/axllent/mailpit:v2.0.0 has no linux/amd64 image", "linux/arm64, windows/amd64")
        self.assertEqual(self.app(arch="arm64")["app_version"], "v2.0.0")

    def test_no_stable_release(self):
        self.web.releases("axllent/mailpit", [{"tag_name": "v1.0.0", "prerelease": True}])
        self.refuses("GitHub releases of axllent/mailpit has no stable release")
        self.web.releases("axllent/mailpit", [])
        self.refuses("has no stable release")

    def test_unreachable(self):
        self.refuses("/repos/axllent/mailpit/releases", "404")
        self.web.put("/repos/axllent/mailpit/releases?per_page=100", {"message": "rate limit exceeded"}, 403)
        self.refuses("HTTP 403", "rate limit exceeded")
        self.web.put("/repos/axllent/mailpit/releases?per_page=100", b"oops", 500)
        self.refuses("HTTP 500", "unreachable")
        self.web.put("/repos/axllent/mailpit/releases?per_page=100", b"<html>")
        self.refuses("not JSON")
        self.web.releases("axllent/mailpit", ["v1.0.0"], ["v2.0.0"])
        self.web.image("v1.0.0")
        del self.web.answers["/repos/axllent/mailpit/releases?per_page=100&page=2"]
        self.refuses("page=2", "404")
        resolve.GITHUB_API = "https://elsewhere.example.com"
        self.refuses("unreachable", "refused")

    def test_an_answer_that_is_cut_short(self):
        """What came is still valid JSON, or a whole archive: only the advertised length tells."""
        listed = "/repos/axllent/mailpit/releases?per_page=100"
        self.web.releases("axllent/mailpit", ["v1.0.0"])
        self.web.image("v1.0.0", platforms=["linux/amd64"])
        self.app()
        for path in [listed, *(path for path in self.web.answers if path.startswith("/v2/"))]:
            answer = self.web.answers[path]
            with self.subTest(path):
                self.web.put(path, answer[2], Content_Length="5000")
                self.refuses(f"{path}: the answer was cut short: {len(answer[2])} of 5000 bytes came")
            self.web.answers[path] = answer
        self.app()
        with tempfile.TemporaryDirectory() as work:
            for name, headers in (("short", {"Content_Length": "5000"}), ("whole", {})):
                digest = self.web.put("/archive", b"content", **headers).removeprefix("sha256:")
                with contextlib.nullcontext() if name == "whole" else self.assertRaisesRegex(
                        Failure, "/archive: the answer was cut short: 7 of 5000 bytes came"):
                    fetch.download(self.web, f"{self.web.url}/archive", f"{work}/{name}", digest)

    def test_conflicting_metadata(self):
        release = {"tag_name": "v1.0.0"}
        self.web.image("v1.0.0")
        self.web.releases("axllent/mailpit", [release], [release])  # the list moved while it was read
        self.assertEqual(self.app()["app_version"], "v1.0.0")
        self.web.releases("axllent/mailpit", [release], [release | {"id": 2}])
        self.refuses("conflicting metadata", "v1.0.0 is listed twice")
        self.web.releases("axllent/mailpit", ["v2.0.0", "2.0.0", "v1.0.0"])
        self.refuses("conflicting metadata", "2.0.0 and v2.0.0")
        self.web.releases("axllent/mailpit", [{"tag_name": "v2.0.0", "draft": None}])
        self.refuses("lacks tag_name, draft or prerelease")
        self.web.releases("axllent/mailpit", [release])
        self.web.put("/v2/axllent/mailpit/manifests/v1.0.0", {"manifests": []},
                          Docker_Content_Digest="sha256:" + "0" * 64)
        self.refuses("conflicting metadata", "the registry says")

    def test_a_key_that_is_given_twice(self):
        """At every depth of every answer, and in either order: only one of the two values would be read."""
        repository, release = "kevinorr-dev/labrack", self.web.engine("v2.0.0", {})
        release["assets"][0]["digest"] = "sha256:" + hashlib.sha256(
            self.web.answers["/v2.0.0/labrack-v2.0.0.tar.gz"][2]).hexdigest()
        self.web.releases(repository, [release])
        self.web.releases("axllent/mailpit", ["v2.0.0"])
        self.web.image("v2.0.0", platforms=["linux/amd64"])
        self.app()
        seen, answers = set(), dict(self.web.answers)

        def change(path, body):
            """Serve another body there, or, when the path is its digest, at its own. Returns the path."""
            new, (start, _, old) = self.web.put(path, body), path.partition("sha256:")
            if not old:
                return path
            for parent, answer in list(self.web.answers.items()):
                if old.encode() in answer[2]:
                    change(parent, re.sub(rb'sha256:%s", "size": \d+' % old.encode(),
                                                  b'%s", "size": %d' % (new.encode(), len(body)), answer[2]))
            self.web.put(start + new, body)
            return start + new
        for path in [path for path, answer in self.web.answers.items() if answer[2][:1] in b"[{"]:
            text = answers[path][2]
            for match in re.finditer(rb'"(\w+)": ("[^"]*"|\d+|true|false)', text):
                key = match[1].decode()
                seen.add(key)
                for pair in ((match[0], b'"%s": "other"' % match[1]), (b'"%s": "other"' % match[1], match[0])):
                    with self.subTest(path, pair=pair):
                        self.web.answers = dict(answers)
                        where = change(path, text[:match.start()] + b", ".join(pair) + text[match.end():])
                        with self.assertRaises(Failure) as caught:
                            self.app()
                            resolve.engine(self.web, repository)
                        self.assertEqual(str(caught.exception), f"{self.web.url}{where}: conflicting metadata: "
                                                                f"{key!r} is given twice in one object")
        self.assertLessEqual({"tag_name", "draft", "name", "size", "digest", "architecture", "token"}, seen)

    def test_a_release_that_changes_its_tag(self):
        """One release ID with two tags, on two pages or on one, in either order, whatever else is newest."""
        release, other = {"tag_name": "v2.0.0", "id": 13}, {"tag_name": "v1.0.0", "id": 13}
        for tag in ("v1.0.0", "v2.0.0", "v3.0.0"):
            self.web.image(tag)
        for one, two in ((release, other), (release, other | {"prerelease": True}),
                         (release, {"tag_name": "nightly", "id": 13})):
            for pages in ([[one], [two]], [[two], [one]], [[one, two]], [[two, one]], [["v3.0.0", one], [two]]):
                with self.subTest(pages=pages):
                    self.web.releases("axllent/mailpit", *pages)
                    self.refuses("GitHub releases of axllent/mailpit has conflicting metadata: release 13 is listed as",
                                 one["tag_name"], two["tag_name"])
        self.web.releases("axllent/mailpit", [release, "v1.0.0"], [release])
        self.assertEqual(self.app()["app_version"], "v2.0.0")
        self.web.releases("axllent/mailpit", [release], [other | {"draft": True}])  # a draft's tag says nothing
        self.assertEqual(self.app()["app_version"], "v2.0.0")
        self.web.releases("axllent/mailpit", [release | {"id": None}], [other | {"id": None}])
        self.assertEqual(self.app()["app_version"], "v2.0.0")
        self.web.releases("axllent/mailpit", [release | {"id": [13]}])
        self.refuses("a release's id is [13]")

    def test_content_that_is_not_what_its_header_says(self):
        """The index, the image's manifest and its config each come with a digest, which is checked when it is there."""
        self.web.releases("axllent/mailpit", ["v1.0.0"])
        self.web.image("v1.0.0", platforms=["linux/amd64"])
        paths = [path for path in self.web.answers if path.startswith("/v2/")]
        self.assertEqual(len(paths), 3)
        size = 1000 + self.web.config_size("v1.0.0")
        zeros = "sha256:" + "0" * 64
        for path in paths:
            answer = self.web.answers[path]
            right = "sha256:" + hashlib.sha256(answer[2]).hexdigest()
            for headers in ({}, {"Docker_Content_Digest": right}):
                self.web.put(path, answer[2], **headers)
                self.assertEqual(self.app()["download_size"], size)
            for headers in ({"Docker_Content_Digest": zeros},
                            {"Docker_Content_Digest": right, "docker_content_digest": zeros}):
                with self.subTest(path, headers=headers):
                    self.web.put(path, answer[2], **headers)
                    self.refuses(f"{path}: conflicting metadata: the content is {right}, the registry says "
                                 f"{list(headers.values())[-1]}")
            self.web.answers[path] = answer
        self.assertEqual(self.app()["download_size"], size)

    def test_single_platform_image(self):
        self.web.releases("axllent/mailpit", ["v1.0.0"])
        content = b'{"os": "linux", "architecture": "arm64"}'
        config = self.web.put("/config", content)
        self.web.put(f"/v2/axllent/mailpit/blobs/{config}", content)
        self.web.put("/v2/axllent/mailpit/manifests/v1.0.0", {
            "config": {"digest": config, "size": len(content)}, "layers": [{"digest": config, "size": 2}]})
        self.assertEqual(self.app(arch="arm64")["download_size"], len(content) + 2)
        self.refuses("no linux/amd64 image", "linux/arm64")

    def test_an_index_that_does_not_fit_its_images(self):
        self.web.releases("axllent/mailpit", ["v1.0.0"])
        image, conflict = "docker.io/axllent/mailpit:v1.0.0", "has conflicting metadata"
        for arch, platforms, texts in (
                ("amd64", [("linux/amd64", "linux/arm64")],
                 (conflict, "its index says linux/amd64, and that image's config says linux/arm64")),
                ("amd64", [("linux/amd64", "windows/amd64")], (conflict, "config says windows/amd64")),
                ("arm", [("linux/arm/v7", "linux/arm/v6")], (conflict, "says linux/arm, and", "says linux/arm/v6")),
                ("amd64", [("linux/amd64", "linux/amd64/v3")], (conflict, "config says linux/amd64/v3")),
                ("amd64", ["linux/amd64", "linux/arm64", "linux/amd64"], (conflict, "two images for linux/amd64")),
                ("arm64", ["linux/arm64", "linux/arm64/v8"], (conflict, "two images for linux/arm64")),
                ("amd64", ["linux/amd64/v3", "linux/arm/v7"], ("no linux/amd64 image", "linux/amd64/v3, linux/arm)")),
                ("arm", ["linux/arm/v8", "unknown/unknown"], ("no linux/arm image", "it has linux/arm/v8)"))):
            with self.subTest(platforms=platforms):
                self.web.image("v1.0.0", platforms=platforms)
                self.refuses(image, *texts, arch=arch)

    def test_the_variant_that_suits_the_architecture(self):
        self.web.releases("axllent/mailpit", ["v1.0.0"])
        for arch, platforms, expected in (
                ("arm", ["linux/arm/v5", "linux/arm/v7", "linux/arm64", "linux/arm/v6"], 1),
                ("arm", ["linux/arm/v5", "linux/arm/v6"], 1), ("arm64", [("linux/arm64/v8", "linux/arm64")], 0),
                ("arm", [("linux/arm/v6", "linux/arm")], 0), ("amd64", ["linux/amd64/v2", "linux/amd64"], 1),
                ("amd64", ["windows/amd64", "windows/amd64", "unknown/unknown", "unknown/unknown", "linux/amd64"], 4)):
            with self.subTest(platforms=platforms):
                self.web.image("v1.0.0", platforms=platforms)
                index = json.loads(self.web.answers["/v2/axllent/mailpit/manifests/v1.0.0"][2])
                self.web.requests.clear()
                self.app(arch=arch)
                read = [path.rpartition("/")[2] for path in self.web.requests if "/manifests/sha256:" in path]
                self.assertEqual(set(read), {index["manifests"][expected]["digest"]})
                self.assertTrue([path for path in self.web.requests if "/blobs/sha256:" in path])

    def test_an_image_that_lacks_a_part(self):
        self.web.releases("axllent/mailpit", ["v1.0.0"])
        self.web.image("v1.0.0")
        for path in [path for path in self.web.answers if "sha256:" in path]:
            answer = self.web.answers.pop(path)
            if "/blobs/" in path and b"amd64" in answer[2]:
                self.refuses(path, "404")
            self.web.answers[path] = answer
        self.web.put("/v2/axllent/mailpit/manifests/v1.0.0", {"manifests": [
            {"digest": "latest", "platform": {"os": "linux", "architecture": "amd64"}}]})
        self.refuses("malformed", "'latest' is not a SHA-256 digest")

    def test_sizes_that_are_no_byte_counts(self):
        release = self.web.engine("v0.2.0", {})
        for size in (-1, -99999, 1.5, 1e3, "1000", None, True, [1]):
            with self.subTest(size=size):
                self.web.releases("axllent/mailpit", ["v1.0.0"])
                for part in ({"size": size}, {"config_size": size}, {"manifest_size": size}):
                    self.web.image("v1.0.0", **part)
                    self.refuses("docker.io/axllent/mailpit:v1.0.0", "malformed", f"size {size!r} is not a number of")
                release["assets"][0]["size"] = size
                self.web.releases("kevinorr-dev/labrack", [release])
                with self.assertRaisesRegex(Failure, "v0.2.0 of kevinorr-dev/labrack is malformed: .*is not a number"):
                    resolve.engine(self.web, "kevinorr-dev/labrack")
        self.web.image("v1.0.0", size=0)
        self.assertEqual(self.app()["download_size"], self.web.config_size("v1.0.0"))

    def test_sizes_that_are_not_those_of_the_content(self):
        """Of each document that is read. An index and GitHub may leave a size out, and then nothing contradicts it."""
        self.web.releases("axllent/mailpit", ["v1.0.0"])
        for claim in ("config_size", "manifest_size"):
            for size in (0, 1, 1 << 40):
                with self.subTest(claim, size=size):
                    self.web.image("v1.0.0", **{claim: size})
                    self.refuses("/v2/axllent/mailpit/", "conflicting metadata: the content has",
                                 f"the registry says {size}")
        self.web.image("v1.0.0")
        path = "/v2/axllent/mailpit/manifests/v1.0.0"
        index = json.loads(self.web.answers[path][2])
        first = index["manifests"][0]
        for other, fits in (({}, True), ({"size": 1}, False)):  # the same image again, for this platform or another
            for platform in (first["platform"], {"os": "linux", "architecture": "s390x"}):
                for order in (1, -1):
                    with self.subTest(other=other, platform=platform, order=order):
                        self.web.put(path, {"manifests": [first, first | other | {"platform": platform}][::order]})
                        if fits:
                            self.app()
                        else:
                            self.refuses("conflicting metadata: the content has", "the registry says 1")
        del first["size"]
        self.web.put(path, index)
        self.assertEqual(self.app()["app_version"], "v1.0.0")
        repository, release = "kevinorr-dev/labrack", self.web.engine("v0.2.0", {})
        archive, sums = release["assets"]
        for size in (0, archive["size"], None):
            sums["size"] = size
            self.web.releases(repository, [release])
            if size is None:
                self.assertEqual(resolve.engine(self.web, repository)["release"], "v0.2.0")
                continue
            with self.assertRaisesRegex(Failure, "/v0.2.0/SHA256SUMS: conflicting metadata: the content has 88 bytes, "
                                                 f"GitHub says {size}$"):
                resolve.engine(self.web, repository)

    def test_an_image_whose_layers_have_no_digest(self):
        self.web.releases("axllent/mailpit", ["v1.0.0"])
        good = {"digest": "sha256:" + "0" * 64, "size": 1}
        for layers, text in (([], "the image has no layers"), ([{"size": 1}], "KeyError('digest')"),
                             ([good, {"size": 1}], "KeyError('digest')"), ([good | {"digest": None}], "TypeError"),
                             ([good | {"digest": "sha256:0"}], "'sha256:0' is not a SHA-256 digest"),
                             ([good | {"digest": "latest"}, good], "'latest' is not a SHA-256 digest"),
                             (None, "the image has no layers")):
            with self.subTest(layers=layers):
                self.web.image("v1.0.0", layers=layers)
                self.refuses("docker.io/axllent/mailpit:v1.0.0: the registry's manifest is malformed", text)
        self.web.image("v1.0.0", layers=[good, good])
        self.assertEqual(self.app()["download_size"], self.web.config_size("v1.0.0") + 2)

    def test_registry_tags_as_the_source(self):
        self.web.put("/v2/axllent/mailpit/tags/list?n=1000", {"tags": ["latest", "1", "1.9", "1.10.1", "1.11"]},
                          Link='</v2/axllent/mailpit/tags/list?n=1000&last=x>; rel="next"')
        self.web.put("/v2/axllent/mailpit/tags/list?n=1000&last=x",
                          {"tags": ["2.0.0-beta1", "1.10", "1.2.3", "1.11.0"]})
        self.web.image("1.11.0")
        source = {"source": "oci", "image": "docker.io/axllent/mailpit"}
        self.assertEqual(self.app(upstream=source)["app_version"], "1.11.0")

    def test_debian_packages(self):
        ordered = ["1.0~rc1-1", "1.0-1", "1.0-1+b1", "1.0-1.1", "1.0a-1", "1.0+dfsg-1", "1.9-1", "1.10-1~bpo13+1",
                   "1.10-1", "1.10-1+deb13u2", "1.10-1+deb13u10", "1:0.5-1"]
        for i, low in enumerate(ordered):
            self.assertEqual(versions.debian_compare(low, low), 0)
            for high in ordered[i + 1:]:
                self.assertEqual((versions.debian_compare(low, high), versions.debian_compare(high, low)), (-1, 1),
                                 (low, high))
        source = {"source": "debian", "url": self.web.url, "suite": "stable", "package": "notes"}
        component = {"notes": {key: value for key, value in source.items() if key != "source"} | {"type": "deb"}}

        a, b = "a" * 64, "b" * 64

        def publish(*items, index="amd64", **changes):
            stanzas = []
            for name, version, sha in items:
                fields = {"Package": name, "Version": version, "Architecture": "amd64", "Filename": "pool/x.deb",
                          "Size": "9", "SHA256": sha, "Description": "a\n Version: 99"} | changes
                stanzas.append("\n".join(f"{key}: {value}" for key, value in fields.items() if value is not None))
            self.web.put(f"/dists/stable/main/binary-{index}/Packages.gz",
                              gzip.compress("\n\n".join(stanzas).encode()))

        shuffled = random.Random(1).sample(ordered, len(ordered))
        publish(*(("notes", version, a) for version in shuffled), ("notes-extra", "9:9-9", b))
        found = self.app(source, component)
        self.assertEqual(found["app_version"], "1:0.5-1")
        for version in ("2-", "2:", ":2", "2:-1", "-1", "2-1:1", "x:2", "2_1", "2-1_1", "v2", "2 1", "2147483648:1",
                        "\u0662", "2-\u0662", ""):
            with self.subTest(version):  # what `dpkg --validate-version` refuses, next to versions that are fine
                self.assertRaises(ValueError, versions.debian_compare, version, "1")
                publish(("notes", "1", a), ("notes", version, a))
                self.refuses("package notes is malformed: not a Debian version", upstream=source, components=component)
        for version in ("1:1:2-3", "1-2-3", "1.0-~", "0", "2147483647:1", "1.0~~-0"):
            self.assertEqual(versions.debian_compare(version, version), 0)
        self.assertEqual(found["artifacts"]["notes"], {
            "type": "deb", "package": "notes", "version": "1:0.5-1", "sha256": a})
        self.assertEqual(found["download_size"], 9)
        publish(("notes", "1", a), Architecture="all")
        self.assertEqual(self.app(source, component)["app_version"], "1")
        publish(("notes", "1", a), index="armhf", Architecture="armhf")
        self.assertEqual(self.app(source, component, arch="arm")["app_version"], "1")
        publish(("notes", "1", a), ("notes", "1", b))
        self.refuses("conflicting metadata", upstream=source, components=component)
        for one, two in (("1.0", "1.0-0"), ("1.0", "0:1.0"), ("1.0-1", "1.00-01")):  # dpkg finds each pair equal
            self.assertEqual(versions.debian_compare(one, two), 0)
            for sha in (a, b):
                items = [("notes", one, a), ("notes", two, sha)]
                newer, older = ("notes", "3", a), ("notes", "0.9", a)
                for listed in (items, items[::-1], [*items, older], [items[1], newer, items[0]]):
                    with self.subTest(listed):
                        publish(*listed)
                        self.refuses(f"conflicting metadata: notes {' and '.join(sorted((one, two)))} are the same",
                                     upstream=source, components=component)
        publish(("other", "1", a))
        self.refuses("has no package notes for amd64", upstream=source, components=component)
        for text, changes in (("conflicting metadata: notes 1 is for arm64, in the index of amd64",
                               {"Architecture": "arm64"}),
                              ("conflicting metadata: notes 1 has a field twice", {"Size": f"9\nSHA256: {b}"}),
                              ("it has no Architecture", {"Architecture": None}),
                              ("it has no SHA256", {"SHA256": None}),
                              ("its sha256 is 'a'", {"SHA256": "a"}), ("its sha256 is", {"SHA256": "g" * 64}),
                              ("it has no Size", {"Size": None}), ("its size is '0'", {"Size": "0"}),
                              ("its size is '-9'", {"Size": "-9"}), ("it has no Filename", {"Filename": None}),
                              ("not a Debian version", {"Version": "one two"})):
            with self.subTest(text, changes=changes):
                publish(("notes", "1", a), **changes)
                self.refuses(text, upstream=source, components=component)

    def test_engine_release(self):
        release = self.web.engine("v0.2.0", {})
        self.web.releases("kevinorr-dev/labrack", ["v0.1.0", {"tag_name": "v0.3.0-rc.1", "prerelease": True}],
                               [release])
        found = resolve.engine(self.web, "kevinorr-dev/labrack")
        self.assertEqual((found["release"], found["url"].rpartition("/")[2]), ("v0.2.0", "labrack-v0.2.0.tar.gz"))
        for change, text in ((lambda r: r["assets"].pop(), "has no SHA256SUMS"),
                             (lambda r: r["assets"][0].update(digest="sha256:0"), "conflicting metadata"),
                             (lambda r: r.pop("assets"), "malformed")):
            broken = self.web.engine("v0.2.0", {})
            change(broken)
            self.web.releases("kevinorr-dev/labrack", [broken, "v0.1.0"])
            if "assets" not in broken:
                self.web.releases("kevinorr-dev/labrack", [broken | {"assets": None}])
            with self.assertRaisesRegex(Failure, text):
                resolve.engine(self.web, "kevinorr-dev/labrack")

    def test_engine_with_no_production_release(self):
        repository = "kevinorr-dev/labrack"
        for listed in ([], [{"tag_name": "v0.1.0-rc.1", "prerelease": True},
                            {"tag_name": "v0.1.0-rc.2", "prerelease": True}],
                       [{"tag_name": "v0.1.0", "draft": True}],
                       ["v0.1.0-rc.1", "nightly"]):
            with self.subTest(listed=listed):
                self.web.releases(repository, listed)
                self.assertIsNone(resolve.engine(self.web, repository))
        # An unreadable or malformed list is still a failure, even with no production release.
        path = f"/repos/{repository}/releases?per_page=100"
        self.web.answers.pop(path, None)
        with self.assertRaisesRegex(Failure, "404"):
            resolve.engine(self.web, repository)
        for body, status, text in ((b"oops", 500, "HTTP 500"), (b"<html>", 200, "not JSON"),
                                   ({}, 200, "expected a list of releases"),
                                   ([{"tag_name": "v0.1.0-rc.1", "draft": None}], 200,
                                    "lacks tag_name, draft or prerelease")):
            with self.subTest(body=body, status=status):
                self.web.put(path, body, status)
                with self.assertRaisesRegex(Failure, text):
                    resolve.engine(self.web, repository)
        self.web.releases(repository, [{"tag_name": "v0.1.0-rc.1", "id": 1, "prerelease": True}],
                          [{"tag_name": "v0.1.0-rc.2", "id": 1, "prerelease": True}])
        with self.assertRaisesRegex(Failure, "conflicting metadata: release 1 is listed as"):
            resolve.engine(self.web, repository)

    def test_sums_that_are_not_what_github_says(self):
        repository, release = "kevinorr-dev/labrack", self.web.engine("v0.2.0", {})
        right = "sha256:" + hashlib.sha256(self.web.answers["/v0.2.0/SHA256SUMS"][2]).hexdigest()
        for digest in (right, None):
            release["assets"][1]["digest"] = digest
            self.web.releases(repository, [release])
            self.assertEqual(resolve.engine(self.web, repository)["release"], "v0.2.0")
        zeros = "sha256:" + "0" * 64
        release["assets"][1]["digest"] = zeros
        self.web.releases(repository, [release])
        with self.assertRaisesRegex(Failure, f"/v0.2.0/SHA256SUMS: conflicting metadata: the content is {right}, "
                                             f"GitHub says {zeros}$"):
            resolve.engine(self.web, repository)

    def test_listings_of_an_engine_that_disagree(self):
        """The same release on two pages, or the same asset twice in it: in either order, only agreement will do."""
        repository, release = "kevinorr-dev/labrack", self.web.engine("v0.2.0", {})
        for number, asset in enumerate(release["assets"]):
            asset["id"] = number
        archive, sums = release["assets"]
        digest = hashlib.sha256(self.web.answers["/v0.2.0/labrack-v0.2.0.tar.gz"][2]).hexdigest()
        archive["digest"] = f"sha256:{digest}"
        self.web.releases(repository, [release], [release | {"assets": [
            {**sums, "download_count": 5}, archive, {"name": "other"}]}])
        self.assertEqual(resolve.engine(self.web, repository)["sha256"], digest)
        self.web.releases(repository, [release | {"assets": [archive, archive, sums]}])
        self.assertEqual(resolve.engine(self.web, repository)["sha256"], digest)
        for asset, change in ((archive, {"digest": f"sha256:{'0' * 64}"}), (archive, {"digest": None}),
                              (archive, {"size": 5}), (archive, {"id": 7}),
                              (archive, {"browser_download_url": f"{self.web.url}/other"}),
                              (sums, {"browser_download_url": f"{self.web.url}/other"}), (sums, None)):
            other = [] if change is None else [asset | change]
            rest = [item for item in release["assets"] if item is not asset]
            pages = [[release], [release | {"assets": rest + other}]]
            within = [[release | {"assets": rest + pair}] for pair in ([asset, *other], [*other, asset]) if change]
            for listed in (pages, pages[::-1], *([page] for page in within)):
                with self.subTest(asset["name"], change=change, listed=listed):
                    self.web.releases(repository, *listed)
                    with self.assertRaisesRegex(Failure, "v0.2.0 of .* has conflicting metadata: .*" + asset["name"]):
                        resolve.engine(self.web, repository)
        for asset in release["assets"]:  # one asset with two names, next to each other or on another page
            other = asset | {"name": "other"}
            for listed in ([release | {"assets": [*release["assets"], other]}],
                           [release | {"assets": [other, *release["assets"]]}]):
                for pages in ([listed], [[release], listed], [listed, [release]]):
                    with self.subTest(asset["name"], pages=pages):
                        self.web.releases(repository, *pages)
                        with self.assertRaisesRegex(Failure, f"asset {asset['id']} is listed as {asset['name']} and"):
                            resolve.engine(self.web, repository)
