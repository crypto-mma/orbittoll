.PHONY: install build test lint bench demo testnet-setup testnet-e2e verify-testnet verify-hygiene

UV ?= uv
PY := $(UV) run

install:
	$(UV) sync

build:
	stellar contract build

test:
	cargo test
	$(PY) pytest -q

lint:
	cargo fmt --check
	cargo clippy --all-targets -- -D warnings
	$(PY) ruff check .
	$(PY) ruff format --check .
	$(PY) mypy

bench:
	$(PY) python bench/run_bench.py

demo:
	$(PY) uvicorn orbittoll.app:create_app --factory --app-dir python --port 8402

testnet-setup: build
	$(PY) python scripts/testnet_setup.py

testnet-e2e:
	$(PY) python scripts/testnet_e2e.py

verify-testnet:
	ORBITTOLL_LIVE=1 $(PY) pytest -q -m testnet

verify-hygiene:
	bash scripts/verify_hygiene.sh
