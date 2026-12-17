"""客户端使用的 Mutter 契约与 Portal 授权/生命周期边界。"""
import importlib.util
import array
import os
from pathlib import Path
import subprocess
import socket
import struct
import tempfile
import sys
import threading
import time
import unittest
from unittest.mock import ANY, Mock, call as mock_call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
spec = importlib.util.spec_from_file_location('uuyc_kde_bridge',
    Path(__file__).resolve().parents[1] / 'scripts/uuyc-kde-bridge.py')
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)


def monitor():
    return dict(connector='eDP-1', friendly='Panel', mode='1', width=1920, height=1080,
                scale=1.25, refresh=60, logical_x=100, logical_y=20, primary=True, transform=0)


class LockerInputTests(unittest.TestCase):
    def setUp(self):
        self.worker = bridge.Bridge.__new__(bridge.Bridge)
        self.worker.portal = Mock()
        self.worker.locked = Mock(return_value=True)
        self.worker.us_layout = Mock(return_value=True)
        self.item = dict(keys=set())
        led = patch.object(bridge, 'led_active', return_value=False)
        self.caps = led.start()
        self.addCleanup(led.stop)

    def send(self, *events):
        for key in events:
            self.worker.input(self.item, 'NotifyKeyboardKeycode', (abs(key), key > 0))

    def output(self):
        return [code if down else -code for call in self.worker.portal.notify.call_args_list
                for code, down in [call.args[2]]]

    def compose(self, *digits):
        self.send(29, 42, 22, -22, -42, -29)
        for digit in digits:
            self.send(digit, -digit)
        self.send(28, -28)
        self.assertEqual(self.item['keys'], set())
        self.assertNotIn('compose', self.item)

    def test_consecutive_text_and_manual_enter(self):
        self.compose(7, 2)  # 61 -> a
        self.compose(5, 2)  # 41 -> A
        self.compose(3, 2)  # 21 -> !
        self.compose(4, 11)  # 30 -> 0
        self.send(28, -28)
        self.assertEqual(self.output(), [30, -30] + [42, 30, -30, -42] +
                         [42, 2, -2, -42] + [11, -11, 28, -28])

    def test_caps_lock_and_hex_letter(self):
        self.caps.return_value = True
        self.compose(7, 33)  # 6f -> o
        self.assertEqual(self.output()[-4:], [42, 24, -24, -42])

    def test_unlocked_passthrough(self):
        self.worker.locked.return_value = False
        self.compose(7, 2)
        self.assertEqual(self.output(), [29, 42, 22, -22, -42, -29, 7, -7, 2, -2, 28, -28])

    def test_no_submit_on_unsupported_input(self):
        self.compose(32)  # 0d
        self.compose(5, 18, 3, 32)  # 4e2d
        self.worker.us_layout.return_value = False
        self.compose(7, 2)
        self.assertEqual(self.output(), [])

    def test_unlock_during_sequence(self):
        self.worker.locked.side_effect = [True, False]
        self.compose(7, 2)
        self.assertEqual(self.output(), [])

    def test_chinese_backspace_then_repeated_digit(self):
        self.compose(5, 18, 3, 32)  # U+4E2D
        self.assertEqual(self.output(), [])
        self.send(14, -14)
        self.compose(4, 10)
        self.compose(4, 10)
        self.assertEqual(self.output(), [14, -14, 10, -10, 10, -10])

    def test_ime_separator_after_ignored_han(self):
        for deletes in range(3):
            with self.subTest(deletes=deletes):
                self.worker.portal.reset_mock()
                self.compose(6, 6, 5, 30)  # U+554A
                self.send(*([14, -14] * deletes))
                if deletes < 2:
                    self.compose(3, 11)  # U+0020 before the next digit
                self.compose(4, 10)
                self.compose(3, 11)
                self.assertEqual(self.output(), [14, -14] * deletes + [10, -10, 57, -57])

    def test_explicit_space_after_han(self):
        self.compose(6, 6, 5, 30)
        self.send(57, -57)
        self.compose(3, 11)
        self.assertEqual(self.output(), [57, -57, 57, -57])

    def test_han_separator_expires(self):
        with patch.object(bridge.time, 'monotonic', return_value=100):
            self.compose(6, 6, 5, 30)
        with patch.object(bridge.time, 'monotonic', return_value=120):
            self.compose(3, 11)
        self.assertEqual(self.output(), [57, -57])

    def test_literal_space_and_shortcuts(self):
        self.compose(3, 11)
        keys = [29, 30, -30, -29, 29, 42, -42, -29, 57, -57]
        self.send(*keys)
        self.assertEqual(self.output(), [57, -57] + keys)

    def test_interrupted_hex_input(self):
        self.send(29, 42, 22, -22, -42, -29, 5, -5, 14, -14)
        self.compose(4, 10)
        self.assertEqual(self.output(), [14, -14, 10, -10])

    def test_normal_keyboard_and_cancel(self):
        self.send(30, -30, 14, -14, 29, 42, 22, -22, -42, -29, 1, -1, 28, -28)
        self.assertEqual(self.output(), [30, -30, 14, -14, 1, -1, 28, -28])


class BridgeTests(unittest.TestCase):
    def test_uu_wheel_direction_is_corrected_for_kde_on_both_axes(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.portal = Mock()
        for dx, dy in ((0., 10.), (0., -10.), (10., 0.), (-10., 0.), (0., 0.)):
            with self.subTest(dx=dx, dy=dy):
                worker.input({}, 'NotifyPointerAxis', (dx, dy, 3))
                worker.portal.notify.assert_called_with('NotifyPointerAxis', 'dd', (-dx, -dy))
        for axis in (0, 1):
            for steps in (-1, 0, 1):
                worker.input({}, 'NotifyPointerAxisDiscrete', (axis, steps))
                worker.portal.notify.assert_called_with('NotifyPointerAxisDiscrete', 'ui', (axis, -steps))

    def test_finger_and_continuous_scrolling_keep_their_direction(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.portal = Mock()
        for flags in (0, 1, 4, 5, 8, 9):
            worker.input({}, 'NotifyPointerAxis', (2.5, -3., flags))
            worker.portal.notify.assert_called_with('NotifyPointerAxis', 'dd', (2.5, -3.))

    def test_wayland_proxy_preserves_bytes_descriptors_and_peer_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            upstream.bind(directory + '/wayland-test')
            upstream.listen(1)
            upstream.settimeout(3)
            with patch.dict(os.environ, XDG_RUNTIME_DIR=directory, WAYLAND_DISPLAY='wayland-test'):
                proxy = bridge.WaylandProxy()
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server = None
            try:
                client.settimeout(3)
                client.connect(str(proxy.path))
                pid, uid, _ = struct.unpack('3i', client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                self.assertEqual((pid, uid), (os.getpid(), os.getuid()))
                server, _ = upstream.accept()
                server.settimeout(3)
                for source, destination in ((client, server), (server, client)):
                    read_fd, write_fd = os.pipe()
                    try:
                        os.write(write_fd, b'Wayland descriptor payload')
                        source.sendmsg([b'protocol bytes'], [(socket.SOL_SOCKET, socket.SCM_RIGHTS,
                                                           array.array('i', [read_fd]))])
                        data, controls, flags, _ = destination.recvmsg(4096, socket.CMSG_SPACE(4), socket.MSG_CMSG_CLOEXEC)
                        self.assertEqual(data, b'protocol bytes')
                        self.assertFalse(flags & socket.MSG_CTRUNC)
                        descriptors = array.array('i', controls[0][2])
                        try:
                            self.assertEqual(len(descriptors), 1)
                            self.assertFalse(os.get_inheritable(descriptors[0]))
                            self.assertEqual(os.read(descriptors[0], 100), b'Wayland descriptor payload')
                        finally:
                            for descriptor in descriptors:
                                os.close(descriptor)
                    finally:
                        os.close(read_fd)
                        os.close(write_fd)
                proxy.close()
                self.assertFalse(proxy.path.exists())
                self.assertEqual(client.recv(1), b'')
            finally:
                if not proxy.closed:
                    proxy.close()
                client.close()
                if server:
                    server.close()
                upstream.close()

    def test_display_state_preserves_native_mutter_wire_types_and_logical_coordinates(self):
        state = bridge.display_state(dict(serial=7, monitors=[monitor()]))
        self.assertEqual(state.get_type_string(), bridge.STATE_SIGNATURE)
        serial, physical, logical, properties = state.unpack()
        self.assertEqual(serial, 7)
        self.assertEqual(physical[0][1][0][1:3], (1920, 1080))
        self.assertEqual(physical[0][1][0][5], [1.0, 1.25, 1.5, 1.75, 2.0])
        self.assertEqual(logical[0][:3], (100, 20, 1.25))
        self.assertEqual(properties['layout-mode'], 2)
        self.assertTrue(properties['supports-changing-layout-mode'])

    def test_native_layout_retains_165_hz_and_rotated_outputs(self):
        size = dict(width=1920, height=1080)
        output = dict(name='eDP-1', connected=True, enabled=True, currentModeId='1',
                      modes=[dict(id='1', size=size, refreshRate=165.014)],
                      pos=dict(x=0, y=0), scale=1.25, rotation=2)
        with patch.object(bridge, 'plasma_state', return_value=dict(outputs=[output])):
            layout = bridge.layout_state()
        self.assertEqual(layout['monitors'][0]['refresh'], 165.014)
        self.assertEqual(layout['monitors'][0]['transform'], 1)

    def test_mutter_contract_over_a_real_private_dbus(self):
        completed = subprocess.run(['dbus-run-session', '--', '/usr/bin/python3',
            str(Path(__file__).resolve()), '--private-contract'], capture_output=True,
            text=True, timeout=15)
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    def test_cancelled_authorization_closes_the_portal_session(self):
        portal = bridge.Portal(Mock(), Path('/unused'), Mock())
        portal.request = Mock(side_effect=[dict(session_handle='/session'), {}, {},
                                           RuntimeError('permission denied')])
        with patch.object(bridge.restore, 'load_restore_token', return_value=None):
            with self.assertRaisesRegex(RuntimeError, 'permission denied'):
                portal.start()
        self.assertIsNone(portal.session)
        self.assertEqual(portal.streams, [])
        self.assertFalse(portal.busy)

    def test_normal_local_apps_are_denied_input_access(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.allowed = {}
        worker.bus = Mock()
        worker.bus.call_sync.return_value.unpack.return_value = [dict(UnixUserID=os.getuid(), ProcessID=123)]
        with patch.object(bridge.os, 'readlink', return_value='/usr/bin/unrelated'):
            with self.assertRaises(PermissionError):
                worker.authorize_caller(':1.unrelated')

    def test_root_backend_authenticated_as_desktop_user_is_still_accepted(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.allowed = {}
        worker.bus = Mock()
        worker.bus.call_sync.return_value.unpack.return_value = [dict(UnixUserID=os.getuid(), ProcessID=123)]
        with patch.object(bridge.os, 'readlink', side_effect=PermissionError), \
             patch.object(bridge.Path, 'read_text', return_value='Name:\tuuyc_server\nUid:\t0\t0\t0\t0\n'):
            worker.authorize_caller(':1.root-backend')
        self.assertTrue(worker.allowed[':1.root-backend'])

    def test_unreadable_executable_does_not_authorize_an_unprivileged_caller(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.allowed = {}
        worker.bus = Mock()
        worker.bus.call_sync.return_value.unpack.return_value = [dict(UnixUserID=os.getuid(), ProcessID=123)]
        with patch.object(bridge.os, 'readlink', side_effect=PermissionError), \
             patch.object(bridge.Path, 'read_text', return_value='Uid:\t1000\t1000\t1000\t1000\n'):
            with self.assertRaises(PermissionError):
                worker.authorize_caller(':1.unrelated')

    def test_unselected_output_is_never_substituted_with_another_screen(self):
        portal = bridge.Portal(Mock(), Path('/unused'), Mock())
        portal.start = Mock()
        portal.streams = [(42, dict(position=(0, 0), size=(1920, 1080)))]
        with self.assertRaisesRegex(RuntimeError, 'not selected'):
            portal.stream(monitor())
        portal.streams = [(43, dict(position=(100, 20), size=(1536, 864)))]
        self.assertEqual(portal.stream(monitor())[0], 43)
        self.assertEqual(portal.stream(dict(monitor(), logical_x=0, logical_y=0), (100, 20))[0], 43)

    def test_input_requires_an_active_portal_grant(self):
        portal = bridge.Portal(Mock(), Path('/unused'), Mock())
        with self.assertRaisesRegex(RuntimeError, 'no longer active'):
            portal.notify('NotifyKeyboardKeycode', 'iu', (30, 1))
        portal.bus.call_sync.assert_not_called()

    def test_input_conversion_and_released_key_tracking(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.portal = Mock()
        item = dict(keys=set(), buttons=set())
        worker.input(item, 'NotifyKeyboardKeycode', (79, True))
        worker.portal.notify.assert_called_with('NotifyKeyboardKeycode', 'iu', (79, 1))
        self.assertEqual(item['keys'], {('NotifyKeyboardKeycode', 79)})
        worker.input(item, 'NotifyKeyboardKeycode', (79, False))
        self.assertEqual(item['keys'], set())
        worker.input(item, 'NotifyPointerMotionRelative', (2.5, -3.0))
        worker.portal.notify.assert_called_with('NotifyPointerMotion', 'dd', (2.5, -3.0))

    def test_absolute_pointer_does_not_use_another_clients_stream(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.portal = Mock()
        worker.objects = {'/stream': dict(owner=':1.other', started=True, monitor=monitor())}
        with self.assertRaisesRegex(ValueError, 'Unknown'):
            worker.input(dict(owner=':1.client'), 'NotifyPointerMotionAbsolute', ('/stream', 2., 3.))
        worker.portal.notify.assert_not_called()
        worker.objects['/stream']['owner'] = ':1.client'
        worker.portal.stream.return_value = (42, {})
        worker.input(dict(owner=':1.client'), 'NotifyPointerMotionAbsolute', ('/stream', 2., 3.))
        # 绝对坐标要除以输出缩放（1.25），从物理缓冲换算到合成器逻辑空间。
        worker.portal.notify.assert_called_with('NotifyPointerMotionAbsolute', 'udd', (42, 1.6, 2.4))

    def test_revocation_closes_sessions_even_with_pressed_inputs(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.bus = Mock()
        worker.portal = Mock()
        worker.portal.notify.side_effect = RuntimeError('Portal permission is no longer active')
        item = dict(path='/session', interface=bridge.RD + '.Session', owner=':1.client',
                    session_id='abc', registration=9, keys={('NotifyKeyboardKeycode', 30)}, buttons={272})
        worker.objects = {'/session': item}
        worker.stopping = False
        worker.reauth_source = None
        worker.schedule_reauth = Mock()
        worker.revoked()
        self.assertEqual(worker.objects, {})
        worker.bus.unregister_object.assert_called_once_with(9)
        worker.bus.emit_signal.assert_called_once_with(':1.client', '/session', bridge.RD + '.Session', 'Closed', None)
        worker.schedule_reauth.assert_not_called()

    def test_foreign_session_cannot_be_linked_to_capture(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.objects = {'/session': dict(owner=':1.other', session_id='abc')}
        with self.assertRaises(PermissionError):
            worker.call(dict(interface=bridge.SC, path='/cast'), ':1.client', 'CreateSession',
                        ({'remote-desktop-session-id': 'abc'},))

    def test_session_start_authorizes_portal_lazily(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.portal = Mock()
        worker.objects = {}
        worker.bus = Mock()
        item = dict(path='/session', interface=bridge.RD + '.Session', owner=':1.client',
                    session_id='abc', registration=1, started=False, keys=set(), buttons=set())
        worker.call(item, ':1.client', 'Start', ())
        worker.portal.start.assert_called_once_with()
        self.assertTrue(item['started'])

    def test_layout_change_keeps_sessions_and_updates_stream_geometry(self):
        old = monitor()
        new = dict(monitor(), mode='2', width=1600, height=900, scale=1.0,
                   logical_x=0, logical_y=0, transform=0)
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.layout = dict(serial=7, monitors=[old])
        worker.display_cache = (7, object())
        worker.layout_query_lock = threading.Lock()
        worker.layout_query_pending = True
        worker.stopping = False
        worker.last_layout_error = None
        worker.portal = Mock()
        worker.portal.session = '/portal/session'
        worker.portal.streams = [(42, dict(position=(100, 20)))]
        worker.bus = Mock()
        worker.objects = {
            '/rd': dict(path='/rd', interface=bridge.RD + '.Session', owner=':1.client',
                        session_id='abc', registration=1, started=True, keys=set(), buttons=set()),
            '/sc': dict(path='/sc', interface=bridge.SC + '.Session', owner=':1.client',
                        parent='abc', registration=2, started=True),
            '/stream': dict(path='/stream', interface=bridge.SC + '.Stream', owner=':1.client',
                            monitor=old, parent='/sc', registration=3, started=True,
                            portal_position=(100, 20)),
        }
        with patch.object(bridge, 'log'):
            worker._apply_layout(dict(serial=8, monitors=[new]), None)
        self.assertEqual(worker.layout['serial'], 8)
        self.assertEqual(worker.objects['/stream']['monitor']['width'], 1600)
        self.assertEqual(worker.objects['/stream']['monitor']['height'], 900)
        self.assertEqual(worker.objects['/stream']['monitor']['scale'], 1.0)
        self.assertEqual(worker.objects['/stream']['portal_position'], (100, 20))
        parameters = worker.property(None, None, '/stream', bridge.SC + '.Stream', 'Parameters').unpack()
        self.assertEqual(parameters['size'], (1600, 900))
        worker.portal.close.assert_not_called()
        worker.bus.emit_signal.assert_called_once_with(None, '/org/gnome/Mutter/DisplayConfig',
                                                       bridge.DC, 'MonitorsChanged', None)

    def test_absolute_pointer_uses_live_geometry_and_saved_portal_position(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.portal = Mock()
        worker.portal.stream.return_value = (42, {})
        rotated = dict(monitor(), scale=2.0, transform=1, logical_x=0, logical_y=0)
        worker.objects = {'/stream': dict(owner=':1.client', started=True, monitor=rotated,
                                          portal_position=(100, 20))}
        worker.input(dict(owner=':1.client'), 'NotifyPointerMotionAbsolute', ('/stream', 100., 200.))
        worker.portal.stream.assert_called_once_with(rotated, (100, 20))
        worker.portal.notify.assert_called_with('NotifyPointerMotionAbsolute', 'udd', (42, 100., 50.))

    def test_stopping_last_remote_session_releases_portal(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.bus = Mock()
        worker.portal = Mock()
        item = dict(path='/session', interface=bridge.RD + '.Session', owner=':1.client',
                    session_id='abc', registration=9, keys=set(), buttons=set())
        worker.objects = {'/session': item}
        worker.stop(item)
        worker.portal.close.assert_called_once_with()
        self.assertEqual(worker.objects, {})

    def test_display_state_is_cached_and_invalidated_by_serial(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.layout = dict(serial=1, monitors=[monitor()])
        worker.display_cache = None
        with patch.object(bridge, 'display_state', side_effect=lambda layout: object()) as build:
            first = worker.current_display_state()
            second = worker.current_display_state()
            self.assertIs(first, second)
            self.assertEqual(build.call_count, 1)
            worker.layout = dict(serial=2, monitors=[monitor()])
            third = worker.current_display_state()
            self.assertIsNot(first, third)
            self.assertEqual(build.call_count, 2)

    def test_native_display_query_log_is_rate_limited(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.display_clients = set()
        worker.last_query_log = None
        worker.query_suppressed = 0
        with patch.object(bridge.time, 'monotonic', side_effect=[100.0, 101.0, 161.0]), \
             patch.object(bridge, 'log') as log:
            worker.log_display_query(':1.a')
            worker.log_display_query(':1.b')
            worker.log_display_query(':1.c')
        self.assertEqual(log.call_count, 2)
        self.assertEqual(log.call_args_list[0].args, ('native_display_query',))
        self.assertEqual(log.call_args_list[0].kwargs, {'client': ':1.a', 'suppressed': 0})
        self.assertEqual(log.call_args_list[1].kwargs, {'client': ':1.c', 'suppressed': 1})
        self.assertEqual(worker.display_clients, {':1.a', ':1.b', ':1.c'})

    def test_portal_revocation_unsubscribes_and_clears_session(self):
        bus = Mock()
        portal = bridge.Portal(bus, Path('/unused'), Mock())
        portal.subscription = 42
        portal.session = '/session'
        portal.streams = [(1, {})]
        portal._closed()
        bus.signal_unsubscribe.assert_called_once_with(42)
        self.assertIsNone(portal.subscription)
        self.assertIsNone(portal.session)
        self.assertEqual(portal.streams, [])

    def test_portal_start_replaces_old_subscription(self):
        bus = Mock()
        bus.signal_subscribe.return_value = 99
        portal = bridge.Portal(bus, Path('/unused'), Mock())
        portal.registered = True
        portal.subscription = 12
        portal.request = Mock(side_effect=[dict(session_handle='/session'), {}, {},
                                           dict(devices=3, streams=[(1, {})])])
        with patch.object(bridge.restore, 'load_restore_token', return_value=None):
            portal.start()
        bus.signal_unsubscribe.assert_called_once_with(12)
        self.assertEqual(portal.subscription, 99)

    def test_invalid_restore_token_is_renamed_and_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / 'portal.json'
            state.write_text('{broken', encoding='utf-8')
            state.chmod(0o600)
            bus = Mock()
            portal = bridge.Portal(bus, state, Mock())
            portal.registered = True
            portal.request = Mock(side_effect=[dict(session_handle='/session'), {}, {},
                                               dict(devices=3, streams=[(1, {})])])
            with patch.object(bridge, 'log') as log:
                portal.start()
            self.assertFalse(state.exists())
            self.assertTrue((Path(directory) / 'portal.json.invalid').exists())
            log.assert_any_call('portal_state_reset', reason=ANY)

    def test_portal_owner_change_resets_state_and_reauths(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.stopping = False
        worker.portal = Mock()
        worker.revoked = Mock()
        event = Mock()
        event.unpack.return_value = (bridge.PORTAL, ':1.old', ':1.new')
        worker.owner_changed(None, None, None, None, None, event)
        worker.portal.reset_after_portal_restart.assert_called_once_with()
        worker.revoked.assert_called_once_with(reauth=True)

    def test_bridge_close_is_idempotent(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.stopping = False
        worker.reauth_source = None
        worker.revoked = Mock()
        worker.portal = Mock()
        worker.bus = Mock()
        worker.names = ['org.gnome.Mutter.RemoteDesktop']
        worker.loop = Mock()
        worker.close()
        worker.close()
        worker.revoked.assert_called_once_with()
        worker.portal.close.assert_called_once_with()
        self.assertEqual(worker.bus.call_sync.call_count, 1)
        worker.loop.quit.assert_called_once_with()

    def test_apply_monitors_config_verifies_and_applies_single_monitor(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.layout = dict(serial=7, monitors=[monitor()])
        new_layout = dict(serial=8, monitors=[monitor()])
        request = [(100, 20, 1.5, 1, True, [('eDP-1', '1', {})])]
        with patch.object(bridge, 'apply_kscreen_config') as apply, \
             patch.object(bridge, 'layout_state', return_value=new_layout), \
             patch.object(bridge.GLib, 'idle_add') as idle, \
             patch.object(bridge, 'log'):
            worker.apply_monitors_config((7, 0, request, {}))
            apply.assert_not_called()
            worker.apply_monitors_config((7, 1, request, {}))
            apply.assert_called_once_with([
                'output.eDP-1.mode.1', 'output.eDP-1.scale.1.5',
                'output.eDP-1.rotation.left', 'output.eDP-1.position.100,20'])
            idle.assert_called_once_with(worker._apply_layout, new_layout, None)

    def test_apply_monitors_config_verify_log_is_throttled(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.layout = dict(serial=7, monitors=[monitor()])
        request = [(100, 20, 1.25, 0, True, [('eDP-1', '1', {})])]
        with patch.object(bridge.time, 'monotonic', side_effect=[100.0, 101.0, 161.0]), \
             patch.object(bridge, 'log') as log:
            worker.apply_monitors_config((7, 0, request, {}))
            worker.apply_monitors_config((7, 0, request, {}))
            log.assert_called_once()
            self.assertEqual(log.call_args.kwargs['suppressed'], 0)
            worker.apply_monitors_config((7, 0, request, {}))
            self.assertEqual(log.call_count, 2)
            self.assertEqual(log.call_args.kwargs['suppressed'], 1)

    def test_apply_monitors_config_restores_on_failure(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.layout = dict(serial=7, monitors=[monitor()])
        request = [(100, 20, 1.5, 0, True, [('eDP-1', '1', {})])]
        with patch.object(bridge, 'apply_kscreen_config',
                          side_effect=[RuntimeError('apply failed'), None]) as apply, \
             patch.object(bridge, 'log') as log:
            with self.assertRaisesRegex(RuntimeError, 'apply failed'):
                worker.apply_monitors_config((7, 1, request, {}))
        self.assertEqual(apply.call_count, 2)
        self.assertEqual(apply.call_args_list[1].args[0], [
            'output.eDP-1.mode.1', 'output.eDP-1.scale.1.25',
            'output.eDP-1.rotation.none', 'output.eDP-1.position.100,20'])
        log.assert_any_call('display_config_apply_failed', method=1, reason='apply failed')

    def test_apply_monitors_config_rejects_unsupported_layouts(self):
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.layout = dict(serial=7, monitors=[monitor()])
        cases = [
            (8, 0, [(100, 20, 1.25, 0, True, [('eDP-1', '1', {})])], {}),
            (7, 0, [(100, 20, 1.25, 0, True, [('eDP-1', '1', {}), ('DP-1', '1', {})])], {}),
            (7, 0, [(100, 20, 1.25, 0, True, [('eDP-1', '99', {})])], {}),
            (7, 0, [], {}),
        ]
        with patch.object(bridge, 'log'):
            for args in cases:
                with self.subTest(args=args):
                    with self.assertRaises(RuntimeError):
                        worker.apply_monitors_config(args)
        multi = dict(monitor(), connector='eDP-1', primary=True)
        second = dict(monitor(), connector='HDMI-A-1', primary=False, logical_x=0, logical_y=0)
        worker.layout = dict(serial=7, monitors=[multi, second])
        with patch.object(bridge, 'log'):
            with self.assertRaisesRegex(bridge.UnsupportedDisplayConfig, 'Disabling or adding'):
                worker.apply_monitors_config((7, 0, [(0, 0, 1.25, 0, True, [('eDP-1', '1', {})])], {}))

    def test_layout_state_rejects_missing_current_mode(self):
        output = dict(name='eDP-1', connected=True, enabled=True, currentModeId='1',
                      modes=[dict(id='2', size=dict(width=1920, height=1080), refreshRate=60)],
                      pos=dict(x=0, y=0), scale=1.0, rotation=1, priority=1)
        with patch.object(bridge, 'plasma_state', return_value=dict(outputs=[output])):
            with self.assertRaisesRegex(RuntimeError, 'Unknown current mode'):
                bridge.layout_state()

    def test_layout_state_collects_sorted_modes_and_stable_serial(self):
        output = dict(name='eDP-1', connected=True, enabled=True, currentModeId='1',
                      preferredModes=['1'],
                      modes=[dict(id='2', size=dict(width=1280, height=720), refreshRate=59.94),
                             dict(id='1', size=dict(width=1920, height=1080), refreshRate=60.0)],
                      pos=dict(x=0, y=0), scale=1.0, rotation=1, priority=1)
        with patch.object(bridge, 'plasma_state', return_value=dict(outputs=[output])):
            first = bridge.layout_state()
            output['modes'].reverse()
            second = bridge.layout_state()
            output['modes'].append(dict(id='3', size=dict(width=800, height=600), refreshRate=60.0))
            changed = bridge.layout_state()
        self.assertEqual(first['serial'], second['serial'])
        self.assertNotEqual(first['serial'], changed['serial'])
        self.assertEqual([m['id'] for m in first['monitors'][0]['modes']], ['1', '2'])
        self.assertTrue(first['monitors'][0]['modes'][0]['preferred'])
        self.assertFalse(first['monitors'][0]['modes'][1]['preferred'])

    def test_display_state_exposes_all_modes(self):
        multi = dict(monitor(), modes=[
            dict(id='1', width=1920, height=1080, refresh=60.0, preferred=True),
            dict(id='2', width=1280, height=720, refresh=59.94, preferred=False)])
        state = bridge.display_state(dict(serial=7, monitors=[multi]))
        _, physical, _, _ = state.unpack()
        modes = physical[0][1]
        self.assertEqual([m[0] for m in modes], ['1', '2'])
        self.assertTrue(modes[0][6]['is-current'])
        self.assertTrue(modes[0][6]['is-preferred'])
        self.assertFalse(modes[1][6]['is-current'])
        self.assertFalse(modes[1][6]['is-preferred'])
        self.assertEqual(modes[0][5], [1.0, 1.25, 1.5, 1.75, 2.0])
        self.assertEqual(modes[1][5], [1.0, 1.25, 1.5])

    def test_fractional_scale_geometry_uses_physical_parameters(self):
        fractional = dict(monitor(), mode='8', width=1600, height=900, scale=1.5)
        state = bridge.display_state(dict(serial=7, monitors=[fractional]))
        self.assertEqual(state.unpack()[3]['layout-mode'], 2)
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.objects = {'/stream': dict(interface=bridge.SC + '.Stream', monitor=fractional)}
        parameters = worker.property(None, None, '/stream', bridge.SC + '.Stream', 'Parameters').unpack()
        self.assertEqual(parameters['size'], (1600, 900))

    def test_display_state_keeps_current_scale_selectable(self):
        multi = dict(monitor(), scale=2.5, modes=[
            dict(id='1', width=960, height=480, refresh=60.0, preferred=True)])
        state = bridge.display_state(dict(serial=7, monitors=[multi]))
        modes = state.unpack()[1][0][1]
        self.assertEqual(modes[0][5], [1.0, 2.5])

    def test_absolute_pointer_respects_rotation_before_scale(self):
        rotated = dict(monitor(), transform=1)
        worker = bridge.Bridge.__new__(bridge.Bridge)
        worker.portal = Mock()
        worker.objects = {'/stream': dict(owner=':1.client', started=True, monitor=rotated)}
        worker.portal.stream.return_value = (42, {})
        worker.input(dict(owner=':1.client'), 'NotifyPointerMotionAbsolute', ('/stream', 100., 200.))
        worker.portal.notify.assert_called_with('NotifyPointerMotionAbsolute', 'udd', (42, 160., 80.))
        # physical 布局模式下 Parameters 直接交换旋转移出的物理缓冲宽高。
        worker.objects['/stream']['interface'] = bridge.SC + '.Stream'
        parameters = worker.property(None, None, '/stream', bridge.SC + '.Stream', 'Parameters').unpack()
        self.assertEqual(parameters['size'], (1080, 1920))

    def test_mixed_dpi_multi_monitor_layout_is_stable(self):
        outputs = [
            dict(name='DP-1', connected=True, enabled=True, currentModeId='1',
                 modes=[dict(id='1', size=dict(width=2560, height=1440), refreshRate=60.0)],
                 pos=dict(x=1920, y=0), scale=1.5, rotation=1, priority=0),
            dict(name='eDP-1', connected=True, enabled=True, currentModeId='1',
                 modes=[dict(id='1', size=dict(width=1920, height=1080), refreshRate=60.0)],
                 pos=dict(x=0, y=0), scale=1.0, rotation=1, priority=1)]
        with patch.object(bridge, 'plasma_state', return_value=dict(outputs=outputs)):
            layout = bridge.layout_state()
        self.assertEqual([m['connector'] for m in layout['monitors']], ['DP-1', 'eDP-1'])
        self.assertEqual([m['scale'] for m in layout['monitors']], [1.5, 1.0])
        self.assertTrue(layout['monitors'][1]['primary'])


def private_contract():
    """在不做真实取屏的情况下测试 Gio 编组与会话生命周期。"""
    with patch.object(bridge, 'layout_state', return_value=dict(serial=7, monitors=[monitor()])):
        service = bridge.Bridge(Path('/unused'))
    # 这个替换只作用于新建的私有测试总线，不连接真实 Portal。
    service.authorize_caller = Mock()
    service.portal = Mock()
    service.portal.stream.return_value = (42, {})
    thread = threading.Thread(target=service.loop.run)
    thread.start()
    client = bridge.Gio.DBusConnection.new_for_address_sync(os.environ['DBUS_SESSION_BUS_ADDRESS'],
        bridge.Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
        bridge.Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)

    def call(destination, path, iface, name, signature=None, values=()):
        return client.call_sync(destination, path, iface, name,
            bridge.GLib.Variant(signature, values) if signature else None, None,
            bridge.Gio.DBusCallFlags.NONE, 3000, None).unpack()

    def check(condition, message):
        # 显式抛异常，在 `python -O` 下也不会失效。
        if not condition:
            raise AssertionError(message)

    try:
        state = call(bridge.DC, '/org/gnome/Mutter/DisplayConfig', bridge.DC, 'GetCurrentState')
        check(state[0] == 7, 'display serial')
        request = [(100, 20, 1.25, 0, True, [('eDP-1', '1', {})])]
        call(bridge.DC, '/org/gnome/Mutter/DisplayConfig', bridge.DC, 'ApplyMonitorsConfig',
             '(uua(iiduba(ssa{sv}))a{sv})', (7, 0, request, {}))
        try:
            call(bridge.DC, '/org/gnome/Mutter/DisplayConfig', bridge.DC, 'ApplyMonitorsConfig',
                 '(uua(iiduba(ssa{sv}))a{sv})', (7, 0, [], {}))
            check(False, 'unsupported layout must be rejected')
        except bridge.GLib.Error as error:
            check('NotSupported' in str(error), 'unsupported layout error: %s' % error)
        try:
            call(bridge.DC, '/org/gnome/Mutter/DisplayConfig', bridge.DC, 'ApplyMonitorsConfig',
                 '(uua(iiduba(ssa{sv}))a{sv})', (8, 0, request, {}))
            check(False, 'stale ApplyMonitorsConfig serial must be rejected')
        except bridge.GLib.Error as error:
            check('serial' in str(error), 'ApplyMonitorsConfig error: %s' % error)
        rd = call(bridge.RD, '/org/gnome/Mutter/RemoteDesktop', bridge.RD, 'CreateSession')[0]
        session_id = call(bridge.RD, rd, 'org.freedesktop.DBus.Properties', 'Get', '(ss)',
                          (bridge.RD + '.Session', 'SessionId'))[0]
        caps = call(bridge.RD, rd, 'org.freedesktop.DBus.Properties', 'Get', '(ss)',
                    (bridge.RD + '.Session', 'CapsLockState'))[0]
        check(isinstance(caps, bool), 'CapsLockState type')
        sc = call(bridge.SC, '/org/gnome/Mutter/ScreenCast', bridge.SC, 'CreateSession', '(a{sv})',
                  ({'remote-desktop-session-id': bridge.GLib.Variant('s', session_id)},))[0]
        stream = call(bridge.SC, sc, bridge.SC + '.Session', 'RecordMonitor', '(sa{sv})',
                      ('eDP-1', {'cursor-mode': bridge.GLib.Variant('u', 2)}))[0]
        parameters = call(bridge.SC, stream, 'org.freedesktop.DBus.Properties', 'Get', '(ss)',
                          (bridge.SC + '.Stream', 'Parameters'))[0]
        check(parameters['size'] == (1920, 1080), 'stream parameters size')
        nodes = []
        client.signal_subscribe(bridge.SC, bridge.SC + '.Stream', 'PipeWireStreamAdded', stream,
            None, bridge.Gio.DBusSignalFlags.NONE, lambda *args: nodes.append(args[5].unpack()[0]))
        call(bridge.RD, rd, bridge.RD + '.Session', 'Start')
        deadline = time.monotonic() + 2
        while not nodes and time.monotonic() < deadline:
            time.sleep(0.01)
        check(nodes == [42], 'pipewire stream nodes: %r' % (nodes,))
        call(bridge.RD, rd, bridge.RD + '.Session', 'NotifyKeyboardKeycode', '(ub)', (79, True))
        service.portal.notify.assert_called_with('NotifyKeyboardKeycode', 'iu', (79, 1))
        call(bridge.RD, rd, bridge.RD + '.Session', 'NotifyPointerButton', '(ib)', (272, True))
        service.portal.notify.assert_called_with('NotifyPointerButton', 'iu', (272, 1))
        call(bridge.RD, rd, bridge.RD + '.Session', 'NotifyPointerMotionRelative', '(dd)', (2., -3.))
        service.portal.notify.assert_called_with('NotifyPointerMotion', 'dd', (2., -3.))
        call(bridge.RD, rd, bridge.RD + '.Session', 'NotifyPointerAxis', '(ddu)', (1., 2., 3))
        service.portal.notify.assert_called_with('NotifyPointerAxis', 'dd', (-1., -2.))
        call(bridge.RD, rd, bridge.RD + '.Session', 'NotifyPointerMotionAbsolute', '(sdd)',
             (stream, 100., 200.))
        # 物理缓冲坐标按 1.25 的输出缩放折算。
        service.portal.notify.assert_called_with('NotifyPointerMotionAbsolute', 'udd', (42, 80., 160.))
        closed = []
        changed = []
        client.signal_subscribe(None, bridge.RD + '.Session', 'Closed', rd, None,
                                bridge.Gio.DBusSignalFlags.NONE, lambda *args: closed.append(args))
        client.signal_subscribe(None, bridge.DC, 'MonitorsChanged',
                                '/org/gnome/Mutter/DisplayConfig', None,
                                bridge.Gio.DBusSignalFlags.NONE, lambda *args: changed.append(args))
        new_layout = dict(serial=8, monitors=[dict(monitor(), mode='2', width=1600, height=900,
                                                   scale=1.25, transform=1,
                                                   logical_x=0, logical_y=0)])
        layout_request = [(100, 20, 1.25, 0, True, [('eDP-1', '1', {})])]
        with patch.object(bridge, 'apply_kscreen_config'), \
             patch.object(bridge, 'layout_state', return_value=new_layout):
            call(bridge.DC, '/org/gnome/Mutter/DisplayConfig', bridge.DC, 'ApplyMonitorsConfig',
                 '(uua(iiduba(ssa{sv}))a{sv})', (7, 1, layout_request, {}))
        deadline = time.monotonic() + 2
        while not changed and time.monotonic() < deadline:
            time.sleep(0.01)
        check(changed, 'MonitorsChanged was not emitted')
        check(not closed, 'layout change must not close UU sessions')
        state = call(bridge.DC, '/org/gnome/Mutter/DisplayConfig', bridge.DC, 'GetCurrentState')
        check(state[0] == 8, 'display serial after layout change: %r' % (state[0],))
        parameters = call(bridge.SC, stream, 'org.freedesktop.DBus.Properties', 'Get', '(ss)',
                          (bridge.SC + '.Stream', 'Parameters'))[0]
        check(parameters['size'] == (900, 1600), 'stream parameters after layout change: %r' % (parameters,))
        call(bridge.RD, rd, bridge.RD + '.Session', 'NotifyPointerMotionAbsolute', '(sdd)',
             (stream, 200., 100.))
        service.portal.notify.assert_called_with('NotifyPointerMotionAbsolute', 'udd', (42, 80., 160.))
        call(bridge.RD, rd, bridge.RD + '.Session', 'Stop')
        notify_calls = service.portal.notify.call_args_list
        check(mock_call('NotifyKeyboardKeycode', 'iu', (79, 0)) in notify_calls,
              'released key missing: %r' % (notify_calls,))
        check(mock_call('NotifyPointerButton', 'iu', (272, 0)) in notify_calls,
              'released button missing: %r' % (notify_calls,))
        check(set(service.objects) == {'/org/gnome/Mutter/DisplayConfig',
                                       '/org/gnome/Mutter/RemoteDesktop', '/org/gnome/Mutter/ScreenCast'},
              'remaining objects: %r' % (set(service.objects),))
    finally:
        service.close()
        thread.join(timeout=3)
        client.close_sync(None)


if __name__ == '__main__':
    if '--private-contract' in sys.argv:
        private_contract()
    else:
        unittest.main()
