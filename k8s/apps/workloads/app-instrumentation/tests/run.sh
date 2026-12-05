#!/usr/bin/env bash
set -euo pipefail
: "${LAB_HERMES_SOURCE:?point at the pinned Hermes source archive}"
: "${LLM_PAYLOAD_ADAPTER_PATH:?point at the reviewed PR49 adapter with CORE_ONLY}"
component_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export PYTHONDONTWRITEBYTECODE=1
"${PYTHON:-python3}" - "$component_dir" <<'PY'
import pathlib, sys, unittest
from importlib.metadata import version
for package, pin in {'opentelemetry-sdk':'1.45.3','opentelemetry-api':'1.45.3',
                     'opentelemetry-exporter-otlp-proto-http':'1.45.0',
                     'prometheus-client':'0.26.0','boto3':'1.40.76','litellm':'1.96.2'}.items():
    if version(package) != pin:
        raise SystemExit(f'{package} must be {pin}')
tests=pathlib.Path(sys.argv[1])/'tests'
suite=unittest.defaultTestLoader.discover(str(tests))
result=unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(0 if result.wasSuccessful() and not result.skipped else 1)
PY
