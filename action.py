#!/usr/bin/env python3

"""
GHCR untagged cleaner

Deletes all truly untagged GHCR containers in a repository. Versions that are not depended on by
kept tags (and are older than --min-age) will be deleted. Handles multi-arch OCI image indexes,
nested indexes, and BuildKit provenance/SBOM attestations safely.
"""

from __future__ import annotations

# Standard lib
from datetime import datetime, timedelta, timezone
from operator import attrgetter
from typing import Any, Iterable
from urllib.parse import urljoin
import argparse
import fnmatch
import json
import os
import re
import sys
import time

# Third party
from colorama import Fore
from dxf import DXF
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

PER_PAGE = 100
DOCKER_ENDPOINT = "ghcr.io"
DEFAULT_MIN_AGE = "1h"
INDEX_MEDIA_TYPES = frozenset({
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
})
DURATION_TOKEN_RE = re.compile(r"(\d+)([wdhms])")
DURATION_FULL_RE = re.compile(r"^(?:\d+[wdhms])+$")
DURATION_UNITS = {
    "w": "weeks",
    "d": "days",
    "h": "hours",
    "m": "minutes",
    "s": "seconds",
}


class ManifestFetchError(RuntimeError):
    """Raised when a registry manifest cannot be fetched or parsed."""


def str2bool(value: Any) -> bool:
    """Convert a boolean string representation to a bool."""
    if str(value).lower() in ("yes", "true", "y", "1", "on"):
        return True
    if str(value).lower() in ("no", "false", "n", "0", "off"):
        return False
    raise argparse.ArgumentTypeError("Boolean value expected.")


def parse_duration(value: str) -> timedelta:
    """Parse a human-readable duration (e.g. '0', '30m', '1h', '7d', '1h30m') into a timedelta."""
    cleaned = str(value).strip().lower()
    if not cleaned:
        raise argparse.ArgumentTypeError("Duration cannot be empty.")
    if cleaned == "0":
        return timedelta(0)
    if not DURATION_FULL_RE.match(cleaned):
        raise argparse.ArgumentTypeError(
            f"Invalid duration '{value}'. Expected '0' or values like '30m', '1h', '7d', '1h30m'."
        )

    kwargs: dict[str, int] = {}
    for amount_str, unit in DURATION_TOKEN_RE.findall(cleaned):
        key = DURATION_UNITS[unit]
        kwargs[key] = kwargs.get(key, 0) + int(amount_str)
    return timedelta(**kwargs)


class ArgList(argparse.Action):
    """
    Handle a list of values passed in from GitHub Actions or CLI.

    Supported formats:
        * value1,value2
        * value1, value2
        * [value1, value2]
        * ["value1", "value2"]
        * multiline strings
    """

    # noinspection PyMethodOverriding
    def __call__(self, parser, namespace, values, option_string=None):
        raw = ",".join(values).strip()
        # Only strip outer list brackets (e.g. "[a, b]" or "[]"), never glob classes like "[0-9]*".
        if raw.startswith("[") and raw.endswith("]") and ("," in raw or raw == "[]"):
            raw = raw[1:-1]

        parsed: list[str] = []
        for item in raw.replace("\n", ",").split(","):
            cleaned = item.strip()
            if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
                cleaned = cleaned[1:-1].strip()
            if cleaned:
                parsed.append(cleaned)
        setattr(namespace, self.dest, parsed)


def get_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments (falling back to GHCR_TOKEN env var for token)."""
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--token", type=str, default=os.environ.get("GHCR_TOKEN", ""),
        help="GitHub Personal Access Token with read:packages and delete:packages permissions "
             "(defaults to GHCR_TOKEN env var).",
    )
    parser.add_argument(
        "--repo-owner", type=str.lower, required=True,
        help="The repository owner name.",
    )
    parser.add_argument(
        "--repo-name", type=str.lower, required=False, nargs="?", const="", default="",
        help="Delete containers only from this repository.",
    )
    parser.add_argument(
        "--package-name", type=str.lower, required=False, nargs="?", const="", default="",
        help="Delete only comma-separated package names.",
    )
    parser.add_argument(
        "--owner-type", type=str.lower, choices=["org", "user"], default="org",
        help="Owner type (org or user).",
    )
    parser.add_argument(
        "--dry-run", type=str2bool, default=False,
        help="Run the script without making any changes.",
    )
    parser.add_argument(
        "--delete-untagged", type=str2bool, default=True,
        help="Delete package versions that have no tags and are not a dependency of kept tags.",
    )
    parser.add_argument(
        "--keep-at-most", type=int, default=0,
        help="Keep at most the given amount of image versions. Only applies to tagged image versions.",
    )
    parser.add_argument(
        "--filter-tags", action=ArgList, nargs="*", default=[],
        help="List of tags to filter for when using --keep-at-most. Accepts Unix shell-style wildcards.",
    )
    parser.add_argument(
        "--skip-tags", action=ArgList, nargs="*", default=[],
        help="List of tags to ignore when using --keep-at-most. Accepts Unix shell-style wildcards.",
    )
    parser.add_argument(
        "--min-age", type=parse_duration, default=parse_duration(DEFAULT_MIN_AGE),
        help="Minimum age before untagged image versions can be deleted (e.g. 30m, 1h, 7d, or 0 to disable). "
             f"Default: {DEFAULT_MIN_AGE}.",
    )

    args = parser.parse_args(argv)

    if not args.token:
        parser.error("A token must be provided via --token or the GHCR_TOKEN environment variable.")

    if args.keep_at_most < 0:
        parser.error("--keep-at-most must be 0 or greater.")

    # GitHub offers the repository as an owner/repo variable.
    if "/" in args.repo_name:
        owner, repo_name = args.repo_name.lower().split("/", 1)
        if owner != args.repo_owner:
            msg = f"Mismatch in repository: {args.repo_name} and owner:{args.repo_owner}"
            raise ValueError(msg)
        args.repo_name = repo_name

    args.package_name = args.package_name.strip("/")
    return args


class GitHubClient:
    """HTTP client for the GitHub Packages REST API with automatic retries."""

    def __init__(self, token: str, api_url: str | None = None, session: requests.Session | None = None):
        self.token = token
        self.api_url = api_url or os.environ.get("GITHUB_API_URL", "https://api.github.com")
        self.session = session or self._build_session()

    def _build_session(self) -> requests.Session:
        session = requests.Session()
        retry = Retry(
            total=3,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            allowed_methods=frozenset(["GET", "HEAD", "DELETE"]),
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update({
            "X-GitHub-Api-Version": "2022-11-28",
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
        })
        return session

    def request(self, url: str, method: str = "GET", **options: Any) -> requests.Response:
        """Make an HTTP request to the GitHub API."""
        full_url = urljoin(self.api_url, url)

        if os.environ.get("ACTIONS_STEP_DEBUG", "").lower() == "true":
            print(f"DEBUG: {method} {full_url}")

        return self.session.request(
            method,
            full_url,
            timeout=options.pop("timeout", 15),
            **options,
        )

    def get_paged(self, url: str, params: dict[str, Any] | None = None) -> Iterable[dict[str, Any]]:
        """Yield all items across paginated GitHub API responses."""
        query_params: dict[str, Any] | None = dict(params or {})
        query_params["page"] = "1"
        query_params.setdefault("per_page", min(PER_PAGE, 100))

        while True:
            resp = self.request(url, params=query_params)
            resp.raise_for_status()
            yield from resp.json()

            if "next" in resp.links:
                url = resp.links["next"]["url"]
                # Next URL already embeds pagination and filter query parameters.
                query_params = None
            else:
                break


class Version:
    """Represents a single version of a GHCR container package."""

    def __init__(self, pkg: Package, version: dict[str, Any]):
        self.version = version
        self.pkg = pkg

    @property
    def id(self) -> int:
        """Return the version ID."""
        return self.version["id"]

    @property
    def digest(self) -> str:
        """Return the sha256 digest of the image version."""
        return self.version["name"]

    @property
    def date(self) -> datetime:
        """Return the timezone-aware UTC date the version was last updated."""
        created = self.version["updated_at"].replace("Z", "+00:00")
        dt = datetime.fromisoformat(created)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    @property
    def tags(self) -> list[str]:
        """Return list of tags for this version."""
        return self.version.get("metadata", {}).get("container", {}).get("tags", [])

    def match_tags(self, patterns: Iterable[str]) -> bool:
        """Return True if any glob pattern matches any tag on this version."""
        for pattern in patterns:
            if fnmatch.filter(self.tags, pattern):
                return True
        return False

    def _fetch_manifest_json(
        self,
        digest: str,
        max_retries: int = 3,
        retry_backoff: float = 1.0,
    ) -> dict[str, Any]:
        """Fetch and parse a manifest from the registry with retry on transient errors."""
        last_err: Exception | None = None
        for attempt in range(1, max_retries + 1):
            try:
                manifest_raw = self.pkg.registry.get_manifest_and_response(digest)[0]
                if isinstance(manifest_raw, str):
                    manifest = json.loads(manifest_raw)
                elif isinstance(manifest_raw, dict):
                    manifest = manifest_raw
                else:
                    raise ManifestFetchError(f"Unexpected manifest payload type: {type(manifest_raw).__name__}")
                if not isinstance(manifest, dict):
                    raise ManifestFetchError("Manifest JSON root is not an object.")
                return manifest
            except Exception as err:
                last_err = err
                if attempt < max_retries:
                    time.sleep(retry_backoff * (2 ** (attempt - 1)))

        raise ManifestFetchError(f"Could not fetch manifest for {digest}: {last_err}") from last_err

    def get_deps(self, max_retries: int = 3, retry_backoff: float = 1.0) -> set[str]:
        """
        Return all descendant digests referenced by this tagged version.

        Recursively walks nested OCI image indexes and Docker manifest lists.
        Raises ManifestFetchError on failure so callers fail closed instead of deleting live layers.
        """
        if not self.tags:
            return set()

        deps: set[str] = set()
        visited: set[str] = {self.digest}
        to_inspect: list[str] = [self.digest]

        while to_inspect:
            current_digest = to_inspect.pop()
            manifest = self._fetch_manifest_json(
                current_digest,
                max_retries=max_retries,
                retry_backoff=retry_backoff,
            )
            for entry in manifest.get("manifests", []):
                child_digest = entry.get("digest")
                if not child_digest:
                    continue
                deps.add(child_digest)
                media_type = entry.get("mediaType", "")
                if media_type in INDEX_MEDIA_TYPES and child_digest not in visited:
                    visited.add(child_digest)
                    to_inspect.append(child_digest)

        return deps

    def delete(self, dry_run: bool = False) -> bool:
        """Delete this image version from the registry."""
        print(Fore.YELLOW + "Deleting" + Fore.RESET, f"{self.digest}:", end=" ")
        if dry_run:
            print(Fore.GREEN + "Dry Run" + Fore.RESET)
            return True

        try:
            resp = self.pkg.client.request(self.version["url"], method="DELETE")
        except requests.RequestException as err:
            reason = err.response.reason if getattr(err, "response", None) is not None else str(err)
            print(Fore.RED + f"Fatal error: {reason}" + Fore.RESET)
            return False

        if resp.status_code in (204, 404):
            print(Fore.GREEN + ("OK" if resp.status_code == 204 else "Already deleted (404)") + Fore.RESET)
            return True

        print(Fore.RED + f"Error: {resp.status_code} {resp.reason}" + Fore.RESET)
        return False

    def __hash__(self) -> int:
        return hash(self.id)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, self.__class__):
            return self.id == other.id
        return False


class Package:
    """Represents a container package on GHCR."""

    def __init__(self, client: GitHubClient, owner: str, pkg_data: dict[str, Any], registry: Any = None):
        self.client = client
        self.pkg = pkg_data
        self.owner = owner.lower()
        self.registry = registry or DXF(
            DOCKER_ENDPOINT,
            repo=f"{self.owner}/{self.name.lower()}",
            auth=lambda dxf, resp: dxf.authenticate(self.owner, self.client.token, response=resp),
        )

    @property
    def name(self) -> str:
        """Return the package name."""
        return self.pkg["name"]

    @property
    def version_url(self) -> str:
        """REST URL to package versions."""
        return f"{self.pkg['url']}/versions"

    def get_versions(self) -> Iterable[Version]:
        """Yield Version instances for this package."""
        for version in self.client.get_paged(self.version_url):
            yield Version(self, version)

    @classmethod
    def get_all_packages(
        cls,
        client: GitHubClient,
        owner_type: str,
        owner: str,
        repo_name: str,
        package_names: list[str],
    ) -> Iterable[Package]:
        """Yield container Package instances matching the filter criteria."""
        path = f"/{owner_type}s/{owner}/packages?package_type=container"
        for pkg in client.get_paged(path):
            pkg_repo_name = (pkg.get("repository") or {}).get("name", "")
            if repo_name and pkg_repo_name.lower() != repo_name.lower():
                continue

            if package_names and pkg["name"].lower() not in package_names:
                continue

            yield cls(client, owner, pkg)


def bulk_delete(delete_list: Iterable[Version], dry_run: bool = False, prior_errors: int = 0) -> int:
    """Delete all versions in delete_list and return a process exit code (0 on success, 1 on error)."""
    deleted_count = 0
    error_count = prior_errors

    for unwanted_version in delete_list:
        if unwanted_version.delete(dry_run=dry_run):
            deleted_count += 1
        else:
            error_count += 1

    print("")
    print(deleted_count, Fore.GREEN + "Deletions" + Fore.RESET)
    print(error_count, Fore.RED + "Errors" + Fore.RESET)

    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"num_deleted={deleted_count}\n")

    return 1 if error_count > 0 else 0


def collect_unwanted(
    client: GitHubClient,
    args: argparse.Namespace,
    now: datetime | None = None,
) -> tuple[list[Version], int]:
    """
    Scan GHCR packages and return (ordered_delete_list, manifest_error_count).

    Tagged versions are ordered before untagged versions so parent manifests are deleted first.
    If manifest lookup fails for any kept tag in a package, untagged cleanup is skipped for that
    package (fail-closed) and manifest_error_count is incremented.
    """
    current_time = now or datetime.now(timezone.utc)
    parsed_package_names = (
        [p.strip().lower() for p in args.package_name.split(",") if p.strip()]
        if args.package_name
        else []
    )
    all_packages = Package.get_all_packages(
        client=client,
        owner=args.repo_owner,
        repo_name=args.repo_name,
        package_names=parsed_package_names,
        owner_type=args.owner_type,
    )

    delete_list: list[Version] = []
    manifest_errors = 0

    for pkg in all_packages:
        unwanted_tagged: list[Version] = []
        unwanted_tagged_set: set[Version] = set()
        unwanted_untagged: list[Version] = []
        tagged: list[Version] = []
        untagged: list[Version] = []
        skipped_recent = 0

        print(Fore.CYAN + "Processing package:", Fore.BLUE + pkg.name + Fore.RESET, end="... ")
        for version in pkg.get_versions():
            if version.tags:
                tagged.append(version)
            else:
                untagged.append(version)

        tag_count = len(tagged)

        # Keep the most recent tagged image versions up to --keep-at-most.
        if args.keep_at_most > 0:
            sortable_list = []
            for version in tagged:
                if args.skip_tags and version.match_tags(args.skip_tags):
                    continue
                if args.filter_tags and not version.match_tags(args.filter_tags):
                    continue
                sortable_list.append(version)

            sorted_tagged = sorted(sortable_list, key=attrgetter("date"), reverse=True)
            for version in sorted_tagged[args.keep_at_most:]:
                if version not in unwanted_tagged_set:
                    unwanted_tagged_set.add(version)
                    unwanted_tagged.append(version)

            tagged = [version for version in tagged if version not in unwanted_tagged_set]

        # Delete untagged versions that are not referenced by any kept tag and are older than --min-age.
        if args.delete_untagged:
            tag_dependencies: set[str] = set()
            pkg_manifest_failed = False

            for version in tagged:
                try:
                    deps = version.get_deps()
                except ManifestFetchError as err:
                    print("")
                    print(
                        Fore.RED + "Manifest error:" + Fore.RESET,
                        f"Skipping untagged cleanup for '{pkg.name}' to protect live tags ({err})",
                    )
                    pkg_manifest_failed = True
                    manifest_errors += 1
                    break
                tag_dependencies.update(deps)

            if not pkg_manifest_failed:
                cutoff = current_time - args.min_age
                for version in untagged:
                    if version.digest in tag_dependencies:
                        continue
                    if args.min_age > timedelta(0) and version.date > cutoff:
                        skipped_recent += 1
                        continue
                    unwanted_untagged.append(version)

        total_unwanted = len(unwanted_tagged) + len(unwanted_untagged)
        summary_parts = [
            f"{Fore.GREEN + 'total' + Fore.RESET}={tag_count + len(untagged)}",
            f"{Fore.GREEN + 'tagged' + Fore.RESET}={tag_count}",
            f"{Fore.GREEN + 'untagged' + Fore.RESET}={len(untagged)}",
        ]
        if skipped_recent:
            summary_parts.append(f"{Fore.YELLOW + 'skipped_recent' + Fore.RESET}={skipped_recent}")
        summary_parts.append(f"{Fore.GREEN + 'unwanted' + Fore.RESET}={total_unwanted}")
        print(f"({', '.join(summary_parts)})")

        # Delete parent tagged manifests before untagged child manifests.
        delete_list.extend(unwanted_tagged)
        delete_list.extend(unwanted_untagged)

    return delete_list, manifest_errors


def main(argv: list[str] | None = None) -> int:
    """Entry point for CLI and GitHub Action execution."""
    args = get_args(argv)
    client = GitHubClient(token=args.token)
    delete_list, manifest_errors = collect_unwanted(client, args)
    return bulk_delete(delete_list, dry_run=args.dry_run, prior_errors=manifest_errors)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
