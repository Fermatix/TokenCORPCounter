PYTHON ?= python3
VENV := .venv
PY := $(VENV)/bin/python
out ?= token_report.xlsx

.PHONY: help setup check-setup count languages test

help:
	@echo "make setup                      install dependencies and cache the tokenizer for offline analysis"
	@echo "make count path=DIR [out=FILE]  count tokens for a folder or file (default out: $(out))"
	@echo "                                extra flags: args=\"--base64 --exclude '*.log'\""
	@echo "make languages path=DIR        count language shares locally (default out: language_report.xlsx)"
	@echo "make test                       run the test suite"

$(PY):
	$(PYTHON) -m venv $(VENV)

$(VENV)/.installed: requirements.txt | $(PY)
	$(PY) -m pip install -q -r requirements.txt
	@touch $@

setup: $(VENV)/.installed
	$(PY) -c 'from token_counter.tokens import prepare_encoding; prepare_encoding()'

check-setup:
	@test -x "$(PY)" && test -f "$(VENV)/.installed" || { echo "Run make setup once before offline analysis." >&2; exit 2; }

count: check-setup
	@test -n "$(path)" || { echo "usage: make count path=/folder/or/file [out=report.xlsx] [args=\"--base64\"]" >&2; exit 2; }
	$(PY) token_counter --path "$(path)" --out "$(out)" $(args)

languages: out = language_report.xlsx
languages: check-setup
	@test -n "$(path)" || { echo "usage: make languages path=/folder/or/file [out=report.xlsx] [args=\"--exclude '*.log'\"]" >&2; exit 2; }
	$(PY) token_counter --path "$(path)" --out "$(out)" --languages-only $(args)

test: setup
	$(PY) -m unittest discover -s tests -v
