import argparse
import json
import os
from pathlib import Path
import socket
import sys

from .hardware import devices


def socket_path():
    return Path(os.environ['XDG_RUNTIME_DIR']) / 'legion-rgb' / 'control.sock'


def call(*args):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(str(socket_path()))
        sock.sendall(json.dumps(args).encode() + b'\n')
        with sock.makefile('rb') as stream:
            reply = json.loads(stream.readline(65536))
    if 'error' in reply and 'mode' not in reply:
        raise ValueError(reply['error'])
    return reply


def main():
    parser = argparse.ArgumentParser(description='Control Legion keyboard lighting')
    sub = parser.add_subparsers(dest='command', required=True)
    for name in ('status', 'devices', 'off', 'restore', 'ambient'):
        sub.add_parser(name)
    sub.add_parser('static').add_argument('color', metavar='RRGGBB')
    zone = sub.add_parser('zone')
    zone.add_argument('number', type=int)
    zone.add_argument('color')
    sub.add_parser('zones').add_argument('colors', nargs=24)
    sub.add_parser('brightness').add_argument('percent', type=int)
    sub.add_parser('effect').add_argument('name', choices=['wave', 'breathe'])
    values = vars(parser.parse_args())
    command = values.pop('command')
    args = values.pop('colors', list(values.values()))
    try:
        result = devices() if command == 'devices' else call(command, *args)
        print(json.dumps(result, indent=2))
    except (OSError, KeyError, ValueError) as exc:
        sys.exit(f'legion-rgbctl: {exc}')
