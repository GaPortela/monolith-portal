"""Testes locais; o executor simulado nunca chama Docker ou Tailscale."""
import fcntl
import http.client
import json
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from http.server import ThreadingHTTPServer
from pathlib import Path
from socketserver import ThreadingUnixStreamServer
from unittest.mock import call, patch

from comum import BASE, Handler, locked
from controlador import Compose, Controller, ControlHandler, Failure
from portal import PortalHandler, TailnetServer, configure, identity


class Executor:
    def __init__(self):
        self.running = False
        self.healthy = threading.Event()
        self.starts = self.stops = 0

    def state(self):
        return 'ligado' if self.running else 'parado'

    def ready(self):
        return self.running and self.healthy.is_set()

    def start(self):
        self.starts += 1
        self.running = True

    def stop(self):
        self.stops += 1
        self.running = False


class Backend(Handler):
    def respond(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        self.server.seen.append((self.command, self.path, self.headers, body))
        self.server.received.set()
        if self.command == 'POST':
            self.server.release.wait(4)
        self.reply(200, {'ok': True})

    do_GET = respond
    do_POST = respond


def wait_state(controller, *states):
    until = time.monotonic() + 3
    while time.monotonic() < until:
        status = controller.status()
        if status['estado'] in states:
            return status
        time.sleep(.02)
    raise AssertionError(f'Estado esperado {states}, observado {status}')


class ControllerTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.activity = Path(tmp) / 'atividade.lock'
        self.exe = Executor()
        self.ctrl = Controller(self.exe, self.activity, timeout=.27)

    def test_single_start_concurrency_then_open_healthy(self):
        with ThreadPoolExecutor(8) as threads:
            answers = list(threads.map(self.ctrl.request, ['start'] * 8))
        self.assertTrue(all(r == (202, {'estado':'iniciando', 'mensagem':''}) for r in answers))
        self.assertEqual(409, self.ctrl.request('stop')[0])
        self.exe.healthy.set()
        wait_state(self.ctrl, 'saudavel')
        self.assertEqual(200, self.ctrl.request('start')[0])
        self.assertEqual(1, self.exe.starts)

    def test_timeout_late_readiness_then_idempotent_stop(self):
        self.ctrl.request('start')
        self.assertIn('Tempo', wait_state(self.ctrl, 'falha')['mensagem'])
        self.exe.healthy.set()
        wait_state(self.ctrl, 'saudavel')
        self.ctrl.request('stop')
        wait_state(self.ctrl, 'parado')
        self.assertEqual(200, self.ctrl.request('stop')[0])
        self.assertEqual(1, self.exe.stops)

    def test_timeout_with_active_request_preserves_backend_and_allows_retry(self):
        self.exe.running = True
        self.exe.healthy.set()
        with locked(self.activity, fcntl.LOCK_SH):
            self.assertEqual('em_uso', self.ctrl.status()['estado'])
            self.ctrl.request('stop')
            self.assertIn('requisição', wait_state(self.ctrl, 'falha')['mensagem'])
            self.assertEqual(0, self.exe.stops)
        self.ctrl.request('stop')
        wait_state(self.ctrl, 'parado')
        self.assertEqual(1, self.exe.stops)

    def test_docker_failure_and_restart(self):
        with patch.object(self.exe, 'state', side_effect=Failure('Executor indisponível.')):
            self.assertEqual('falha', self.ctrl.status()['estado'])
            self.ctrl.request('stop')
            self.assertIn('Executor', wait_state(self.ctrl, 'falha')['mensagem'])
            self.assertEqual(0, self.exe.stops)
        self.exe.running = True
        self.exe.healthy.set()
        self.assertEqual('saudavel', Controller(self.exe, self.activity).status()['estado'])

    def test_production_executor_has_fixed_arguments(self):
        exe = Compose(self.activity.parent)
        with patch('controlador.subprocess.run') as run:
            run.return_value.stdout = b'[{"Service":"dividas","State":"created"}]'
            self.assertEqual('parado', exe.state())
            exe.start()
            exe.stop()
            commands = [call.args[0] for call in run.call_args_list]
        for cmd in commands:
            self.assertEqual(cmd[:8], ['/usr/bin/docker','--host','unix:///var/run/docker.sock',
                                      'compose','--env-file','/dev/null','-p','monolith-dividas'])
            self.assertTrue(cmd[9].endswith('/apps/dividas/compose.yml'))
        self.assertEqual([c[10:] for c in commands],
                         [['ps','--all','--format','json','dividas'], ['start','dividas'], ['stop','dividas']])

    def test_whois_uses_connected_ip_and_port_and_fails_closed(self):
        address = ('100.64.0.23', 43210)
        with patch('portal.subprocess.run') as run:
            run.return_value.stdout = b'{"UserProfile":{"LoginName":"exemplo"}}'
            self.assertEqual('exemplo', identity(address))
            self.assertEqual(run.call_args.args[0][-1], '100.64.0.23:43210')
            run.side_effect = subprocess.TimeoutExpired('tailscale', 2)
            self.assertIsNone(identity(address))

    def test_bind_requires_tailscale_device(self):
        with patch('portal.ThreadingHTTPServer.server_bind'), patch('socket.socket') as sock:
            server = TailnetServer(('100.64.0.1', 8766), PortalHandler, bind_and_activate=False)
            server.server_bind()
            sock.return_value.setsockopt.assert_called_with(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b'tailscale0\0')
            server.server_close()


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.stack = self.enterContext(ExitStack())
        self.tmp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.exe = Executor()
        self.ctrl = Controller(self.exe, self.tmp / 'atividade.lock', timeout=2)
        server = ThreadingUnixStreamServer(str(self.tmp / 'controle.sock'), ControlHandler)
        server.control = self.ctrl
        self.start(server)
        self.web = ThreadingHTTPServer(('127.0.0.1', 0), PortalHandler)
        self.login = 'piloto@example.invalid'
        self.host = '127.0.0.1:' + str(self.web.server_port)
        self.sources = []

        def identify(address):
            self.sources.append(address)
            return self.login

        configure(self.web, self.tmp, self.tmp, self.login, self.host, identify)
        self.start(self.web)

    def start(self, server):
        self.stack.enter_context(server)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval':.01})
        thread.start()
        self.stack.callback(thread.join)
        self.stack.callback(server.shutdown)

    def backend(self):
        backend = ThreadingUnixStreamServer(str(self.tmp / 'painel.sock'), Backend)
        backend.seen = []
        backend.release = threading.Event()
        backend.received = threading.Event()
        self.start(backend)
        self.stack.callback(backend.release.set)
        return backend

    def call(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.web.server_port, timeout=5)
        try:
            conn.request(method, path, body, headers or {})
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            conn.close()

    def test_catalog_assets_and_passive_access_do_not_start(self):
        code, _, html = self.call('GET', '/')
        self.assertEqual(200, code)
        self.assertIn('Ligar e abrir', html.decode())
        for asset in ('/portal.css','/portal.js'):
            self.assertEqual(200, self.call('GET', asset)[0])
        for app_id in ('dividas', 'grafana', 'prometheus', 'node-exporter'):
            code, headers, logo = self.call('GET', f'/logos/{app_id}.png')
            self.assertEqual(200, code)
            self.assertEqual('image/png', headers['Content-Type'])
            self.assertTrue(logo.startswith(b'\x89PNG\r\n\x1a\n'))
        self.assertEqual('parado', json.loads(self.call('GET', '/api/apps')[2])[0]['estado'])
        self.assertEqual('/dividas/', self.call('GET', '/dividas')[1]['Location'])
        self.assertEqual('/dividas/?id=1', self.call('GET', '/dividas?id=1')[1]['Location'])
        code, _, offline = self.call('GET', '/dividas/')
        self.assertEqual(503, code)
        self.assertIn(b'<a href="/">', offline)
        self.assertEqual(503, self.call('GET', '/dividas/healthz')[0])
        self.assertEqual(0, self.exe.starts)

    def test_spoofed_identity_origin_host_and_unknown_actions(self):
        self.assertEqual(403, self.call('GET','/',headers={'Host':'outro'})[0])
        self.assertEqual(403, self.call('POST',BASE+'start',headers={'X-Portal':'1','Origin':'http://outro'})[0])
        self.assertEqual(400, self.call('POST',BASE+'start')[0])
        self.assertEqual(400, self.call('POST',BASE+'start',b'{}',{'X-Portal':'1'})[0])
        self.assertEqual(404, self.call('POST','/api/apps/outro/start',headers={'X-Portal':'1'})[0])
        self.assertEqual(404, self.call('POST',BASE+'start?arg=1',headers={'X-Portal':'1'})[0])
        self.login = 'outro@example.invalid'
        self.assertEqual(403, self.call('GET','/dividas/',headers={'Tailscale-User-Login':self.web.login})[0])
        self.assertEqual(0, self.exe.starts)

    def test_monitoring_catalog_and_protected_stops(self):
        with patch('portal.HTTPConnection') as probe:
            response = probe.return_value.getresponse
            response.return_value.status = 200
            response.side_effect = [response.return_value, TimeoutError(), response.return_value]
            code, _, payload = self.call('GET', '/api/monitoramento')
        self.assertEqual(200, code)
        apps = json.loads(payload)
        self.assertEqual(['grafana', 'prometheus', 'node-exporter'], [app['id'] for app in apps])
        self.assertEqual(['saudavel', 'falha', 'saudavel'], [app['estado'] for app in apps])
        self.assertEqual('http://127.0.0.1:9100/metrics', apps[-1]['url'])
        self.assertTrue(all(app['pode_desligar'] is False for app in apps))
        self.assertEqual([call('GET', '/api/health'), call('GET', '/-/ready'), call('GET', '/')],
                         probe.return_value.request.call_args_list)
        self.assertEqual(3, probe.return_value.close.call_count)
        code, _, payload = self.call('GET', '/api/apps')
        self.assertEqual(200, code)
        self.assertTrue(json.loads(payload)[0]['pode_desligar'])
        for app_id in ('grafana', 'prometheus', 'node-exporter'):
            path = f'/api/apps/{app_id}/stop'
            self.assertEqual(403, self.call('POST', path, headers={'X-Portal': '1'})[0])
        with patch.dict('portal.STOP_ENABLED', {'dividas': False}):
            self.assertFalse(json.loads(self.call('GET', '/api/apps')[2])[0]['pode_desligar'])
            self.assertEqual(403, self.call('POST', BASE + 'stop', headers={'X-Portal': '1'})[0])
        self.assertEqual(0, self.exe.stops)

    def test_stop_waits_for_write_rejects_new_requests_and_preserves_headers(self):
        self.exe.healthy.set()
        self.assertIn(self.call('POST',BASE+'start',headers={'X-Portal':'1'})[0], (200,202))
        wait_state(self.ctrl, 'saudavel')
        app = self.backend()
        path = '/dividas/api/lancamentos?teste=sim'
        body = '{"sintetico":true}'.encode()
        headers = {'Tailscale-User-Login':'forjado', 'Forwarded':'ignorado', 'Cookie':'sintetico',
                   'X-Painel':'1','Content-Type':'application/json'}
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(self.call, 'POST', path, body, headers)
            self.assertTrue(app.received.wait(2))
            self.assertEqual('em_uso', self.ctrl.status()['estado'])
            code, _, response = self.call('POST', BASE + 'stop', headers={'X-Portal':'1'})
            self.assertEqual(202, code)
            self.assertEqual('parando', json.loads(response)['estado'])
            until = time.monotonic() + 1
            while self.call('GET','/dividas/')[0] != 503:
                self.assertLess(time.monotonic(), until)
            self.assertEqual(0, self.exe.stops)
            app.release.set()
            self.assertEqual(200, result.result()[0])
        wait_state(self.ctrl, 'parado')
        self.assertEqual(1, self.exe.stops)
        method, target, forwarded, received = app.seen[0]
        self.assertEqual(('POST', '/api/lancamentos?teste=sim', body), (method,target,received))
        self.assertEqual([self.login], forwarded.get_all('Tailscale-User-Login'))
        self.assertIsNone(forwarded.get('Cookie'))
        self.assertIsNone(forwarded.get('Forwarded'))
        self.assertTrue(all(ip == '127.0.0.1' and port > 0 for ip,port in self.sources))


if __name__ == '__main__':
    unittest.main()
