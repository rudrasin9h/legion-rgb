import argparse
import asyncio
import colorsys
import contextlib
import fcntl
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import sys
import time
import tomllib

from .control import socket_path
from .hardware import companion_lamp, connect

DEFAULT = dict(mode='static', colors=['ffffff'] * 24, brightness=50, enabled=True)


def color(s):
    if not isinstance(s, str) or not re.fullmatch(r'#?[a-fA-F0-9]{6}', s):
        raise ValueError('expected an RGB color such as ff4400')
    return s.lstrip('#').lower()


def change(state, command, args):
    s = state.copy()
    match command, args:
        case 'static', [c]:
            s.update(colors=[color(c)] * 24, mode='static', enabled=True)
        case 'zones', [*colors] if len(colors) == 24:
            s.update(colors=list(map(color, colors)), mode='custom', enabled=True)
        case 'zone', [i, c] if type(i) is int and 1 <= i <= 24:
            colors = s['colors'].copy()
            colors[i-1] = color(c)
            s.update(colors=colors, mode='custom', enabled=True)
        case 'brightness', [n] if type(n) is int and 0 <= n <= 100:
            s['brightness'] = n
        case 'effect', [name] if name in ('wave', 'breathe'):
            s.update(mode=name, enabled=True)
        case 'ambient', []:
            s.update(mode='ambient', enabled=True)
        case 'off' | 'restore', []:
            s['enabled'] = command == 'restore'
        case _:
            raise ValueError('invalid command or arguments')
    return s


def render(s, ambient=None, saturation=1.0):
    mode, t = s['mode'], time.monotonic()
    if not s['enabled']:
        return [(0, 0, 0)] * 24
    level = s['brightness'] / 100
    if mode == 'ambient':
        result = []
        for channels in ambient or [(0, 0, 0)] * 24:
            hue, sat, value = colorsys.rgb_to_hsv(*(v / 255 for v in channels))
            rgb = colorsys.hsv_to_rgb(hue, min(1.0, sat * saturation), value)
            result.append(tuple(round(v * 255) for v in rgb))
        return result
    elif mode == 'wave':
        rgb = [[v * 255 for v in colorsys.hsv_to_rgb((i/24 - t/5) % 1, 1, 1)] for i in range(24)]
    else:
        rgb = [bytes.fromhex(c) for c in s['colors']]
        if mode == 'breathe':
            level *= .55 + .45 * math.sin(t * math.pi / 2)
    return [tuple(round(v * level) for v in channels) for channels in rgb]


class Controller:
    def __init__(self, config, statefile, mock):
        self.statefile = statefile
        self.state = DEFAULT.copy()
        if statefile.exists():
            data = json.loads(statefile.read_text())
            if (data.get('mode') not in ('static', 'custom', 'wave', 'breathe', 'ambient')
                    or type(data.get('enabled')) is not bool):
                raise ValueError('invalid saved lighting state')
            self.state = change(self.state, 'zones', data['colors'])
            self.state = change(self.state, 'brightness', [data['brightness']])
            self.state.update(mode=data['mode'], enabled=data['enabled'])
        self.saturation = config.get('ambient_saturation', 1.0)
        if (type(self.saturation) not in (int, float)
                or not 0 <= self.saturation <= sys.float_info.max):
            raise ValueError('ambient_saturation must be a finite nonnegative number')
        self.ambient_output = config.get('ambient_output', 'lamp')
        if self.ambient_output not in ('lamp', 'vendor-profile'):
            raise ValueError('ambient_output must be lamp or vendor-profile')
        self.ambient_hz = config.get('ambient_hz', 1)
        if type(self.ambient_hz) is not int or not 1 <= self.ambient_hz <= 165:
            raise ValueError('ambient_hz must be in 1..165')
        self.next_ambient_write = 0.0
        self.pending_write = None
        self.fps = config.get('fps', 12)
        self.order = config.get('zone_order', list(range(1, 25)))
        if not isinstance(self.order, list) or any(type(n) is not int for n in self.order) or sorted(self.order) != list(range(1, 25)):
            raise ValueError('zone_order must be a permutation of 1..24')
        if type(self.fps) is not int or not 1 <= self.fps <= 30:
            raise ValueError('fps must be in 1..30')
        self.keyboard = None if mock else connect(config)
        self.backend = 'mock' if mock else self.keyboard.backend
        self.task = self.proc = self.last = self.ambient = None
        self.live_keyboard = None
        self.source_selected = False
        self.error = None
        self.capture_frames = 0
        self.last_capture_at = None
        self.frames = 0
        self.lock = asyncio.Lock()

    def status(self):
        state = self.state.copy()
        if state['mode'] == 'ambient' and state['enabled']:
            state['brightness'] = 100
        return dict(**state, backend=self.backend, frames=self.frames, error=self.error,
                    ambient_hz_limit=self.ambient_hz, capture_frames=self.capture_frames,
                    sample_age_s=(round(time.monotonic() - self.last_capture_at, 1)
                                  if self.last_capture_at is not None else None),
                    screen_color=self.ambient[0].hex() if self.ambient else None,
                    ambient_device=(self.live_keyboard.path if self.live_keyboard else
                                    self.keyboard.path if self.ambient and self.keyboard else None),
                    source_selected=self.source_selected, capture_active=self.ambient is not None,
                    device=self.keyboard.path if self.keyboard else None)

    def output(self):
        if self.backend == 'vendor' and self.state['enabled'] and self.state['mode'] in ('wave', 'breathe'):
            mode = self.state['mode']
            percent = self.state['brightness']
            level = max(1, round(percent * 9 / 100)) if percent else 0
            colors = [bytes.fromhex(self.state['colors'][i-1]) for i in self.order]
            signature = (mode, level, tuple(colors))
            if self.last != signature:
                self.keyboard.write(colors, mode, level)
                self.last = signature
                self.frames += 1
            return
        target = self.keyboard
        ambient = self.state['enabled'] and self.state['mode'] == 'ambient'
        if ambient:
            if self.ambient is None:
                return
            loop = asyncio.get_running_loop()
            if loop.time() < self.next_ambient_write:
                if self.pending_write is None:
                    self.pending_write = loop.call_at(self.next_ambient_write, self.flush_ambient)
                return
            if self.backend == 'vendor' and self.ambient_output == 'lamp':
                if self.live_keyboard is None:
                    self.live_keyboard = companion_lamp(self.keyboard.path)
                    self.last = None
                target = self.live_keyboard
        frame = render(self.state, self.ambient, self.saturation)
        frame = [frame[i-1] for i in self.order]
        if frame != self.last:
            started = time.monotonic()
            if target:
                target.write(frame)
            if ambient:
                self.next_ambient_write = started + 1 / self.ambient_hz
            self.last = frame
            self.frames += 1

    def flush_ambient(self):
        self.pending_write = None
        try:
            self.output()
        except OSError as exc:
            self.error = str(exc)
            self.task.cancel()

    async def capture_messages(self, stream):
        reason = ''
        async for line in stream:
            message = line.decode(errors='replace').strip()
            if message == 'source-selected':
                self.source_selected = True
            elif message:
                reason = message
        return reason

    async def animate(self):
        messages = None
        try:
            if self.state['mode'] == 'ambient':
                self.proc = await asyncio.create_subprocess_exec(
                    sys.executable, '-m', 'legion_rgb.capture', str(max(self.fps, self.ambient_hz)),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                messages = asyncio.create_task(self.capture_messages(self.proc.stderr))
                tail = b''
                while True:
                    chunk = await self.proc.stdout.read(65536)
                    if not chunk:
                        reason = await messages
                        raise RuntimeError(reason.strip() or 'screen sharing ended')
                    data = tail + chunk
                    count, remainder = divmod(len(data), 72)
                    end = len(data) - remainder
                    tail = data[end:]
                    if not count:
                        continue
                    buf = data[end-72:end]
                    self.capture_frames += count
                    self.last_capture_at = time.monotonic()
                    self.ambient = [buf[i:i+3] for i in range(0, 72, 3)]
                    self.output()
            else:
                while True:
                    await asyncio.sleep(1/self.fps)
                    self.output()
        except (OSError, RuntimeError) as exc:
            self.error = str(exc)
            print(f'Lighting error: {exc}', file=sys.stderr, flush=True)
        finally:
            if self.pending_write:
                self.pending_write.cancel()
                self.pending_write = None
            self.ambient = None
            if self.live_keyboard:
                try:
                    self.live_keyboard.close()
                except OSError as exc:
                    self.error = str(exc)
                finally:
                    self.live_keyboard = None
                    self.last = None
            if self.proc:
                if self.proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        self.proc.terminate()
                    try:
                        await asyncio.wait_for(self.proc.wait(), 2)
                    except TimeoutError:
                        self.proc.kill()
                        await self.proc.wait()
                self.proc = None
            if messages:
                messages.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await messages
            self.source_selected = False

    async def stop(self):
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task
            self.task = None

    async def apply(self, state):
        dynamic = state['enabled'] and state['mode'] in ('ambient', 'wave', 'breathe')
        if self.backend == 'vendor' and state['mode'] in ('wave', 'breathe'):
            dynamic = False
        running = self.task and not self.task.done() and dynamic and state['mode'] == self.state['mode']
        if not running:
            await self.stop()
        self.state = state
        self.error = None
        self.output()
        if dynamic and not running:
            if state['mode'] == 'ambient':
                self.capture_frames = 0
                self.last_capture_at = None
            self.task = asyncio.create_task(self.animate())

    async def client(self, reader, writer):
        try:
            request = json.loads(await asyncio.wait_for(reader.readline(), 3))
            if not isinstance(request, list) or not request:
                raise ValueError('expected a command array')
            async with self.lock:
                if request != ['status']:
                    previous = self.state
                    desired = change(previous, request[0], request[1:])
                    try:
                        await self.apply(desired)
                        tmp = self.statefile.with_suffix('.tmp')
                        tmp.write_text(json.dumps(desired))
                        tmp.replace(self.statefile)
                    except Exception:
                        if self.state is desired:
                            self.last = None
                            await self.apply(previous)
                        raise
                reply = self.status()
        except Exception as exc:
            reply = {'error': str(exc)}
        try:
            writer.write(json.dumps(reply).encode() + b'\n')
            await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()


async def serve(mock):
    os.umask(0o077)
    path = socket_path()
    path.parent.mkdir(mode=0o700, exist_ok=True)
    lock = (path.parent / 'daemon.lock').open('a')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    config = Path(os.environ.get('XDG_CONFIG_HOME', Path.home()/'.config')) / 'legion-rgb/config.toml'
    settings = tomllib.loads(config.read_text()) if config.exists() else {}
    folder = Path(os.environ.get('XDG_STATE_HOME', Path.home()/'.local/state')) / 'legion-rgb'
    folder.mkdir(parents=True, exist_ok=True)
    app = Controller(settings, folder / ('mock.json' if mock else 'state.json'), mock)
    try:
        if app.backend != 'vendor' or app.statefile.exists():
            try:
                await app.apply(app.state)
            except ValueError as exc:
                app.error = str(exc)
        path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(app.client, path=path, limit=8192)
        done = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            asyncio.get_running_loop().add_signal_handler(sig, done.set)
        async with server:
            address = os.environ.get('NOTIFY_SOCKET')
            if address:
                if address.startswith('@'):
                    address = '\0' + address[1:]
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as notify:
                    notify.sendto(b'READY=1', address)
            await done.wait()
    finally:
        await app.stop()
        if app.keyboard:
            app.keyboard.close()
        path.unlink(missing_ok=True)
        lock.close()


def main():
    parser = argparse.ArgumentParser(description='Legion RGB user daemon')
    parser.add_argument('--mock', action='store_true', help='simulate HID output')
    try:
        asyncio.run(serve(parser.parse_args().mock))
    except (ValueError, KeyError, OSError) as exc:
        sys.exit(f'legion-rgbd: {exc}')
