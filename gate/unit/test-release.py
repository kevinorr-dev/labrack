"""Releases and the catalog site: SemVer ordering, what is refused, what a failure leaves, and what the site says."""
import html
import io
import json
import sys
import unittest
from pathlib import Path

from fake.github import GitHub
from release import github, publish, tags

ROOT = Path(__file__).resolve().parents[2]
sys.path.append(str(ROOT / "site"))
import generate  # noqa: E402

COMMIT = "0123456789abcdef0123456789abcdef01234567"
COMMIT_2 = "1123456789abcdef0123456789abcdef01234567"
COMMIT_3 = "2123456789abcdef0123456789abcdef01234567"
ASSETS = ["labrack-{}.tar.gz", "labrack", "SHA256SUMS"]


class Asset:
    def __init__(self, name):
        self.name = name

    def read_bytes(self):
        return self.name.encode()

    def open(self, mode):
        return io.BytesIO(self.read_bytes())


def build(tree, tag, target):
    return [Asset(name.format(tag)) for name in ASSETS]


def release(tag, prerelease=False, draft=False, at="2026-01-01T00:00:00Z", commit=COMMIT):
    return {"tag_name": tag, "prerelease": prerelease, "draft": draft, "published_at": None if draft else at,
            "target_commitish": commit}


class Tags(unittest.TestCase):
    def test_the_next_release_candidate(self):
        done = [release("v0.5.0"), release("v0.4.9"), release("v0.10.0", draft=True), release("v0.9.0", True)]
        for releases, git, expected in (
                ([], [], "v0.1.0-rc.1"),
                ([], ["v0.1.0-rc.2", "v0.1.0-rc.10", "v0.2.0-rc.30", "v0.1.0-rc.x"], "v0.1.0-rc.11"),
                ([release("v0.1.0-rc.4", True)], [], "v0.1.0-rc.5"),
                ([release("v0.1.0-rc.1", True, draft=True)], [], "v0.1.0-rc.1"),
                (done, ["v0.5.0"], "v0.6.0-rc.1"),
                (done, ["v0.6.0-rc.1"], "v0.6.0-rc.2"),
                ([release("v0.9.0", at="2026-03-01T00:00:00Z"), release("v0.10.0", at="2026-02-01T00:00:00Z")],
                 [], "v0.11.0-rc.1")):
            with self.subTest(expected):
                self.assertEqual(tags.next_rc(releases, git), expected)

    def test_semver_order(self):
        releases = [release("v0.9.0", at="2026-04-01T00:00:00Z"), release("v0.10.0", at="2026-02-01T00:00:00Z"),
                    release("v0.11.0", draft=True),
                    release("v0.11.0-rc.10", True, at="2026-02-01T00:00:00Z"),
                    release("v0.11.0-rc.2", True, at="2026-03-01T00:00:00Z"),
                    release("v0.9.0-rc.99", True, at="2026-05-01T00:00:00Z"),
                    release("v0.12.0-rc.1", True, draft=True), release("nightly", True)]
        self.assertEqual((tags.newest_production(releases), tags.newest_rc(releases)),
                         ("v0.10.0", "v0.11.0-rc.10"))
        self.assertEqual((tags.newest_production([]), tags.newest_rc([])), (None, None))


class Publish(unittest.TestCase):
    def setUp(self):
        self.api = GitHub()

    def production(self, candidate="", version="", branch="refs/heads/main", commit=COMMIT):
        return publish.production(self.api, build, candidate, version, Path("tested"), commit, Path("out"), branch)

    def candidate(self, commit=COMMIT):
        return publish.candidate(self.api, build, ROOT, commit, Path("out"))

    def check(self, tag, prerelease, latest, commit=COMMIT):
        [found] = [item for item in self.api.made if item["tag_name"] == tag]
        self.assertEqual((found["draft"], found["prerelease"], found["make_latest"], found["target_commitish"]),
                         (False, prerelease, latest, commit))
        self.assertEqual(sorted(asset["name"] for asset in found["assets"]),
                         sorted(name.format(tag) for name in ASSETS))
        return found

    def test_candidates_and_a_production_release(self):
        self.assertEqual((self.candidate(COMMIT), self.candidate(COMMIT_2)), ("v0.1.0-rc.1", "v0.1.0-rc.2"))
        rc = self.check("v0.1.0-rc.2", True, "false", COMMIT_2)
        self.assertIn("testing build", rc["body"])
        self.assertIn(
            'labrack_script=$(curl -fsSL https://github.com/kevinorr-dev/labrack/releases/download/v0.1.0-rc.2/labrack)'
            ' && bash -c "$labrack_script" labrack up <app>',
            rc["body"])
        self.assertEqual(self.production(candidate="v0.1.0-rc.1", version="v0.1.0"), "v0.1.0")
        self.check("v0.1.0", False, "true")
        self.assertEqual(self.candidate(COMMIT_3), "v0.2.0-rc.1")

    def test_candidate_skips_already_published_commit(self):
        self.assertEqual(self.candidate(COMMIT), "v0.1.0-rc.1")
        before = self.api.releases()
        self.assertIsNone(self.candidate(COMMIT))
        self.assertEqual(self.api.releases(), before)
        self.assertEqual(self.candidate(COMMIT_2), "v0.1.0-rc.2")

    def test_production_defaults_and_explicit_version(self):
        self.api.published("v0.1.0-rc.2", prerelease=True, commit=COMMIT)
        self.api.published("v0.1.0-rc.10", prerelease=True, commit=COMMIT_2)
        self.assertEqual(publish.plan(self.api, "", "", "refs/heads/main"), ("v0.1.0-rc.10", "v0.1.0"))
        self.assertEqual(self.production(commit=COMMIT_2), "v0.1.0")
        self.check("v0.1.0", False, "true", COMMIT_2)
        # Explicit version for a patch or major release from an explicit candidate
        self.api.published("v0.2.0-rc.1", prerelease=True, commit=COMMIT_3)
        self.assertEqual(publish.plan(self.api, "v0.2.0-rc.1", "v0.1.1", "refs/heads/main"), ("v0.2.0-rc.1", "v0.1.1"))
        self.assertEqual(self.production(candidate="v0.2.0-rc.1", version="v0.1.1", commit=COMMIT_3), "v0.1.1")
        self.check("v0.1.1", False, "true", COMMIT_3)
        self.assertEqual(publish.plan(self.api, "", "v1.0.0", "refs/heads/main"), ("v0.2.0-rc.1", "v1.0.0"))

    def test_refuses_before_it_creates_anything(self):
        # No published RC exists yet (even if a draft RC exists)
        self.api.create({"tag_name": "v0.1.0-rc.1", "target_commitish": COMMIT, "draft": True, "prerelease": True})
        before = self.api.releases()
        with self.assertRaisesRegex(ValueError, "no published release candidate"):
            self.production()
        with self.assertRaisesRegex(ValueError, "not a published release candidate"):
            self.production(candidate="v0.1.0-rc.1")
        self.assertEqual(self.api.releases(), before)

        self.api.published("v0.1.0-rc.1", prerelease=True, commit=COMMIT)
        self.api.published("v0.10.0")
        self.api.git_tags["v0.11.0"] = COMMIT
        before = self.api.releases()
        for text, words in (
                ("not higher than published release v0.10.0", {"version": "v0.10.0"}),
                ("not higher than published release v0.10.0", {"version": "v0.9.9"}),
                ("not higher than published release v0.10.0", {"version": "v0.2.0"}),
                ("not higher than published release v0.10.0", {"candidate": "v0.1.0-rc.1", "version": ""}),
                ("already exists", {"version": "v0.11.0"}),
                ("on main", {"version": "v0.12.0", "branch": "refs/heads/other"}),
                ("not a published release candidate", {"candidate": " ", "version": "v0.12.0"}),
                ("not a published release candidate", {"candidate": "v0.10.0", "version": "v0.12.0"}),
                ("not a published release candidate", {"candidate": "v0.1.0-rc.9", "version": "v0.12.0"}),
                ("not a published release candidate", {"candidate": COMMIT, "version": "v0.12.0"}),
                *(("not a production version", {"version": version}) for version in
                  (" ", "0.12.0", "v0.12", "v0.012.0", "v0.12.0-rc.1", "v0.12.0+1", "v0.12.0\n", "v0.12.0 $(x)"))):
            with self.subTest(words), self.assertRaisesRegex(ValueError, text):
                self.production(**words)
        self.assertEqual(self.api.releases(), before)

    def test_a_failure_leaves_a_draft_that_the_next_run_publishes(self):
        for call in ("upload SHA256SUMS", "publish"):
            with self.subTest(call):
                self.api = GitHub()
                self.api.published("v0.1.0-rc.1", prerelease=True, commit=COMMIT)
                self.api.fails[call] = "HTTP 502"
                with self.assertRaisesRegex(github.Failure, "502"):
                    self.production()
                drafts = [item for item in self.api.made if item["tag_name"] == "v0.1.0"]
                self.assertEqual([(item["draft"], item["published_at"]) for item in drafts], [(True, None)])
                self.assertNotIn("v0.1.0", self.api.tags())
                uploaded = list(drafts[0]["assets"])
                if call == "upload SHA256SUMS":
                    drafts[0]["assets"].append({"id": 99, "name": "SHA256SUMS", "state": "starter", "size": 0})
                del self.api.fails[call]
                self.production()
                self.assertEqual(len([item for item in self.api.made if item["tag_name"] == "v0.1.0"]), 1)
                found = self.check("v0.1.0", False, "true")
                self.assertEqual(found["assets"][:len(uploaded)], uploaded)

    def test_a_draft_does_not_lose_its_commit_or_assets(self):
        self.api.published("v0.1.0-rc.1", prerelease=True, commit=COMMIT)
        draft = self.api.create({"tag_name": "v0.1.0", "target_commitish": "a" * 40,
                                 "draft": True, "prerelease": False})
        with self.assertRaisesRegex(ValueError, "different release inputs"):
            self.production()
        self.assertEqual(self.api.releases()[-1], draft)
        self.api.made[-1]["target_commitish"] = COMMIT
        self.api.upload(draft, Asset("labrack"))
        self.api.made[-1]["assets"][0]["digest"] = "sha256:different"
        before = self.api.releases()
        with self.assertRaisesRegex(ValueError, "different contents"):
            self.production()
        self.assertEqual(self.api.releases(), before)

    def test_candidate_reserves_a_draft_of_another_commit(self):
        self.api.fails["upload SHA256SUMS"] = "HTTP 502"
        with self.assertRaises(github.Failure):
            self.candidate(COMMIT)
        draft = self.api.releases()[0]
        del self.api.fails["upload SHA256SUMS"]
        self.assertEqual(self.candidate("a" * 40), "v0.1.0-rc.2")
        self.assertEqual(self.api.releases()[0], draft)

    def test_says_why_github_may_refuse_a_commit(self):
        self.api.published("v0.1.0-rc.1", prerelease=True, commit=COMMIT)
        self.api.fails["create"] = "HTTP 403: Resource not accessible by integration"
        with self.assertRaisesRegex(github.Failure, r"403(.|\n)*\.github/workflows/"):
            self.production()


class Site(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.apps = generate.apps(ROOT)

    def site(self, releases, **apps_of):
        made = generate.files("kevinorr-dev/labrack", releases,
                              lambda tag: apps_of.get(tag.replace(".", "_").replace("-", "_"), self.apps))
        self.assertEqual(set(made), {"catalog.json", "index.html"})
        catalog = json.loads(made["catalog.json"])
        self.assertNotIn("channels", catalog)
        return catalog, made["index.html"]

    def command(self, tag):
        return (f'labrack_script=$(curl -fsSL https://github.com/kevinorr-dev/labrack/releases/download/{tag}/labrack) '
                '&& bash -c "$labrack_script" labrack up mailpit')

    def test_before_the_first_production_release(self):
        catalog, page = self.site([release("v0.1.0-rc.1", True), release("v0.1.0", draft=True)])
        self.assertEqual(catalog, {"release": None, "apps": []})
        self.assertIn("no production release yet", page)
        self.assertNotIn("v0.1.0-rc.1", page)
        self.assertNotIn("curl -fsSL", page)

    def test_with_production_releases_uses_semver_and_names_no_rc(self):
        releases = [release("v0.9.0", at="2026-03-01T00:00:00Z"),
                    release("v0.10.0", at="2026-02-01T00:00:00Z"),
                    release("v0.11.0-rc.1", True, at="2026-04-01T00:00:00Z")]
        catalog, page = self.site(releases)
        self.assertEqual(catalog["release"], "v0.10.0")
        [mailpit] = catalog["apps"]
        self.assertEqual(mailpit["install"], {"tag": "v0.10.0", "command": self.command("v0.10.0")})
        self.assertIn("Release v0.10.0", page)
        self.assertIn(html.escape(self.command("v0.10.0")), page)
        self.assertNotIn("rc.1", page)
        self.assertNotIn("rc.1", json.dumps(catalog))

    def test_text_of_a_manifest_is_escaped(self):
        app = {**self.apps[0], "summary": '<script>"$&', "install": None}
        self.assertIn("&lt;script&gt;&quot;$&amp;", generate.section(app))
