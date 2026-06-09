#!/usr/bin/env python3
"""
Download full-resolution photos from your own 500px account.

The public 500px REST API was retired in 2018, so this talks directly to the
private GraphQL endpoint the website uses (https://api.500px.com/graphql) with
your browser session cookies. It:

  1. Pages through every photo via the `myPhotosV2` query.
  2. For each photo, asks `downloadUrlByPhotoId` for the original-file link
     (only returned for photos you own -> true full resolution).
  3. Streams the file to disk as  <photo name>.<ext>

--------------------------------------------------------------------------------
SETUP
--------------------------------------------------------------------------------
1. Log in to https://500px.com in your browser.
2. Open DevTools -> Network, click any GraphQL request to api.500px.com.
3. Copy the entire `Cookie:` request header value.
4. Paste it into a file next to this script called  cookie.txt
   (single line, raw value, e.g.  `_500px3_session=...; cf_clearance=...; ...`)

   Optional: if requests get rejected, copy any extra auth headers the browser
   sends (e.g. `authorization`, `x-csrf-token`) into a  headers.json  file:
       { "authorization": "Bearer eyJ...", "x-csrf-token": "..." }

Then run:
    python fetch.py

Options:
    -j / --concurrency N   parallel downloads (default: 4)
    --no-skip              re-download files that already exist
    -o / --output DIR      output directory (default: downloads)
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urlparse

import requests

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
API_URL = "https://api.500px.com/graphql"
OUTPUT_DIR = pathlib.Path("downloads")
PRIVACY = "ALL"            # ALL | PROFILE | ...
SORT = "CREATED_AT_DESC"
PAGE_SIZE = 100            # photos fetched per list request
REQUEST_TIMEOUT = 60       # seconds
DEFAULT_CONCURRENCY = 4    # parallel downloads
SCRIPT_DIR = pathlib.Path(__file__).resolve().parent

LIST_QUERY = """
query MyPhotosQueryRenderQuery($privacy: PhotoPrivacy, $sort: MyPhotosSort, $first: Int, $after: String) {
  photos: myPhotosV2(privacy: $privacy, sort: $sort, first: $first, after: $after) {
    edges {
      node {
        id
        legacyId
        canonicalPath
        name
      }
    }
    totalCount
  }
}
""".strip()

DOWNLOAD_QUERY = """
query photoDownloadLinkQuery($legacyId: ID!, $licensingDownload: Boolean) {
  photoDownloadLink: downloadUrlByPhotoId(photoId: $legacyId, licensingDownload: $licensingDownload) {
    downloadUrl
  }
}
""".strip()


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def build_headers() -> dict:
    cookie_file = SCRIPT_DIR / "cookie.txt"
    if not cookie_file.exists():
        sys.exit(
            "Missing cookie.txt -- paste your 500px `Cookie:` header into "
            f"{cookie_file}\nSee the setup notes at the top of this script."
        )

    cookie = cookie_file.read_text(encoding="utf-8").strip()
    if not cookie:
        sys.exit("cookie.txt is empty.")

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Origin": "https://500px.com",
        "Referer": "https://500px.com/",
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0 Safari/537.36"
        ),
        "Cookie": cookie,
    }

    # 500px requires the CSRF / auth tokens to be echoed back as request headers,
    # otherwise the API replies "CSRF invalid" (HTTP 422). Pull them from the
    # cookie automatically so there's nothing extra to configure.
    cookie_pairs = {}
    for part in cookie.split(";"):
        if "=" in part:
            key, _, value = part.strip().partition("=")
            cookie_pairs[key.strip()] = value.strip()

    if "x-csrf-token" in cookie_pairs:
        headers["x-csrf-token"] = cookie_pairs["x-csrf-token"]
    if "x-500px-token" in cookie_pairs:
        headers["x-500px-token"] = cookie_pairs["x-500px-token"]
    if "x-csrf-token" not in cookie_pairs:
        print(
            "Warning: no x-csrf-token found in cookie.txt -- the API will likely "
            "reject requests with 'CSRF invalid'. Re-copy the full Cookie header."
        )

    headers_file = SCRIPT_DIR / "headers.json"
    if headers_file.exists():
        try:
            extra = json.loads(headers_file.read_text(encoding="utf-8"))
            headers.update({str(k): str(v) for k, v in extra.items()})
        except json.JSONDecodeError as exc:
            sys.exit(f"headers.json is not valid JSON: {exc}")

    return headers


class SessionPool:
    """Hands out one requests.Session per thread (Session isn't thread-safe)."""

    def __init__(self, headers: dict):
        self._headers = headers
        self._local = threading.local()

    def get(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers.update(self._headers)
            self._local.session = session
        return session


def graphql(session: requests.Session, operation_name: str, query: str, variables: dict) -> dict:
    payload = {
        "operationName": operation_name,
        "query": query,
        "variables": variables,
    }
    resp = session.post(API_URL, json=payload, timeout=REQUEST_TIMEOUT)
    if resp.status_code in (401, 403):
        sys.exit(
            f"Auth failed ({resp.status_code}). Your cookie.txt is likely expired "
            "or incomplete. Re-copy the Cookie header from DevTools."
        )
    if not resp.ok:
        # Surface the server's message (GraphQL 4xx bodies explain what's wrong).
        raise RuntimeError(
            f"{operation_name} HTTP {resp.status_code}: {resp.text[:1000]}"
        )
    data = resp.json()
    if data.get("errors"):
        raise RuntimeError(f"GraphQL errors for {operation_name}: {data['errors']}")
    return data["data"]


def iter_photos(session: requests.Session):
    """Yield photo nodes across all pages.

    Quirk: despite the Relay-style names, 500px's myPhotosV2 maps the variables
    to a classic page/size backend:
        first  -> page number (1-based)
        after  -> page size (as a string)
    (Your captured request used first:1, after:"50" = page 1, 50 per page.)
    """
    page = 1
    total = None
    while True:
        variables = {
            "privacy": PRIVACY,
            "sort": SORT,
            "first": page,
            "after": str(PAGE_SIZE),
        }
        data = graphql(session, "MyPhotosQueryRenderQuery", LIST_QUERY, variables)
        photos = data["photos"]
        if total is None:
            total = photos.get("totalCount")
            print(f"Found {total} photos.\n")

        edges = photos.get("edges") or []
        if not edges:
            break

        for edge in edges:
            yield edge["node"]

        if len(edges) < PAGE_SIZE:
            break
        page += 1


def get_download_url(session: requests.Session, legacy_id) -> str | None:
    data = graphql(
        session,
        "photoDownloadLinkQuery",
        DOWNLOAD_QUERY,
        {"legacyId": str(legacy_id), "licensingDownload": False},
    )
    link = data.get("photoDownloadLink") or {}
    return link.get("downloadUrl")


def sanitize_filename(name: str) -> str:
    name = (name or "").strip()
    name = re.sub(r'[\\/:*?"<>|]+', "_", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name[:180]


def extension_from_url(url: str) -> str:
    path = urlparse(url).path
    ext = os.path.splitext(path)[1]
    return ext if ext else ".jpg"


def unique_path(directory: pathlib.Path, stem: str, ext: str) -> pathlib.Path:
    candidate = directory / f"{stem}{ext}"
    counter = 2
    while candidate.exists():
        candidate = directory / f"{stem} ({counter}){ext}"
        counter += 1
    return candidate


def reserve_stem(stem: str, used_stems: set[str]) -> str:
    """Give each photo a deterministic, collision-free filename stem.

    This runs single-threaded up front so duplicate photo names get stable
    ' (2)', ' (3)' suffixes regardless of download order or extension. That
    makes the resume-skip check reliable across reruns.
    """
    candidate = stem
    counter = 2
    while candidate.lower() in used_stems:
        candidate = f"{stem} ({counter})"
        counter += 1
    used_stems.add(candidate.lower())
    return candidate


def existing_file_for_stem(directory: pathlib.Path, stem: str) -> pathlib.Path | None:
    """Return an already-downloaded file matching this stem (any extension)."""
    for path in directory.glob(glob_escape(stem) + ".*"):
        if path.suffix.lower() != ".part":
            return path
    return None


def glob_escape(text: str) -> str:
    # Escape glob metacharacters so names with [] etc. match literally.
    return re.sub(r"([\[\]\*\?])", r"[\1]", text)


def download_file(url: str, dest: pathlib.Path) -> None:
    # The download URL is a pre-signed CDN link; fetch it without our API headers.
    with requests.get(url, stream=True, timeout=REQUEST_TIMEOUT) as resp:
        resp.raise_for_status()
        tmp = dest.with_suffix(dest.suffix + ".part")
        with open(tmp, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=1 << 16):
                if chunk:
                    fh.write(chunk)
        tmp.rename(dest)


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def process_photo(
    pool: "SessionPool",
    node: dict,
    stem: str,
    output_dir: pathlib.Path,
    skip_existing: bool,
) -> tuple[str, str]:
    """Fetch the download link and save one photo. Returns (status, message).

    status is one of: 'ok', 'skip', 'fail'.
    """
    legacy_id = node.get("legacyId") or node.get("id")

    if skip_existing:
        existing = existing_file_for_stem(output_dir, stem)
        if existing is not None:
            return "skip", f"  = [{legacy_id}] exists, skipped {existing.name}"

    session = pool.get()
    try:
        url = get_download_url(session, legacy_id)
    except Exception as exc:  # noqa: BLE001
        return "fail", f"  ! [{legacy_id}] {stem}: download-link error: {exc}"

    if not url:
        return "fail", f"  - [{legacy_id}] {stem}: no download URL (skipped)"

    ext = extension_from_url(url)
    dest = unique_path(output_dir, stem, ext)
    try:
        download_file(url, dest)
    except Exception as exc:  # noqa: BLE001
        return "fail", f"  ! [{legacy_id}] {stem}: download failed: {exc}"

    return "ok", f"  > [{legacy_id}] saved {dest.name}"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Download full-resolution photos from your own 500px account."
    )
    parser.add_argument(
        "-j",
        "--concurrency",
        type=int,
        default=DEFAULT_CONCURRENCY,
        metavar="N",
        help=f"number of parallel downloads (default: {DEFAULT_CONCURRENCY})",
    )
    parser.add_argument(
        "--no-skip",
        dest="skip_existing",
        action="store_false",
        help="re-download even if a file with that name already exists",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=pathlib.Path,
        default=OUTPUT_DIR,
        help=f"output directory (default: {OUTPUT_DIR})",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    concurrency = max(1, args.concurrency)
    output_dir = args.output

    headers = build_headers()
    pool = SessionPool(headers)
    output_dir.mkdir(parents=True, exist_ok=True)

    # List pagination is sequential and cheap; gather everything first so we can
    # assign stable filenames and then download in parallel.
    list_session = pool.get()
    used_stems: set[str] = set()
    jobs: list[tuple[dict, str]] = []
    for node in iter_photos(list_session):
        legacy_id = node.get("legacyId") or node.get("id")
        base = sanitize_filename(node.get("name")) or f"photo_{legacy_id}"
        stem = reserve_stem(base, used_stems)
        jobs.append((node, stem))

    ok = skipped = failed = 0
    with ThreadPoolExecutor(max_workers=concurrency) as executor:
        futures = [
            executor.submit(
                process_photo, pool, node, stem, output_dir, args.skip_existing
            )
            for node, stem in jobs
        ]
        for future in as_completed(futures):
            status, message = future.result()
            print(message)
            if status == "ok":
                ok += 1
            elif status == "skip":
                skipped += 1
            else:
                failed += 1

    print(
        f"\nDone. {ok} downloaded, {skipped} skipped, {failed} failed. "
        f"Files in: {output_dir.resolve()}"
    )


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nInterrupted.")
