"""The calls to GitHub's releases, through `gh`, which takes its token from GH_TOKEN."""
import json
import subprocess
from urllib.parse import quote


class Failure(Exception):
    """A call that GitHub did not answer as asked."""


class GitHub:
    def __init__(self, repository):
        self.repository = repository

    def _api(self, path, *options, body=None):
        command = ["gh", "api", path, *options]
        if body is not None:
            command.extend(["-H", "Content-Type: application/json", "--input", "-"])
        done = subprocess.run(command, input=None if body is None else json.dumps(body), capture_output=True, text=True)
        if done.returncode:
            raise Failure(f"gh api {path}: {done.stderr.strip()}")
        try:
            return json.loads(done.stdout) if done.stdout.strip() else None
        except ValueError:
            raise Failure(f"gh api {path}: the answer is not JSON") from None

    def _all(self, path):
        pages = self._api(f"repos/{self.repository}/{path}", "--paginate", "--slurp")
        if not isinstance(pages, list) or any(not isinstance(page, list) for page in pages):
            raise Failure(f"gh api {path}: expected pages of results")
        return [item for page in pages for item in page]

    def releases(self):
        """Every release, with drafts when the token may see them."""
        return self._all("releases?per_page=100")

    def latest_release(self):
        return self._api(f"repos/{self.repository}/releases/latest")

    def tags(self):
        return [ref["ref"].removeprefix("refs/tags/") for ref in self._all("git/matching-refs/tags/v")]

    def create(self, fields):
        """A new release from these fields of GitHub's. Returns it."""
        return self._api(f"repos/{self.repository}/releases", "--method", "POST", body=fields)

    def update(self, release, fields):
        return self._api(f"repos/{self.repository}/releases/{release['id']}", "--method", "PATCH", body=fields)

    def delete_asset(self, asset):
        self._api(f"repos/{self.repository}/releases/assets/{asset['id']}", "--method", "DELETE")

    def upload(self, release, path):
        url = (f"https://uploads.github.com/repos/{self.repository}/releases/{release['id']}/assets"
               f"?name={quote(path.name)}")
        return self._api(url, "--method", "POST", "-H", "Content-Type: application/octet-stream", "--input", str(path))
