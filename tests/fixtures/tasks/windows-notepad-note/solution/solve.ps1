# Reference final state for calibrating the verifier, not a desktop rollout.
$ErrorActionPreference = 'Stop'
Set-Content -LiteralPath (Join-Path $env:ORBIT_HOME 'note.txt') -Value 'Orbit station note: saved from Notepad'
