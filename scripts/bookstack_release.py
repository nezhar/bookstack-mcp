"""Find a BookStack release on Docker Hub that is newer than every version the nightly tests.

The nightly workflow's `bookstack-image-tag` matrix (`.github/workflows/nightly.yml`) is the
only list of tested versions: this script reads it from there, so adding a version to the
matrix is the whole change. It then reads the `version-v` tags of `linuxserver/bookstack` on
Docker Hub. Only release tags count, `version-vYY.MM` and `version-vYY.MM.P`; architecture tags
(`amd64-version-v26.12`) and anything else are ignored.

    python3 scripts/bookstack_release.py [--github-output FILE]

Prints the newest tag that is newer than the matrix, or nothing. With `--github-output` it
also writes `tag=` (that tag, or empty) and `tested=` (the newest tag in the matrix) for a
later workflow step. Uses only the standard library, so it runs without the project's
dependencies.
"""

from __future__ import annotations

import argparse
import http.client
import json
import re
import sys
import urllib.request
from collections.abc import Iterable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "nightly.yml"
MATRIX_KEY = "bookstack-image-tag"
HUB_URL = (
    "https://hub.docker.com/v2/repositories/linuxserver/bookstack/tags"
    "?page_size=50&name=version-v&ordering=last_updated"
)
"""The 50 tags containing `version-v` that were pushed last: a new release is among them."""
HUB_TIMEOUT_S = 30.0

_RELEASE_TAG = re.compile(r"version-v(\d{2})\.(\d{2})(?:\.(\d+))?")
_KEY = re.compile(rf"(\s*){re.escape(MATRIX_KEY)}:\s*(#.*)?")
_ITEM = re.compile(r"(\s*)-\s*([^\s#]+)\s*(#.*)?")

Version = tuple[int, int, int]


def release_version(tag: str) -> Version | None:
    """`version-v26.09.3` is (26, 9, 3) and `version-v26.12` is (26, 12, 0); anything that
    is not a release tag is `None`."""
    match = _RELEASE_TAG.fullmatch(tag)
    if match is None:
        return None
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch or 0)


def matrix_tags(workflow: str) -> list[str]:
    """The tags listed under the one `bookstack-image-tag:` key of the workflow, a block list.

    Raises `ValueError` when the key is missing or listed twice, when its list is empty, or
    when an entry is not a release tag.
    """
    lines = workflow.splitlines()
    keys = [(i, match) for i, line in enumerate(lines) if (match := _KEY.fullmatch(line))]
    if len(keys) != 1:
        raise ValueError(f"expected one '{MATRIX_KEY}:' list in the workflow, found {len(keys)}")
    start, key = keys[0]
    indent = len(key.group(1))
    tags: list[str] = []
    for line in lines[start + 1 :]:
        if not line.strip() or line.strip().startswith("#"):
            continue
        item = _ITEM.fullmatch(line)
        if item is None or len(item.group(1)) <= indent:
            break
        tags.append(item.group(2).strip("'\""))
    if not tags:
        raise ValueError(f"the '{MATRIX_KEY}:' list in the workflow is empty")
    if wrong := [tag for tag in tags if release_version(tag) is None]:
        raise ValueError(f"not release tags (version-vYY.MM or version-vYY.MM.P): {wrong}")
    return tags


def hub_tags(body: bytes) -> list[str]:
    """The tag names of a Docker Hub tag list (`{"results": [{"name": ...}, ...]}`)."""
    data = json.loads(body)
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise ValueError("Docker Hub's answer has no list of results")
    return [r["name"] for r in results if isinstance(r, dict) and isinstance(r.get("name"), str)]


def newer_tag(tested: Iterable[str], published: Iterable[str]) -> str | None:
    """The newest release tag in `published` that is newer than every tag in `tested`."""
    newest = max(v for tag in tested if (v := release_version(tag)) is not None)
    newer = [(v, tag) for tag in published if (v := release_version(tag)) and v > newest]
    return max(newer)[1] if newer else None


def fetch(url: str = HUB_URL, timeout: float = HUB_TIMEOUT_S) -> bytes:
    request = urllib.request.Request(url, headers={"Accept": "application/json"})  # noqa: S310 - fixed https URL
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
        body: bytes = response.read()
    return body


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--workflow", type=Path, default=WORKFLOW, help="the nightly workflow")
    parser.add_argument("--github-output", type=Path, help="append tag= and tested= here")
    args = parser.parse_args(argv)
    try:
        tested = matrix_tags(args.workflow.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return _fail(f"cannot read the tested versions from {args.workflow}: {error}")
    newest = max(tested, key=lambda tag: release_version(tag) or (0, 0, 0))
    try:
        published = hub_tags(fetch())
    # URLError, HTTPError and timeouts are OSErrors; a truncated answer is an IncompleteRead.
    except (OSError, ValueError, http.client.HTTPException) as error:
        return _fail(f"cannot read the BookStack tags on Docker Hub ({HUB_URL}): {error}")
    tag = newer_tag(tested, published)
    print(
        f"newest tested: {newest}; newer on Docker Hub: {tag or 'none'}",
        file=sys.stderr,
    )
    if tag is not None:
        print(tag)
    if args.github_output is not None:
        with args.github_output.open("a", encoding="utf-8") as output:
            output.write(f"tag={tag or ''}\ntested={newest}\n")
    return 0


def _fail(message: str) -> int:
    print("error: " + " ".join(message.split()), file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
