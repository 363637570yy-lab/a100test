#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_SCRIPT="${SCRIPT_DIR}/a100_verify_card.py"
INSTALL_DIR="/usr/local/share/a100test"
BIN_PATH="/usr/local/bin/a100test"
PYTHON_BIN=""

usage() {
  cat <<'EOF'
Usage: sudo bash install.sh [--python /path/to/python3]

Installs a100_verify_card.py to /usr/local/share/a100test/
and creates the /usr/local/bin/a100test launcher command.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --python)
      PYTHON_BIN="${2:-}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ ! -f "${SRC_SCRIPT}" ]]; then
  echo "ERROR: ${SRC_SCRIPT} not found." >&2
  exit 1
fi

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: please run with sudo (e.g. sudo bash install.sh)." >&2
  exit 1
fi

if [[ -z "${PYTHON_BIN}" ]]; then
  if [[ -n "${VIRTUAL_ENV:-}" && -x "${VIRTUAL_ENV}/bin/python" ]]; then
    PYTHON_BIN="${VIRTUAL_ENV}/bin/python"
  elif command -v python3 >/dev/null 2>&1; then
    PYTHON_BIN="$(command -v python3)"
  else
    echo "ERROR: python3 not found in PATH. Pass --python /path/to/python3." >&2
    exit 1
  fi
fi

if [[ ! -x "${PYTHON_BIN}" ]]; then
  echo "ERROR: Python binary not executable: ${PYTHON_BIN}" >&2
  exit 1
fi

mkdir -p "${INSTALL_DIR}"
install -m 0755 "${SRC_SCRIPT}" "${INSTALL_DIR}/a100_verify_card.py"

cat <<EOF > "${BIN_PATH}"
#!/usr/bin/env bash
exec "${PYTHON_BIN}" -u "${INSTALL_DIR}/a100_verify_card.py" "\$@"
EOF
chmod 0755 "${BIN_PATH}"

echo "Installed ${BIN_PATH} -> ${PYTHON_BIN} ${INSTALL_DIR}/a100_verify_card.py"

if ! "${PYTHON_BIN}" -c "import torch, numpy" >/dev/null 2>&1; then
  echo "NOTE: torch or numpy is not installed in ${PYTHON_BIN}."
  echo "      'sudo a100test --info' works right away; for full GEMM/HBM/Burn tests,"
  echo "      install CUDA PyTorch + NumPy or re-run with: sudo bash install.sh --python /path/to/venv/bin/python"
else
  echo "OK: torch & numpy detected in ${PYTHON_BIN}. Ready to run: sudo a100test"
fi
