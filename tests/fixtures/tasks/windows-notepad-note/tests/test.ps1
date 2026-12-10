$ErrorActionPreference = 'Stop'
& $env:ORBIT_VERIFY_PYTHON verify.py
exit $LASTEXITCODE
