import hashlib
import hmac
from urllib.parse import urlsplit,parse_qs
from unittest.mock import patch
import pytest
from pydantic import ValidationError
from app.config import Settings
from app.lead_management.inbox_actions import CallBody,NoteBody,call_summary
from app.lead_management.inbox_reads import media_url


def test_logged_call_summary_and_bounds():
    assert call_summary(CallBody(outcome='connected',durationSec=252,notes='Fixture'))=='Call completed · 4m 12s · Fixture'
    for body in ({'outcome':'unknown'},{'outcome':'busy','durationSec':-1},{'outcome':'busy','durationSec':86401}):
        with pytest.raises(ValidationError):CallBody(**body)
    with pytest.raises(ValidationError):NoteBody(body='  ')


def test_media_signature_preserves_api_prefix_and_matches_legacy_hmac():
    cfg=Settings(_env_file=None,twilio_account_sid='fixture',twilio_auth_token='fixture-secret',twilio_sms_from='+1',twilio_whatsapp_from='+1',twilio_webhook_url='https://example.test/admin/lead-management/api/webhooks/twilio')
    with patch('app.lead_management.inbox_reads.get_settings',return_value=cfg),patch('app.lead_management.inbox_reads.time.time',return_value=1000):
        parsed=urlsplit(media_url('fixture-asset'));query=parse_qs(parsed.query)
        assert parsed.path=='/admin/lead-management/api/media/fetch/fixture-asset'
        assert query['exp']==['1900000']
        assert query['sig']==[hmac.new(b'fixture-secret',b'fixture-asset|1900000',hashlib.sha256).hexdigest()]
