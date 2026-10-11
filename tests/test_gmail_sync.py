import base64
from unittest.mock import patch
import pytest
from app.config import Settings
from app.lead_management import gmail_parse,gmail_sync


def email_fixture():
    return dict(id='fixture01',threadId='thread01',internalDate='1700000000000',labelIds=['INBOX'],payload=dict(mimeType='multipart/mixed',headers=[
        dict(name='From',value='"Visitor, Name" <visitor@example.test>'),dict(name='To',value='advisor@example.test'),dict(name='Subject',value='Course question')],parts=[
        dict(mimeType='text/plain',body=dict(data=base64.urlsafe_b64encode(b'Please help').decode())),
        dict(mimeType='application/pdf',filename='receipt.pdf',body=dict(attachmentId='attachment01',size=12))]))


def test_gmail_mime_and_private_mail_filtering():
    parsed=gmail_parse.parse(email_fixture(),'advisor@example.test','internal.test')
    assert parsed['from_name']=='Visitor, Name' and parsed['counterparty']=='visitor@example.test'
    assert parsed['body']=='Please help' and len(parsed['attachments'])==1
    assert gmail_parse.skip(parsed,parsed['counterparty'],False)
    assert not gmail_parse.skip(parsed,parsed['counterparty'],True)
    assert not gmail_parse.skip(parsed,parsed['counterparty'],False,'all')
    parsed['labels']=['DRAFT'];assert gmail_parse.skip(parsed,parsed['counterparty'],True,'all',True)
    parsed['labels']=[];parsed['bulk']=True;assert gmail_parse.skip(parsed,parsed['counterparty'],True)
    assert gmail_parse.skip(parsed,'noreply@example.test',True)


def test_incremental_watermark_advances_only_after_every_page_is_imported():
    account=dict(id='fixture',history_id='10');calls=[]
    with patch.object(gmail_sync.gmail_provider,'account_token',return_value='fixture'),patch.object(gmail_sync,'get',side_effect=[
        {'history':[{'messagesAdded':[{'message':{'id':'first'}}]}],'historyId':'30','nextPageToken':'next'},
        {'history':[{'messagesAdded':[{'message':{'id':'second'}}]}],'historyId':'40'}]),patch.object(gmail_sync,'ingest',side_effect=lambda *args:calls.append(args[3]) or True),patch.object(gmail_sync,'watermark') as mark:
        assert gmail_sync.sync_account('tenant',account,Settings(_env_file=None))==2
        assert calls==['first','second'];mark.assert_called_once_with('tenant',account,'40')


def test_import_failure_retains_cursor_for_replay():
    account=dict(id='fixture',history_id='10')
    with patch.object(gmail_sync.gmail_provider,'account_token',return_value='fixture'),patch.object(gmail_sync,'get',return_value={'history':[{'messagesAdded':[{'message':{'id':'first'}}]}],'historyId':'40'}),patch.object(gmail_sync,'ingest',side_effect=RuntimeError('fixture')),patch.object(gmail_sync,'watermark') as mark:
        with pytest.raises(RuntimeError):gmail_sync.sync_account('tenant',account,Settings(_env_file=None))
        mark.assert_not_called()


def test_expired_history_seeds_before_recent_backfill():
    account=dict(id='fixture',history_id='10')
    with patch.object(gmail_sync.gmail_provider,'account_token',return_value='fixture'),patch.object(gmail_sync,'get',side_effect=[gmail_sync.ProviderError(404),{'historyId':'20'},{'messages':[{'id':'recent'}]}]) as get,patch.object(gmail_sync,'ingest',return_value=True),patch.object(gmail_sync,'watermark') as mark:
        assert gmail_sync.sync_account('tenant',account,Settings(_env_file=None))==1
        assert [call.args[1] for call in get.call_args_list]==['history','profile','messages']
        mark.assert_called_once_with('tenant',account,'20')
