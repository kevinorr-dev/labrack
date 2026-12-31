#!/usr/bin/env python3
"""Build a release: labrack-<tag>.tar.gz, the script `labrack` that installs it, and their SHA256SUMS.

    release/archive.py <tag> <directory>

The archive holds the bin/, node/ and ansible/ that Git tracks, as they are in this checkout, with bin/labrack stamped
with the tag. The same files always give the same archive.
"""
import gzip
import hashlib
import io
import re
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PARTS = ("bin", "node", "ansible")
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?")
STAMP = b'LABRACK_RELEASE="${LABRACK_RELEASE:-}"\n'


def stamped(script, tag):
    if script.count(STAMP) != 1:
        raise ValueError("bin/labrack doesn't have one line to stamp")
    return script.replace(STAMP, f'LABRACK_RELEASE="{tag}"\n'.encode())


def pack(files):
    """A .tar.gz of {name: (content, whether it can be run)}, without anything that differs between two builds."""
    packed = io.BytesIO()
    with gzip.GzipFile(fileobj=packed, mode="wb", mtime=0) as zipped, \
            tarfile.open(fileobj=zipped, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, (content, runs) in sorted(files.items()):
            entry = tarfile.TarInfo(name)
            entry.size, entry.mode = len(content), 0o755 if runs else 0o644
            tar.addfile(entry, io.BytesIO(content))
    return packed.getvalue()


def build(tag, target):
    if not TAG.fullmatch(tag):
        raise ValueError(f"{tag} is not a version such as v0.1.0 or v0.1.0-rc.1")
    listed = subprocess.run(["git", "-C", ROOT, "ls-files", "-z", *PARTS], capture_output=True, check=True).stdout
    files = {name: ((ROOT / name).read_bytes(), bool((ROOT / name).stat().st_mode & 0o100))
             for name in listed.decode().split("\0") if name}
    files["bin/labrack"] = (stamped(files["bin/labrack"][0], tag), True)
    made = {f"labrack-{tag}.tar.gz": pack(files), "labrack": files["bin/labrack"][0]}
    made["SHA256SUMS"] = "".join(f"{hashlib.sha256(content).hexdigest()}  {name}\n"
                                 for name, content in made.items()).encode()
    target.mkdir(parents=True, exist_ok=True)
    for name, content in made.items():
        (target / name).write_bytes(content)
        print(target / name)


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    try:
        build(sys.argv[1], Path(sys.argv[2]))
    except (ValueError, OSError, subprocess.CalledProcessError) as problem:
        sys.exit(f"archive.py: {problem}")
