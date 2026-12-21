# Development and releases

## Development

```bash
make install   # uv sync, and the git hooks (no commits to or pushes to master; use a branch)
make check     # lint + tests (tests need Docker for testcontainers)
make alerts-check   # check docs/prometheus/alerts.yml and run its tests with promtool (Docker; CI runs it)
make watch     # stack with live code sync into containers
make seed email=demo@example.com   # a new account full of made-up data, to look around with
make migration m="add something"   # autogenerate a migration (stack must be up)
make docs      # build this site, strictly (any warning fails), into docs/_build/html
make docs-serve     # build it and serve it at http://localhost:8848 (DOCS_PORT=...)
make docs-linkcheck # check the links to other sites
make secrets-check  # scan every commit for secrets with gitleaks (Docker; CI runs it)
make image-scan     # build the image and scan it for vulnerabilities with Trivy (Docker; CI runs it)
```

See [AGENTS.md](https://github.com/jzucker2/terminator/blob/master/AGENTS.md) for layout and conventions.

### Upgrading from 0.4.x: the Compose project is now `terminator`

Before 0.5.0 the Compose project was called `strava-app`. Docker names volumes after the
project, so after upgrading the stack would start with new, empty `terminator_pgdata` and
`terminator_redisdata` volumes. Your data is still in the `strava-app_*` ones; copy it across
once, with the stack stopped:

```bash
docker compose -p strava-app down            # stop the old stack; keeps its volumes
docker compose up --no-start db redis        # create the new, empty volumes
for v in pgdata redisdata; do
  docker run --rm --entrypoint sh -v strava-app_$v:/from:ro -v terminator_$v:/to \
    postgres:17-alpine -c 'cp -a /from/. /to/'
done
make up
```

Check your data is there (e.g. `GET /activities/count`), then remove the old volumes and image:
`docker volume rm strava-app_pgdata strava-app_redisdata` and `docker image rm strava-app:local`.

## CI / images

- `.github/workflows/ci.yml`: `make lint` (ruff, mypy and pylint's check for import cycles, about
  10 seconds of it), `make test-cov` (the database tests, in parallel)
  and `make test-scripts` (the tests needing no database, in parallel, beside the rest;
  together they're `make test`: see [Testing](testing.md)), `make alerts-check`, `make
  scripts-check` (shellcheck on `scripts/gcp/` and the git hooks), an `alembic
  check` that fails if models changed without a migration, `make docs` (the site builds with
  no warnings: no broken links between pages) and `make docs-linkcheck` (links elsewhere), and gitleaks scans of every commit and of
  the built site (`make secrets-check`, `make docs-secrets-check`), and a scan of the image
  for vulnerabilities (`make image-scan`, see below).
- Vulnerability scans: `make image-scan` builds the image and scans it with
  [Trivy](https://trivy.dev), which runs from its own image, pinned by digest (Trivy's GitHub
  Action and some of its images were hijacked in March 2026, so never a moving tag). It fails on
  high and critical vulnerabilities that have a fix; ones without a fix are left out, since
  there's nothing to update to yet. `make image-scan image=ghcr.io/jzucker2/terminator:<version>`
  scans a published image instead. Three places run it:
  - CI, on every change, which catches a dependency update that brings one in.
  - The Docker workflow, on each release's image as soon as it pushes it (a few minutes after
    the release is published). It doesn't wait for the image's provenance attestation, a job
    of its own: if Sigstore is down, that job fails alone, and "Re-run failed jobs" attests
    the same image again without rebuilding it.
  - `.github/workflows/image-scan.yml`, on the latest release's image every Monday and by hand
    (Actions > Image scan > Run workflow), since vulnerabilities are found after an image
    ships. If that image isn't on ghcr.io yet, it fails saying so.

  If a scan of a release finds something, a rebuild usually fixes it: Actions > Release > Run
  workflow (on `master`) rebuilds the current version's image (and scans it again), and the
  Dockerfile installs Debian's security fixes as it builds. That step never comes from the
  build cache (`APT_REFRESH`, a new value each build): before 0.57.1 it did, so a rebuild kept
  the packages of the day the layer was first made, and a fix Debian published since was
  missed (CVE-2026-150246 in `shadow`, found in 0.57.0's image). A fix in a Python package needs the
  dependency updated (`uv lock --upgrade-package <name>`) and a new release.

  The runtime image has no `pip` (the app never uses it; uv installs everything), so its
  vendored copies of other packages aren't there to flag. A finding that doesn't apply goes in
  `.trivyignore`, with a comment saying why, only after checking it; a finding with a fix is
  fixed by updating, not listed there.
- `.github/workflows/docker.yml`: builds the image on PRs; on `master` and `v*` tags pushes
  multi-arch images to `ghcr.io/<owner>/<repo>` (`latest`, `sha-…`, semver), with OCI labels,
  and the same as annotations on the image index (ghcr.io's package page reads those). It also
  attaches a signed build provenance attestation (GitHub only offers them for public repos on
  personal accounts; see [Deploying](deploy/index.md#check-the-image) to verify one).
- `.github/workflows/release.yml`: when `VERSION` changes on `master`, creates the GitHub
  release (see below) and starts the Docker build and the docs for its tag.
- `.github/workflows/docs.yml`: builds this site from a release tag (the latest, unless you
  give one) and publishes it to GitHub Pages, so the site describes the latest release. It
  runs on `master` and checks out the tag, because the `github-pages` environment only takes
  deployments from the default branch. Turn Pages on once: Settings > Pages > Source:
  "GitHub Actions".
- Docs previews, for unreleased changes:
  - Every CI run uploads the built site, with a banner naming the branch, as `docs-preview`
    on the run's summary page (kept 14 days). Unzip it, run
    `python3 -m http.server -d <folder>` and open http://localhost:8000. Locally,
    `DOCS_PREVIEW=<name> make docs` builds the same.
  - To publish one: Actions > Docs > Run workflow (on `master`) with a branch in "preview".
    The site keeps the latest release at its root and adds that branch's docs at
    [/preview/](https://jzucker2.github.io/terminator/preview/). Pages holds one site, so the
    next publish without a preview (every release's) removes it.
- Dependabot keeps Actions, Python deps and the base image current.

## Versioning and releases

The version lives in [`VERSION`](https://github.com/jzucker2/terminator/blob/master/VERSION), as plain `MAJOR.MINOR.PATCH` (semver without
pre-release suffixes). `pyproject.toml` holds the same number; a test fails if they differ.
The running app reports it at `GET /version` and in `/docs`.

To release:

```bash
make bump part=patch    # 0.1.0 -> 0.1.1: fixes
make bump part=minor    # 0.1.0 -> 0.2.0: new features, nothing breaks
make bump part=major    # 0.1.0 -> 1.0.0: breaking API changes
make bump version=1.4.0 # or set it exactly
make version            # print the current version
```

`make bump` updates `VERSION`, `pyproject.toml` and `uv.lock`. Commit those three and merge to
`master`. The Release workflow then:

1. Checks `VERSION` is valid, matches `pyproject.toml`, and is higher than the last release.
   If that version is already released it stops there, so merging other changes never
   re-releases.
2. Creates tag `v<VERSION>` and a GitHub release. The notes start with a summary (version,
   number of commits, Docker image) and every commit since the previous release, followed by
   GitHub's generated list of merged pull requests and new contributors.
3. Starts the Docker workflow for the tag, which pushes `ghcr.io/<owner>/<repo>:<version>` and
   `:<major>.<minor>`.

**If something failed** (for example the release exists but its Docker image never built),
run it by hand: Actions → Release → Run workflow, on `master`. For the current version it
creates the release if it's missing, and always rebuilds the Docker image for its tag. An
existing tag isn't moved, and its notes cover only the commits in that tag.

The first release was `v0.1.0`, created when `VERSION` first landed on `master`. To preview the
notes locally: `GITHUB_OUTPUT=/dev/stdout .github/scripts/prepare-release.sh`, then read
`release-notes.md` (it's gitignored).
