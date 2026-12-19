# orbit-verify

Optional tools for Task-owned verification programs: Judges and checks return ordinary
dictionaries, `load_trajectory()` returns the agent's trajectory with retained long messages
and tool results expanded in `.document`, and `write` atomically saves the final result.

```python
from orbit_verify import checks, write

check = checks.text_equals("/home/user/output/result.txt", "hello world")
write({"reward": check["score"], "content": check})
```

Text and JSON checks score missing files and non-regular paths as zero.
Task code may write the result files directly without this package. The result contract,
the Judge tools and their failures are specified in
[Verification](../../docs/specs/verification.md). The package imports neither `orbit.core`
nor `orbit.run`; Orbit stages it, with its pinned pure-Python JSON Schema library, in the
verifier's Python.

```bash
uv run pytest packages/orbit-verify/tests
```
