import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('watchdog', Path(__file__).parents[1] / 'scripts/pool-watchdog.py')
watchdog = importlib.util.module_from_spec(spec)
spec.loader.exec_module(watchdog)


class WatchdogPolicy(unittest.TestCase):
    def setUp(self):
        self.limits = dict(memory_bytes=100, failures=3, startup_seconds=900,
                           cooldown_seconds=900, window_seconds=21600, max_restarts=6)
        self.snapshot = dict(pid=123, boot_id='boot', unit_state='active',
                             anonymous_bytes=50, pid_age_seconds=1800, rpc_ok=True, pool_ok=True)

    def tick(self, state=None, now=100000, **changes):
        return watchdog.decide(dict(self.snapshot, **changes), state or {}, now, self.limits)

    def three(self, **changes):
        state = {}
        for _ in range(3):
            state, action, reason = self.tick(state, **changes)
        return state, action, reason

    def test_healthy_even_if_block_height_is_not_advancing(self):
        self.assertIsNone(self.tick()[1])

    def test_one_failure_does_not_restart(self):
        self.assertIsNone(self.tick(rpc_ok=False)[1])

    def test_rpc_failure_restarts_daemon_after_three_checks(self):
        self.assertEqual(self.three(rpc_ok=False)[1], 'daemon')

    def test_http_failure_only_restarts_pool(self):
        self.assertEqual(self.three(pool_ok=False)[1], 'pool')

    def test_memory_threshold_requires_three_checks(self):
        self.assertIsNone(self.tick(anonymous_bytes=100)[1])
        self.assertEqual(self.three(anonymous_bytes=100)[1], 'daemon')

    def test_proactive_memory_restart_defers_for_recent_payout(self):
        self.assertIsNone(self.three(anonymous_bytes=100, payout_busy=True)[1])

    def test_unresponsive_rpc_can_recover_despite_blocked_payout(self):
        state, action, _ = self.three(rpc_ok=False, payout_busy=True)
        self.assertIsNone(action)
        self.assertEqual(self.tick(state, now=100300, rpc_ok=False, payout_busy=True)[1], 'daemon')

    def test_payout_grace_expires_even_while_lock_remains_busy(self):
        state, _, _ = self.three(rpc_ok=False, payout_busy=True)
        self.assertIsNone(self.tick(state, now=100299, rpc_ok=False, payout_busy=True)[1])
        self.assertEqual(self.tick(state, now=100301, rpc_ok=False, payout_busy=True)[1], 'daemon')

    def test_rpc_recovery_clears_payout_grace(self):
        state, _, _ = self.three(rpc_ok=False, payout_busy=True)
        state, _, _ = self.tick(state, rpc_ok=True, payout_busy=True)
        self.assertIsNone(state['payout_rpc_wait_since'])

    def test_finished_payout_does_not_delay_failed_rpc_recovery(self):
        state, _, _ = self.three(rpc_ok=False, payout_busy=True)
        self.assertEqual(self.tick(state, rpc_ok=False, payout_busy=False)[1], 'daemon')

    def test_startup_grace_prevents_restart_loop(self):
        self.assertIsNone(self.three(rpc_ok=False, pid_age_seconds=200)[1])

    def test_service_shutdown_is_respected(self):
        self.assertIsNone(self.three(unit_state='deactivating', rpc_ok=False)[1])

    def test_failed_service_can_recover_even_without_pid(self):
        self.assertEqual(self.three(unit_state='failed', pid=0, pid_age_seconds=0, rpc_ok=False)[1], 'daemon')

    def test_healthy_check_resets_failures(self):
        state, _, _ = self.tick(rpc_ok=False)
        state, _, _ = self.tick(state)
        self.assertEqual(state['rpc_failures'], 0)

    def test_cooldown(self):
        state, _, _ = self.three(rpc_ok=False)
        state['last_restart'] = 99999
        self.assertEqual(self.tick(state, rpc_ok=False)[2], 'restart cooldown')

    def test_restart_budget(self):
        state, _, _ = self.three(rpc_ok=False)
        state['restarts'] = [98000] * 6
        self.assertEqual(self.tick(state, rpc_ok=False)[2], 'restart budget exhausted; manual investigation required')

    def test_old_restart_history_expires(self):
        state, _, _ = self.three(rpc_ok=False)
        state['restarts'] = [1000] * 6
        self.assertEqual(self.tick(state, rpc_ok=False)[1], 'daemon')

    def test_new_daemon_pid_resets_consecutive_failures(self):
        state, _, _ = self.three(rpc_ok=False)
        self.assertIsNone(self.tick(state, pid=456, rpc_ok=False)[1])

    def test_pending_pool_resumes_after_rpc_recovers(self):
        state, _, _ = self.tick()
        state.update(resume_pool=True, last_restart=99999)
        self.assertEqual(self.tick(state)[1], 'resume_pool')

    def test_pending_pool_does_not_resume_during_rpc_warmup(self):
        state, _, _ = self.tick()
        state['resume_pool'] = True
        self.assertIsNone(self.tick(state, rpc_ok=False, pid_age_seconds=100)[1])

    def test_recovery_only_targets_main_pool_and_daemon(self):
        config = dict(pool_user='pool', pm2_home='/state/pm2', pm2_binary='/bin/pm2',
                      pool_app='main-pool', daemon_unit='core.service')
        with patch.object(watchdog, 'command') as command:
            watchdog.recover('daemon', config)
            self.assertEqual(command.call_count, 2)
            self.assertEqual(command.call_args_list[0].args[0][-2:], ['stop', 'main-pool'])
            self.assertEqual(command.call_args_list[1].args[0], ['systemctl', 'restart', '--no-block', 'core.service'])
        with patch.object(watchdog, 'command') as command:
            watchdog.recover('pool', config)
            self.assertEqual(command.call_count, 1)
            self.assertEqual(command.call_args.args[0][-2:], ['restart', 'main-pool'])


if __name__ == '__main__':
    unittest.main()
