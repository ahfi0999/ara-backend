"""Sign-in limits count each person by an address they cannot make up."""
from types import SimpleNamespace

from starlette.requests import Request

from app import auth_local


def request(headers, client=('198.51.100.7', 52000)):
    return Request({'type': 'http', 'client': client,
                    'headers': [(k.lower().encode(), v.encode()) for k, v in headers.items()]})


def use_key(monkeypatch, key):
    monkeypatch.setattr(auth_local, 'get_settings', lambda: SimpleNamespace(visitor_forward_key=key))


def test_the_web_app_server_passes_on_the_visitor_address_with_the_shared_key(monkeypatch):
    use_key(monkeypatch, 'k' * 64)
    assert auth_local.visitor(request({'X-Visitor-IP': '203.0.113.9', 'X-Visitor-Key': 'k' * 64})) == '203.0.113.9'


def test_a_made_up_address_without_the_key_counts_as_the_caller(monkeypatch):
    use_key(monkeypatch, 'k' * 64)
    assert auth_local.visitor(request({'X-Visitor-IP': '203.0.113.9'})) == '198.51.100.7'
    assert auth_local.visitor(request({'X-Visitor-IP': '203.0.113.9', 'X-Visitor-Key': 'wrong'})) == '198.51.100.7'


def test_without_a_configured_key_no_passed_on_address_is_trusted(monkeypatch):
    use_key(monkeypatch, '')
    assert auth_local.visitor(request({'X-Visitor-IP': '203.0.113.9', 'X-Visitor-Key': ''})) == '198.51.100.7'
    assert auth_local.visitor(request({}, client=None)) == 'unknown'
