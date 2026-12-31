"""fetch.Web without a network: GitHub's API and Docker Hub's, serving what a test publishes."""
import email.message
import hashlib
import io
import json
import tarfile
import urllib.error


class Answer(io.BytesIO):
    """What urlopen() gives: the content, its headers, and how much of the advertised length is still to come."""

    def __init__(self, body, headers):
        super().__init__(body)
        self.headers = headers
        self.advertised = int(headers.get("Content-Length") or len(body))

    @property
    def length(self):
        return self.advertised - self.tell()


class Web:
    """`answers` holds (status, headers, body) for each path, and `requests` lists every path asked for."""
    url = "https://upstream.example.com"

    def __init__(self):
        self.answers, self.requests = {}, []
        self.put("/token?service=fixture&scope=pull", {"token": "fixture"})

    def open(self, url, headers):
        if not url.startswith(self.url):
            raise urllib.error.URLError("Connection refused")
        path = url.removeprefix(self.url)
        self.requests.append(path)
        status, given, body = self.answers.get(path, (404, {}, b'{"message": "Not Found"}'))
        if path.startswith("/v2/") and headers.get("Authorization") != "Bearer fixture":
            status, body = 401, b"{}"
            given = {"WWW-Authenticate": f'Bearer realm="{self.url}/token",service="fixture",scope="pull"'}
        message = email.message.Message()
        for name, value in given.items():
            message[name] = value
        if status >= 400:
            raise urllib.error.HTTPError(url, status, {404: "Not Found"}.get(status, ""), message, io.BytesIO(body))
        return Answer(body, message)

    def put(self, path, body, status=200, **headers):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.answers[path] = (status, {name.replace("_", "-"): value for name, value in headers.items()}, body)
        return "sha256:" + hashlib.sha256(body).hexdigest()

    def releases(self, repository, *pages):
        """Publish pages of releases. A release is a tag, or a dict over the defaults of one."""
        for number, page in enumerate(pages, 1):
            path = f"/repos/{repository}/releases?per_page=100"
            headers = {"Link": f'<{self.url}{path}&page={number + 1}>; rel="next"'} if number < len(pages) else {}
            body = []
            for item in page:
                item = {"tag_name": item} if isinstance(item, str) else item
                body.append({"id": item["tag_name"], "draft": False, "prerelease": False, "assets": [], **item})
            self.put(path if number == 1 else f"{path}&page={number}", body, **headers)

    def image(self, tag, name="axllent/mailpit", platforms=("linux/amd64", "linux/arm64"), size=1000,
              **claims):
        """Publish an image with one layer of that size. Returns its digest.

        The sizes are the true ones, unless config_size or manifest_size is given.
        A platform is os/architecture[/variant], or a pair of what the index says and what the image's config says.
        """
        def described(platform):
            return dict(zip(("os", "architecture", "variant"), platform.split("/"), strict=False))

        def blob(kind, value):
            body = json.dumps(value).encode()
            digest = "sha256:" + hashlib.sha256(body).hexdigest()
            self.put(f"/v2/{name}/{kind}/{digest}", body)
            return digest, len(body)
        manifests = []
        for number, platform in enumerate(platforms):
            stated, actual = (platform, platform) if isinstance(platform, str) else platform
            config, length = blob("blobs", {"for": f"{tag} {number}", **described(actual)})
            layer = {"digest": "sha256:" + hashlib.sha256(tag.encode()).hexdigest(), "size": size}
            digest, length = blob("manifests", {"config": {"digest": config,
                                                           "size": claims.get("config_size", length)},
                                                "layers": claims.get("layers", [layer])})
            manifests.append({"digest": digest, "size": claims.get("manifest_size", length),
                              "platform": described(stated)})
        index = json.dumps({"tag": tag, "manifests": manifests}).encode()
        digest = "sha256:" + hashlib.sha256(index).hexdigest()
        self.put(f"/v2/{name}/manifests/{tag}", index, Docker_Content_Digest=digest)
        return digest

    def config_size(self, tag, name="axllent/mailpit"):
        """What the first platform's image config adds to the download of a published image."""
        [size] = [len(answer[2]) for path, answer in self.answers.items()
                  if path.startswith(f"/v2/{name}/blobs/") and f'"{tag} 0"'.encode() in answer[2]]
        return size

    def engine(self, tag, trees):
        """Publish directories, given as {name: path}, as the archive of a Labrack release."""
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w:gz", compresslevel=1) as tar:
            for name, path in sorted(trees.items()):
                tar.add(path, name)
        archive, digest = f"labrack-{tag}.tar.gz", hashlib.sha256(data.getvalue()).hexdigest()
        files = {archive: data.getvalue(), "SHA256SUMS": f"{digest}  {archive}\n".encode()}
        for name, content in files.items():
            self.put(f"/{tag}/{name}", content)
        return {"tag_name": tag, "assets": [
            {"name": name, "browser_download_url": f"{self.url}/{tag}/{name}", "size": len(content)}
            for name, content in files.items()]}
