#!/bin/sh
set -eu
exec "$ORBIT_VERIFY_PYTHON" "$ORBIT_STAGE_DIR/verify.py"
