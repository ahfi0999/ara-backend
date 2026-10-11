from types import SimpleNamespace
from unittest.mock import Mock
from app import storage


def test_cleanup_accepts_only_configured_bucket(monkeypatch):
    monkeypatch.setattr(storage, 'get_settings', lambda: SimpleNamespace(aws_s3_bucket='fiona-test', aws_region='ap-south-1'))
    client = Mock()
    monkeypatch.setattr(storage, 's3_client', lambda: client)
    storage.remove_stored_files([
        'https://fiona-test.s3.ap-south-1.amazonaws.com/private/test/a%20b.pdf',
        'https://other.s3.ap-south-1.amazonaws.com/private/test/other.pdf',
        'https://fiona-test.s3.ap-south-1.amazonaws.com.attacker.test/private/test/file',
        'https://attacker.test/?host=fiona-test.s3.ap-south-1.amazonaws.com/private/test/file',
        'http://fiona-test.s3.ap-south-1.amazonaws.com/private/test/file',
    ])
    client.delete_object.assert_called_once_with(Bucket='fiona-test', Key='private/test/a b.pdf')
