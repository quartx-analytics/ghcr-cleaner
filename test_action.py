"""Unit tests for ghcr-cleaner action.py."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

# Allow running unit tests with stdlib-only Python when third-party deps aren't installed locally.
try:
    import colorama  # noqa: F401
except ImportError:
    _colorama = types.ModuleType("colorama")
    _colorama.Fore = types.SimpleNamespace(
        CYAN="", BLUE="", GREEN="", YELLOW="", RED="", RESET="",
    )
    sys.modules["colorama"] = _colorama

try:
    import dxf  # noqa: F401
except ImportError:
    _dxf = types.ModuleType("dxf")

    class _DummyDXF:
        def __init__(self, *args, **kwargs):
            pass

    _dxf.DXF = _DummyDXF
    sys.modules["dxf"] = _dxf

try:
    import requests  # noqa: F401
except ImportError:
    _requests = types.ModuleType("requests")

    class _RequestException(Exception):
        response = None

    class _DummySession:
        def __init__(self):
            self.headers = {}

        def mount(self, *args, **kwargs):
            pass

        def request(self, *args, **kwargs):
            raise NotImplementedError

    _requests.RequestException = _RequestException
    _requests.Session = _DummySession
    _requests.Response = object

    _adapters = types.ModuleType("requests.adapters")

    class _DummyHTTPAdapter:
        def __init__(self, *args, **kwargs):
            pass

    _adapters.HTTPAdapter = _DummyHTTPAdapter

    _urllib3 = types.ModuleType("urllib3")
    _urllib3_util = types.ModuleType("urllib3.util")
    _urllib3_retry = types.ModuleType("urllib3.util.retry")

    class _DummyRetry:
        def __init__(self, *args, **kwargs):
            pass

    _urllib3_retry.Retry = _DummyRetry

    sys.modules["requests"] = _requests
    sys.modules["requests.adapters"] = _adapters
    sys.modules["urllib3"] = _urllib3
    sys.modules["urllib3.util"] = _urllib3_util
    sys.modules["urllib3.util.retry"] = _urllib3_retry

import action  # noqa: E402


def make_version_data(version_id: int, digest: str, updated_at: datetime, tags: list[str]) -> dict:
    """Create a GitHub Packages container version payload."""
    return {
        "id": version_id,
        "name": digest,
        "url": f"https://api.github.com/users/alice/packages/container/app/versions/{version_id}",
        "updated_at": updated_at.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "metadata": {
            "package_type": "container",
            "container": {
                "tags": tags,
            },
        },
    }


class FakeRegistry:
    """In-memory stand-in for dxf.DXF registry manifest lookups."""

    def __init__(self, manifests: dict[str, object]):
        self.manifests = manifests
        self.calls: list[str] = []

    def get_manifest_and_response(self, digest: str):
        self.calls.append(digest)
        item = self.manifests[digest]
        if isinstance(item, list):
            # Pop sequenced responses/exceptions to test retries.
            next_item = item.pop(0)
            if isinstance(next_item, Exception):
                raise next_item
            return json.dumps(next_item), None
        if isinstance(item, Exception):
            raise item
        return json.dumps(item), None


class FakeClient:
    """In-memory stand-in for GitHubClient."""

    def __init__(self, packages: list[dict], versions_by_url: dict[str, list[dict]]):
        self.token = "test-token"
        self.packages = packages
        self.versions_by_url = versions_by_url
        self.deleted_urls: list[str] = []

    def get_paged(self, url: str, params=None):
        if "/packages?package_type=container" in url:
            return iter(self.packages)
        return iter(self.versions_by_url.get(url, []))

    def request(self, url: str, method: str = "GET", **options):
        if method == "DELETE":
            self.deleted_urls.append(url)
            return types.SimpleNamespace(status_code=204, reason="No Content")
        raise AssertionError(f"Unexpected request: {method} {url}")


class TestParsing(unittest.TestCase):
    """Tests for CLI parsing, duration parsing, and glob-safe ArgList."""

    def test_parse_duration_valid(self):
        self.assertEqual(action.parse_duration("0"), timedelta(0))
        self.assertEqual(action.parse_duration("30s"), timedelta(seconds=30))
        self.assertEqual(action.parse_duration("45m"), timedelta(minutes=45))
        self.assertEqual(action.parse_duration("1h"), timedelta(hours=1))
        self.assertEqual(action.parse_duration("7d"), timedelta(days=7))
        self.assertEqual(action.parse_duration("2w"), timedelta(weeks=2))
        self.assertEqual(action.parse_duration("1h30m"), timedelta(hours=1, minutes=30))
        self.assertEqual(action.parse_duration(" 2H15M "), timedelta(hours=2, minutes=15))

    def test_parse_duration_invalid(self):
        for bad in ("", "   ", "-1h", "10", "abc", "1x", "1h-5m"):
            with self.assertRaises(action.argparse.ArgumentTypeError):
                action.parse_duration(bad)

    def test_arglist_preserves_bracket_glob_patterns(self):
        with mock.patch.dict(os.environ, {"GHCR_TOKEN": "env-tok"}, clear=False):
            args = action.get_args([
                "--repo-owner", "BuildPlan",
                "--skip-tags", "[0-9]*.[0-9]*.[0-9]*",
                "--filter-tags", "latest, [0-9]*.[0-9]*.[0-9]*",
            ])
        self.assertEqual(args.token, "env-tok")
        self.assertEqual(args.repo_owner, "buildplan")
        self.assertEqual(args.min_age, timedelta(hours=1))
        self.assertEqual(args.skip_tags, ["[0-9]*.[0-9]*.[0-9]*"])
        self.assertEqual(args.filter_tags, ["latest", "[0-9]*.[0-9]*.[0-9]*"])

    def test_arglist_strips_json_list_brackets_and_multiline(self):
        with mock.patch.dict(os.environ, {"GHCR_TOKEN": "env-tok"}, clear=False):
            args = action.get_args([
                "--repo-owner", "alice",
                "--skip-tags", '["latest", "main"]',
                "--filter-tags", "v*\ndev-*\n",
            ])
        self.assertEqual(args.skip_tags, ["latest", "main"])
        self.assertEqual(args.filter_tags, ["v*", "dev-*"])

    def test_repo_owner_mismatch_raises(self):
        with mock.patch.dict(os.environ, {"GHCR_TOKEN": "env-tok"}, clear=False):
            with self.assertRaises(ValueError):
                action.get_args(["--repo-owner", "alice", "--repo-name", "bob/app"])


class TestPaginationAndPackages(unittest.TestCase):
    """Tests for pagination hygiene and null repository handling."""

    def test_get_paged_clears_params_for_next_link(self):
        seen_calls: list[tuple[str, object]] = []

        class StubSession:
            headers: dict = {}

            def request(self, method, url, timeout=15, params=None, **kwargs):
                seen_calls.append((url, params))
                if len(seen_calls) == 1:
                    return types.SimpleNamespace(
                        raise_for_status=lambda: None,
                        json=lambda: [{"id": 1}],
                        links={"next": {"url": "https://api.github.com/items?per_page=100&page=2"}},
                    )
                return types.SimpleNamespace(
                    raise_for_status=lambda: None,
                    json=lambda: [{"id": 2}],
                    links={},
                )

        client = action.GitHubClient(token="tok", session=StubSession())
        caller_params = {"state": "active"}
        items = list(client.get_paged("/items", params=caller_params))

        self.assertEqual(items, [{"id": 1}, {"id": 2}])
        self.assertEqual(caller_params, {"state": "active"})
        self.assertEqual(seen_calls[0][1], {"state": "active", "page": "1", "per_page": 100})
        self.assertIsNone(seen_calls[1][1])

    def test_get_all_packages_handles_null_repository(self):
        packages = [
            {"name": "orphan-pkg", "url": "https://api.github.com/pkg/1", "repository": None},
            {"name": "app", "url": "https://api.github.com/pkg/2", "repository": {"name": "WiredAlter-Term"}},
        ]
        client = FakeClient(packages, {})
        with mock.patch.object(action, "DXF", return_value=FakeRegistry({})):
            matched = list(action.Package.get_all_packages(client, "user", "alice", "wiredalter-term", []))
        self.assertEqual([p.name for p in matched], ["app"])


class TestManifestDependencies(unittest.TestCase):
    """Tests for recursive OCI index traversal, retries, and fail-closed errors."""

    def _make_version(self, digest: str, tags: list[str], registry: FakeRegistry) -> action.Version:
        pkg = action.Package(
            client=FakeClient([], {}),
            owner="alice",
            pkg_data={"name": "app", "url": "https://api.github.com/pkg/app"},
            registry=registry,
        )
        return action.Version(pkg, make_version_data(1, digest, datetime.now(timezone.utc), tags))

    def test_recursive_nested_oci_index_and_cycle_guard(self):
        oci_index_mt = "application/vnd.oci.image.index.v1+json"
        image_mt = "application/vnd.oci.image.manifest.v1+json"
        registry = FakeRegistry({
            "sha256:root": {
                "manifests": [
                    {"digest": "sha256:sub-amd64", "mediaType": oci_index_mt},
                    {"digest": "sha256:sub-arm64", "mediaType": oci_index_mt},
                ],
            },
            "sha256:sub-amd64": {
                "manifests": [
                    {"digest": "sha256:img-amd64", "mediaType": image_mt},
                    {"digest": "sha256:att-amd64", "mediaType": image_mt},
                    {"digest": "sha256:root", "mediaType": oci_index_mt},
                ],
            },
            "sha256:sub-arm64": {
                "manifests": [
                    {"digest": "sha256:img-arm64", "mediaType": image_mt},
                ],
            },
        })
        ver = self._make_version("sha256:root", ["latest"], registry)
        deps = ver.get_deps(retry_backoff=0)
        self.assertEqual(
            deps,
            {
                "sha256:sub-amd64",
                "sha256:sub-arm64",
                "sha256:img-amd64",
                "sha256:att-amd64",
                "sha256:img-arm64",
                "sha256:root",
            },
        )

    def test_get_deps_retries_then_succeeds(self):
        registry = FakeRegistry({
            "sha256:root": [
                RuntimeError("transient 502"),
                {"manifests": [{"digest": "sha256:child", "mediaType": "application/vnd.oci.image.manifest.v1+json"}]},
            ],
        })
        ver = self._make_version("sha256:root", ["latest"], registry)
        deps = ver.get_deps(max_retries=3, retry_backoff=0)
        self.assertEqual(deps, {"sha256:child"})
        self.assertEqual(len(registry.calls), 2)

    def test_get_deps_fails_closed_after_retries(self):
        registry = FakeRegistry({"sha256:root": RuntimeError("GHCR 503")})
        ver = self._make_version("sha256:root", ["latest"], registry)
        with self.assertRaises(action.ManifestFetchError):
            ver.get_deps(max_retries=2, retry_backoff=0)
        self.assertEqual(len(registry.calls), 2)


class TestCollectUnwantedAndBulkDelete(unittest.TestCase):
    """End-to-end safety tests for min-age, fail-closed, ordering, and tag retention."""

    def _run_collect(self, versions: list[dict], registry: FakeRegistry, extra_args: list[str], now: datetime):
        pkg_url = "https://api.github.com/users/alice/packages/container/app"
        packages = [{"name": "app", "url": pkg_url, "repository": {"name": "app"}}]
        client = FakeClient(packages, {f"{pkg_url}/versions": versions})
        with mock.patch.dict(os.environ, {"GHCR_TOKEN": "tok"}, clear=False):
            args = action.get_args(["--repo-owner", "alice", "--owner-type", "user", *extra_args])
        with mock.patch.object(action, "DXF", return_value=registry):
            return action.collect_unwanted(client, args, now=now), client

    def test_min_age_protects_inflight_untagged_digests(self):
        now = datetime(2026, 12, 1, 21, 0, 0, tzinfo=timezone.utc)
        versions = [
            make_version_data(1, "sha256:latest", now - timedelta(hours=2), ["latest"]),
            make_version_data(2, "sha256:latest-amd64", now - timedelta(hours=2), []),
            make_version_data(3, "sha256:inflight-amd64", now - timedelta(minutes=10), []),
            make_version_data(4, "sha256:stale-orphan", now - timedelta(hours=3), []),
        ]
        registry = FakeRegistry({
            "sha256:latest": {
                "manifests": [
                    {"digest": "sha256:latest-amd64", "mediaType": "application/vnd.oci.image.manifest.v1+json"},
                ],
            },
        })

        # Default min-age (1h): keeps latest-amd64 (referenced) and inflight-amd64 (10m < 1h), deletes stale-orphan.
        (to_delete, errors), _ = self._run_collect(versions, registry, ["--delete-untagged", "true"], now)
        self.assertEqual(errors, 0)
        self.assertEqual([v.digest for v in to_delete], ["sha256:stale-orphan"])

        # With --min-age 0: deletes both inflight-amd64 and stale-orphan.
        (to_delete_zero, errors_zero), _ = self._run_collect(
            versions, registry, ["--delete-untagged", "true", "--min-age", "0"], now,
        )
        self.assertEqual(errors_zero, 0)
        self.assertEqual([v.digest for v in to_delete_zero], ["sha256:inflight-amd64", "sha256:stale-orphan"])

    def test_fail_closed_skips_untagged_cleanup_on_manifest_error(self):
        now = datetime(2026, 12, 1, 21, 0, 0, tzinfo=timezone.utc)
        versions = [
            make_version_data(1, "sha256:latest", now - timedelta(days=2), ["latest"]),
            make_version_data(2, "sha256:latest-amd64", now - timedelta(days=2), []),
            make_version_data(3, "sha256:old-orphan", now - timedelta(days=5), []),
        ]
        registry = FakeRegistry({"sha256:latest": RuntimeError("502 Bad Gateway")})
        with mock.patch.object(action.time, "sleep"):
            (to_delete, errors), _ = self._run_collect(versions, registry, ["--delete-untagged", "true"], now)

        self.assertEqual(errors, 1)
        self.assertEqual(to_delete, [])

    def test_tagged_deleted_before_untagged_and_skip_tags_glob_works(self):
        now = datetime(2026, 12, 1, 21, 0, 0, tzinfo=timezone.utc)
        versions = [
            make_version_data(1, "sha256:latest", now - timedelta(hours=5), ["latest"]),
            make_version_data(2, "sha256:v0149", now - timedelta(hours=5), ["0.14.9"]),
            make_version_data(3, "sha256:dev-new", now - timedelta(hours=2), ["dev-new"]),
            make_version_data(4, "sha256:dev-old", now - timedelta(hours=6), ["dev-old"]),
            make_version_data(5, "sha256:dev-old-child", now - timedelta(hours=6), []),
            make_version_data(6, "sha256:v0149-child", now - timedelta(hours=5), []),
        ]
        registry = FakeRegistry({
            "sha256:latest": {"manifests": []},
            "sha256:v0149": {
                "manifests": [
                    {"digest": "sha256:v0149-child", "mediaType": "application/vnd.oci.image.manifest.v1+json"},
                ],
            },
            "sha256:dev-new": {"manifests": []},
        })

        (to_delete, errors), client = self._run_collect(
            versions,
            registry,
            [
                "--delete-untagged", "true",
                "--keep-at-most", "1",
                "--skip-tags", "latest, [0-9]*.[0-9]*.[0-9]*",
            ],
            now,
        )
        self.assertEqual(errors, 0)
        # dev-old (tagged) MUST be deleted before dev-old-child (untagged); v0149-child must be kept.
        self.assertEqual([v.digest for v in to_delete], ["sha256:dev-old", "sha256:dev-old-child"])

        with tempfile.NamedTemporaryFile(mode="w+", delete=False) as tf:
            output_path = tf.name
        try:
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": output_path}, clear=False):
                exit_code = action.bulk_delete(to_delete, dry_run=False, prior_errors=errors)
            self.assertEqual(exit_code, 0)
            self.assertEqual(len(client.deleted_urls), 2)
            with open(output_path, encoding="utf-8") as f:
                self.assertEqual(f.read(), "num_deleted=2\n")
        finally:
            os.unlink(output_path)

    def test_bulk_delete_returns_nonzero_when_prior_errors(self):
        exit_code = action.bulk_delete([], dry_run=True, prior_errors=1)
        self.assertEqual(exit_code, 1)


if __name__ == "__main__":
    unittest.main()
