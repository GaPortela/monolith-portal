"""Controlador local do serviço Compose previamente provisionado."""
import fcntl
import http.client
import json
import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from socketserver import ThreadingUnixStreamServer

from comum import BASE, INFO, Handler, UnixHTTP, locked, private_dir

COMPOSE_FILE = Path(__file__).resolve().parent.parent / 'dividas' / 'compose.yml'
TIMEOUT = 45
log = logging.getLogger('controlador')


class Failure(Exception):
    """Erro de operação publicável, sem dados de configuração."""


class Compose:
    def __init__(self, socket_dir):
        self.socket = socket_dir / 'painel.sock'
        self.project = 'monolith-dividas'
        self.env = {'PATH': '/usr/bin:/bin', 'HOME': os.environ['HOME']}
        for key in ('DIVIDAS_DATA_DIR', 'DIVIDAS_SOCKET_DIR', 'DIVIDAS_TAILSCALE_LOGIN',
                    'DIVIDAS_UID', 'DIVIDAS_GID'):
            if key in os.environ:
                self.env[key] = os.environ[key]

    def command(self, args, timeout):
        cmd = ['/usr/bin/docker', '--host', 'unix:///var/run/docker.sock', 'compose', '--env-file', '/dev/null', '-p',
               self.project, '-f', str(COMPOSE_FILE), *args, 'dividas']
        try:
            return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, env=self.env, check=True,
                                  timeout=timeout).stdout
        except (subprocess.SubprocessError, OSError):
            raise Failure('O executor Compose não confirmou a operação.') from None

    def state(self):
        raw = self.command(['ps', '--all', '--format', 'json'], timeout=5).strip()
        try:
            record = json.loads(raw) if raw else []
            if isinstance(record, list):
                record = record[0] if len(record) == 1 else {}
            if record.get('Service') == 'dividas':
                state = record.get('State')
                if state in ('created', 'exited'):
                    return 'parado'
                if state == 'running':
                    return 'ligado'
        except (ValueError, AttributeError):
            pass
        raise Failure('Confirme se o contêiner foi provisionado e está disponível no Compose.')

    def ready(self):
        conn = UnixHTTP(self.socket, 1)
        try:
            conn.request('GET', '/healthz')
            res = conn.getresponse()
            return res.status == 200 and json.loads(res.read(256)) == {'ok': True}
        except (OSError, http.client.HTTPException, ValueError):
            return False
        finally:
            conn.close()

    def start(self):
        self.command(['start'], timeout=15)

    def stop(self):
        self.command(['stop'], timeout=60)


class Controller:
    def __init__(self, executor, activity, timeout=TIMEOUT):
        self.executor = executor
        self.activity = activity
        self.timeout = timeout
        self.mutex = threading.Lock()
        self.transition = None
        self.failed = None

    def observe(self):
        if self.transition:
            return {'estado': self.transition, 'mensagem': ''}
        try:
            stopped = self.executor.state() == 'parado'
            ready = not stopped and self.executor.ready()
            if self.failed:
                action, message = self.failed
                recovered = ready if action == 'start' else stopped
                if not recovered:
                    raise Failure(message)
                self.failed = None
            if stopped:
                return {'estado': 'parado', 'mensagem': ''}
            if not ready:
                raise Failure('O serviço está ligado e ainda não responde ao teste de prontidão.')
            try:
                with locked(self.activity, fcntl.LOCK_EX):
                    return {'estado': 'saudavel', 'mensagem': ''}
            except BlockingIOError:
                return {'estado': 'em_uso', 'mensagem': ''}
        except (Failure, OSError) as error:
            return {'estado': 'falha', 'mensagem': str(error) if isinstance(error, Failure)
                    else 'Não foi possível verificar a atividade.'}

    def status(self):
        with self.mutex:
            return self.observe()

    def request(self, action):
        phase = {'start': 'iniciando', 'stop': 'parando'}[action]
        with self.mutex:
            if self.transition:
                return (202 if self.transition == phase else 409), self.observe()
            self.failed = None
            current = self.observe()
            if ((action == 'start' and current['estado'] in ('saudavel', 'em_uso'))
                    or (action == 'stop' and current['estado'] == 'parado')):
                return 200, current
            self.transition = phase
            threading.Thread(target=self.run, args=(action,), daemon=False).start()
            return 202, self.observe()

    def run(self, action):
        started = time.monotonic()
        failed = None
        try:
            if action == 'start':
                if self.executor.state() == 'parado':
                    self.executor.start()
                while not self.executor.ready():
                    if time.monotonic() - started >= self.timeout:
                        raise Failure('Tempo de inicialização esgotado. Verifique o serviço e tente novamente.')
                    time.sleep(0.2)
            else:
                # Bloqueia novas admissões enquanto as requisições anteriores terminam.
                with locked(self.activity.with_name('admissao.lock'), fcntl.LOCK_EX, wait=True):
                    self.drain_and_stop(started)
        except (Failure, OSError) as error:
            failed = str(error) if isinstance(error, Failure) else 'Não foi possível proteger as requisições em curso.'
        finally:
            log.info('origem=controle_local app=dividas acao=%s resultado=%s duracao_ms=%.0f',
                     action, 'falha' if failed else 'concluido', (time.monotonic() - started) * 1000)
            with self.mutex:
                self.failed = (action, failed) if failed else None
                self.transition = None

    def drain_and_stop(self, started):
        # O gateway segura uma trava compartilhada durante cada ida ao painel.
        while True:
            try:
                with locked(self.activity, fcntl.LOCK_EX):
                    if self.executor.state() != 'parado':
                        self.executor.stop()
                    if self.executor.state() != 'parado':
                        raise Failure('A parada não foi confirmada pelo Compose.')
                    return
            except BlockingIOError:
                if time.monotonic() - started >= self.timeout:
                    raise Failure('Há uma requisição em curso. O serviço continua ligado.')
                time.sleep(0.1)


class ControlHandler(Handler):
    def do_GET(self):
        if self.path == '/api/apps':
            return self.reply(200, [{**INFO, **self.server.control.status()}])
        if self.path == BASE + 'status':
            return self.reply(200, self.server.control.status())
        self.reply(404, {'erro': 'Rota desconhecida.'})

    def do_POST(self):
        if self.path not in (BASE + 'start', BASE + 'stop'):
            return self.reply(404, {'erro': 'Ação desconhecida.'})
        if not self.empty_action():
            return self.reply(400, {'erro': 'A ação exige X-Portal e corpo vazio.'})
        self.reply(*self.server.control.request(self.path.rsplit('/', 1)[1]))


def main():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(message)s')
    runtime = private_dir('PORTAL_RUNTIME_DIR')
    executor = Compose(private_dir('DIVIDAS_SOCKET_DIR'))
    if not Path(os.environ['DIVIDAS_DATA_DIR']).is_absolute() or not os.environ['DIVIDAS_TAILSCALE_LOGIN'].strip():
        raise SystemExit('Informe a configuração privada do serviço.')
    address = runtime / 'controle.sock'
    with locked(runtime / 'controlador.lock', fcntl.LOCK_EX):
        if address.is_socket():
            address.unlink()
        with ThreadingUnixStreamServer(str(address), ControlHandler) as server:
            server.control = Controller(executor, runtime / 'atividade.lock')
            try:
                server.serve_forever()
            finally:
                address.unlink(missing_ok=True)


if __name__ == '__main__':
    main()
