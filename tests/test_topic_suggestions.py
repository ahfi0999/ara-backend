"""Topic name suggestions from what was said in a class video."""
from contextlib import contextmanager
from time import monotonic
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from app import topic_suggestions as m
from app.auth import Principal, authenticate

VTT = '''WEBVTT

1
00:03:33.940 --> 00:03:34.040
Hi,

2
00:03:35.060 --> 00:03:35.380
everyone.

3
00:03:36.000 --> 00:03:38.000
<v Trainer>Today we build a <c>flow</c> in Flow Designer.</v>

4
00:03:38.000 --> 00:03:39.000
<v Trainer>Today we build a <c>flow</c> in Flow Designer.</v>
'''

ZOOM_VTT = '''WEBVTT

1
00:00:01.000 --> 00:00:04.000
Anita Yellapu: Triggers start the flow.

2
01:00:05.000 --> 01:00:09.000
Trainer: Note: actions run in order.
'''


def test_vimeo_links_of_every_shape():
    for link in ('https://player.vimeo.com/video/1257052440?h=abc&badge=0', 'https://vimeo.com/1257052440',
                 'https://vimeo.com/1257052440/ab12cd34ef', 'https://vimeo.com/channels/staff/1257052440',
                 'vimeo.com/manage/videos/1257052440'):
        assert m.vimeo_id(link) == '1257052440', link
    for link in ('https://youtube.com/watch?v=1257052440', 'https://vimeo.com/user12', 'https://vimeo.com/12345',
                 'not a link', ''):
        assert m.vimeo_id(link) is None, link


def test_captions_become_plain_words_without_times_tags_or_names():
    assert m.vtt_words(VTT) == 'Hi, everyone. Today we build a flow in Flow Designer.'
    assert m.vtt_words(ZOOM_VTT, speakers=True) == 'Triggers start the flow. Note: actions run in order.'


def test_long_classes_are_sampled_from_start_to_end():
    words = ' '.join(f'w{i}' for i in range(20000))
    short = m.excerpt(words)
    assert 3000 <= len(short.split()) <= 3600 and short.startswith('w0 ') and short.endswith('w19999')
    assert m.excerpt('only a few words') == 'only a few words'


def test_titles_are_read_from_json_or_a_plain_list():
    assert m.parse_titles('```json\n{"titles": ["Flow Designer basics.", "flow designer basics", "Triggers"]}\n```') == [
        'Flow Designer basics', 'Triggers']
    assert m.parse_titles('Here are three names:\n1. "Flow triggers"\n2) Actions and outputs\n- Subflows') == [
        'Flow triggers', 'Actions and outputs', 'Subflows']
    assert m.parse_titles('{"titles": "not a list"}') == []


def _fake_db(rows):
    class Db:
        def execute(self, sql, params=()):
            self.sql = sql
            return self

        def fetchone(self):
            for marker, row in rows.items():
                if marker in self.sql:
                    return row
            return None

    @contextmanager
    def connection():
        yield Db()
    return connection


@pytest.fixture
def client(monkeypatch):
    from app import trainer_scope
    m._answers.clear(); m._usage.clear(); m._words.clear()
    monkeypatch.setattr(m, 'lms_connection', _fake_db({'FROM "TrainingProgram"': {'title': 'ServiceNow Admin'}}))
    monkeypatch.setattr(trainer_scope, 'course_editor', lambda db, p, pid: 'admin')
    app = FastAPI(); app.include_router(m.router)
    app.dependency_overrides[authenticate] = lambda: Principal(subject='admin-1', permissions=frozenset(['admin:dashboards']))
    return TestClient(app)


BODY = {'trainingProgramId': 7, 'link': 'https://player.vimeo.com/video/1257052440?h=x', 'module': 'Flows',
        'topics': ['Introduction to flows', '  ', 'Tables and fields']}


def test_suggestions_use_the_course_and_earlier_topics(client, monkeypatch):
    asked = []
    monkeypatch.setattr(m, 'ai_config', lambda: {'provider': 'anthropic'})
    monkeypatch.setattr(m, 'vimeo_transcript', lambda video: 'today we build flows ' * 30)
    monkeypatch.setattr(m, 'zoom_transcript', lambda video: pytest.fail('Zoom is only a backup'))
    def complete(system, prompt, **kwargs):
        asked.append(prompt)
        return '{"titles": ["Building your first flow", "Flow triggers", "Flow actions"]}'
    monkeypatch.setattr(m, 'complete', complete)

    response = client.post('/api/lms/topic-suggestions', json=BODY)
    assert response.json() == {'titles': ['Building your first flow', 'Flow triggers', 'Flow actions'], 'source': 'vimeo'}
    prompt = asked[0]
    assert 'Course: ServiceNow Admin' in prompt and 'Module: Flows' in prompt
    assert '- Introduction to flows\n- Tables and fields' in prompt and 'today we build flows' in prompt
    # The same link in the same place is answered from memory, not asked again.
    assert client.post('/api/lms/topic-suggestions', json=BODY).status_code == 200 and len(asked) == 1


def test_zoom_transcript_is_the_backup_and_missing_words_are_said_plainly(client, monkeypatch):
    monkeypatch.setattr(m, 'ai_config', lambda: {'provider': 'openai'})
    monkeypatch.setattr(m, 'complete', lambda *a, **k: '{"titles": ["Flow triggers"]}')
    monkeypatch.setattr(m, 'vimeo_transcript', lambda video: '')
    monkeypatch.setattr(m, 'zoom_transcript', lambda video: 'triggers ' * 50)
    assert client.post('/api/lms/topic-suggestions', json=BODY).json() == {'titles': ['Flow triggers'], 'source': 'zoom'}

    m._words.clear()
    monkeypatch.setattr(m, 'zoom_transcript', lambda video: '')
    other = {**BODY, 'link': 'https://vimeo.com/1257052999'}
    assert client.post('/api/lms/topic-suggestions', json=other).json() == {'titles': [], 'reason': 'no-transcript'}
    youtube = {**BODY, 'link': 'https://youtube.com/watch?v=abc'}
    assert client.post('/api/lms/topic-suggestions', json=youtube).json() == {'titles': [], 'reason': 'not-vimeo'}
    monkeypatch.setattr(m, 'ai_config', lambda: None)
    assert client.post('/api/lms/topic-suggestions', json=other).json() == {'titles': [], 'reason': 'not-set-up'}


def test_only_editors_of_the_course_can_ask(client, monkeypatch):
    from app import trainer_scope
    def refuse(db, principal, program_id):
        raise HTTPException(403, 'You can only change courses assigned to you')
    monkeypatch.setattr(trainer_scope, 'course_editor', refuse)
    assert client.post('/api/lms/topic-suggestions', json=BODY).status_code == 403


def test_recordings_get_a_name_for_the_picker_and_wait_for_captions(monkeypatch):
    from app import class_recordings
    log = []

    class Db:
        def execute(self, sql, params=()):
            log.append((' '.join(sql.split()), params))
            self.sql = sql
            return self

        def fetchone(self):
            return {'ok': 1}

        def fetchall(self):
            return [{'id': 'r1', 'vimeoUri': '/videos/111'}, {'id': 'r2', 'vimeoUri': '/videos/222'}]

    @contextmanager
    def connection():
        yield Db()
    monkeypatch.setattr(m, 'lms_connection', connection)
    monkeypatch.setattr(class_recordings, 'table_ready', lambda db: True)
    monkeypatch.setattr(m, 'ai_config', lambda: {'provider': 'groq'})
    monkeypatch.setattr(m, 'transcript', lambda video: ('flows ' * 50, 'vimeo') if video == '111' else ('', ''))
    monkeypatch.setattr(m, 'ask_titles', lambda words, **k: ['Flow Designer basics', 'Other'])

    assert m.name_recordings(deadline=monotonic() + 30) == 1
    updates = [entry for entry in log if entry[0].startswith('UPDATE')]
    assert updates[0] == ('UPDATE "ClassRecording" SET "aiTitle"=%s,"aiTitleTriedAt"=now() WHERE id=%s',
                          ('Flow Designer basics', 'r1'))
    assert '"aiTitleTriedAt"=now()' in updates[1][0] and "interval '3 days'" in updates[1][0] and updates[1][1] == ('r2',)

    log.clear()
    assert m.name_recordings(deadline=monotonic() - 1) == 0  # no time left in this run
    assert not [entry for entry in log if entry[0].startswith('UPDATE')]
    monkeypatch.setattr(m, 'ai_config', lambda: None)
    assert m.name_recordings(deadline=monotonic() + 30) == 0
