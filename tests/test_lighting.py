import asyncio
import json
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch

from legion_rgb import control, hardware
from legion_rgb.daemon import Controller


class SocketControl(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.file = Path(self.temp.name) / 'state.json'
        self.app = Controller({}, self.file, True)
        await self.app.apply(self.app.state)
        self.addAsyncCleanup(self.app.stop)

    async def call(self, *cmd):
        reader = asyncio.StreamReader()
        reader.feed_data(json.dumps(cmd).encode() + b'\n')
        reader.feed_eof()

        class Reply:
            def write(self, data):
                self.data = json.loads(data)

            async def drain(self):
                pass

            def close(self):
                pass

        writer = Reply()
        await self.app.client(reader, writer)
        if 'mode' not in writer.data:
            raise ValueError(writer.data['error'])
        return writer.data

    async def test_unix_listener_and_cli_client(self):
        path = Path(self.temp.name) / 'test.sock'
        try:
            server = await asyncio.start_unix_server(self.app.client, path)
        except PermissionError:
            self.skipTest('sandbox prohibits Unix socket bind')
        async with server:
            with patch.object(control, 'socket_path', return_value=path):
                state = await asyncio.to_thread(control.call, 'static', 'ff1100')
        self.assertEqual(state['colors'], ['ff1100'] * 24)

    async def test_custom_off_restore_and_restart(self):
        await self.call('static', '#cc2200')
        await self.call('zone', 24, '22cc44')
        await self.call('brightness', 50)
        self.assertEqual(self.app.last[-1], (17, 102, 34))
        await self.call('off')
        self.assertEqual(self.app.last, [(0, 0, 0)] * 24)
        await self.call('restore')
        other = Controller({}, self.file, True)
        await other.apply(other.state)
        self.assertEqual(other.last, self.app.last)
        self.assertEqual(other.last[0], (102, 17, 0))

    async def test_validation_and_animation(self):
        await self.call('zones', *['ab1234'] * 24)
        with self.assertRaises(ValueError):
            await self.call('zone', 25, 'aaaaaa')
        for effect in ('wave', 'breathe'):
            await self.call('effect', effect)
            n = self.app.frames
            await asyncio.sleep(.25)
            self.assertGreater(self.app.frames, n)
        await self.call('off')
        self.assertIsNone(self.app.task)
        self.assertFalse(json.loads(self.file.read_text())['enabled'])

    async def test_vendor_animation_runs_on_keyboard(self):
        from unittest.mock import Mock
        self.app.backend = 'vendor'
        self.app.keyboard = Mock(path='/dev/hidraw4')
        for mode in ('wave', 'breathe'):
            await self.call('effect', mode)
            self.assertEqual(self.app.keyboard.write.call_args.args[1], mode)
            self.assertIsNone(self.app.task)
        await self.call('off')
        await self.call('restore')
        self.assertEqual(self.app.keyboard.write.call_args.args[1], 'breathe')

    async def test_vendor_media_frames_use_sibling_until_off(self):
        from unittest.mock import Mock
        self.app.backend = 'vendor'
        self.app.keyboard = Mock(path='/dev/hidraw4')
        lamp = Mock(path='/dev/hidraw5')
        # Keep the producer alive like a portal capture until the off command.
        proc = await asyncio.create_subprocess_exec(
            'python', '-c', 'import sys,time;sys.stdout.buffer.write(bytes([255,0,0])*24 + bytes(range(72))*2);sys.stdout.flush();time.sleep(10)',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        with patch('asyncio.create_subprocess_exec', return_value=proc), patch(
                'legion_rgb.daemon.companion_lamp', return_value=lamp) as acquire:
            await self.call('ambient')
            async with asyncio.timeout(2):
                while self.app.capture_frames != 3:
                    await asyncio.sleep(.01)
            self.app.keyboard.write.assert_not_called()
            frame = [tuple(range(i, i+3)) for i in range(0, 72, 3)]
            self.assertEqual(lamp.write.call_count, 1)
            lamp.write.assert_called_with(frame)
            state = await self.call('status')
            self.assertEqual(state['capture_frames'], 3)
            self.assertEqual(state['screen_color'], '000102')
            self.assertIsNotNone(state['sample_age_s'])
            acquire.assert_called_once_with('/dev/hidraw4')
            self.assertEqual((await self.call('status'))['ambient_device'], '/dev/hidraw5')
            await self.call('off')
            lamp.close.assert_called_once()
            self.assertIsNotNone(proc.returncode)
            self.assertFalse(self.app.status()['capture_active'])
            self.app.keyboard.write.assert_called_once_with([(0, 0, 0)] * 24)

    async def test_vendor_profile_ambient_coalesces_last_color(self):
        from unittest.mock import Mock
        app = Controller({'ambient_output': 'vendor-profile'}, self.file, True)
        app.backend = 'vendor'
        app.keyboard = Mock(path='/dev/hidraw4')
        app.state.update(mode='ambient', brightness=100)
        writes = []
        app.keyboard.write.side_effect = lambda frame: writes.append(
            (asyncio.get_running_loop().time(), frame[0]))
        for rgb in ((255, 0, 0), (0, 255, 0), (0, 0, 255)):
            app.ambient = [bytes(rgb)] * 24
            app.output()
        self.assertEqual(len(writes), 1)
        async with asyncio.timeout(2):
            while len(writes) < 2:
                await asyncio.sleep(.01)
        self.assertGreaterEqual(writes[1][0] - writes[0][0], 1)
        self.assertEqual([c for _, c in writes], [(255, 0, 0), (0, 0, 255)])
        self.assertIsNone(app.pending_write)
        self.assertEqual(app.status()['ambient_device'], '/dev/hidraw4')

    async def test_fast_mode_counts_transfer_time_toward_interval(self):
        import time
        from unittest.mock import Mock
        app = Controller({'ambient_hz': 165, 'ambient_output': 'vendor-profile'}, self.file, True)
        app.backend = 'vendor'
        app.keyboard = Mock()
        app.keyboard.write.side_effect = lambda _: time.sleep(.01)
        app.state.update(mode='ambient', brightness=100)
        for color in ('abcdef', 'fedcba'):
            app.ambient = [bytes.fromhex(color)] * 24
            app.output()
        self.assertEqual(app.keyboard.write.call_count, 2)
        self.assertIsNone(app.pending_write)

    async def test_ambient_full_brightness_and_saturation(self):
        app = Controller({'ambient_saturation': 2.0}, self.file, True)
        app.state.update(mode='ambient', brightness=20)
        app.ambient = [bytes((160, 120, 100))] * 24
        app.output()
        self.assertEqual(app.last, [(160, 80, 40)] * 24)
        self.assertEqual(app.status()['brightness'], 100)
        await app.apply(dict(app.state, mode='static'))
        self.assertEqual(app.status()['brightness'], 20)
        self.assertEqual(app.last[0], (51, 51, 51))

    async def test_source_confirmation_is_status_only(self):
        stream = asyncio.StreamReader()
        stream.feed_data(b'source-selected\n')
        stream.feed_eof()
        self.app.state['mode'] = 'ambient'
        self.assertEqual(await self.app.capture_messages(stream), '')
        state = self.app.status()
        self.assertTrue(state['source_selected'])
        self.assertEqual(state['mode'], 'ambient')
        self.assertFalse(state['capture_active'])

    async def test_capture_failure_and_recovery(self):
        proc = await asyncio.create_subprocess_exec(
            '/bin/sh', '-c', 'echo "capture declined" >&2; exit 1',
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        with patch('asyncio.create_subprocess_exec', return_value=proc):
            await self.call('ambient')
            await asyncio.wait_for(self.app.task, 3)
        self.assertIn('declined', (await self.call('status'))['error'])
        self.assertIsNone((await self.call('static', 'ffffff'))['error'])


class Reports(unittest.TestCase):
    def test_probe_uses_reported_descriptor_size(self):
        descriptor = bytes.fromhex('0689ff0907a1018507750896bf03b100c0')

        def ioctl(fd, request, buf):
            if request == 0x80084803:
                buf[:] = struct.pack('IHH', 3, 0x048d, 0xc195)
            elif request == 0x80044801:
                buf[:] = struct.pack('I', len(descriptor))
            elif request == 0x90044802:
                self.assertEqual(struct.unpack_from('I', buf)[0], len(descriptor))
                self.assertEqual(len(buf), 4100)
                buf[4:4 + len(descriptor)] = descriptor
            else:
                self.fail(f'unexpected ioctl {request:#x}')
            return 0

        with patch.object(hardware.os, 'open', return_value=42), patch.object(
                hardware.fcntl, 'ioctl', side_effect=ioctl):
            keyboard = hardware.Keyboard('/dev/hidraw4', 'vendor')
        self.assertEqual(keyboard.backend, 'vendor')

    def test_multireport(self):
        kbd = hardware.Keyboard.__new__(hardware.Keyboard)
        kbd.fd, kbd.backend = 1, 'lamp'
        kbd.order = list(reversed(range(24)))
        kbd.intensity = dict.fromkeys(kbd.order, 1)
        colors = [(i, 0, 255) for i in range(24)]
        with patch.object(hardware, 'feature') as send:
            kbd.write(colors)
        for index, call in enumerate(send.call_args_list):
            _, packet = call.args
            self.assertEqual(len(packet), 51)
            self.assertEqual(packet[:3], bytes((4, 8, index == 2)))
            self.assertEqual(struct.unpack_from('<8H', packet, 3), tuple(kbd.order[index*8:index*8+8]))
            self.assertEqual(packet[19:23], bytes((*colors[index*8], 1)))

    def test_vendor_effect_payloads(self):
        colors = [(255, 10, 0)] * 24
        for mode, effect in [('wave', 2), ('breathe', 4)]:
            reports = list(hardware.vendor_frame(colors, mode, 5))
            self.assertEqual(reports[1][1][6], effect)
            self.assertEqual(reports[1][1][-48:], struct.pack('<24H', *range(1, 25)))
            self.assertEqual(reports[-1], (0xce, bytes([5])))
            self.assertEqual(list(hardware.vendor_frame(colors, mode, 0))[-1], (0xcb, bytes([1, 1, 1])))

    def test_vendor_groups(self):
        reports = list(hardware.vendor_frame([(20, 50, 100)] * 24))
        self.assertEqual([code for code, _ in reports], [0xc8, 0xcb, 0xce])
        self.assertEqual(reports[1][1][-48:], struct.pack('<24H', *range(1, 25)))
        self.assertEqual(list(hardware.vendor_frame([(0, 0, 0)] * 24))[-1], (0xcb, bytes([1, 1, 1])))


class Video(unittest.TestCase):
    def test_average_includes_background_in_proportion_to_area(self):
        from legion_rgb.capture import Gst, keyboard_frame, pipeline_for
        Gst.init(None)
        pipeline = pipeline_for('appsrc name=video format=time caps="video/x-raw,format=RGB,width=320,height=180,framerate=12/1"', 12)
        try:
            pipeline.set_state(Gst.State.PLAYING)
            src = pipeline.get_by_name('video')
            # A blue desktop above a red video occupying the bottom quarter.
            frame = bytes([0, 0, 255]) * (320*135) + bytes([255, 0, 0]) * (320*45)
            buf = Gst.Buffer.new_wrapped(frame)
            buf.pts = 0
            buf.duration = Gst.SECOND // 12
            src.emit('push-buffer', buf)
            src.emit('end-of-stream')
            sample = pipeline.get_by_name('out').emit('try-pull-sample', 2*Gst.SECOND)
            self.assertIsNotNone(sample)
            colors = keyboard_frame(sample.get_buffer())
            self.assertEqual(colors, colors[:3] * 24)
            for actual, expected in zip(colors[:3], (64, 0, 191)):
                self.assertLessEqual(abs(actual - expected), 2)
        finally:
            pipeline.set_state(Gst.State.NULL)

    def test_changing_live_buffers_with_repeated_timestamps(self):
        from legion_rgb.capture import Gst, keyboard_frame, pipeline_for
        Gst.init(None)
        pipeline = pipeline_for('appsrc name=video is-live=true format=time caps="video/x-raw,format=RGB,width=64,height=36,framerate=60/1"', 12)
        try:
            pipeline.set_state(Gst.State.PLAYING)
            for red in (20, 90, 150, 210):
                buf = Gst.Buffer.new_wrapped(bytes((red, 0, 0)) * (64 * 36))
                buf.pts = Gst.SECOND
                pipeline.get_by_name('video').emit('push-buffer', buf)
                sample = pipeline.get_by_name('out').emit('try-pull-sample', Gst.SECOND)
                self.assertIsNotNone(sample)
                self.assertEqual(keyboard_frame(sample.get_buffer()), bytes((red, 0, 0)) * 24)
        finally:
            pipeline.set_state(Gst.State.NULL)

    def test_native_downscale(self):
        from legion_rgb.capture import Gst, keyboard_frame, pipeline_for
        Gst.init(None)
        pipeline = pipeline_for('videotestsrc num-buffers=1 pattern=red', 12)
        try:
            pipeline.set_state(Gst.State.PLAYING)
            sample = pipeline.get_by_name('out').emit('try-pull-sample', 2*Gst.SECOND)
            self.assertIsNotNone(sample)
            self.assertEqual(keyboard_frame(sample.get_buffer()), b'\xff\0\0' * 24)
        finally:
            pipeline.set_state(Gst.State.NULL)


class PanelModes(unittest.TestCase):
    def test_poll_and_color_notifications_never_replace_ambient(self):
        from unittest.mock import Mock
        from legion_rgb.gui import Panel
        panel = Mock(syncing=False)
        panel.modes = {mode: Mock() for mode in ('static', 'breathe', 'wave', 'ambient')}
        state = dict(mode='ambient', enabled=True, backend='vendor', brightness=50,
                     capture_active=True, error=None)
        with patch('legion_rgb.gui.call', return_value=state) as send:
            Panel.refresh(panel, 'poll')
            send.assert_called_once_with('status')
        panel.modes['ambient'].set_active.assert_called_once_with(True)
        panel.modes['static'].set_active.assert_called_once_with(False)
        panel.color_row.set_visible.assert_called_once_with(False)
        Panel.color_changed(panel)
        panel.apply_color.assert_not_called()
        panel.status.set_label.assert_called_once_with('Ambient · matching screen color')

    def test_one_click_dispatches_selected_mode(self):
        from unittest.mock import Mock, call
        from legion_rgb.gui import Panel
        panel = Mock(syncing=False)
        for mode in ('static', 'breathe', 'wave', 'ambient'):
            Panel.choose_mode(panel, mode)
        panel.apply_color.assert_called_once_with()
        self.assertEqual(panel.refresh.call_args_list,
                         [call('effect', 'breathe'), call('effect', 'wave'), call('ambient')])
