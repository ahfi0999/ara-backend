import base64
from email import policy
from email.parser import BytesParser
from unittest.mock import patch
import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from app.lead_management import gmail_send_provider as provider
from app.lead_management.gmail_send import SendBody


def test_mime_unicode_reply_and_binary_attachment():
    raw,rfc=provider.mime_message('advisor@example.test','Advisor','lead@example.test',['copy@example.test'],'Course details','Plain body','<p>HTML body</p>',[({'filename':'receipt.pdf','content_type':'application/pdf'},b'%PDF fixture')],'<parent@example.test>')
    message=BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(raw))
    assert message['Message-ID']==rfc
    assert message['In-Reply-To']=='<parent@example.test>'
    assert message.get_body(preferencelist=('plain',)).get_content().strip()=='Plain body'
    assert next(message.iter_attachments()).get_payload(decode=True)==b'%PDF fixture'


@pytest.mark.parametrize('value',['bad','a@example.test\r\nBcc: stolen@example.test','a@example.test,b@example.test','Name <a@example.test>'])
def test_email_injection_rejected(value):assert provider.email_address(value) is None


def test_headers_and_message_content_validated():
    with pytest.raises(ValidationError):SendBody(to='a@example.test',subject='Hi\r\nBcc: stolen@example.test',body='Hello')
    with pytest.raises(ValidationError):SendBody(to='a@example.test')
    with pytest.raises(HTTPException):provider.mime_message('a@example.test','Name\nBcc: stolen@example.test','b@example.test',[],'Hi','Hello',None,[])


@pytest.mark.parametrize('status,payload,ok,uncertain',[(200,{'id':'mail-id','threadId':'thread-id'},True,False),(403,{'error':'private diagnostic'},False,False),(500,{},False,True),(200,{},False,True)])
def test_provider_outcomes(status,payload,ok,uncertain):
    with patch.object(provider.httpx,'post',return_value=httpx.Response(status,json=payload)) as post:
        result=provider.send('fixture-token','fixture-raw','fixture-thread')
        assert result.ok==ok and result.uncertain==uncertain
        assert 'private diagnostic' not in str(result)
        assert post.call_args.args[0]=='https://gmail.googleapis.com/gmail/v1/users/me/messages/send'
        assert post.call_args.kwargs['follow_redirects'] is False


def test_timeout_is_unconfirmed_not_retried():
    with patch.object(provider.httpx,'post',side_effect=httpx.ReadTimeout('fixture')) as post:
        assert provider.send('fixture','raw').uncertain
        post.assert_called_once()
