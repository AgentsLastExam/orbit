"""The note Notepad saved in the agent's home, its one line as asked."""

import os
from pathlib import Path

from orbit_verify import write

WANTED = "Orbit station note: saved from Notepad"
note = Path(os.environ["ORBIT_HOME"]) / "note.txt"
try:
    text = note.read_bytes().decode("utf-8-sig").strip()
except (OSError, UnicodeDecodeError):
    text = None
write({"reward": 1.0 if text == WANTED else 0.0, "found": text is not None})
