"""Servidor privado do painel para a rede Tailscale."""
import argparse
import fcntl
import ipaddress
import json
import os
import signal
import socket
import stat
import subprocess
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import ThreadingUnixStreamServer
from urllib.parse import urlsplit

from ledger import DEFAULT_DATA, Conflict, empty, read, save_item, totals, transaction, write

PUBLIC = Path(__file__).resolve().parent / 'public'
ASSETS = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/app.js': ('app.js', 'text/javascript; charset=utf-8'),
          '/style.css': ('style.css', 'text/css; charset=utf-8')}


def snapshot(state):
    return {'revisao': state['revisao'], 'totais': totals(state['lancamentos']),
            'lancamentos': state['lancamentos']}


class Handler(BaseHTTPRequestHandler):
    server_version = 'Painel'
    sys_version = ''

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def log_message(self, fmt, *args):
        pass  # Não registrar URL, dados ou identidade do usuário.

    def reply(self, code, data, mime='application/json; charset=utf-8'):
        body = data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', mime)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('X-Frame-Options', 'DENY')
        self.send_header('Referrer-Policy', 'no-referrer')
        self.send_header('Content-Security-Policy', "default-src 'self'; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        expected = self.server.login
        if expected:
            supplied = self.headers.get_all('Tailscale-User-Login', [])
            ok = len(supplied) == 1 and supplied[0].casefold() == expected.casefold()
        else:
            ok = self.headers.get('Host', '').split(':')[0] in ('127.0.0.1', 'localhost')
        return self.authorize(ok)

    def authorize(self, allowed):
        if not allowed:
            self.reply(403, {'erro': 'Acesso privado.'})
        return allowed

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == '/healthz':
            return self.reply(200, {'ok': True})
        if not self.allowed():
            return
        if path == '/api/painel':
            try:
                return self.reply(200, snapshot(read(self.server.data)))
            except (OSError, ValueError, KeyError, TypeError):
                return self.reply(503, {'erro': 'Falha ao ler os dados.'})
        if path in ASSETS:
            name, mime = ASSETS[path]
            return self.reply(200, (PUBLIC / name).read_bytes(), mime)
        self.reply(404, {'erro': 'Recurso desconhecido.'})

    def do_POST(self):
        if not self.allowed():
            return
        if self.path != '/api/lancamentos':
            return self.reply(404, {'erro': 'Recurso desconhecido.'})
        if (self.headers.get_content_type() != 'application/json' or
                self.headers.get('X-Painel') != '1'):
            return self.reply(415, {'erro': 'Requisição inválida.'})
        try:
            length = int(self.headers.get('Content-Length', ''))
            if not 0 < length <= 96_000:
                return self.reply(413, {'erro': 'Tamanho inválido.'})
            req = json.loads(self.rfile.read(length))
            if not isinstance(req, dict) or req.get('acao') not in ('criar', 'corrigir'):
                raise ValueError('Operação inválida.')
            state = save_item(self.server.data, req['lancamento'], req['revisao'], req['acao'] == 'criar')
        except Conflict as exc:
            return self.reply(409, {'erro': str(exc)})
        except (KeyError, TypeError, ValueError):
            return self.reply(400, {'erro': 'Confira os campos, o valor, a descrição única da dívida e o vínculo.'})
        except OSError:
            return self.reply(503, {'erro': 'Falha ao gravar. Confira os dados e tente novamente.'})
        self.reply(200, snapshot(state))


class ForwardedHandler(Handler):
    """Consulta no daemon do Tailscale a identidade da conexão TCP."""

    def allowed(self):
        hosts = self.headers.get_all('Host', [])
        if len(hosts) != 1 or hosts[0].casefold() not in self.server.forward_hosts:
            return self.authorize(False)

        ip, port = self.client_address
        try:
            whois = subprocess.run(
                ['/usr/bin/tailscale', 'whois', '--json', '--proto=tcp', f'{ip}:{port}'],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2,
            )
            login = (json.loads(whois.stdout).get('UserProfile') or {}).get('LoginName')
        except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
            return self.authorize(False)

        return self.authorize(isinstance(login, str) and login.casefold() == self.server.login.casefold())


class DirectTailnetHandler(ForwardedHandler):
    def reply(self, code, data, mime='application/json; charset=utf-8'):
        if code == 200 and self.command == 'GET' and urlsplit(self.path).path == '/':
            try:
                self.server.verification.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                pass
        super().reply(code, data, mime)


class DirectTailnetServer(ThreadingHTTPServer):
    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b'tailscale0\0')
        super().server_bind()


@contextmanager
def private_socket(path, handler):
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        directory = os.fstat(fd)
        if directory.st_uid != os.getuid() or directory.st_mode & 0o077:
            raise OSError('O socket exige um diretório privado da conta do painel.')
        # Serializa o reaproveitamento do socket após uma parada abrupta.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            existing = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(existing.st_mode):
                raise OSError('O caminho configurado já existe e não é um socket.')
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise OSError('Já existe um painel ouvindo no socket configurado.')
        with ThreadingUnixStreamServer(str(path), handler) as server:
            try:
                yield server
            finally:
                path.unlink(missing_ok=True)
    finally:
        os.close(fd)


def terminate(signum, frame):
    raise SystemExit(0)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--data', type=Path, default=DEFAULT_DATA)
    listen = cli.add_mutually_exclusive_group()
    listen.add_argument('--port', type=int, help='Porta de teste em loopback (padrão: 8765).')
    listen.add_argument('--socket', type=Path, help='Socket Unix em diretório privado.')
    listen.add_argument('--forward-port', type=int, help='Porta de loopback para o Serve em modo TCP.')
    listen.add_argument('--direct-ip', type=ipaddress.IPv4Address, help='IPv4 local da interface Tailscale.')
    cli.add_argument('--verification-file', type=Path, help='Registro local do primeiro acesso autorizado.')
    cli.add_argument('--forward-hosts', help='Endereços HTTP aceitos na rota TCP, separados por espaço.')
    group = cli.add_mutually_exclusive_group(required=True)
    group.add_argument('--tailscale-login', help='Login da única pessoa autorizada pelo Tailscale Serve.')
    group.add_argument('--local-test', action='store_true', help='Teste em loopback, com um arquivo de dados separado.')
    args = cli.parse_args()
    os.umask(0o077)
    if args.local_test and args.data.resolve() == DEFAULT_DATA.resolve():
        cli.error('Indique --data com um caminho separado para testes.')
    if not args.local_test and not (args.tailscale_login or '').strip():
        cli.error('Informe um login Tailscale.')
    if args.forward_port is not None and (args.local_test or not args.forward_hosts):
        cli.error('A rota TCP exige login Tailscale e endereços HTTP explícitos.')
    if args.direct_ip is not None and (args.local_test or
            args.direct_ip not in ipaddress.IPv4Network('100.64.0.0/10') or not args.verification_file):
        cli.error('A rota direta exige endereço Tailscale, login e arquivo local de verificação.')
    if args.local_test:
        with transaction(args.data):
            if not args.data.exists():
                write(args.data, empty())
    try:
        snapshot(read(args.data))
    except (OSError, ValueError, KeyError):
        sys.exit('Arquivo de dados indisponível ou inválido.')
    if args.direct_ip is not None:
        server_class = DirectTailnetServer
        address = (str(args.direct_ip), 8766)
        handler = DirectTailnetHandler
    elif args.socket:
        signal.signal(signal.SIGTERM, terminate)
        server_class = private_socket
        address = args.socket
        handler = Handler
    else:
        server_class = ThreadingHTTPServer
        port = args.forward_port if args.forward_port is not None else args.port
        address = ('127.0.0.1', 8765 if port is None else port)
        handler = ForwardedHandler if args.forward_port is not None else Handler
    with server_class(address, handler) as server:
        server.login = args.tailscale_login
        server.data = args.data
        if args.direct_ip is not None:
            server.forward_hosts = {f'{address[0]}:{address[1]}'}
            server.verification = args.verification_file
        elif args.forward_port is not None:
            server.forward_hosts = set(args.forward_hosts.casefold().split())
        if args.socket or args.direct_ip is not None:
            print('Servidor do painel pronto.', flush=True)
        else:
            print(f'Painel em 127.0.0.1:{server.server_port}', flush=True)
        server.serve_forever()


if __name__ == '__main__':
    main()
