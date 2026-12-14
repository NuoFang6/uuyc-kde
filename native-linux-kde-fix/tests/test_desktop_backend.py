"""KScreen 到 Windows/Mutter 拓扑转换的边界测试。"""
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import desktop_backend as db


def output(name='eDP-1', pos=(0, 0), size=(1920, 1080), scale=1.25,
           rotation=1, enabled=True, connected=True, replication=0, priority=1,
           refresh=60.0, mode_id='1'):
    return dict(name=name, connected=connected, enabled=enabled, pos=dict(x=pos[0], y=pos[1]),
                size=dict(width=size[0], height=size[1]), scale=scale, rotation=rotation,
                replicationSource=replication, priority=priority, currentModeId=mode_id,
                modes=[dict(id=mode_id, size=dict(width=size[0], height=size[1]),
                            refreshRate=refresh)])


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

    def test_shown_output_rejects_rotation_mirroring_and_odd_size(self):
        self.assertTrue(db._plasma_output(output())['shown'])
        self.assertFalse(db._plasma_output(output(rotation=2))['shown'])
        self.assertFalse(db._plasma_output(output(replication=1))['shown'])
        self.assertFalse(db._plasma_output(output(size=(1921, 1080)))['shown'])

    def test_fractional_scale_maps_physical_size_to_logical(self):
        item = db._plasma_output(output(pos=(100, 20), scale=1.25))
        self.assertAlmostEqual(item['logical']['x'], 100)
        self.assertAlmostEqual(item['logical']['width'], 1920 / 1.25)

    def test_more_than_eight_shown_outputs_are_refused(self):
        outs = [output(name='D%d' % i, pos=(i * 2000, 0)) for i in range(9)]
        with self.assertRaises(RuntimeError):
            db.plasma_layout(dict(outputs=outs))

    def test_no_shown_output_is_refused(self):
        with self.assertRaises(RuntimeError):
            db.plasma_layout(dict(outputs=[output(rotation=2)]))

    def test_input_map_covers_every_shown_output(self):
        layout = db.plasma_layout(dict(outputs=[output(name='A', pos=(0, 0)),
                                                 output(name='B', pos=(1920, 0), priority=0)]))
        self.assertEqual(len(layout['monitors']), 2)
        mapping = db.input_map(layout['monitors'])
        self.assertEqual(len(mapping.split(';')), 2)
        # 主输出排在最前并从绝对轴原点开始；其范围与它在逻辑包围盒中的
        # 占比成正比。
        first = mapping.split(';')[0].split(',')
        self.assertEqual(tuple(map(int, first[4:6])), (0, 0))
        w, h = int(first[6]), int(first[7])
        self.assertTrue(0 < w < db.ABSOLUTE_AXIS_MAX)
        self.assertEqual(h, db.ABSOLUTE_AXIS_MAX)

    def test_topology_uses_primary_origin_and_stable_generation(self):
        state = dict(outputs=[output(name='A', pos=(0, 0)),
                              output(name='B', pos=(1920, 0), priority=0)])
        topology = db.plasma_topology(state)
        self.assertEqual(topology['connectors'], ['A'])
        self.assertEqual(topology['layout'][0]['x'], 0)
        self.assertEqual(topology['generation'], db.plasma_topology(state)['generation'])


if __name__ == '__main__':
    unittest.main()
