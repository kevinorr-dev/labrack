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
# The variants of an architecture that every such guest runs, best first. No variant means the first.
VARIANTS = {"amd64": ("v1",), "arm64": ("v8",), "arm": ("v7", "v6", "v5")}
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


def github_release(web, repository, required=True):
    """The newest stable release of owner/name: its tag, every listing of it, and the ignored tags.

    When required is false and no stable release exists, returns (None, [], ignored). A release is listed twice when
    the list moves while its pages are read.
    """
    source = f"GitHub releases of {repository}"
    url = f"{GITHUB_API}/repos/{repository}/releases?per_page=100"
    found, tags = {}, {}  # the listings of each tag, and the tag of each release ID
    for page, releases in _pages(url, lambda page: _github_get(web, page)):
        if not isinstance(releases, list):
            raise Failure(f"{page}: expected a list of releases")
        for release in releases:
            if (not isinstance(release, dict) or not isinstance(release.get("tag_name"), str)
                    or not isinstance(release.get("draft"), bool) or not isinstance(release.get("prerelease"), bool)):
                raise Failure(f"{page}: a release lacks tag_name, draft or prerelease")
            if release["draft"]:
                continue  # a draft has no tag of its own yet, and may name one that is already released
            listings = found.setdefault(release["tag_name"], [])
            listings.append(release)
            if any(listings[0].get(key) != release.get(key) for key in ("id", "prerelease")):
                raise Failure(f"{source} has conflicting metadata: {release['tag_name']} is listed twice, differently")
            number = release.get("id")
            if not isinstance(number, int | str | None):
                raise Failure(f"{page}: a release's id is {number!r}")
            if number is not None and tags.setdefault(number, release["tag_name"]) != release["tag_name"]:
                raise Failure(f"{source} has conflicting metadata: release {number} is listed as {tags[number]} "
                              f"and as {release['tag_name']}")
    candidates = [tag for tag, listings in found.items() if not listings[0]["prerelease"]]
    if not required and not any(versions.is_stable(tag) for tag in candidates):
        return None, [], sorted(tag for tag in candidates if versions.semver(tag) is None)
    tag, ignored = newest(candidates, source)
    return tag, found[tag], ignored


def _github_get(web, url):
    try:
        return fetch.get(web, url, {"Accept": "application/vnd.github+json"})
    except urllib.error.HTTPError as error:
        raise Failure(f"{url}: HTTP {error.code} {error.reason}") from None


def _verify(url, body, claims, source, sizes=()):
    """The digest of what was downloaded. It and the size have to be those of every claim that was made."""
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    for stated in claims:
        if stated and stated != digest:
            raise Failure(f"{url}: conflicting metadata: the content is {digest}, {source} says {stated}")
    for size in sizes:
        if _bytes(size) != len(body):
            raise Failure(f"{url}: conflicting metadata: the content has {len(body)} bytes, {source} says {size}")
    return digest


class Registry:
    """The read side of one image repository, such as docker.io/axllent/mailpit."""

    def __init__(self, web, image):
        self.web = web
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
                return fetch.get(self.web, url, headers)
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
            answer = fetch.parse(url, fetch.get(self.web, url)[0])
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

    def _read(self, kind, reference, sizes=()):
        """A manifest or blob as (JSON, digest), checked against the digests and sizes that were given for it."""
        url = f"{self.base}/v2/{self.name}/{kind}/{quote(reference, safe=':')}"
        body, headers = self.get(url)
        asked = [reference] if reference.startswith("sha256:") else []
        digest = _verify(url, body, asked + headers.get_all("Docker-Content-Digest", []), "the registry",
                         sizes)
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
            image, stated = top, None
            if "manifests" in top:
                stated, chosen = self._choose(tag, top["manifests"], arch)
                image, _ = self._read("manifests", _sha256(chosen), [
                    item["size"] for item in top["manifests"] if item.get("digest") == chosen and "size" in item])
            size = _bytes(image["config"]["size"])
            config, _ = self._read("blobs", _sha256(image["config"]["digest"]), [size])
            actual = _platform(config)
            # A config may leave out the variant that the index gives.
            if stated and actual != stated and (config.get("variant") or actual[:2] != stated[:2]):
                raise Failure(f"{self.image}:{tag} has conflicting metadata: its index says {_named(stated)}, "
                              f"and that image's config says {_named(actual)}")
            if _rank(actual, arch) is None:
                raise Failure(f"{self.image}:{tag} has no linux/{arch} image (it has {_named(actual)})")
            if not image["layers"]:
                raise ValueError("the image has no layers")
            for layer in image["layers"]:
                _sha256(layer["digest"])
                size += _bytes(layer["size"])
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise Failure(f"{self.image}:{tag}: the registry's manifest is malformed: {error!r}") from None
        return digest, size

    def _choose(self, tag, manifests, arch):
        """The platform and digest in an index that Docker runs on this architecture."""
        found = {}
        for item in manifests:
            if not item.get("platform"):
                continue
            platform_ = _platform(item["platform"])
            other = found.setdefault(platform_, item["digest"])
            if other != item["digest"] and _rank(platform_, arch) is not None:
                raise Failure(f"{self.image}:{tag} has conflicting metadata: its index has two images for "
                              f"{_named(platform_)}: {other} and {item['digest']}")
        usable = [platform_ for platform_ in found if _rank(platform_, arch) is not None]
        if not usable:
            offered = ", ".join(sorted(_named(platform_) for platform_ in found if "unknown" not in platform_))
            raise Failure(f"{self.image}:{tag} has no linux/{arch} image (it has {offered or 'none'})")
        best = min(usable, key=lambda platform_: _rank(platform_, arch))
        return best, found[best]


def _platform(value):
    """(os, architecture, variant) of an index entry or an image config, with the variant that none stands for."""
    system, arch, variant = value.get("os"), value.get("architecture"), value.get("variant") or ""
    if variant.isdigit():
        variant = f"v{variant}"
    return system, arch, variant or VARIANTS.get(arch, ("",))[0]


def _rank(platform_, arch):
    """How well a platform suits a guest of this architecture, 0 being best, or None when it doesn't run there."""
    system, offered, variant = platform_
    variants = VARIANTS.get(arch, ("",))
    return variants.index(variant) if (system, offered) == ("linux", arch) and variant in variants else None


def _named(platform_):
    system, arch, variant = platform_
    return f"{system}/{arch}" + (f"/{variant}" if variant != VARIANTS.get(arch, ("",))[0] else "")


def _sha256(digest):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError(f"{digest!r} is not a SHA-256 digest")
    return digest


def _bytes(size):
    if type(size) is not int or size < 0:  # a bool is an int too
        raise ValueError(f"size {size!r} is not a number of bytes")
    return size


def debian_package(web, source, arch):
    """The newest version of a package in an apt repository, by dpkg's ordering."""
    arch = DEBIAN.get(arch, arch)
    url = (f"{source['url'].rstrip('/')}/dists/{source['suite']}/{source.get('component', 'main')}"
           f"/binary-{arch}/Packages.gz")
    try:
        text = gzip.decompress(fetch.get(web, url)[0]).decode()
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
    ordered = sorted(found, key=versions.debian_key)
    for one, two in zip(ordered, ordered[1:], strict=False):  # 1.0 and 1.0-0 are equal, so neither is the newest
        if not versions.debian_compare(one, two):
            raise Failure(f"{url}: conflicting metadata: {source['package']} {' and '.join(sorted((one, two)))} are "
                          "the same version")
    return found[ordered[-1]]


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


def app(web, upstream, components, arch=None):
    """The newest stable version of an app and its pinned components."""
    arch = arch or architecture()
    upstream = {"source": "github", "repository": upstream} if isinstance(upstream, str) else upstream
    ignored = []
    if upstream["source"] == "github":
        version, _, ignored = github_release(web, upstream["repository"])
    elif upstream["source"] == "oci":
        version, _ = newest(Registry(web, upstream["image"]).tags(), f"image {upstream['image']}")
    else:
        version = debian_package(web, upstream, arch)["version"]
    artifacts, size = {}, 0
    for name, component in components.items():
        if component["type"] == "oci":
            tag = component["tag"].replace("{version}", version).replace("{number}", version.removeprefix("v"))
            digest, bytes_ = Registry(web, component["image"]).pin(tag, arch)
            artifacts[name] = {"type": "oci", "image": component["image"], "tag": tag, "digest": digest}
        else:
            package = debian_package(web, component, arch)
            bytes_ = package["size"]
            artifacts[name] = {"type": "deb", "package": component["package"], "version": package["version"],
                               "sha256": package["sha256"]}
        size += bytes_
    return {"app_version": version, "artifacts": artifacts, "download_size": size, "ignored_tags": ignored}


def _asset(source, listings, name):
    """A release's asset, which has to be the same one wherever the release is listed."""
    given = [[{key: asset.get(key) for key in ("id", "browser_download_url", "size", "digest")}
              for asset in release["assets"] if asset["name"] == name] for release in listings]
    found = [asset for assets in given for asset in assets]
    if not found:
        raise Failure(f"{source} has no {name}")
    if not all(given) or any(asset != found[0] for asset in found):
        raise Failure(f"{source} has conflicting metadata: {name} is not the same wherever it is listed")
    number = found[0]["id"]
    names = {asset["name"] for release in listings for asset in release["assets"] if asset.get("id") == number}
    if number is not None and names != {name}:
        raise Failure(f"{source} has conflicting metadata: asset {number} is listed as "
                      f"{' and as '.join(sorted(names))}")
    return found[0]


def engine(web, repository):
    """The newest production release of Labrack, with the digest its SHA256SUMS gives the archive, or None."""
    tag, listings, _ = github_release(web, repository, required=False)
    if tag is None:
        return None
    source, archive = f"release {tag} of {repository}", f"labrack-{tag}.tar.gz"
    try:
        asset, listed = _asset(source, listings, archive), _asset(source, listings, "SHA256SUMS")
        url, size, stated = asset["browser_download_url"], _bytes(asset["size"]), asset["digest"]
        if not isinstance(url, str) or not isinstance(listed["browser_download_url"], str):
            raise ValueError("an asset has no browser_download_url")
        body = _github_get(web, listed["browser_download_url"])[0]
        _verify(listed["browser_download_url"], body, [listed["digest"]], "GitHub",
                [] if listed["size"] is None else [listed["size"]])
        sums = body.decode()
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise Failure(f"{source} is malformed: {error!r}") from None
    digests = {digest for digest, name in re.findall(r"^([0-9a-f]{64}) [ *](.+)$", sums, re.M) if name == archive}
    if len(digests) != 1:
        raise Failure(f"{source}: SHA256SUMS has {len(digests)} digests for {archive}")
    sha256 = digests.pop()
    if stated and stated != f"sha256:{sha256}":
        raise Failure(f"{source} has conflicting metadata: SHA256SUMS says {sha256}, GitHub says {stated}")
    return {"release": tag, "url": url, "sha256": sha256, "size": size}
