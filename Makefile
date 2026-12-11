ifeq ($(OS),Windows_NT)
PYTHON ?= python
PY := .venv/Scripts/python.exe
else
PYTHON ?= python3
PY := .venv/bin/python
endif
VENV := .venv
out ?= token_report.xlsx

.PHONY: help setup setup-figma setup-figma-native check-setup count figma languages test

help:
	@echo "make setup                      install dependencies and cache the tokenizer for offline analysis"
	@echo "make count path=DIR [out=FILE]  count tokens for a folder or file (default out: $(out))"
	@echo "                                extra flags: args=\"--base64 --exclude '*.log'\""
	@echo "make languages path=DIR        count language shares locally (default out: language_report.xlsx)"
	@echo "make setup-figma                prepare optional local vision model and native .fig renderer"
	@echo "make figma path=DIR             prepare missing Figma tools/model once, then count and analyze locally"
	@echo "make test                       run the test suite"

setup:
	$(PYTHON) tools/setup.py base

setup-figma: check-setup
	$(PYTHON) tools/setup.py figma

setup-figma-native:
	$(PYTHON) tools/setup.py native

check-setup:
	@$(PYTHON) tools/setup.py check

count: check-setup
	$(PY) token_counter --path "$(path)" --out "$(out)" $(args)

figma: override args += --figma
figma: count

languages: out = language_report.xlsx
languages: check-setup
	$(PY) token_counter --path "$(path)" --out "$(out)" --languages-only $(args)

test: check-setup
	$(PY) -m unittest discover -s tests -v
