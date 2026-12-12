#!/usr/bin/env bash
set -euo pipefail
exec "$ORBIT_VERIFY_PYTHON" "$ORBIT_STAGE_DIR/verify.py"
