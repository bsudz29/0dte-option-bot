"""Run inside the candidate image without network access or trading credentials."""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

from zero_dte.broker import AlpacaPaperBroker
from zero_dte.engine import Engine
from zero_dte.models import EngineState
from zero_dte.shadow_models import implementation_hash

assert Engine and AlpacaPaperBroker and EngineState().mode == 'PAPER'
assert len(implementation_hash()) == 64
with tempfile.TemporaryDirectory() as directory:
    task_env = {**os.environ, 'DATA_DIR': directory, 'API_HOST': '127.0.0.1',
                'DASHBOARD_PASSWORD': 'ci-only-isolated-smoke-password'}
    process = subprocess.Popen([sys.executable, '-m', 'zero_dte.cli', 'api'], env=task_env)
    try:
        for _ in range(40):
            if process.poll() is not None:
                raise RuntimeError('API exited before becoming healthy')
            try:
                with urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=.5) as response:
                    assert json.load(response) == {'api': 'ok', 'mode': 'PAPER'}
                break
            except urllib.error.URLError:
                time.sleep(.25)
        else:
            raise RuntimeError('API did not become healthy')
    finally:
        process.terminate()
        process.wait(timeout=5)
print('Container imports and API health passed')
