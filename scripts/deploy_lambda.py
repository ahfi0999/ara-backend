"""Deploy code only; preserve Lambda secrets/settings and restore code on failure.

Deploys to production unless LAMBDA_FUNCTION and LAMBDA_URL name another environment's Lambda.
"""
import base64
import hashlib
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

FUNCTION = os.environ.get('LAMBDA_FUNCTION') or 'fiona-backend-prod'
URL = (os.environ.get('LAMBDA_URL') or 'https://sz52t4g4fyjhzoz74tn67rb74u0jtwkw.lambda-url.ap-south-1.on.aws').rstrip('/')
ROOT = Path(__file__).resolve().parents[1]


def aws(*args):
    result = subprocess.run(['aws', 'lambda', *args, '--region', 'ap-south-1',
                             '--output', 'json'], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError('AWS Lambda command failed: ' + args[0])
    return json.loads(result.stdout) if result.stdout.strip() else {}


def smoke():
    for path, expected in [('/health/live', 200), ('/api/me', 401)]:
        for attempt in range(6):
            try:
                with urllib.request.urlopen(URL + path, timeout=20) as response:
                    status = response.status
            except urllib.error.HTTPError as error:
                status = error.code
            except (OSError, TimeoutError):
                status = 0
            if status == expected:
                break
            if attempt == 5:
                raise RuntimeError(f'{path}: expected {expected}, received {status}')
            time.sleep(5)


def main():
    package = ROOT / '.runtime/lambda-backend.zip'
    previous = ROOT / '.runtime/lambda-previous.zip'
    current = aws('get-function', '--function-name', FUNCTION)
    # The signed download URL and configuration contain secrets: never log them.
    with urllib.request.urlopen(current['Code']['Location'], timeout=60) as response:
        previous.write_bytes(response.read())
    expected = base64.b64encode(hashlib.sha256(package.read_bytes()).digest()).decode()
    updated = False
    try:
        aws('update-function-code', '--function-name', FUNCTION,
            '--revision-id', current['Configuration']['RevisionId'],
            '--zip-file', 'fileb://' + str(package))
        updated = True
        aws('wait', 'function-updated-v2', '--function-name', FUNCTION)
        config = aws('get-function-configuration', '--function-name', FUNCTION)
        if config['CodeSha256'] != expected:
            raise RuntimeError('Deployed package digest does not match tested source')
        smoke()
        print(f'{FUNCTION} updated; package digest, health and authentication checks passed.')
    except Exception:
        if updated:
            aws('wait', 'function-updated-v2', '--function-name', FUNCTION)
            aws('update-function-code', '--function-name', FUNCTION,
                '--zip-file', 'fileb://' + str(previous))
            aws('wait', 'function-updated-v2', '--function-name', FUNCTION)
            smoke()
            print('Deployment verification failed; previous code restored.')
        raise
    finally:
        previous.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
