from types import SimpleNamespace
from unittest.mock import patch
import pytest
from scripts import setup_auth0 as setup


def test_preview_does_not_call_identity_provider(capsys):
    with patch('sys.argv', ['setup_auth0.py']), patch.object(setup, 'configure') as configure:
        setup.main()
    configure.assert_not_called()
    assert 'Preview only' in capsys.readouterr().out


def test_apply_rejects_different_tenant_before_any_network_call():
    settings = SimpleNamespace(auth0_issuer='https://tenant.example/', auth0_audience='api')
    with patch.object(setup, 'get_settings', return_value=settings), patch.object(setup, 'management_get') as get:
        with pytest.raises(ValueError):
            setup.configure('resource', 'other.example')
    get.assert_not_called()


def test_role_reconciliation_preserves_unrelated_api_permissions():
    settings = SimpleNamespace(auth0_issuer='https://tenant.example/', auth0_audience='api')
    def listing(path, params=None):
        if path == 'roles':
            return [{'id': params['name_filter'], 'name': params['name_filter']}]
        return [
            {'permission_name': 'obsolete', 'resource_server_identifier': 'api'},
            {'permission_name': 'external', 'resource_server_identifier': 'unrelated-api'},
        ]
    with patch.object(setup, 'get_settings', return_value=settings), \
         patch.object(setup, 'management_get', return_value={'identifier': 'api', 'scopes': [{'value': 'external-scope'}]}), \
         patch.object(setup, 'management_list', side_effect=listing), \
         patch.object(setup, 'management_patch') as update, \
         patch.object(setup, 'management_write') as write:
        setup.configure('resource', 'tenant.example')
    assert {'value': 'external-scope'} in update.call_args.args[1]['scopes']
    deletions = [call.args[2] for call in write.call_args_list if call.args[0] == 'DELETE']
    assert len(deletions) == 4
    assert all(body == {'permissions': [{'permission_name': 'obsolete', 'resource_server_identifier': 'api'}]} for body in deletions)
