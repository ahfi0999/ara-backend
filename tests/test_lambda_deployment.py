"""Guard the production deployment rollback and configuration boundary."""
import base64
import hashlib
import importlib.util
from io import BytesIO
from pathlib import Path

import pytest


@pytest.fixture
def deploy(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('deploy_lambda',
        Path(__file__).parents[1] / 'scripts/deploy_lambda.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'ROOT', tmp_path)
    (tmp_path / '.runtime').mkdir()
    (tmp_path / '.runtime/lambda-backend.zip').write_bytes(b'new-code')
    monkeypatch.setattr(module.urllib.request, 'urlopen', lambda *a, **k: BytesIO(b'old-code'))
    return module


@pytest.mark.parametrize('fail_smoke', [False, True])
def test_code_only_deploy_and_rollback(deploy, monkeypatch, fail_smoke):
    calls = []
    def fake_aws(*args):
        calls.append(args)
        if args[0] == 'get-function':
            return {'Code': {'Location': 'https://example.invalid/code'},
                    'Configuration': {'RevisionId': 'existing-revision'}}
        if args[0] == 'get-function-configuration':
            return {'CodeSha256': base64.b64encode(hashlib.sha256(b'new-code').digest()).decode()}
        return {}
    checks = []
    def smoke():
        checks.append(True)
        if fail_smoke and len(checks) == 1:
            raise RuntimeError('unhealthy deployment')
    monkeypatch.setattr(deploy, 'aws', fake_aws)
    monkeypatch.setattr(deploy, 'smoke', smoke)
    if fail_smoke:
        with pytest.raises(RuntimeError, match='unhealthy deployment'):
            deploy.main()
    else:
        deploy.main()
    updates = [call for call in calls if call[0] == 'update-function-code']
    assert len(updates) == (2 if fail_smoke else 1)
    assert '--revision-id' in updates[0]
    if fail_smoke:
        assert updates[1][-1].endswith('lambda-previous.zip')
    assert not any(call[0] == 'update-function-configuration' for call in calls)
    assert not (deploy.ROOT / '.runtime/lambda-previous.zip').exists()


def load_deploy(monkeypatch, **env):
    for key in ('LAMBDA_FUNCTION', 'LAMBDA_URL'):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location('deploy_lambda_target',
        Path(__file__).parents[1] / 'scripts/deploy_lambda.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_deploy_target_defaults_to_production(monkeypatch):
    module = load_deploy(monkeypatch)
    assert module.FUNCTION == 'fiona-backend-prod'
    assert module.URL.startswith('https://') and not module.URL.endswith('/')


def test_deploy_target_follows_environment(monkeypatch):
    module = load_deploy(monkeypatch, LAMBDA_FUNCTION='fiona-backend-qa',
                         LAMBDA_URL='https://qa.example.invalid/')
    assert module.FUNCTION == 'fiona-backend-qa'
    assert module.URL == 'https://qa.example.invalid'
