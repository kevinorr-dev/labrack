"""Releases and the catalog site: the next tag, what is refused, what a failure leaves, and what the site says."""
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


def release(tag, prerelease=False, draft=False, at="2026-01-01T00:00:00Z"):
    return {"tag_name": tag, "prerelease": prerelease, "draft": draft, "published_at": None if draft else at}


class Tags(unittest.TestCase):
    def test_the_next_release_candidate(self):
        done = [release("v0.5.0"), release("v0.4.9"), release("v0.10.0", draft=True), release("v0.9.0", True)]
        for latest, releases, git, expected in (
                (None, [], [], "v0.1.0-rc.1"),
                (None, [], ["v0.1.0-rc.2", "v0.1.0-rc.10", "v0.2.0-rc.30", "v0.1.0-rc.x"], "v0.1.0-rc.11"),
                (None, [release("v0.1.0-rc.4", True)], [], "v0.1.0-rc.5"),
                (None, [release("v0.1.0-rc.1", True, draft=True)], [], "v0.1.0-rc.1"),
                ("v0.5.0", done, ["v0.5.0"], "v0.6.0-rc.1"),
                ("v0.5.0", done, ["v0.6.0-rc.1"], "v0.6.0-rc.2")):
            with self.subTest(expected):
                self.assertEqual(tags.next_rc(latest, releases, git), expected)

    def test_the_channels(self):
        releases = [release("v0.9.0"), release("v0.10.0"), release("v0.11.0", draft=True),
                    release("v0.11.0-rc.2", True, at="2026-02-01T00:00:00Z"),
                    release("v0.11.0-rc.1", True, at="2026-03-01T00:00:00Z"), release("nightly", True)]
        api = GitHub()
        api.made = releases
        releases[0]["make_latest"] = "true"
        self.assertEqual((tags.latest_production(api, releases), tags.newest_rc(releases)),
                         ("v0.9.0", "v0.11.0-rc.1"))
        api.fails["latest"] = "HTTP 404"
        with self.assertRaisesRegex(github.Failure, "404"):
            tags.latest_production(api, releases)


class Publish(unittest.TestCase):
    def setUp(self):
        self.api = GitHub()

    def production(self, version="v0.1.0", ref="v0.1.0-rc.1", branch="refs/heads/main"):
        return publish.production(self.api, build, version, ref, Path("tested"), COMMIT, Path("out"), branch)

    def candidate(self, commit=COMMIT):
        return publish.candidate(self.api, build, ROOT, commit, Path("out"))

    def check(self, tag, prerelease, latest):
        [found] = [item for item in self.api.made if item["tag_name"] == tag]
        self.assertEqual((found["draft"], found["prerelease"], found["make_latest"], found["target_commitish"]),
                         (False, prerelease, latest, COMMIT))
        self.assertEqual(sorted(asset["name"] for asset in found["assets"]),
                         sorted(name.format(tag) for name in ASSETS))

    def test_candidates_and_a_production_release(self):
        self.assertEqual((self.candidate(), self.candidate()), ("v0.1.0-rc.1", "v0.1.0-rc.2"))
        self.check("v0.1.0-rc.2", True, "false")
        self.assertEqual(self.production(), "v0.1.0")
        self.check("v0.1.0", False, "true")
        self.assertEqual(self.candidate(), "v0.2.0-rc.1")
        self.production(version="v0.0.9")
        self.assertEqual(self.candidate(), "v0.1.0-rc.3")

    def test_refuses_before_it_creates_anything(self):
        self.api.published("v0.1.0")
        self.api.git_tags["v0.2.0"] = COMMIT
        before = self.api.releases()
        for text, words in (("already published", {}), ("already exists", {"version": "v0.2.0"}),
                            ("on main", {"version": "v0.3.0", "branch": "refs/heads/other"}),
                            ("as the ref", {"version": "v0.3.0", "ref": " "}),
                            *(("not a production version", {"version": version}) for version in
                              ("", "0.3.0", "v0.3", "v0.03.0", "v0.3.0-rc.1", "v0.3.0+1", "v0.3.0\n", "v0.3.0 $(x)"))):
            with self.subTest(words), self.assertRaisesRegex(ValueError, text):
                self.production(**words)
        self.assertEqual(self.api.releases(), before)

    def test_checkout_input(self):
        self.assertEqual(publish.tested_ref(COMMIT), COMMIT)
        self.assertEqual(publish.tested_ref("v0.1.0-rc.1"), "refs/tags/v0.1.0-rc.1")
        for ref in ("", "main", "v0.1.0-rc.1\n"):
            with self.subTest(ref), self.assertRaisesRegex(ValueError, "as the ref"):
                publish.tested_ref(ref)

    def test_a_failure_leaves_a_draft_that_the_next_run_publishes(self):
        for call in ("upload SHA256SUMS", "publish"):
            with self.subTest(call):
                self.api = GitHub()
                self.api.fails[call] = "HTTP 502"
                with self.assertRaisesRegex(github.Failure, "502"):
                    self.production()
                self.assertEqual([(item["draft"], item["published_at"]) for item in self.api.made], [(True, None)])
                self.assertEqual(self.api.tags(), [])
                uploaded = self.api.releases()[0]["assets"]
                if call == "upload SHA256SUMS":
                    self.api.made[0]["assets"].append(
                        {"id": 99, "name": "SHA256SUMS", "state": "starter", "size": 0})
                del self.api.fails[call]
                self.production()
                self.assertEqual(len(self.api.made), 1)
                self.check("v0.1.0", False, "true")
                self.assertEqual(self.api.made[0]["assets"][:len(uploaded)], uploaded)

    def test_a_draft_does_not_lose_its_commit_or_assets(self):
        draft = self.api.create({"tag_name": "v0.1.0", "target_commitish": "a" * 40,
                                 "draft": True, "prerelease": False})
        with self.assertRaisesRegex(ValueError, "different release inputs"):
            self.production()
        self.assertEqual(self.api.releases(), [draft])
        self.api.made[0]["target_commitish"] = COMMIT
        self.api.upload(draft, Asset("labrack"))
        self.api.made[0]["assets"][0]["digest"] = "sha256:different"
        before = self.api.releases()
        with self.assertRaisesRegex(ValueError, "different contents"):
            self.production()
        self.assertEqual(self.api.releases(), before)

    def test_candidate_reserves_a_draft_of_another_commit(self):
        self.api.fails["upload SHA256SUMS"] = "HTTP 502"
        with self.assertRaises(github.Failure):
            self.candidate()
        draft = self.api.releases()[0]
        del self.api.fails["upload SHA256SUMS"]
        self.assertEqual(self.candidate("a" * 40), "v0.1.0-rc.2")
        self.assertEqual(self.api.releases()[0], draft)

    def test_says_why_github_may_refuse_a_commit(self):
        self.api.fails["create"] = "HTTP 403: Resource not accessible by integration"
        with self.assertRaisesRegex(github.Failure, r"403(.|\n)*\.github/workflows/"):
            self.production()


class Site(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.apps = generate.apps(ROOT)

    def site(self, releases, stable=None, **apps_of):
        catalog = [dict(app) for app in self.apps]
        made = generate.files("kevinorr-dev/labrack", catalog, releases, stable,
                              lambda tag: apps_of.get(tag.replace(".", "_").replace("-", "_"), {"mailpit"}))
        channels = [json.loads(made[f"channels/{name}.json"])["tag"] for name in ("stable", "rc")]
        [mailpit] = [app for app in json.loads(made["catalog.json"])["apps"] if app["id"] == "mailpit"]
        return channels, mailpit, made["index.html"]

    def command(self, tag):
        return (f'labrack_script=$(curl -fsSL https://github.com/kevinorr-dev/labrack/releases/download/{tag}/labrack) '
                '&& bash -c "$labrack_script" labrack up mailpit')

    def test_before_the_first_production_release(self):
        channels, mailpit, page = self.site([release("v0.1.0-rc.1", True), release("v0.1.0", draft=True)])
        self.assertEqual(channels, [None, "v0.1.0-rc.1"])
        self.assertEqual(mailpit["install"]["command"], self.command("v0.1.0-rc.1"))
        self.assertIn("no production release yet", page)
        self.assertIn("Testing build", page)
        self.assertEqual(page.count("curl -fsSL"), 1)

    def test_with_a_production_release(self):
        releases = [release("v0.1.0"), release("v0.2.0-rc.1", True), release("v0.1.1")]
        channels, mailpit, page = self.site(releases, stable="v0.1.0")
        self.assertEqual(channels, ["v0.1.0", "v0.2.0-rc.1"])
        self.assertEqual(mailpit["install"]["command"], self.command("v0.1.0"))
        self.assertNotIn("Testing build", page)
        self.assertNotIn("v0.2.0-rc.1/labrack", page)
        # An app that the production release lacks is offered from the candidate that has it
        _, mailpit, page = self.site(releases, stable="v0.1.0", v0_1_0=set())
        self.assertEqual(mailpit["install"]["command"], self.command("v0.2.0-rc.1"))
        self.assertIn("Testing build", page)

    def test_before_any_release(self):
        channels, mailpit, page = self.site([])
        self.assertEqual((channels, mailpit["install"]), ([None, None], None))
        self.assertIn("No release has this app yet", page)

    def test_text_of_a_manifest_is_escaped(self):
        app = {**self.apps[0], "summary": '<script>"$&', "install": None}
        self.assertIn("&lt;script&gt;&quot;$&amp;", generate.section(app))
