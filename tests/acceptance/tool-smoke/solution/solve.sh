#!/usr/bin/env bash
set -eu
mkdir -p /home/user/output
test "$(printf marker)" = marker
printf '%s\n' '{"tools_tested":["shell"],"tools_passed":["shell"],"tools_failed":{},"tools_untested":{},"total":1,"tested":1,"passed":1,"failed":0,"untested":0}' > /home/user/output/tool_report.json
