"""Download a model's files at a pinned revision, and check every one against its SHA-256.

  fetch_model.py MANIFEST DIR

MANIFEST lists the files as sha256sum prints them, after a "# source: <url>" line that names
the pinned revision. A file already in DIR is checked and kept, so running this again only
checks, or continues after an interruption. A download gets its real name only once its
checksum is right. Nothing in DIR is deleted.

It also writes DIR/SHA256SUMS, the list that the EC2 GPU server checks the same files against.
"""

import hashlib
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

USAGE = "usage: fetch_model.py MANIFEST DIR"
SOURCE = re.compile(r"# source: (https://\S+/[0-9a-f]{40})")
# Plain names only: a manifest must not be able to write outside DIR.
ENTRY = re.compile(r"([0-9a-f]{64})  ([A-Za-z0-9_-][A-Za-z0-9._-]*)")
CHUNK = 8 * 1024 * 1024
TIMEOUT_S = 60


class FetchError(Exception):
    """A failure to report to the user."""


def read_manifest(path: Path) -> tuple[str, dict[str, str]]:
    """The source URL, and each file's checksum by name."""
    sources: list[str] = []
    files: dict[str, str] = {}
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if match := SOURCE.fullmatch(line):
            sources.append(match[1])
        elif match := ENTRY.fullmatch(line):
            if match[2] in files or match[2] == "SHA256SUMS":
                raise FetchError(f"{path}:{number}: {match[2]} can't be listed here")
            files[match[2]] = match[1]
        elif line and not (line.startswith("#") and not line.startswith("# source:")):
            raise FetchError(f"{path}:{number}: malformed line")
    if len(sources) != 1 or not files:
        raise FetchError(f"{path}: needs one '# source: https://.../<40-digit commit>' and files")
    return sources[0], files


def chunks(stream: BinaryIO) -> Iterator[bytes]:
    while chunk := stream.read(CHUNK):
        yield chunk


def checksum(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in chunks(stream):
            digest.update(chunk)
    return digest.hexdigest()


def download(url: str, target: Path, expected: str) -> None:
    part = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as response, part.open("wb") as out:
            for chunk in chunks(response):
                digest.update(chunk)
                out.write(chunk)
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        raise FetchError(f"{target.name}: download failed: {exc}") from exc
    if digest.hexdigest() != expected:
        raise FetchError(f"{target.name}: the download doesn't match its checksum, left as {part}")
    part.replace(target)


def fetch(manifest: Path, directory: Path) -> None:
    source, files = read_manifest(manifest)
    directory.mkdir(parents=True, exist_ok=True)
    for name, expected in files.items():
        target = directory / name
        if target.exists():
            if checksum(target) != expected:
                raise FetchError(f"{target} doesn't match its checksum. Move it away and retry")
            print(f"ok          {name}", flush=True)
            continue
        print(f"downloading {name}", flush=True)
        download(f"{source}/{name}", target, expected)
    sums = "".join(f"{expected}  {name}\n" for name, expected in files.items())
    (directory / "SHA256SUMS").write_text(sums, encoding="utf-8")
    print(f"{len(files)} files in {directory} match {manifest.name}")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(USAGE, file=sys.stderr)
        return 2
    try:
        fetch(Path(argv[0]), Path(argv[1]))
    except (FetchError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
