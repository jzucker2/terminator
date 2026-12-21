.DEFAULT_GOAL := help
SHELL := /bin/bash

COMPOSE ?= docker compose
RUN ?= uv run
# The compose database, reached from the host.
LOCAL_DATABASE_URL ?= postgresql+psycopg://app:app@localhost:5432/app
# Build info for the image (shown on the GUI's settings page). Commit gets "-dirty" when the
# working tree has uncommitted changes.
export BUILD_SHA ?= $(shell git describe --always --dirty --abbrev=7 --exclude='*' 2>/dev/null)
export BUILD_DATE ?= $(shell date -u +%Y-%m-%dT%H:%M:%SZ)

##@ Setup
.PHONY: install
install: ## Install deps (incl. dev) into .venv, and the git hooks (no commits to master)
	uv sync --locked
	git config core.hooksPath .githooks

# Same generator as env-json (app/envgen.py), keeping .env.example's comments. Written to a
# temporary file first, so a failure doesn't leave a half-made .env that make thinks is done.
.env:
	@(umask 077 && $(RUN) python -m app.envgen --from .env.example --format env > .env.tmp)
	@mv .env.tmp .env
	@echo "Created .env with fresh secrets. Add your STRAVA_CLIENT_ID and STRAVA_CLIENT_SECRET."

.PHONY: env
env: .env ## Create .env from .env.example with generated secrets

.PHONY: env-json
env-json: ## Print a server's settings as JSON with fresh secrets (from=FILE, format=env)
	@$(RUN) python -m app.envgen --format $(or $(format),json) $(if $(from),--from $(from))

.PHONY: webhook-token
webhook-token: ## Print a fresh STRAVA_WEBHOOK_VERIFY_TOKEN (for a .env that already exists)
	@$(RUN) python -m app.envgen --secret STRAVA_WEBHOOK_VERIFY_TOKEN

##@ Quality
.PHONY: lint
lint: ## Ruff lint + format check + mypy + import cycles (pylint)
	$(RUN) ruff check .
	$(RUN) ruff format --check .
	$(RUN) mypy app
	$(RUN) pylint --disable=all --enable=cyclic-import --score=n app

.PHONY: fmt
fmt: ## Auto-fix lint issues and format
	$(RUN) ruff check --fix .
	$(RUN) ruff format .

# Database tests in parallel: one worker per CPU, at most 8, each with a Postgres of its own
# (docs/testing.md has the timings that chose these numbers).
DB_WORKERS = -n auto --maxprocesses 8

.PHONY: test
test: ## Run tests: those needing Postgres (a throwaway one per worker via testcontainers; needs Docker), then those needing none, each in parallel
	$(RUN) pytest -m "not no_database" $(DB_WORKERS)
	$(RUN) pytest -m no_database -n auto

.PHONY: test-scripts
test-scripts: ## Run only the tests needing no database (the Google Cloud scripts, name tidying), in parallel
	$(RUN) pytest -m no_database -n auto

.PHONY: test-cov
test-cov: ## Run the tests needing Postgres, in parallel, with coverage of app/ (the others cover none of it)
	$(RUN) pytest -m "not no_database" $(DB_WORKERS) --cov=app --cov-report=term-missing

.PHONY: check
check: lint test ## Lint and tests (CI also runs alerts-check)

# promtool from Prometheus's official image, so nothing is installed. Pinned: bump it by hand
# with Prometheus releases (the alert rules only need to load in the versions people run).
PROMETHEUS_IMAGE ?= prom/prometheus:v3.16.0

.PHONY: alerts-check
alerts-check: ## Check docs/prometheus/alerts.yml with promtool, and run its tests (needs Docker)
	docker run --rm --entrypoint promtool -v "$(CURDIR)/docs/prometheus:/rules:ro" \
		$(PROMETHEUS_IMAGE) check rules /rules/alerts.yml
	docker run --rm --entrypoint promtool -v "$(CURDIR)/docs/prometheus:/rules:ro" -w /rules \
		$(PROMETHEUS_IMAGE) test rules alerts.test.yml

SHELLCHECK_IMAGE ?= koalaman/shellcheck:v0.12.0

.PHONY: scripts-check
scripts-check: ## Check the shell scripts (scripts/gcp, .githooks) with shellcheck (needs Docker)
	docker run --rm -v "$(CURDIR):/mnt:ro" -w /mnt $(SHELLCHECK_IMAGE) -x scripts/gcp/*.sh .githooks/*

GITLEAKS_IMAGE ?= ghcr.io/gitleaks/gitleaks:v8.30.1
# Colour off for gitleaks' git: colour codes in its diffs make it see no files and pass.
GITLEAKS = docker run --rm -e GIT_CONFIG_COUNT=2 -e GIT_CONFIG_KEY_0=color.ui \
	-e GIT_CONFIG_VALUE_0=never -e GIT_CONFIG_KEY_1=color.diff -e GIT_CONFIG_VALUE_1=never \
	-v "$(CURDIR):/repo:ro" -w /repo $(GITLEAKS_IMAGE)
GITLEAKS_ARGS = --redact --no-banner --log-level warn --config .gitleaks.toml \
	--gitleaks-ignore-path .gitleaksignore

.PHONY: secrets-check
secrets-check: ## Scan every commit for secrets with gitleaks (needs Docker; CI runs it)
	$(GITLEAKS) git $(GITLEAKS_ARGS) /repo

.PHONY: docs-secrets-check
docs-secrets-check: ## Scan the built docs site for secrets before it's published (after make docs)
	@test -d docs/_build/html || { echo "Run make docs first."; exit 1; }
	$(GITLEAKS) dir $(GITLEAKS_ARGS) /repo/docs/_build/html

# Trivy, from its image, pinned by digest: its GitHub Action and some of its images were
# hijacked in March 2026 (CVE-2026-33634), so never a moving tag. Bump it by hand: a release's
# digest from `docker buildx imagetools inspect ghcr.io/aquasecurity/trivy:<version>`.
TRIVY_IMAGE ?= ghcr.io/aquasecurity/trivy:0.77.0@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36
# Its vulnerability database is kept in a volume between runs. No Docker socket: the image is
# handed over as a file, .image-scan/image.tar (ignored by git and docker build; each scan
# overwrites it, and it's safe to delete).
TRIVY = docker run --rm -v terminator-trivy-cache:/root/.cache/trivy \
	-v "$(CURDIR)/.trivyignore:/src/.trivyignore:ro"
# Fails on high and critical vulnerabilities that have a fix (a newer package to move to);
# ones without a fix are left out, since nothing here can act on them yet.
TRIVY_ARGS = image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 \
	--no-progress --ignorefile /src/.trivyignore

.PHONY: image-scan
image-scan: ## Scan the Docker image for fixable high and critical vulnerabilities with Trivy (needs Docker; CI runs it): make image-scan [image=ghcr.io/jzucker2/terminator:latest]
	@if [ -n "$(image)" ]; then \
		$(TRIVY) $(TRIVY_IMAGE) $(TRIVY_ARGS) "$(image)"; \
	else \
		docker build -q --build-arg APT_REFRESH="$$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
			-t terminator:scan . >/dev/null && mkdir -p .image-scan && \
		docker save terminator:scan -o .image-scan/image.tar && \
		$(TRIVY) -v "$(CURDIR)/.image-scan:/scan:ro" $(TRIVY_IMAGE) $(TRIVY_ARGS) \
			--input /scan/image.tar; \
	fi

DOCS_PORT ?= 8848

.PHONY: docs
docs: ## Build the docs site into docs/_build/html (strict: any warning fails it, as in CI)
	rm -rf docs/_build/html
	$(RUN) sphinx-build -b dirhtml -W --keep-going -q docs docs/_build/html

.PHONY: docs-linkcheck
docs-linkcheck: ## Check the docs site's links to other sites (needs the internet; CI runs it)
	$(RUN) sphinx-build -b linkcheck -q docs docs/_build/linkcheck

.PHONY: docs-serve
docs-serve: docs ## Build the docs site and serve it at http://localhost:8848 (DOCS_PORT=...)
	$(RUN) python -m http.server $(DOCS_PORT) --bind 127.0.0.1 --directory docs/_build/html

##@ Run (Docker)
.PHONY: up
up: .env ## Build and start db, redis, migrations, api and worker
	$(COMPOSE) up -d --build

.PHONY: watch
watch: .env ## Start the stack and live-sync code changes into the containers
	$(COMPOSE) up --build --watch

.PHONY: down
down: ## Stop the stack (keeps data)
	$(COMPOSE) down

.PHONY: logs
logs: ## Tail api and worker logs
	$(COMPOSE) logs -f api worker

.PHONY: shell
shell: ## Shell inside the api container
	$(COMPOSE) exec api bash

.PHONY: psql
psql: ## psql into the database
	$(COMPOSE) exec db psql -U $${POSTGRES_USER:-app} $${POSTGRES_DB:-app}

##@ Auth
.PHONY: token
token: ## Print an access token (stack up): TOKEN=$$(make token) [email=me@x.com] [minutes=N]
	@$(COMPOSE) exec -T api python -m app.cli token $(if $(email),"$(email)") $(if $(minutes),--minutes $(minutes))

.PHONY: superuser
superuser: ## Grant superuser (stack up): make superuser email=me@x.com [remove=1 to take it away]
	@test -n "$(email)" || (echo 'usage: make superuser email=me@example.com [remove=1]' && exit 1)
	@$(COMPOSE) exec -T api python -m app.cli superuser "$(email)" $(if $(remove),--remove)

.PHONY: api-key
api-key: ## Create an API key, printed once (stack up): make api-key email=me@x.com name=prometheus [days=N]
	@test -n "$(email)" -a -n "$(name)" || (echo 'usage: make api-key email=me@example.com name=prometheus [scope=metrics] [days=N]' && exit 1)
	@$(COMPOSE) exec -T api python -m app.cli api-key "$(email)" --name "$(name)" $(if $(scope),--scope "$(scope)") $(if $(days),--days $(days))

.PHONY: api-keys
api-keys: ## List API keys, not the keys themselves (stack up) [all=1 to include revoked]
	@$(COMPOSE) exec -T api python -m app.cli api-keys $(if $(all),--all)

.PHONY: create-user
create-user: ## Add an account, prompting for its password (stack up): make create-user email=me@x.com [superuser=1]
	@test -n "$(email)" || (echo 'usage: make create-user email=me@example.com [name="Me"] [superuser=1]' && exit 1)
	@$(COMPOSE) exec api python -m app.cli create-user "$(email)" $(if $(name),--name "$(name)") $(if $(superuser),--superuser)

.PHONY: signups
signups: ## Show who may sign up, or choose it, at once (stack up): make signups [mode=open|invite|closed|setting]
	@$(COMPOSE) exec -T api python -m app.cli signups $(if $(mode),"$(mode)")

.PHONY: set-password
set-password: ## Give a user a new password, prompting for it, and end their logins (stack up): make set-password email=me@x.com
	@test -n "$(email)" || (echo 'usage: make set-password email=me@example.com' && exit 1)
	@$(COMPOSE) exec api python -m app.cli set-password "$(email)"

.PHONY: delete-user
delete-user: ## Delete an account and everything of theirs, for good (stack up): make delete-user email=me@x.com yes=1
	@test -n "$(email)" || (echo 'usage: make delete-user email=me@example.com yes=1' && exit 1)
	@$(COMPOSE) exec -T api python -m app.cli delete-user "$(email)" $(if $(yes),--yes)

.PHONY: seed
seed: ## Make a new account full of made-up data, prompting for its password (stack up, not production): make seed email=demo@x.com [days=90]
	@test -n "$(email)" || (echo 'usage: make seed email=demo@example.com [days=90] [name="Demo"]' && exit 1)
	@$(COMPOSE) exec api python -m app.cli seed "$(email)" $(if $(days),--days $(days)) $(if $(name),--name "$(name)")

.PHONY: apns-check
apns-check: ## Check Apple takes the APNS_* settings, no phone needed (stack up) [sandbox=1 for development builds]
	@$(COMPOSE) exec -T api python -m app.cli apns-check $(if $(sandbox),--sandbox)

.PHONY: revoke-api-key
revoke-api-key: ## Revoke an API key (stack up): make revoke-api-key prefix=<prefix from api-keys>
	@test -n "$(prefix)" || (echo 'usage: make revoke-api-key prefix=<prefix>' && exit 1)
	@$(COMPOSE) exec -T api python -m app.cli revoke-api-key "$(prefix)"

##@ Database
.PHONY: migrate
migrate: ## Apply migrations (in Docker)
	$(COMPOSE) run --rm migrate

.PHONY: migration
migration: ## New autogenerated migration (stack must be up): make migration m="add foo"
	@test -n "$(m)" || (echo 'usage: make migration m="message"' && exit 1)
	DATABASE_URL=$(LOCAL_DATABASE_URL) $(RUN) alembic upgrade head
	DATABASE_URL=$(LOCAL_DATABASE_URL) $(RUN) alembic revision --autogenerate -m "$(m)"

##@ Strava webhook (optional)
.PHONY: strava-subscribe
strava-subscribe: ## Register webhook: make strava-subscribe url=https://host (the app's public address)
	@test -n "$(url)" || (echo 'usage: make strava-subscribe url=https://<the app'"'"'s public address>' && exit 1)
	$(COMPOSE) exec api python -m app.strava_webhook_cli subscribe "$(url)"

.PHONY: strava-subscriptions
strava-subscriptions: ## List webhook subscriptions
	$(COMPOSE) exec api python -m app.strava_webhook_cli list

##@ Versioning
.PHONY: version
version: ## Print the current version
	@cat VERSION

.PHONY: bump
bump: ## Bump the version: make bump part=patch|minor|major (or version=1.2.3)
	@test -n "$(part)$(version)" || (echo 'usage: make bump part=patch|minor|major  (or version=1.2.3)' && exit 1)
	@test -z "$(version)" || echo "$(version)" | grep -Eq '^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$$' \
		|| (echo 'version must be MAJOR.MINOR.PATCH, e.g. 1.2.3' && exit 1)
	@test -z "$(part)" || echo "$(part)" | grep -Eqx 'patch|minor|major' \
		|| (echo 'part must be patch, minor or major' && exit 1)
	uv version $(if $(version),$(version),--bump $(part))
	@uv version --short > VERSION
	@echo "Now at $$(cat VERSION). Commit VERSION, pyproject.toml and uv.lock; merging to master releases it."

##@ Help
.PHONY: help
help: ## Show this help
	@awk 'BEGIN {FS = ":.*##"; printf "Usage: make \033[36m<target>\033[0m\n"} /^[a-zA-Z_-]+:.*?##/ { printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2 } /^##@/ { printf "\n\033[1m%s\033[0m\n", substr($$0, 5) }' $(MAKEFILE_LIST)
