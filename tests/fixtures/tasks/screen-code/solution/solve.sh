#!/usr/bin/env bash
# The oracle reads the screen too: it matches the code's pixels against each character
# drawn as setup draws it, as the code's text is nowhere the agent account can read.
set -euo pipefail
/usr/bin/python3 "$(dirname "$0")/read_screen.py" > /home/user/output/code.txt
