# Sourced by project launchers after changing to the project directory.
DJ_PYTHON="${HYPHY_ENGINE_PYTHON-${AFTERHOURS_PYTHON:-}}"
if [ -z "$DJ_PYTHON" ]; then
  DJ_PYTHON=python3
  if [ -x .venv/bin/python ]; then
    DJ_PYTHON="$PWD/.venv/bin/python"
  fi
fi
