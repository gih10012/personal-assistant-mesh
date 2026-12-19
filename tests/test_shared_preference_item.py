"""Synthetic per-item projection; no actual memory, transport or authority."""

import unittest

from assistant_mesh.shared_preference_item import project_preference_item


def revision(identity, parent=None, **changes):
    return dict(dict(scope='mesh-general', item_id='note', kind='work_convention',
                     source_id='fixture-origin', revision_id=identity,
                     parent_revision_id=parent, action='publish'), **changes)


def project(verified, observed=(), retained=None):
    return project_preference_item(bound_scope='mesh-general', item_id='note', kind='work_convention',
                                   verified_revisions=verified, observed_revisions=observed,
                                   retained_revocation=retained)


class SharedPreferenceItemTest(unittest.TestCase):
    def test_verified_causal_head_is_visible_but_observation_is_not_evidence(self):
        first = revision('r1')
        second = revision('r2', 'r1', source_id='fixture-reviewed-peer')
        result = project([second, first, second], [first])
        self.assertEqual('visible', result['state'])
        self.assertEqual(second, result['selected_revision'])
        self.assertFalse(result['authorization_granted'])
        unknown = project([first, second], [revision('r3', 'r2')])
        self.assertEqual(('unknown', 'unverified_revision_observed'),
                         (unknown['state'], unknown['reason']))
        self.assertIsNone(unknown['selected_revision'])
        self.assertEqual('no_verified_revisions', project([], [first])['reason'])

    def test_explicit_revocation_and_retained_tombstone_cannot_resurrect(self):
        first = revision('r1')
        revoke = revision('r2', 'r1', action='revoke')
        newer = revision('r3', 'r2')
        result = project([newer, revoke, first])
        self.assertEqual('revoked', result['state'])
        self.assertEqual(revoke, result['retained_revocation'])
        replay = project([first], retained=result['retained_revocation'])
        self.assertEqual('revoked', replay['state'])
        self.assertIsNone(replay['selected_revision'])
        self.assertFalse(replay['authorization_granted'])
        self.assertEqual('invalid_retained_revocation', project([first], retained=first)['reason'])

    def test_verified_fork_duplicate_and_orphan_do_not_expose_a_revision(self):
        first = revision('r1')
        second = revision('r2', 'r1')
        for rows, state in (
                ([first, second, revision('r3', 'r1')], 'conflict'),
                ([first, second, dict(second, source_id='conflicting-origin')], 'conflict'),
                ([revision('c1', 'c2'), revision('c2', 'c1')], 'conflict'),
                ([second], 'unknown')):
            with self.subTest(state=state, revisions=len(rows)):
                result = project(rows)
                self.assertEqual(state, result['state'])
                self.assertIsNone(result['selected_revision'])
                self.assertFalse(result['authorization_granted'])

    def test_projection_rejects_cross_scope_unreviewed_fields_and_unbounded_input(self):
        first = revision('r1')
        for row in (dict(first, scope='private-other'), dict(first, item_id='other'),
                    dict(first, kind='preference'), dict(first, content='never-copy'),
                    dict(first, verified=True)):
            self.assertEqual('invalid_evidence', project([first], [row])['reason'])
        self.assertEqual('invalid_evidence', project([first] * 257)['reason'])
        foreign = revision('r2', 'r1', action='revoke', scope='private-other')
        self.assertEqual('invalid_retained_revocation', project([first], retained=foreign)['reason'])
