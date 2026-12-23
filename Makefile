# Convenience targets. On Windows use run.bat instead of `make run`.
.PHONY: run test verify

run:
	./run.sh

test:
	.venv/bin/python -m pytest -q

verify:
	.venv/bin/python scripts/verify.py
