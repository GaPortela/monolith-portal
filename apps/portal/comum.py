"""Transporte privado e respostas HTTP do portal."""
import fcntl
import http.client
import json
import os
import socket
import stat
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path

BASE = '/api/apps/dividas/'
INFO = {'id': 'dividas', 'nome': 'Dívidas', 'descricao': 'Consulte os saldos e registre lançamentos.', 'url': '/dividas/'}


def private_dir(name):
    path = Path(os.environ[name])
    info = path.lstat()
    if not (path.is_absolute() and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == 0o700):
        raise ValueError(f'{name} exige um diretório absoluto próprio com modo 0700.')
    return path


@contextmanager
def locked(path, mode, *, wait=False):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, mode if wait else mode | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__('localhost', timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(str(self.path))


class Handler(BaseHTTPRequestHandler):
    server_version = 'Monolith'
    sys_version = ''

    def setup(self):
        super().setup()
        self.connection.settimeout(12)

    def log_message(self, *_args):
        pass

    def reply(self, code, body, mime='application/json; charset=utf-8', headers=()):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def empty_action(self):
        return (self.headers.get_all('X-Portal', []) == ['1']
                and self.headers.get_all('Content-Length', []) in ([], ['0'])
                and 'Transfer-Encoding' not in self.headers)
