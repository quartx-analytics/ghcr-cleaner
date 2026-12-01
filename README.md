# Github container registry cleaner
[![pylint](https://github.com/buildplan/ghcr-cleaner/actions/workflows/pylint.yml/badge.svg)](https://github.com/buildplan/ghcr-cleaner/actions/workflows/pylint.yml)

Action for deleting old containers from the GitHub Container Registry.

Deletes all truly untagged GHCR container images in a repository. Truly untagged images are images that
are not depended on by other tags (including multi-platform OCI indexes, nested indexes, and BuildKit
provenance/SBOM attestations that show up as `unknown/unknown` in the GitHub registry UI).

Safety protections built in:
- **Minimum age grace period (`min-age`, default `1h`)**: skips recently pushed untagged digests so concurrent split-runner multi-arch builds (`push-by-digest=true` + `imagetools create`) are never deleted mid-build.
- **Fail-closed dependency resolution**: if a kept tag's manifest cannot be fetched after retries, untagged deletion is skipped for that package instead of risking live multi-arch images.

This action can also be configured to keep at most a specified amount of tagged images, removing all others after the cut off.
The tags that are checked for removal can be controlled using tag filtering.


# Inputs

## `token`

**Required** Personal access token (PAT) with `read:packages` and `delete:packages` permissions.

## `repository-owner`

The repository owner name. Default `${{ github.repository_owner }}`.

## `repository-name`

The repository name. Limits cleaning to only container images linked to the given repository.

## `package-name`

Delete only from comma-separated package names. Limits cleaning to image versions for the given packages only.

## `owner-type`

**Required** Owner type (`org` or `user`).

## `delete-untagged`

Delete package versions that have no tags and are not a dependency of other tags. Default `true`.

## `min-age`

Minimum age before untagged image versions are eligible for deletion. Protects in-flight multi-arch builds pushing untagged digests before manifest merging.
Accepts durations such as `30m`, `1h`, `7d`, `1h30m`, or `0` to disable the grace period. Default `1h`.

## `keep-at-most`

Keep at most the given amount of image versions. Only applies to tagged images. Zero disables this feature. Default `0`.

## `filter-tags`

Comma-separated list of tags to filter for when using `--keep-at-most`. Accepts tags as Unix shell-style wildcards.
Example: `v*, latest`

## `skip-tags`

Comma-separated list of tags to ignore when using `--keep-at-most`. Accepts tags as Unix shell-style wildcards, including bracket expressions.
Example: `latest, main, [0-9]*.[0-9]*.[0-9]*` (Keeps exact tags `latest` and `main`, plus any purely numeric semantic version tag).

## `dry-run`

Run the script without making any changes. Default `false`.

# Outputs

## `num_deleted`

The exact number of package versions that were successfully deleted during the run. Useful for triggering subsequent workflow logic or notifications.

# Usage

#### Delete all truly untagged image versions older than 1 hour from all packages for the given owner.
```yaml
- id: cleaner
  uses: buildplan/ghcr-cleaner@v1
  with:
    owner-type: org # or user
    token: ${{ secrets.PAT_TOKEN }}
    repository-owner: ${{ github.repository_owner }}
    delete-untagged: true
    min-age: 1h

- name: Print deleted count
  run: |
    echo "Deleted ${{ steps.cleaner.outputs.num_deleted }} images!"
```

#### Delete all truly untagged image versions with the given package name.
```yaml
- uses: buildplan/ghcr-cleaner@v1
  with:
    owner-type: org # or user
    token: ${{ secrets.PAT_TOKEN }}
    repository-owner: ${{ github.repository_owner }}
    package-name: test-image
    delete-untagged: true
```

#### Only keep the 5 most recent image versions, removing the rest, while keeping untagged images and limiting to one repository.
```yaml
- uses: buildplan/ghcr-cleaner@v1
  with:
    owner-type: org # or user
    token: ${{ secrets.PAT_TOKEN }}
    repository-owner: ${{ github.repository_owner }}
    repository-name: ${{ github.repository }}
    delete-untagged: false
    keep-at-most: 5
```

#### Keep the 5 most recent image versions that start with "v" while ignoring some tags, and remove truly untagged images older than 1 hour.
```yaml
- uses: buildplan/ghcr-cleaner@v1
  with:
    owner-type: org # or user
    token: ${{ secrets.PAT_TOKEN }}
    repository-owner: ${{ github.repository_owner }}
    package-name: test-image
    delete-untagged: true
    min-age: 1h
    keep-at-most: 5
    filter-tags: v*
    skip-tags: latest,buildcache
```
