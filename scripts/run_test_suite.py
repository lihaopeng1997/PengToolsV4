"""Run the offline verify_* and test_* scripts in separate Python processes."""
import argparse
import os
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]


def run_check(path, timeout):
    env = dict(os.environ, PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1', QT_QPA_PLATFORM='offscreen')
    env.pop('PYTHONOPTIMIZE', None)  # These scripts rely on Python assertions.
    try:
        result = subprocess.run(
            [sys.executable, '-B', '-u', '-X', 'faulthandler', str(path)],
            cwd=ROOT, env=env, timeout=timeout, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            encoding='utf-8', errors='replace',
        )
    except subprocess.TimeoutExpired:
        return f'timeout ({timeout}s)'
    except OSError as exc:
        return f'cannot start ({type(exc).__name__})'
    # A native Qt crash may follow a successful RESULT line.
    if result.returncode:
        return f'exit={result.returncode}'
    if re.search(r'^(?:FAIL(?:ED)?\b|Traceback \(most recent call last\))', result.stdout, re.M):
        return 'failure reported'
    if path.name.startswith('verify_'):
        summaries = [s.strip() for s in result.stdout.splitlines() if s.startswith('RESULT:')]
        if not summaries or not all(re.fullmatch(r'RESULT: [1-9]\d* passed, 0 failed', s) for s in summaries):
            return 'missing successful RESULT'
    elif not re.search(r'^Ran [1-9]\d* tests? in .+\n\s*OK\s*$', result.stdout, re.M):
        return 'missing successful unittest summary'
    return ''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--timeout', type=int, default=90, help='seconds per script (default 90)')
    args = parser.parse_args()
    if args.timeout < 1:
        parser.error('--timeout must be positive')
    checks = sorted(path for path in (ROOT / 'tests').rglob('*.py')
                    if path.name.startswith(('verify_', 'test_')) and path.is_file())
    if not checks:
        parser.error('no offline checks found')
    failures = 0
    for path in checks:
        error = run_check(path, args.timeout)
        label = path.relative_to(ROOT)
        if error:
            failures += 1
            print(f'FAIL {label} ({error})', flush=True)
        else:
            print(f'PASS {label}', flush=True)
    print(f'{len(checks) - failures}/{len(checks)} passed, {failures} failed')
    return int(bool(failures))


if __name__ == '__main__':
    sys.exit(main())
