#!/usr/bin/env bash

# Public, reproducible repository test gate. Keep this script free of private
# index configuration so contributors and CI resolve dependencies from PyPI.
set -euo pipefail

UV_NO_CONFIG=1 uv lock --check --default-index https://pypi.org/simple
UV_NO_CONFIG=1 uv run --locked --default-index https://pypi.org/simple \
  python -m unittest -q
