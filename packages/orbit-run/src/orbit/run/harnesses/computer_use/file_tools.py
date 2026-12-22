"""Standard library only. Executed by the agent account in the guest."""

import json
import re
import sys
from itertools import islice
from pathlib import Path


def run(name, args):
    path = Path(args["path"])
    if name == "read_file":
        start = args.get("start_line", 1)
        if start < 1:
            raise ValueError("start_line must be positive")
        with path.open(encoding="utf-8") as f:
            for line_no, line in enumerate(islice(f, start - 1, start + 199), start):
                print(f"{line_no}: {line.rstrip(chr(10))}")
        return
    if name == "write_file":
        path.write_text(args["content"], encoding="utf-8", newline="")
        print("Written")
        return
    if name == "edit_file":
        original = path.read_bytes().decode("utf-8")
        if not args["old"] or original.count(args["old"]) != 1:
            raise ValueError("old must match exactly once")
        path.write_bytes(original.replace(args["old"], args["new"], 1).encode("utf-8"))
        print("Edited")
        return
    if name == "glob":
        for item in islice(path.glob(args["pattern"]), 100):
            print(item)
        return
    if name == "grep":
        pattern = re.compile(args["pattern"])
        hits = 0
        for item in path.rglob("*") if path.is_dir() else [path]:
            if not item.is_file():
                continue
            try:
                with item.open(encoding="utf-8") as f:
                    for n, line in enumerate(f, 1):
                        if pattern.search(line):
                            print(f"{item}:{n}:{line[:500].rstrip()}")
                            hits += 1
                            if hits >= 100:
                                return
            except (UnicodeError, PermissionError):
                if not path.is_dir():
                    raise
        return
    raise ValueError("unknown file operation")


if __name__ == "__main__":
    try:
        run(sys.argv[1], json.loads(sys.argv[2]))
    except (OSError, ValueError, re.error) as exc:
        sys.exit(str(exc))
