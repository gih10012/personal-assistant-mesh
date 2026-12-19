import json
import sqlite3
import unittest

from assistant_mesh.business_disaster_recovery import _bound_context, _leader_tasks


class RecoveryProjectScopeTest(unittest.TestCase):
    def test_old_task_and_project_and_message_boundaries(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE tasks(id TEXT PRIMARY KEY,scope TEXT,context TEXT)')
        scope = 'recovery:source'

        def submit(identity, context):
            assigned = _bound_context(db, scope, identity, context)
            db.execute('INSERT INTO tasks VALUES(?,?,?)',
                       (identity, assigned['session_scope'], json.dumps(assigned)))
            return assigned['session_scope']

        self.assertEqual(scope, submit('legacy', {}))
        self.assertEqual(scope, _bound_context(db, scope, 'legacy', {'project_id': 'one'})['session_scope'])
        project = submit('first', {'project_id': 'one', 'session_scope': 'leader:owner'})
        self.assertNotEqual('leader:owner', project)
        self.assertNotEqual(scope, project)
        self.assertEqual(project, submit('second', {'project_id': 'one'}))
        self.assertNotEqual(project, submit('different', {'project_id': 'two'}))
        self.assertNotEqual(project, submit('message', {'project_id': 'one', 'origin': {'kind': 'entrance-handoff'}}))
        for i, other in enumerate([project, 'leader:owner', 'recovery:prior', scope + ':project:unbound']):
            db.execute('INSERT INTO tasks VALUES(?,?,?)', ('older-' + str(i), other, '{}'))
        self.assertEqual({'legacy', 'first', 'second', 'different', 'message'}, set(_leader_tasks(db, scope)))
