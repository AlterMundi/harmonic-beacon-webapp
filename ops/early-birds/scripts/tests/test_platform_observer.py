import importlib.util
import os
from pathlib import Path
import tempfile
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
