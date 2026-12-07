#!/usr/bin/env bash
# Decide whether VERSION needs a release, and write its notes.
#
# Run from the repo root with full history and tags. Writes to $GITHUB_OUTPUT:
#   skip=true                     when tag v<VERSION> already exists (nothing to do)
#   version, tag, previous       otherwise
# and writes the release summary to release-notes.md.
#
# Fails if VERSION isn't semver, doesn't match pyproject.toml, or is lower than the latest
# release. Locally: GITHUB_OUTPUT=/dev/stdout .github/scripts/prepare-release.sh
set -euo pipefail

out="${GITHUB_OUTPUT:-/dev/stdout}"
repo="${GITHUB_REPOSITORY:-$(git remote get-url origin | sed -E 's#.*github.com[:/](.*)\.git$#\1#')}"

version="$(tr -d '[:space:]' < VERSION)"
# Plain MAJOR.MINOR.PATCH (see app/core/version.py for why there are no pre-releases).
semver='^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'
if [[ ! "$version" =~ $semver ]]; then
  echo "::error file=VERSION::'$version' is not a MAJOR.MINOR.PATCH version like 1.2.3"
  exit 1
fi

pyproject="$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml | head -n1)"
if [[ "$pyproject" != "$version" ]]; then
  echo "::error file=pyproject.toml::version is '$pyproject' but VERSION is '$version'. Use make bump."
  exit 1
fi

tag="v$version"
if git rev-parse -q --verify "refs/tags/$tag" >/dev/null; then
  echo "$tag already exists; nothing to release."
  echo "skip=true" >> "$out"
  exit 0
fi

previous="$(git tag --list 'v*' --sort=-v:refname | head -n1)"
if [[ -n "$previous" ]]; then
  highest="$(printf '%s\n%s\n' "${previous#v}" "$version" | sort -V | tail -n1)"
  if [[ "$highest" != "$version" ]]; then
    echo "::error file=VERSION::$version is lower than the latest release $previous"
    exit 1
  fi
fi

# Summary: every commit since the previous release (or all of them, for the first).
range="HEAD"
[[ -n "$previous" ]] && range="$previous..HEAD"
commits="$(git log "$range" --no-merges --format='- %s (%h)')"
count="$(git rev-list --count --no-merges "$range")"

{
  echo "## Summary"
  echo
  if [[ -n "$previous" ]]; then
    echo "Version \`$version\`, $count commit(s) since $previous."
  else
    echo "Version \`$version\`, the first release ($count commits)."
  fi
  echo
  echo "Docker image: \`ghcr.io/$(echo "$repo" | tr '[:upper:]' '[:lower:]'):$version\`"
  echo
  echo "## Commits"
  echo
  echo "$commits"
  echo
} > release-notes.md

{
  echo "skip=false"
  echo "version=$version"
  echo "tag=$tag"
  echo "previous=$previous"
} >> "$out"
