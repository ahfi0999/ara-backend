"""Auth0 role provisioning belongs to the backend. Preview is offline by default."""
import argparse
import json
from pathlib import Path
import sys
from urllib.parse import quote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import get_settings
from app.identity_admin import management_get, management_list, management_patch, management_write

ROLES = json.loads(Path(__file__).with_name('auth0-roles.json').read_text())


def configure(resource_id, tenant):
    settings = get_settings()
    issuer = urlparse(settings.auth0_issuer)
    if issuer.scheme != 'https' or not tenant or tenant != issuer.hostname:
        raise ValueError('Explicit --tenant must match the configured HTTPS Auth0 issuer.')
    if not resource_id or not settings.auth0_audience:
        raise ValueError('Supply --resource-id and configure AUTH0_AUDIENCE.')
    resource_path = 'resource-servers/' + quote(resource_id, safe='')
    resource = management_get(resource_path, {})
    if resource.get('identifier') != settings.auth0_audience:
        raise ValueError('Resource ID does not match AUTH0_AUDIENCE.')
    scopes = {item['value']: item for item in resource.get('scopes', [])}
    for permission in ROLES['admin']:
        scopes[permission] = {'value': permission, 'description': permission}
    management_patch(resource_path, {'scopes': list(scopes.values()),
        'enforce_policies': True, 'token_dialect': 'access_token_authz'})
    for name, allowed in ROLES.items():
        existing = management_list('roles', {'name_filter': name})
        role = next((r for r in existing if r.get('name') == name), None)
        if role is None:
            role = management_write('POST', 'roles', {'name': name, 'description': f'Fiona LMS {name}'})
        target = 'roles/' + quote(role['id'], safe='') + '/permissions'
        assigned = management_list(target)
        obsolete = [{'permission_name': p['permission_name'], 'resource_server_identifier': settings.auth0_audience}
            for p in assigned if p.get('resource_server_identifier') == settings.auth0_audience
            and p.get('permission_name') not in allowed]
        if obsolete:
            management_write('DELETE', target, {'permissions': obsolete})
        management_write('POST', target, {'permissions': [
            {'permission_name': p, 'resource_server_identifier': settings.auth0_audience} for p in allowed]})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--tenant', default='')
    parser.add_argument('--resource-id', default='')
    args = parser.parse_args()
    if not args.apply:
        print(json.dumps(ROLES, indent=2))
        print('Preview only. No network calls or changes. Use --apply --tenant HOST --resource-id ID to apply.')
        return
    configure(args.resource_id, args.tenant)
    print('Configured LMS roles. Assign the initial administrator separately in Auth0.')


if __name__ == '__main__':
    try:
        main()
    except Exception:
        # Provider errors can contain credentials or user data; never print raw responses.
        print('Auth0 setup failed. Check tenant, resource ID and management permissions.', file=sys.stderr)
        sys.exit(1)
