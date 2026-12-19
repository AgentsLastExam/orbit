Test each tool visible to you here, including any MCP tools. Count each callable once.
Use tiny, safe checks with observable results. For example, write a marker to a temporary
file, then read it back. Check the returned content before reporting a pass. A queued
operation still needs a verified result. Limit each check to three minutes.

Skip operations that need a person, credentials or real external changes, and any that
end this session. Use a harmless read-only or dry-run operation when available. Report
every skipped tool with a reason. Report errors and unverified calls as failures.

Create `/home/user/output/tool_report.json` (and its parent directory) before testing.
Update it after each check. Use this shape with the actual tool names and counts.

```json
{
  "tools_tested": ["tool_a", "tool_b"],
  "tools_passed": ["tool_a"],
  "tools_failed": {"tool_b": "error message"},
  "tools_untested": {"tool_c": "reason"},
  "total": 3,
  "tested": 2,
  "passed": 1,
  "failed": 1,
  "untested": 1
}
```
