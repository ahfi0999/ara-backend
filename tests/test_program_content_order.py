from app.program_content import read_content


def test_player_uses_saved_module_order_with_stable_unspecified_modules():
    class DB:
        def execute(self, sql, params):
            self.sql = sql
            return self
        def fetchone(self):
            if 'TopicProgress' in self.sql: return {'topicId': 2}
            return {'id': 1, 'modulesOrder': [30, 10], 'resumeFiles': []}
        def fetchall(self):
            if 'FROM "Module"' in self.sql:
                return [{'id': n, 'title': str(n), 'updatedAt': None} for n in [20, 10, 40, 30]]
            if 'FROM "Topic" t' in self.sql and 'FROM "Attachment"' not in self.sql:
                return [{'id': n, 'title': str(n), 'videoLink': None, 'modulesId': 10} for n in [2, 1]]
            return []
    result = read_content(DB(), 1, 'trainee')
    assert [m['id'] for m in result['modules']] == [30, 10, 20, 40]
    assert [t['id'] for t in result['modules'][1]['topics']] == [1, 2]

    assert result['resumeTopicId'] == 2
