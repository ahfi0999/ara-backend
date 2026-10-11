import json

from app.lambda_handler import handler


def event(path, headers=None):
    return {
        'version': '2.0', 'routeKey': '$default', 'rawPath': path,
        'rawQueryString': '', 'headers': {'host': 'example.lambda-url.ap-south-1.on.aws', **(headers or {})},
        'requestContext': {'accountId': 'test', 'domainName': 'example.lambda-url.ap-south-1.on.aws',
            'requestId': 'test', 'stage': '$default',
            'http': {'method': 'GET', 'path': path, 'protocol': 'HTTP/1.1',
                     'sourceIp': '127.0.0.1', 'userAgent': 'test'}},
        'isBase64Encoded': False,
    }


def test_function_url_health():
    result = handler(event('/health/live'), {})
    assert result['statusCode'] == 200
    assert json.loads(result['body'])['status'] == 'ok'


def test_function_url_requires_authentication():
    result = handler(event('/api/me'), {})
    assert result['statusCode'] == 401


def test_function_url_rejects_invalid_bearer(monkeypatch):
    from types import SimpleNamespace
    from app import auth
    monkeypatch.setattr(auth, 'get_settings', lambda: SimpleNamespace(
        auth0_issuer='https://identity.example.invalid', auth0_audience='https://fiona.example/api'))
    result = handler(event('/api/me', {'authorization': 'Bearer invalid'}), {})
    assert result['statusCode'] == 401
