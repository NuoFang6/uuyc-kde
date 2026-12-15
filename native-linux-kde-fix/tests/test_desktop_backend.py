"""Plasma 环境判断与 KScreen 查询的边界测试。"""
from pathlib import Path
import json
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import desktop_backend as db


class DesktopBackendTests(unittest.TestCase):
    def test_plasma_wayland_detects_only_kde_wayland(self):
        self.assertTrue(db.plasma_wayland(dict(XDG_SESSION_TYPE='wayland',
                                               XDG_CURRENT_DESKTOP='KDE')))
        self.assertTrue(db.plasma_wayland(dict(XDG_SESSION_TYPE='wayland',
                                               XDG_CURRENT_DESKTOP='GNOME:KDE')))
        self.assertFalse(db.plasma_wayland(dict(XDG_SESSION_TYPE='x11',
                                                XDG_CURRENT_DESKTOP='KDE')))
        self.assertFalse(db.plasma_wayland(dict(XDG_SESSION_TYPE='wayland',
                                                XDG_CURRENT_DESKTOP='GNOME')))

    def test_plasma_state_sanitizes_environment_and_retries(self):
        completed = Mock(stdout=json.dumps({'outputs': []}))
        environment = {
            'QT_ACCESSIBILITY': '1',
            'QT_LINUX_ACCESSIBILITY_ALWAYS_ON': '1',
            'AT_SPI_BUS_ADDRESS': 'unix:path=/tmp/atspi'
        }
        with patch.dict(db.os.environ, environment, clear=True), \
             patch.object(db.subprocess, 'run', side_effect=[
                 subprocess.TimeoutExpired(['kscreen-doctor'], 5), completed]) as run, \
             patch.object(db.time, 'sleep') as sleep:
            result = db.plasma_state()
        self.assertEqual(result, {'outputs': []})
        self.assertEqual(run.call_count, 2)
        sleep.assert_called_once_with(0.4)
        env = run.call_args.kwargs['env']
        self.assertEqual(env['QT_ACCESSIBILITY'], '0')
        self.assertEqual(env['NO_AT_BRIDGE'], '1')
        self.assertNotIn('QT_LINUX_ACCESSIBILITY_ALWAYS_ON', env)
        self.assertNotIn('AT_SPI_BUS_ADDRESS', env)

    def test_apply_kscreen_config_runs_clean_command(self):
        with patch.object(db.subprocess, 'run', return_value=Mock()) as run:
            db.apply_kscreen_config(['output.eDP-1.scale.1.25'])
        self.assertEqual(run.call_args.args[0],
                         ['kscreen-doctor', 'output.eDP-1.scale.1.25'])
        self.assertEqual(run.call_args.kwargs['env']['QT_ACCESSIBILITY'], '0')
        self.assertTrue(run.call_args.kwargs['check'])

    def test_apply_kscreen_config_reports_failure(self):
        error = subprocess.CalledProcessError(1, ['kscreen-doctor'], stderr='invalid output')
        with patch.object(db.subprocess, 'run', side_effect=error):
            with self.assertRaisesRegex(RuntimeError, 'invalid output'):
                db.apply_kscreen_config(['output.eDP-1.scale.1.25'])

    def test_plasma_state_raises_after_four_failures(self):
        with patch.object(db.subprocess, 'run',
                          side_effect=subprocess.TimeoutExpired(['kscreen-doctor'], 5)) as run, \
             patch.object(db.time, 'sleep') as sleep:
            with self.assertRaises(subprocess.TimeoutExpired):
                db.plasma_state()
        self.assertEqual(run.call_count, 4)
        for actual, expected in zip([call.args[0] for call in sleep.call_args_list],
                                    [0.4, 0.8, 1.2]):
            self.assertAlmostEqual(actual, expected)


if __name__ == '__main__':
    unittest.main()
