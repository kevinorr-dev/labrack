"""Find the newest stable upstream release and pin what it is made of.

Every function returns a complete answer or raises Failure with the exact reason. None falls back to an older
version: when the newest release lacks something, that is the error.
"""
import gzip
import hashlib
import os
import platform
import re
import urllib.error
from urllib.parse import quote, urlencode, urljoin, urlsplit

from . import Failure, fetch, versions

GITHUB_API = os.environ.get("LABRACK_GITHUB_API") or "https://api.github.com"
DOCKER_HUB = os.environ.get("LABRACK_DOCKER_HUB") or "https://registry-1.docker.io"
ARCHITECTURES = {"x86_64": "amd64", "aarch64": "arm64", "armv7l": "arm", "i686": "386"}
DEBIAN = {"arm": "armhf", "386": "i386"}  # Debian's names, where they are others
MANIFESTS = ", ".join(("application/vnd.oci.image.index.v1+json", "application/vnd.oci.image.manifest.v1+json",
                       "application/vnd.docker.distribution.manifest.list.v2+json",
                       "application/vnd.docker.distribution.manifest.v2+json"))
PAGES = 100


def architecture():
    machine = platform.machine()
    return ARCHITECTURES.get(machine, machine)


def _pages(url, get):
    """Each page's JSON, following `Link: rel="next"` on the same host."""
    host = urlsplit(url)[:2]
    for _ in range(PAGES):
        body, headers = get(url)
        yield url, fetch.parse(url, body)
        following = re.search(r'<([^>]+)>\s*;[^,]*\brel=(?:"next"|next\b)', headers.get("Link") or "")
        if not following:
            return
        url = urljoin(url, following[1])
        if urlsplit(url)[:2] != host:
            raise Failure(f"the release list continues on another host: {url}")
    raise Failure(f"{url}: the release list has more than {PAGES} pages")


def newest(tags, source):
    """The highest stable tag, and the tags that are not versions at all."""
    stable = [tag for tag in tags if versions.is_stable(tag)]
    if not stable:
        raise Failure(f"{source} has no stable release")
    best = max(versions.semver(tag) for tag in stable)
    top = sorted(tag for tag in stable if versions.semver(tag) == best)
    if len(top) > 1:
        raise Failure(f"{source} has conflicting metadata: {' and '.join(top)} are the same version")
    return top[0], sorted(tag for tag in tags if versions.semver(tag) is None)


def github_release(repository):
    """The newest stable release of owner/name: its GitHub metadata, and the ignored tags."""
    source = f"GitHub releases of {repository}"
    url = f"{GITHUB_API}/repos/{repository}/releases?per_page=100"
    found = {}
    for page, releases in _pages(url, _github_get):
        if not isinstance(releases, list):
            raise Failure(f"{page}: expected a list of releases")
        for release in releases:
            if (not isinstance(release, dict) or not isinstance(release.get("tag_name"), str)
                    or not isinstance(release.get("draft"), bool) or not isinstance(release.get("prerelease"), bool)):
                raise Failure(f"{page}: a release lacks tag_name, draft or prerelease")
            if release["draft"]:
                continue  # a draft has no tag of its own yet, and may name one that is already released
            seen = found.setdefault(release["tag_name"], release)
            if any(seen.get(key) != release.get(key) for key in ("id", "prerelease")):
                raise Failure(f"{source} has conflicting metadata: {release['tag_name']} is listed twice, differently")
    tag, ignored = newest([tag for tag, release in found.items() if not release["prerelease"]], source)
    return found[tag], ignored


def _github_get(url):
    try:
        return fetch.get(url, {"Accept": "application/vnd.github+json"})
    except urllib.error.HTTPError as error:
        raise Failure(f"{url}: HTTP {error.code} {error.reason}") from None


class Registry:
    """The read side of one image repository, such as docker.io/axllent/mailpit."""

    def __init__(self, image):
        host, _, self.name = image.partition("/")
        if not self.name or not ("." in host or ":" in host):
            raise Failure(f"image {image} must start with its registry, such as docker.io/")
        if host == "docker.io":
            self.base = DOCKER_HUB
            self.name = self.name if "/" in self.name else f"library/{self.name}"
        else:
            self.base = f"https://{host}"
        self.image, self.token = image, None

    def get(self, url):
        for _ in range(2):
            headers = {"Accept": MANIFESTS}
            if self.token:
                headers["Authorization"] = f"Bearer {self.token}"
            try:
                return fetch.get(url, headers)
            except urllib.error.HTTPError as error:
                challenge = error.headers.get("WWW-Authenticate") or ""
                if self.token or not challenge.lower().startswith("bearer "):
                    break
            self.token = self._sign_in(challenge)
        raise Failure(f"{url}: the registry refused access to {self.image}")

    def _sign_in(self, challenge):
        fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm = fields.get("realm", "")
        if self.base.startswith("https:") and not realm.startswith("https:"):
            raise Failure(f"{self.base}: asks to sign in at {realm or 'nowhere'}, which is not https")
        query = {key: fields[key] for key in ("service", "scope") if key in fields}
        url = f"{realm}{'&' if '?' in realm else '?'}{urlencode(query)}" if query else realm
        try:
            answer = fetch.parse(url, fetch.get(url)[0])
        except urllib.error.HTTPError as error:
            raise Failure(f"{url}: HTTP {error.code} {error.reason}") from None
        token = answer.get("token") or answer.get("access_token") if isinstance(answer, dict) else None
        if not token:
            raise Failure(f"{url}: gave no token")
        return token

    def tags(self):
        found = []
        for page, answer in _pages(f"{self.base}/v2/{self.name}/tags/list?n=1000", self.get):
            tags = answer.get("tags") if isinstance(answer, dict) else None
            if not isinstance(tags, list) or not all(isinstance(tag, str) for tag in tags):
                raise Failure(f"{page}: expected a list of tags")
            found += tags
        return sorted(set(found))

    def _read(self, kind, reference):
        """A manifest or blob as (JSON, digest), checked against the digest it was asked for or served with."""
        url = f"{self.base}/v2/{self.name}/{kind}/{quote(reference, safe=':')}"
        body, headers = self.get(url)
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        stated = reference if reference.startswith("sha256:") else headers.get("Docker-Content-Digest")
        if stated and stated != digest:
            raise Failure(f"{url}: conflicting metadata: the content is {digest}, the registry says {stated}")
        answer = fetch.parse(url, body)
        if not isinstance(answer, dict):
            raise Failure(f"{url}: expected an object")
        return answer, digest

    def pin(self, tag, arch):
        """The tag's digest, and what the architecture's image downloads."""
        try:
            top, digest = self._read("manifests", tag)
        except fetch.NotFound:
            raise Failure(f"{self.image} has no tag {tag}") from None
        try:
            if "manifests" in top:
                platforms = {f"{m['platform']['os']}/{m['platform']['architecture']}": m["digest"]
                             for m in reversed(top["manifests"]) if m.get("platform")}
                if f"linux/{arch}" not in platforms:
                    offered = ", ".join(sorted(p for p in platforms if "unknown" not in p)) or "none"
                    raise Failure(f"{self.image}:{tag} has no linux/{arch} image (it has {offered})")
                image, _ = self._read("manifests", platforms[f"linux/{arch}"])
            else:
                image = top
                config, _ = self._read("blobs", image["config"]["digest"])
                if (config.get("os"), config.get("architecture")) != ("linux", arch):
                    raise Failure(f"{self.image}:{tag} has no linux/{arch} image "
                                  f"(it has {config.get('os')}/{config.get('architecture')})")
            size = image["config"]["size"] + sum(layer["size"] for layer in image["layers"])
        except (KeyError, TypeError) as error:
            raise Failure(f"{self.image}:{tag}: the registry's manifest is malformed: {error!r}") from None
        return digest, size


def debian_package(source, arch):
    """The newest version of a package in an apt repository, by dpkg's ordering."""
    arch = DEBIAN.get(arch, arch)
    url = (f"{source['url'].rstrip('/')}/dists/{source['suite']}/{source.get('component', 'main')}"
           f"/binary-{arch}/Packages.gz")
    try:
        text = gzip.decompress(fetch.get(url)[0]).decode()
    except urllib.error.HTTPError as error:
        raise Failure(f"{url}: HTTP {error.code} {error.reason}") from None
    except (OSError, EOFError, ValueError) as error:
        raise Failure(f"{url}: not a gzip package index: {error}") from None
    found = {}
    for stanza in text.split("\n\n"):
        given = re.findall(r"^([A-Za-z0-9-]+):[ \t]*(.*?)[ \t\r]*$", stanza, re.M)
        fields = dict(given)
        if ("Package", source["package"]) not in given:
            continue
        try:
            item = _debian_item(fields)
        except (KeyError, ValueError) as error:
            problem = f"it has no {error.args[0]}" if isinstance(error, KeyError) else error
            raise Failure(f"{url}: package {source['package']} is malformed: {problem}") from None
        if len(fields) != len(given):
            raise Failure(f"{url}: conflicting metadata: {source['package']} {item['version']} has a field twice")
        if item["architecture"] not in (arch, "all"):
            raise Failure(f"{url}: conflicting metadata: {source['package']} {item['version']} is for "
                          f"{item['architecture']}, in the index of {arch}")
        if found.setdefault(item["version"], item) != item:
            raise Failure(f"{url}: conflicting metadata: {source['package']} {item['version']} is listed twice")
    if not found:
        raise Failure(f"{url}: has no package {source['package']} for {arch}")
    return found[max(found, key=versions.debian_key)]


def _debian_item(fields):
    """What a pin needs from a package's stanza. Raises KeyError or ValueError for what is missing or invalid."""
    item = {"version": fields["Version"], "architecture": fields["Architecture"], "sha256": fields["SHA256"],
            "size": fields["Size"], "filename": fields["Filename"]}
    versions.debian_compare(item["version"], "0")  # refuses what is not a version
    for key, pattern in (("architecture", r"[a-z0-9][a-z0-9-]*"), ("sha256", r"[0-9a-f]{64}"),
                         ("size", r"[1-9][0-9]*"), ("filename", r"\S+")):
        if not re.fullmatch(pattern, item[key]):
            raise ValueError(f"its {key} is {item[key]!r}")
    return item | {"size": int(item["size"])}


def app(upstream, components, arch=None):
    """The newest stable version of an app and its pinned components."""
    arch = arch or architecture()
    upstream = {"source": "github", "repository": upstream} if isinstance(upstream, str) else upstream
    ignored = []
    if upstream["source"] == "github":
        release, ignored = github_release(upstream["repository"])
        version = release["tag_name"]
    elif upstream["source"] == "oci":
        version, _ = newest(Registry(upstream["image"]).tags(), f"image {upstream['image']}")
    else:
        version = debian_package(upstream, arch)["version"]
    artifacts, size = {}, 0
    for name, component in components.items():
        if component["type"] == "oci":
            tag = component["tag"].replace("{version}", version).replace("{number}", version.removeprefix("v"))
            digest, bytes_ = Registry(component["image"]).pin(tag, arch)
            artifacts[name] = {"type": "oci", "image": component["image"], "tag": tag, "digest": digest}
        else:
            package = debian_package(component, arch)
            bytes_ = package["size"]
            artifacts[name] = {"type": "deb", "package": component["package"], "version": package["version"],
                               "sha256": package["sha256"]}
        size += bytes_
    return {"app_version": version, "artifacts": artifacts, "download_size": size, "ignored_tags": ignored}


def engine(repository):
    """The newest production release of Labrack, with the digest its SHA256SUMS gives the archive."""
    release, _ = github_release(repository)
    tag = release["tag_name"]
    try:
        assets = {asset["name"]: asset for asset in release["assets"]}
        archive = f"labrack-{tag}.tar.gz"
        for name in (archive, "SHA256SUMS"):
            if name not in assets:
                raise Failure(f"release {tag} of {repository} has no {name}")
        url = assets[archive]["browser_download_url"]
        sums = _github_get(assets["SHA256SUMS"]["browser_download_url"])[0].decode()
        size, stated = int(assets[archive]["size"]), assets[archive].get("digest")
    except (KeyError, TypeError, ValueError) as error:
        raise Failure(f"release {tag} of {repository} is malformed: {error!r}") from None
    listed = {digest for digest, name in re.findall(r"^([0-9a-f]{64}) [ *](.+)$", sums, re.M) if name == archive}
    if len(listed) != 1:
        raise Failure(f"release {tag} of {repository}: SHA256SUMS has {len(listed)} digests for {archive}")
    sha256 = listed.pop()
    if stated and stated != f"sha256:{sha256}":
        raise Failure(f"release {tag} of {repository} has conflicting metadata: "
                      f"SHA256SUMS says {sha256}, GitHub says {stated}")
    return {"release": tag, "url": url, "sha256": sha256, "size": size}

