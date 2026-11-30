.PHONY: init serve serve-monitor monitor kill resume audit replay trace tunnel chat init-ci install-ci review-local sandbox agent-demo test test-review injection-eval clean

BASE ?= HEAD~1
HEAD ?= HEAD
export REPO TARGET BASE HEAD JOB

# The host settings come from .env. Keep inherited shell settings out of these commands.
COBRA_PYTHON_NO_ENV = uv run --no-env-file python
COBRA_PYTHON = env -u OLLAMA_BASE_URL -u OLLAMA_MODEL -u COBRA_URL -u COBRA_TOKEN \
	-u COBRA_CHAT_URL -u COBRA_CHAT_TOKEN -u COBRA_REPO uv run --env-file .env python
COBRA_SOURCE = PYTHONPATH="$$PWD/src$${PYTHONPATH:+:$$PYTHONPATH}"

# Host setup and services
init:
	$(call ensure_tool,uv)
	uv sync
	$(COBRA_PYTHON_NO_ENV) scripts/setup_env.py
	uv tool install pre-commit
	uv tool run pre-commit install --install-hooks

serve:
	@$(COBRA_SOURCE) $(COBRA_PYTHON) -m agent_cobra.api

serve-monitor:
	@COBRA_MONITOR=1 $(COBRA_SOURCE) $(COBRA_PYTHON) -m agent_cobra.api

monitor:
	@if curl --noproxy '*' -fsS --max-time 2 -o /dev/null http://127.0.0.1:8081/state 2>/dev/null; then \
		$(COBRA_PYTHON_NO_ENV) -m webbrowser -n http://127.0.0.1:8081/; \
	elif curl --noproxy '*' -sS --max-time 2 -o /dev/null http://127.0.0.1:8080/ 2>/dev/null; then \
		printf '%s\n' 'Port 8080 already has a server. If it is Cobra, stop it with Ctrl+C and run make monitor again.' >&2; \
		exit 1; \
	else \
		COBRA_MONITOR_OPEN=1 $(MAKE) --no-print-directory serve-monitor; \
	fi

kill:
	@$(COBRA_PYTHON) scripts/request_review.py --kill="$$JOB"

resume:
	@$(COBRA_PYTHON) scripts/request_review.py --resume

# Audit trail: `make audit` lists reviews, `make audit JOB=<id>` shows one, FULL=1 shows everything.
audit:
	@$(COBRA_SOURCE) $(COBRA_PYTHON) -m scripts.audit_replay --job "$$JOB" $(if $(FULL),--full)

replay:
	@test -n "$$JOB" || { echo "Usage: make replay JOB=<job id or prefix>" >&2; exit 1; }
	@$(COBRA_SOURCE) $(COBRA_PYTHON) -m scripts.audit_replay --job "$$JOB" --replay

# Publish one real run from the private audit log into traces/ (checked for secrets first).
trace:
	@test -n "$$JOB" || { echo "Usage: make trace JOB=<job id or prefix> [NAME=short-name]" >&2; exit 1; }
	@$(COBRA_SOURCE) $(COBRA_PYTHON) -m scripts.export_trace --job "$$JOB" --name "$(NAME)"

tunnel:
	$(call ensure_tool,cloudflared)
	cloudflared tunnel --url http://127.0.0.1:8080

chat:
	@$(COBRA_SOURCE) $(COBRA_PYTHON) -m agent_cobra.chat

# Connect a repository or preview a local change
init-ci:
	@test -n "$$REPO" || { echo "Usage: make init-ci REPO=OWNER/REPO" >&2; exit 1; }
	$(call ensure_tool,uv)
	$(call ensure_tool,gh)
	@$(COBRA_PYTHON) scripts/setup_ci.py --repo "$$REPO"

install-ci:
	@test -n "$$TARGET" && test -n "$$REPO" || { echo "Usage: make install-ci TARGET=/path/to/checkout REPO=OWNER/REPO" >&2; exit 1; }
	@$(COBRA_PYTHON_NO_ENV) scripts/target_repo.py install --target "$$TARGET" --repo "$$REPO"

review-local:
	@test -n "$$TARGET" && test -n "$$REPO" || { echo "Usage: make review-local TARGET=/path/to/checkout REPO=OWNER/REPO [BASE=main HEAD=HEAD]" >&2; exit 1; }
	@$(COBRA_PYTHON) scripts/target_repo.py review --target "$$TARGET" --repo "$$REPO" --base "$$BASE" --head "$$HEAD"

# Demo and tests
sandbox:
	@$(COBRA_PYTHON_NO_ENV) -m scripts.create_sandbox --target "$$TARGET"

agent-demo:
	@$(COBRA_SOURCE) $(COBRA_PYTHON) -m scripts.agent_demo --base "$$BASE" --head "$$HEAD"

test:
	@$(COBRA_PYTHON_NO_ENV) -m pytest -q -s

test-review:
	@COBRA_LIVE_REVIEW=1 $(COBRA_PYTHON) -m pytest -q -s tests/test_review.py::test_live_review

# Empirical: run the prompt-injection trap pack against OLLAMA_MODEL. WRITE=1 saves LIVE_RESULTS.md.
injection-eval:
	@$(COBRA_SOURCE) $(COBRA_PYTHON) -m scripts.injection_eval $(if $(WRITE),--write)

clean:
	@$(RM) -r __pycache__
	@find src scripts tests -type d -name __pycache__ -prune -exec rm -rf {} +

define ensure_tool
	@if ! command -v "$(1)" >/dev/null 2>&1; then \
		printf '%s is required. Install it with: brew install %s\n' "$(1)" "$(1)" >&2; \
		if [ ! -t 0 ] || ! command -v brew >/dev/null 2>&1; then exit 1; fi; \
		printf 'Install %s now? [y/N] ' "$(1)" >&2; \
		read -r answer || exit 1; \
		case "$$answer" in y|Y|yes|YES) brew install "$(1)" || exit 1 ;; *) exit 1 ;; esac; \
		command -v "$(1)" >/dev/null 2>&1 || { printf '%s is still missing from PATH.\n' "$(1)" >&2; exit 1; }; \
	fi
endef
