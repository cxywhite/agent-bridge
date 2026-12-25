from unittest import TestCase
from unittest.mock import patch
from agent_bridge import environment as env


class EnvironmentTests(TestCase):
    def test_permission_and_partial_are_separate(self):
        with patch.object(env, 'capability', return_value='allowed'):
            self.assertEqual(env.creation({})['state'], 'unknown')
            denied = env.creation({'workspace_create': 'denied'}, False)
            self.assertEqual(denied['stage'], 'workspace_create')
            self.assertEqual(denied['next_action'], 'request_separate_maintenance_authorization')
            partial = env.creation({'workspace_create': 'allowed', 'symlink': 'denied'}, True)
            self.assertEqual(partial['stage'], 'symlink')
            self.assertEqual(partial['next_action'], 'review_partial_directory')

    def test_metadata_only(self):
        for seen, state in [({'2.3.0a0+build'}, 'mismatch'), (set(), 'missing'),
                            ({'2.6.0'}, 'match'), ({'2.6.0', '2.4.1'}, 'unknown')]:
            with patch.object(env, 'versions', return_value=seen):
                self.assertEqual(env.compare('torch', '2.6.0')['state'], state)
        with patch.object(env, 'versions', side_effect=PermissionError):
            self.assertEqual(env.compare('torch', '2.6.0')['state'], 'unknown')

    def test_hint_is_not_isolation_proof(self):
        with patch.object(env.sys, 'platform', 'linux'), patch.object(
                env, 'versions', side_effect=lambda name: {env.PINS[name]}):
            row = env.observe(expected_prefix='/no-such-prefix')
            self.assertTrue(row['dependencies_satisfied'])
            self.assertFalse(row['isolation_and_pins_verified'])
            self.assertEqual(row['packages'], [])
            self.assertEqual(len(env.observe(details=True)['packages']), 4)
        with patch.object(env.sys, 'platform', 'win32'):
            self.assertIsNone(env.observe()['dependencies_satisfied'])
