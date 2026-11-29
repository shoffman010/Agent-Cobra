.PHONY: init chat serve tunnel init-ci clean test test-review install-ci review-local agent-demo

UV_ENV = env -u OLLAMA_BASE_URL -u OLLAMA_MODEL -u COBRA_URL -u COBRA_TOKEN \
	-u COBRA_CHAT_URL -u COBRA_CHAT_TOKEN -u COBRA_REPO uv run --env-file .env
BASE ?= HEAD~1
HEAD ?= HEAD
export REPO TARGET BASE HEAD

define ensure_tool
	@if ! command -v "$(1)" >/dev/null 2>&1; then \
		printf '%s is required. Install it with: brew install %s\n' "$(1)" "$(1)" >&2; \
		if [ ! -t 0 ] || ! command -v brew >/dev/null 2>&1; then exit 1; fi; \
		printf 'Install %s now? [y/N] ' "$(1)" >&2; \
		read -r answer || exit 1; \
		case "$$answer" in y|Y|yes|Yes|YES) brew install "$(1)" || exit 1 ;; *) exit 1 ;; esac; \
		command -v "$(1)" >/dev/null 2>&1 || { printf '%s is still missing from PATH.\n' "$(1)" >&2; exit 1; }; \
	fi
endef

init:
	$(call ensure_tool,uv)
	uv sync
	uv run --no-env-file python scripts/setup_env.py
	uv tool install pre-commit
	uv tool run pre-commit install --install-hooks

chat:
	@PYTHONPATH="$$PWD/src$${PYTHONPATH:+:$$PYTHONPATH}" $(UV_ENV) python -m agent_cobra.chat

serve:
	@PYTHONPATH="$$PWD/src$${PYTHONPATH:+:$$PYTHONPATH}" $(UV_ENV) python -m agent_cobra.api

tunnel:
	$(call ensure_tool,cloudflared)
	cloudflared tunnel --url http://127.0.0.1:8080

init-ci:
	@test -n "$$REPO" || { echo "Usage: make init-ci REPO=OWNER/REPO" >&2; exit 1; }
	$(call ensure_tool,uv)
	$(call ensure_tool,gh)
	@$(UV_ENV) python scripts/setup_ci.py --repo "$$REPO"

install-ci:
	@test -n "$$TARGET" && test -n "$$REPO" || { echo "Usage: make install-ci TARGET=/path/to/checkout REPO=OWNER/REPO" >&2; exit 1; }
	@uv run --no-env-file python scripts/target_repo.py install --target "$$TARGET" --repo "$$REPO"

review-local:
	@test -n "$$TARGET" && test -n "$$REPO" || { echo "Usage: make review-local TARGET=/path/to/checkout REPO=OWNER/REPO [BASE=main HEAD=HEAD]" >&2; exit 1; }
	@$(UV_ENV) python scripts/target_repo.py review --target "$$TARGET" --repo "$$REPO" --base "$$BASE" --head "$$HEAD"

agent-demo:
	@$(UV_ENV) python scripts/agent_demo.py --base "$$BASE" --head "$$HEAD"

test:
	@uv run --no-env-file python -m pytest -q -s

test-review:
	@COBRA_LIVE_REVIEW=1 $(UV_ENV) python -m pytest -q -s tests/test_review.py::test_live_review

clean:
	@$(RM) -r __pycache__
	@find src scripts -type d -name __pycache__ -prune -exec rm -rf {} +
