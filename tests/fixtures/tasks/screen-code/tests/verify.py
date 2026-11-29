import re
from pathlib import Path

from orbit_verify import checks, write

# Setup kept the code where only the framework reads it; whitespace around it is no other answer.
code = Path("/opt/screen-code/code").read_text().strip()
check = checks.text_regex("/home/user/output/code.txt", rf"\A\s*{re.escape(code)}\s*\Z")
write({"reward": check["score"], "code": check})
