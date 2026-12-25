"""Isolated handshake and session policy tests. No network, no subprocesses."""
import io
import time
from unittest import TestCase
from unittest.mock import Mock, patch

from agent_bridge.protocol.core import Fault, digest, encoded, new_json
from agent_bridge.scheduler import maintenance, ssh_pool as ssh
from support import fixture


class SessionTests(TestCase):
    def setUp(self):
        self.folder = fixture()
        self.routes = {ssh.binding('a', 'a'*64): 1, ssh.binding('b', 'b'*64): 2}
        new_json(self.folder/'routes.json', self.routes)

    def call(self, readonly=True, program='pass', alias='a', budget=False):
        return maintenance.invoke(alias, alias*64, program, b'NO_REPORT', timeout=10,
                                  readonly=readonly, with_budget=budget)

    def test_policy_trial_cutover_and_fallback(self):
        self.assertIsNone(ssh.configured(self.folder, None))
        self.assertTrue(ssh.configured(self.folder, 'trial'))
        new_json(self.folder/'enabled.json', dict(routes_sha256=digest(encoded(self.routes))))
        self.assertTrue(ssh.configured(self.folder, None))
        self.assertIsNone(ssh.configured(self.folder, 'original'))
        new_json(self.folder/'disabled.json', {})
        self.assertIsNone(ssh.configured(self.folder, None))

    def test_immutable_route_digest(self):
        new_json(self.folder/'enabled.json', dict(routes_sha256='0'*64))
        with self.assertRaisesRegex(Fault, 'policy_changed'):
            ssh.configured(self.folder, None)

    def test_shared_gate_has_deadline(self):
        with ssh.gate(self.folder, time.monotonic()+1):
            with self.assertRaises(TimeoutError), ssh.gate(self.folder, time.monotonic()+.03):
                self.fail()
        with ssh.gate(self.folder, time.monotonic()+1):
            pass

    def test_exact_session_and_expiry(self):
        compile('HOST='+repr(maintenance.HOST)+'\n'+ssh.SERVER, '<server>', 'exec')
        compile(ssh.ONCE+maintenance.HOST, '<once>', 'exec')
        def make(*_):
            child = Mock(stderr=b'')
            child.request.return_value = (0, b'{}')
            return child
        with patch.object(ssh, 'Session', side_effect=make) as factory, maintenance.client(self.folder,'trial'):
            self.assertEqual(self.call(), (b'{}', None))
            self.call()
            self.assertTrue(maintenance.observation()['reused'])
            self.assertEqual(factory.call_count, 1)
            self.call(budget=True)
            self.call(program='x=1')
            self.call(alias='b')
            self.assertEqual(factory.call_count, 4)
            self.call(readonly=False)
            self.call(readonly=False)
            self.assertEqual(factory.call_count, 6)
            self.assertNotIn('NO_REPORT', str(factory.call_args))
        self.assertIsNone(maintenance.observation())
        self.assertNotIn('NO_REPORT', (self.folder/'handshakes.jsonl').read_text())

    def test_channel_idle_and_frame_limits(self):
        s = ssh.Session.__new__(ssh.Session)
        s.child = Mock()
        s.child.poll.return_value = None
        s.seq = 0
        s.started = s.last = time.monotonic()
        self.assertTrue(s.live())
        s.last -= 9
        self.assertFalse(s.live())
        s.last = time.monotonic()
        s.seq = 16
        self.assertFalse(s.live())

    def test_hop(self):
        hint = b'Exceeded MaxStartups'
        proxy = b'ProxyJump\nExecuting proxy command\n'
        ok = b'Remote protocol version 2.0\nAuthenticated to PRIVATE\n'
        self.assertEqual(ssh.failure_hop(hint,1), 'direct')
        self.assertEqual(ssh.failure_hop(hint,2), 'unknown')
        self.assertEqual(ssh.failure_hop(proxy+hint,2), 'gateway')
        self.assertEqual(ssh.failure_hop(proxy+ok+hint,2), 'destination')
        self.assertEqual(ssh.failure_hop(proxy+ok+ok+hint,2), 'unknown')

    def test_no_write_retry_or_replay_after_ready(self):
        with patch.object(ssh,'Session') as factory, maintenance.client(self.folder,'trial'):
            s = factory.return_value
            s.open.return_value = False
            s.stderr = b'Exceeded MaxStartups'
            with self.assertRaisesRegex(Fault,'execution_transport_reconcile'):
                self.call(False)
            self.assertEqual(factory.call_count, 1)
            s.request.assert_not_called()
            s.open.return_value = True
            s.request.side_effect = BrokenPipeError()
            with patch.object(ssh.time, 'sleep'), self.assertRaises(BrokenPipeError):
                self.call(False)
            s.request.assert_called_once()

    def test_only_handshake_retries_and_prior_is_available(self):
        with patch.object(ssh,'Session') as factory, maintenance.client(self.folder,'trial'):
            s = factory.return_value
            s.open.side_effect = [False, True]
            s.stderr = b'Exceeded MaxStartups'
            s.request.return_value = (0, b'{}')
            # Rounding this timestamp up would hide the rejection on immediate retry.
            with patch.object(ssh.time, 'time', return_value=100.0008), \
                    patch.object(ssh.random, 'uniform', return_value=.6), \
                    patch.object(ssh.time, 'sleep') as wait:
                self.assertEqual(self.call(), (b'{}','ssh_maxstartups'))
            wait.assert_called_once_with(1.2)
            s.request.assert_called_once()
            self.assertEqual(maintenance.observation()['attempts'], 2)

    def test_wrong_sequence_and_short_frame(self):
        for raw in (b'1 0 2\n{}', b'0 0 65537\n', b'0 0 3\n{}'):
            s = ssh.Session.__new__(ssh.Session)
            s.seq = 0
            s.child = Mock(stdout=io.BytesIO(raw),stdin=io.BytesIO())
            with self.assertRaises(Fault):
                s.request(b'payload',time.monotonic()+1,True)

    def test_age_only_excludes_proven_pre_send_delay(self):
        with maintenance.client(self.folder,'trial'):
            self.assertEqual(maintenance.sample_start(10,100), (10,100))
            maintenance._pool.local.sent = (16,106)
            self.assertEqual(maintenance.sample_start(10,100), (16,106))
            self.assertEqual(maintenance.sample_start(17,107), (17,107))
            maintenance._pool.local.sent = (16,9999)
            self.assertEqual(maintenance.sample_start(10,100), (16,106))
            maintenance._pool.local.sent = (16,90)
            self.assertEqual(maintenance.sample_start(10,100), (10,100))

    def test_no_fallback_on_container_change(self):
        with patch.object(ssh,'Session') as factory, maintenance.client(self.folder,'trial'):
            s = factory.return_value
            s.request.return_value = (82, b'')
            with self.assertRaisesRegex(Fault,'wrong_execution_container'):
                self.call()
            s.close.assert_called_once()
            s.request.assert_called_once()
