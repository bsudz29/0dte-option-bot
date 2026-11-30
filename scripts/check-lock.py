"""Check the runtime pip export without rewriting the checked-in lockfile."""
import difflib
import subprocess
from pathlib import Path

exported = subprocess.run(
    ['uv', 'export', '--frozen', '--no-dev', '--no-emit-project', '--no-header'],
    check=True, capture_output=True, text=True,
).stdout


def normalized(text):
    return [line for line in text.splitlines(keepends=True) if not line.startswith('#')]


expected = normalized(Path('requirements.lock').read_text())
actual = normalized(exported)
if actual != expected:
    print(''.join(difflib.unified_diff(expected, actual, fromfile='requirements.lock',
                                    tofile='uv export')), end='')
    raise SystemExit('Runtime requirements.lock differs from the frozen uv export')
print('Runtime lock export matches')
