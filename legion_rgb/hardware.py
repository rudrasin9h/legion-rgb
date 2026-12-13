"""Linux hidraw transport for the two known ITE 8258 report layouts."""
import fcntl
import os
from pathlib import Path
import struct
import time

HID_ID = '0003:0000048D:0000C195'
SYSFS = Path('/sys/class/hidraw')


def feature_layout(data):
    """Collect feature sizes per application page and report ID (HID short items)."""
    page = size = count = report = usage = 0
    collections, globals_stack, bits = [], [], {}
    pos = 0
    while pos < len(data):
        tag = data[pos]
        pos += 1
        if tag == 0xfe:
            pos += data[pos] + 2
            continue
        length = (0, 1, 2, 4)[tag & 3]
        value = int.from_bytes(data[pos:pos + length], 'little')
        pos += length
        kind = tag & 0xfc
        if kind == 0x04:
            page = value
        elif kind == 0x08:
            usage = value
        elif kind == 0xa0:
            collections.append((page, usage))
        elif kind == 0xc0:
            collections.pop()
        elif kind == 0xa4:
            globals_stack.append((page, size, count, report))
        elif kind == 0xb4:
            page, size, count, report = globals_stack.pop()
        elif kind == 0x74:
            size = value
        elif kind == 0x94:
            count = value
        elif kind == 0x84:
            report = value
        elif kind == 0xb0 and collections:
            key = (*collections[0], report)
            bits[key] = bits.get(key, 0) + size * count
    return {key: (n + 7) // 8 for key, n in bits.items()}


def classify(descriptor):
    layout = feature_layout(descriptor)
    if all(layout.get((0x59, 1, i)) == n
           for i, n in [(1, 22), (2, 2), (3, 28), (4, 50), (6, 1)]):
        return 'lamp'
    if layout.get((0xff89, 7, 7)) == 959:
        return 'vendor'
    return 'unknown'


def devices():
    found = []
    for node in sorted(SYSFS.glob('hidraw*')):
        device = node / 'device'
        try:
            if f'HID_ID={HID_ID}' in (device / 'uevent').read_text().splitlines():
                descriptor = (device / 'report_descriptor').read_bytes()
                found.append((str(Path('/dev') / node.name), classify(descriptor)))
        except FileNotFoundError:
            continue
    return found


def feature(fd, packet, get=False):
    buf = bytearray(packet)
    command = (3 << 30) | (len(buf) << 16) | (ord('H') << 8) | (7 if get else 6)
    if fcntl.ioctl(fd, command, buf) != len(buf):
        raise OSError('short HID feature report')
    return buf


class Keyboard:
    def __init__(self, path, backend):
        self.path, self.backend = path, backend
        self.order = list(range(24))
        self.fd = os.open(path, os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW)
        try:
            info = bytearray(8)
            fcntl.ioctl(self.fd, 0x80084803, info)
            if struct.unpack('IHH', info) != (3, 0x048d, 0xc195):
                raise OSError('hidraw identity changed')
            size = bytearray(4)
            fcntl.ioctl(self.fd, 0x80044801, size)  # HIDIOCGRDESCSIZE
            length, = struct.unpack('I', size)
            if not 0 < length < 4096:
                raise OSError(f'unsupported HID report descriptor length {length}')
            descriptor = size + bytes(4096)
            fcntl.ioctl(self.fd, 0x90044802, descriptor)
            if classify(descriptor[4:4+length]) != backend:
                raise OSError('interface descriptor changed')
            if backend == 'lamp':
                self.discover_lamps()
        except BaseException:
            os.close(self.fd)
            raise

    def discover_lamps(self):
        attrs = feature(self.fd, bytes([1]) + bytes(22), True)
        if int.from_bytes(attrs[1:3], 'little') != 24:
            raise OSError('expected 24 lamps')
        time.sleep(.015)
        positions = []
        self.intensity = {}
        for lamp in range(24):
            feature(self.fd, struct.pack('<BH', 2, lamp))
            time.sleep(.005)
            reply = feature(self.fd, bytes([3]) + bytes(28), True)
            index, x = struct.unpack_from('<HI', reply, 1)
            if index != lamp:
                raise OSError('unexpected lamp attributes')
            self.intensity[index] = reply[26]  # IntensityLevelCount after R/G/B levels
            positions.append((x, index))
            time.sleep(.005)
        self.order = [index for _, index in sorted(positions)]
        feature(self.fd, b'\x06\x01')
        time.sleep(.020)
        feature(self.fd, b'\x06\x00')
        time.sleep(.020)

    def write(self, colors, mode="static", level=9):
        if self.backend == 'vendor':
            for command, payload in vendor_frame(colors, mode, level):
                packet = struct.pack('<BBH', 7, command, len(payload)) + payload
                feature(self.fd, packet.ljust(960, b'\0'))
                time.sleep(.01)
            return
        for start in range(0, 24, 8):
            packet = struct.pack('<BBB8H', 4, 8, int(start == 16), *self.order[start:start+8])
            for offset, rgb in enumerate(colors[start:start+8], start):
                packet += bytes((*rgb, self.intensity[self.order[offset]]))
            feature(self.fd, packet)
            time.sleep(.005)

    def close(self):
        try:
            if self.backend == 'lamp':
                feature(self.fd, b'\x06\x01')
        finally:
            os.close(self.fd)


def vendor_frame(colors, mode="static", level=9):
    """Program profile 1 once per change. Effect types use Spectrum numbering."""
    groups = {}
    for zone, color in enumerate(colors, 1):
        groups.setdefault(tuple(color), []).append(zone)
    payload = bytearray((1, 1, 1))
    enabled = any(any(rgb) for rgb in groups)
    if mode == 'wave' and level > 0:
        # One rainbow effect covers all 24 zone IDs. The firmware generates colors.
        payload.extend(bytes.fromhex('01 06 01 02 02 02 03 00 04 03 05 00 06 00 00 18'))
        payload.extend(struct.pack('<24H', *range(1, 25)))
        enabled = True
    elif enabled and level > 0:
        effect = 4 if mode == 'breathe' else 11
        for i, (rgb, zones) in enumerate(groups.items(), 1):
            payload.append(i)
            payload.extend((6, 1, effect, 2, 2, 3, 0, 4, 0, 5, 2, 6, 0, 1))
            payload.extend((*rgb, len(zones)))
            payload.extend(struct.pack(f'<{len(zones)}H', *zones))
    yield 0xc8, b'\x01'
    yield 0xcb, payload
    if enabled and level > 0:
        yield 0xce, bytes([level])


def connect(config):
    backend, path = config.get('backend', 'auto'), config.get('device')
    errors = []
    for node, kind in sorted(devices(), key=lambda pair: pair[1] != 'lamp'):
        if kind == 'unknown' or backend not in ('auto', kind) or (path and path != node):
            continue
        try:
            return Keyboard(node, kind)
        except OSError as exc:
            errors.append(f'{node}: {exc}')
    raise OSError('; '.join(errors) or 'no compatible keyboard interface found')

def companion_lamp(vendor_path):
    """Find the LampArray interface under the same physical USB device."""
    def usb_parent(path):
        return (SYSFS / Path(path).name / 'device').resolve(strict=True).parent.parent

    parent = usb_parent(vendor_path)
    for path, backend in devices():
        if backend == 'lamp' and usb_parent(path) == parent:
            return Keyboard(path, backend)
    raise OSError(f'No LampArray interface on the keyboard at {vendor_path}')
