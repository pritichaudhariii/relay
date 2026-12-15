.PHONY: install check test report

install:
	pip install -e ".[dev,durable,bench]"

check:
	ruff check .
	ruff format --check .
	mypy relay tests

test:
	pytest -q

report:
	relay report
