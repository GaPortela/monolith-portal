"""Portal humano privado e proxy do painel sobre socket Unix."""
import fcntl
import http.client
import ipaddress
import json
import os
import socket
import subprocess
from contextlib import ExitStack
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from comum import BASE, Handler, UnixHTTP, locked, private_dir

PUBLIC = Path(__file__).resolve().parent / 'public'
ASSETS = {'/': ('index.html', 'text/html; charset=utf-8'),
          '/portal.css': ('portal.css', 'text/css; charset=utf-8'),
          '/portal.js': ('portal.js', 'text/javascript; charset=utf-8')}
CONTROL_READS = ('/api/apps', BASE + 'status')
CONTROL_WRITES = (BASE + 'start', BASE + 'stop')
MONITORING = (
    {'id': 'grafana', 'nome': 'Grafana', 'descricao': 'Painéis e alertas.',
     'porta': 3000, 'abertura': '/', 'sonda': '/api/health', 'pode_desligar': False},
    {'id': 'prometheus', 'nome': 'Prometheus', 'descricao': 'Coleta e consulta de métricas.',
     'porta': 9090, 'abertura': '/', 'sonda': '/-/ready', 'pode_desligar': False},
    {'id': 'node-exporter', 'nome': 'Node Exporter', 'descricao': 'Métricas do host Monolith.',
     'porta': 9100, 'abertura': '/metrics', 'sonda': '/', 'pode_desligar': False},
)
STOP_ENABLED = {
    'dividas': True,
    **{app['id']: app['pode_desligar'] for app in MONITORING},
}
ASSETS.update({
    f'/logos/{app_id}.png': (f'logos/{app_id}.png', 'image/png')
    for app_id in STOP_ENABLED
})


def monitoring_status(app, host):
    conn = HTTPConnection('127.0.0.1', app['porta'], timeout=1)
    try:
        conn.request('GET', app['sonda'])
        healthy = conn.getresponse().status == 200
    except (OSError, http.client.HTTPException):
        healthy = False
    finally:
        conn.close()
    return {
        'id': app['id'], 'nome': app['nome'], 'descricao': app['descricao'],
        'url': f"http://{host}:{app['porta']}{app['abertura']}",
        'pode_desligar': app['pode_desligar'], 'estado': 'saudavel' if healthy else 'falha',
    }


def identity(address):
    ip, port = address
    try:
        result = subprocess.run(['/usr/bin/tailscale', 'whois', '--json', '--proto=tcp', f'{ip}:{port}'],
                                check=True, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=2)
        return json.loads(result.stdout)['UserProfile']['LoginName']
    except (subprocess.SubprocessError, OSError, KeyError, ValueError, TypeError):
        return None


class PortalHandler(Handler):
    def permitted(self):
        if self.headers.get_all('Host', []) != [self.server.host]:
            return False
        login = self.server.identify(self.client_address)
        return isinstance(login, str) and login.casefold() == self.server.login.casefold()

    def control(self):
        conn = UnixHTTP(self.server.runtime / 'controle.sock', 10)
        try:
            conn.request(self.command, self.path, headers={'X-Portal': '1'})
            res = conn.getresponse()
            payload = res.read(8192)
            if self.path == '/api/apps' and res.status == 200:
                payload = json.loads(payload)
                for app in payload:
                    app['pode_desligar'] = STOP_ENABLED.get(app['id'], False)
            return self.reply(res.status, payload)
        except (OSError, http.client.HTTPException, ValueError):
            return self.reply(503, {'erro': 'Controlador indisponível.'})
        finally:
            conn.close()

    def unavailable(self):
        if self.command == 'GET' and self.path.partition('?')[0] == '/dividas/':
            return self.reply(503, (PUBLIC / 'indisponivel.html').read_bytes(), 'text/html; charset=utf-8')
        return self.reply(503, {'erro': 'Painel indisponível. Abra o portal para ligar.', 'portal': '/'})

    def proxy(self):
        length = 0
        # Só os cabeçalhos necessários ao contrato do painel são reconstruídos.
        headers = {'Tailscale-User-Login': self.server.login}
        if self.command == 'POST':
            if (self.headers.get_all('X-Painel', []) != ['1']
                    or self.headers.get_content_type() != 'application/json'):
                return self.reply(415, {'erro': 'Gravação exige requisição JSON do painel.'})
            lengths = self.headers.get_all('Content-Length', [])
            if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdecimal():
                return self.reply(400, {'erro': 'Tamanho inválido.'})
            if len(lengths[0]) > 6 or not 0 < int(lengths[0]) <= 96000:
                return self.reply(413, {'erro': 'Tamanho inválido.'})
            length = int(lengths[0])
            headers.update({'Content-Type': 'application/json', 'X-Painel': '1'})

        target = self.path[len('/dividas'):]
        with ExitStack() as active:
            try:
                with locked(self.server.runtime / 'admissao.lock', fcntl.LOCK_SH):
                    active.enter_context(locked(self.server.runtime / 'atividade.lock', fcntl.LOCK_SH, wait=True))
            except BlockingIOError:
                return self.reply(503, {'erro': 'O serviço está mudando de estado. Consulte o portal.'})
            except OSError:
                return self.reply(503, {'erro': 'Controle de atividade indisponível.'})
            body = self.rfile.read(length) if length else None
            if length and len(body) != length:
                return self.reply(400, {'erro': 'Requisição incompleta.'})
            conn = UnixHTTP(self.server.backend, 10)
            try:
                conn.request(self.command, target, body=body, headers=headers)
                # Uma gravação admitida mantém a trava até o backend concluir a resposta.
                if self.command == 'POST':
                    conn.sock.settimeout(None)
                res = conn.getresponse()
                payload = res.read()
            except (OSError, http.client.HTTPException):
                if self.command == 'POST':
                    return self.reply(503, {'erro': 'Resposta indisponível. Confira os lançamentos antes de repetir.'})
                return self.unavailable()
            finally:
                conn.close()
            return self.reply(res.status, payload, res.getheader('Content-Type', 'application/octet-stream'))

    def dispatch(self):
        if not self.permitted():
            return self.reply(403, {'erro': 'Acesso privado.'})
        if 'Transfer-Encoding' in self.headers:
            return self.reply(400, {'erro': 'Formato de requisição inválido.'})
        if self.command == 'POST' and self.headers.get_all('Origin', []) not in ([], ['http://' + self.server.host]):
            return self.reply(403, {'erro': 'Origem inválida.'})
        if self.command == 'GET' and self.path in ASSETS:
            name, mime = ASSETS[self.path]
            return self.reply(200, (PUBLIC / name).read_bytes(), mime)
        path, separator, query = self.path.partition('?')
        if self.command == 'GET' and path == '/dividas':
            return self.reply(308, b'', headers=[('Location', '/dividas/' + separator + query)])
        if self.path.startswith('/dividas/'):
            return self.proxy()
        if self.command == 'GET' and self.path == '/api/monitoramento':
            host = self.server.host.rsplit(':', 1)[0]
            return self.reply(200, [monitoring_status(app, host) for app in MONITORING])
        if self.command == 'GET' and self.path in CONTROL_READS:
            return self.control()
        prefix = '/api/apps/'
        if self.command == 'POST' and self.path.startswith(prefix) and self.path.endswith('/stop'):
            app_id = self.path[len(prefix):-len('/stop')]
            if STOP_ENABLED.get(app_id) is False:
                return self.reply(403, {'erro': 'O desligamento deste serviço está desabilitado.'})
        if self.command == 'POST' and self.path in CONTROL_WRITES:
            if not self.empty_action():
                return self.reply(400, {'erro': 'A ação exige X-Portal e corpo vazio.'})
            return self.control()
        self.reply(404, {'erro': 'Recurso desconhecido.'})

    do_GET = dispatch
    do_POST = dispatch


class TailnetServer(ThreadingHTTPServer):
    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b'tailscale0\0')
        super().server_bind()


def configure(server, runtime, socket_dir, login, host, identify=identity):
    server.runtime = runtime
    server.backend = socket_dir / 'painel.sock'
    server.login = login
    server.host = host
    server.identify = identify


def main():
    os.umask(0o077)
    runtime = private_dir('PORTAL_RUNTIME_DIR')
    socket_dir = private_dir('DIVIDAS_SOCKET_DIR')
    ip = ipaddress.IPv4Address(os.environ['PORTAL_TAILSCALE_IP'])
    login = os.environ['DIVIDAS_TAILSCALE_LOGIN']
    if ip not in ipaddress.IPv4Network('100.64.0.0/10') or not login.strip() or not login.isascii() or not login.isprintable():
        raise SystemExit('Informe um IPv4 Tailscale e login válidos.')
    with TailnetServer((str(ip), 8766), PortalHandler) as server:
        configure(server, runtime, socket_dir, login, f'{ip}:8766')
        server.serve_forever()


if __name__ == '__main__':
    main()
