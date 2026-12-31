import importlib.util
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('observer', Path(__file__).parents[1]/'platform-observer.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)


class BackupFreshnessTests(unittest.TestCase):
    def test_staging_backup_does_not_refresh_production(self):
        with tempfile.TemporaryDirectory() as directory:
            production = Path(directory)/'periodic-account-20260923T000000Z.dump.age'
            staging = Path(directory)/'periodic-account-staging-20260928T000000Z.dump.age'
            production.write_bytes(b'encrypted-production')
            staging.write_bytes(b'encrypted-staging')
            os.utime(production, (100, 100))
            os.utime(staging, (200, 200))
            with patch.object(Path, 'is_mount', return_value=True):
                self.assertEqual(m.backup_time(directory, m.BACKUPS['account'][1]), 100)
                production.unlink()
                self.assertEqual(m.backup_time(directory, m.BACKUPS['account'][1]), 0)


class RunningUnitTests(unittest.TestCase):
    SHOW_RUNNING = 'LoadState=loaded\nActiveState=activating\nResult=success\nExecMainStatus=0\nExecMainExitTimestamp=\n'
    SHOW_DONE = ('LoadState=loaded\nActiveState=inactive\nResult=success\nExecMainStatus=0\n'
                 'ExecMainExitTimestamp=Wed 2026-12-16 08:46:11 UTC\n')
    KEY = 'beacon_platform_monitor_{}{{service="commerce-authority"}}'

    def test_running_oneshot_keeps_last_completed_observation(self):
        previous = {self.KEY.format('up'): 1.0, self.KEY.format('timestamp_seconds'): 1797410771.0}
        with patch.object(m, 'command', return_value=self.SHOW_RUNNING):
            self.assertIsNone(m.unit_health('pmp-myth-monitor.service'))
            self.assertEqual(m.completed_unit('pmp-myth-monitor.service', previous, 'commerce-authority',
                                              'monitor_up', 'monitor_timestamp_seconds'), (1, 1797410771.0))

    def test_running_oneshot_without_history_is_unreadable(self):
        with patch.object(m, 'command', return_value=self.SHOW_RUNNING):
            self.assertEqual(m.completed_unit('pmp-myth-monitor.service', {}, 'commerce-authority',
                                              'monitor_up', 'monitor_timestamp_seconds'), (0, 0))

    def test_reboot_keeps_last_completed_observation(self):
        never_run = self.SHOW_RUNNING.replace('activating', 'inactive')
        for healthy in (1, 0):
            previous = {self.KEY.format('up'): float(healthy), self.KEY.format('timestamp_seconds'): 1797410771.0}
            with patch.object(m, 'command', return_value=never_run):
                self.assertEqual(m.completed_unit('pmp-myth-monitor.service', previous, 'commerce-authority',
                                                  'monitor_up', 'monitor_timestamp_seconds'), (healthy, 1797410771.0))

    def test_missing_or_failed_unit_without_exit_record_still_fails(self):
        never_run = self.SHOW_RUNNING.replace('activating', 'inactive')
        previous = {self.KEY.format('up'): 1.0, self.KEY.format('timestamp_seconds'): 1797410771.0}
        for shown in (never_run.replace('LoadState=loaded', 'LoadState=not-found'),
                      never_run.replace('ActiveState=inactive', 'ActiveState=failed')
                               .replace('Result=success', 'Result=exit-code')):
            with patch.object(m, 'command', return_value=shown):
                self.assertEqual(m.completed_unit('pmp-myth-monitor.service', previous, 'commerce-authority',
                                                  'monitor_up', 'monitor_timestamp_seconds'), (0, 0))

    def test_completed_run_is_reported_directly(self):
        with patch.object(m, 'command', return_value=self.SHOW_DONE):
            self.assertEqual(m.completed_unit('pmp-myth-monitor.service', {}, 'commerce-authority',
                                              'monitor_up', 'monitor_timestamp_seconds'), (1, 1797410771.0))

    def test_previous_values_round_trip_published_text(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)/'platform-observer.prom'
            target.write_text(self.KEY.format('up') + ' 1\n' + self.KEY.format('timestamp_seconds') + ' 1797410771.0\n')
            with patch.object(m, 'METRICS', target):
                self.assertEqual(m.previous_values(), {self.KEY.format('up'): 1.0,
                                                       self.KEY.format('timestamp_seconds'): 1797410771.0})


class HibernationTests(unittest.TestCase):
    STOPPED = 'LoadState=loaded\nActiveState=inactive\n'
    ACTIVE = 'LoadState=loaded\nActiveState=active\n'

    def declared(self, text='commerce-authority\n', uid=0, mode=0o100644):
        return SimpleNamespace(lstat=lambda: SimpleNamespace(st_mode=mode, st_uid=uid, st_size=len(text)),
                               read_text=lambda: text)

    def state(self, declaration, *timers):
        with patch.object(m, 'HIBERNATED', declaration), patch.object(m, 'command', side_effect=list(timers)):
            return m.hibernated('commerce-authority')

    def test_needs_declaration_and_every_timer_stopped(self):
        self.assertTrue(self.state(self.declared(), self.STOPPED, self.STOPPED))
        self.assertFalse(self.state(self.declared(), self.ACTIVE, self.STOPPED))
        self.assertFalse(self.state(self.declared(), self.STOPPED, self.ACTIVE))
        self.assertFalse(self.state(self.declared(), OSError()))
        self.assertFalse(self.state(self.declared('analytics\n'), self.STOPPED, self.STOPPED))
        self.assertFalse(self.state(Path('/nonexistent/hibernated'), self.STOPPED, self.STOPPED))

    def test_unsafe_declaration_is_ignored(self):
        self.assertFalse(self.state(self.declared(uid=1000), self.STOPPED, self.STOPPED))
        self.assertFalse(self.state(self.declared(mode=0o100666), self.STOPPED, self.STOPPED))
        self.assertFalse(self.state(self.declared(mode=0o120777), self.STOPPED, self.STOPPED))

    def collect(self, paused):
        with patch.object(m, 'hibernated', return_value=paused), patch.object(m, 'http_health', return_value=1), \
                patch.object(m, 'backup_time', return_value=5), patch.object(m, 'unit_health', return_value=(0, 7)), \
                patch.object(m, 'event_state', side_effect=RuntimeError):
            return m.collect()

    def test_paused_service_is_visible_and_others_keep_alerting(self):
        text = self.collect(True)
        self.assertIn('beacon_platform_hibernated{service="commerce-authority"} 1', text)
        for name in ('monitor_up', 'monitor_timestamp_seconds', 'backup_job_up', 'backup_artifact_timestamp_seconds'):
            self.assertNotIn(f'beacon_platform_{name}{{service="commerce-authority"}}', text)
            self.assertIn(f'beacon_platform_{name}{{service="analytics"}}', text)
        self.assertIn('beacon_platform_backup_probe_up{service="commerce-authority"} 1', text)

    def test_resumed_service_is_monitored_again(self):
        text = self.collect(False)
        self.assertIn('beacon_platform_hibernated{service="commerce-authority"} 0', text)
        self.assertIn('beacon_platform_monitor_up{service="commerce-authority"} 0', text)
        self.assertIn('beacon_platform_backup_job_up{service="commerce-authority"} 0', text)
