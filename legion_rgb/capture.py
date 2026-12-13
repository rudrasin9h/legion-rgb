"""Isolated portal session and GStreamer worker. Stdout carries packed RGB frames."""
import contextlib
import os
import signal
import sys
import uuid

import gi
gi.require_version('Gst', '1.0')
from gi.repository import Gio, GLib, Gst

DEST = 'org.freedesktop.portal.Desktop'
ROOT = '/org/freedesktop/portal/desktop'
CAST = 'org.freedesktop.portal.ScreenCast'
V = GLib.Variant
SAMPLE_WIDTH = 64  # RGB rows are a multiple of GStreamer's four-byte alignment.
SAMPLE_HEIGHT = 36


def pipeline_for(source, fps):
    # Pace the streaming thread by elapsed time. The leaky queue retains the
    # newest incoming frame even when a screencast repeats its presentation time.
    interval_us = 1_000_000 // fps
    return Gst.parse_launch(
        f'{source} ! queue max-size-buffers=1 max-size-bytes=0 max-size-time=0 leaky=downstream '
        f'! identity sleep-time={interval_us} '
        '! videoscale method=lanczos add-borders=false ! videoconvert '
        f'! video/x-raw,format=RGB,width={SAMPLE_WIDTH},height={SAMPLE_HEIGHT},pixel-aspect-ratio=1/1 '
        '! appsink name=out emit-signals=true max-buffers=1 drop=true sync=false enable-last-sample=false')


def keyboard_frame(buf):
    pixels = SAMPLE_WIDTH * SAMPLE_HEIGHT
    data = buf.extract_dup(0, pixels * 3)
    if len(data) != pixels * 3:
        raise ValueError('incomplete screen sample')
    average = bytes((sum(data[channel::3]) + pixels // 2) // pixels for channel in range(3))
    return average * 24


def capture(fps):
    Gst.init(None)
    bus = Gio.bus_get_sync(Gio.BusType.SESSION)
    loop = GLib.MainLoop()
    session = pipeline = fd = None
    stopped = False
    failure = None

    def stop(*_):
        nonlocal stopped
        stopped = True
        loop.quit()
        return False

    def request(method, signature, args, options):
        token = 'rgb' + uuid.uuid4().hex
        sender = bus.get_unique_name()[1:].replace('.', '_')
        path = f'{ROOT}/request/{sender}/{token}'
        result = []

        def response(conn, name, obj, iface, sig, params):
            result.append(params.unpack())
            loop.quit()

        sub = bus.signal_subscribe(DEST, 'org.freedesktop.portal.Request', 'Response',
                                   path, None, Gio.DBusSignalFlags.NONE, response)
        try:
            options['handle_token'] = V('s', token)
            bus.call_sync(DEST, ROOT, CAST, method, V(signature, (*args, options)),
                          None, Gio.DBusCallFlags.NONE, 10000, None)
            loop.run()
            if stopped or not result or result[0][0]:
                raise RuntimeError('screen sharing stopped or declined')
            return result[0][1]
        finally:
            bus.signal_unsubscribe(sub)

    try:
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, stop)
        session = request('CreateSession', '(a{sv})', (), {
            'session_handle_token': V('s', 'rgb' + uuid.uuid4().hex)})['session_handle']
        bus.signal_subscribe(DEST, 'org.freedesktop.portal.Session', 'Closed', session,
                             None, Gio.DBusSignalFlags.NONE, stop)
        available = bus.call_sync(DEST, ROOT, 'org.freedesktop.DBus.Properties', 'Get',
                                  V('(ss)', (CAST, 'AvailableSourceTypes')), None,
                                  Gio.DBusCallFlags.NONE, 5000, None).unpack()[0]
        if not available & 1:
            raise RuntimeError('The desktop portal does not offer monitor sharing')
        request('SelectSources', '(oa{sv})', (session,), {'types': V('u', 1)})
        streams = request('Start', '(osa{sv})', (session, ''), {})['streams']
        print('source-selected', file=sys.stderr, flush=True)
        handle, fds = bus.call_with_unix_fd_list_sync(
            DEST, ROOT, CAST, 'OpenPipeWireRemote', V('(oa{sv})', (session, {})),
            None, Gio.DBusCallFlags.NONE, 10000, None, None)
        fd = fds.get(handle.unpack()[0])
        node = int(streams[0][0])
        pipeline = pipeline_for(f'pipewiresrc fd={fd} path={node} always-copy=true do-timestamp=true', fps)

        received_frame = False

        def sample(sink):
            nonlocal received_frame
            buf = sink.emit('pull-sample').get_buffer()
            try:
                frame = keyboard_frame(buf)
            except ValueError:
                return Gst.FlowReturn.ERROR
            os.write(1, frame)
            received_frame = True
            return Gst.FlowReturn.OK

        def message(_, msg):
            nonlocal failure
            if msg.type == Gst.MessageType.ERROR:
                failure = msg.parse_error()[0].message
                stop()
            elif msg.type == Gst.MessageType.EOS:
                stop()

        pipeline.get_by_name('out').connect('new-sample', sample)
        messages = pipeline.get_bus()
        messages.add_signal_watch()
        messages.connect('message', message)
        if pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError('could not start PipeWire capture')
        def check_first_frame():
            nonlocal failure
            if not received_frame:
                failure = 'The selected source supplied no video frames. Click Ambient to select it again.'
                stop()
            return False

        GLib.timeout_add_seconds(15, check_first_frame)
        loop.run()
        if failure:
            raise RuntimeError(failure)
    finally:
        if pipeline:
            pipeline.set_state(Gst.State.NULL)
        if fd is not None:
            os.close(fd)
        if session:
            with contextlib.suppress(GLib.Error):
                bus.call_sync(DEST, session, 'org.freedesktop.portal.Session', 'Close',
                              None, None, Gio.DBusCallFlags.NONE, 2000, None)


if __name__ == '__main__':
    try:
        capture(int(sys.argv[1]))
    except Exception as exc:
        sys.exit(str(exc))
