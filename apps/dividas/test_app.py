"""Regressões do armazenamento, autorização e HTTP. Todos os lançamentos são fictícios."""
import http.client
import json
import socket
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from uuid import uuid4

from ledger import Conflict, deduction, empty, read, save_item, totals, write
from servidor import DirectTailnetHandler, ForwardedHandler, Handler, private_socket


def record(kind, cents, **overrides):
    item = {'id': str(uuid4()), 'tipo': kind, 'centavos': cents, 'data': None,
            'nome': 'Exemplo' if kind == 'divida' else '', 'observacao': '', 'vinculo': None}
    return {**item, **overrides}


class AppTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name) / 'dados.json'
        write(self.data, empty())

    def test_balance_rounding_and_unlinked(self):
        debt = record('divida', 20000)
        base = record('base', 10000)
        self.assertEqual(totals([debt, base])['saldo'], 12000)
        self.assertEqual(totals([debt, base])['semVinculo'], 8000)
        self.assertEqual(deduction(3), 2)
        self.assertEqual(deduction(4), 3)
        self.assertEqual(deduction(2), 2)
        self.assertEqual(totals([debt, base, record('pagamento', 13000)])['credito'], 1000)

    def test_race_does_not_lose_writes(self):
        def update(n):
            try:
                save_item(self.data, record('pagamento', 101 + n), 0, True)
                return True
            except Conflict:
                return False
        with ThreadPoolExecutor(4) as pool:
            self.assertEqual(sum(pool.map(update, range(8))), 1)
        self.assertEqual(len(read(self.data)['lancamentos']), 1)
        self.assertEqual(self.data.stat().st_mode & 0o777, 0o600)

    def test_notes_preserved_create_retry_and_invalid_link(self):
        p = record('pagamento', 500, observacao='Espaços  e\nacentuação.')
        first = save_item(self.data, p, 0, True)
        self.assertEqual(save_item(self.data, p, 0, True), first)
        with self.assertRaises(ValueError):
            save_item(self.data, record('base', 100, vinculo=str(uuid4())), 1, True)
        self.assertEqual(read(self.data), first)
        corrected = {**p, 'observacao': 'Correção', 'data': '2024-02-29'}
        self.assertEqual(save_item(self.data, corrected, 1, False)['lancamentos'], [corrected])

    def test_http_identity_and_writes(self):
        with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
            server.data, server.login = self.data, 'example@test.invalid'
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                self.addCleanup(conn.close)
                def request(method, url, data=None, headers=None):
                    conn.request(method, url, body=json.dumps(data) if data else None, headers=headers or {})
                    response = conn.getresponse()
                    return response.status, response.read()
                self.assertEqual(request('GET', '/healthz')[0], 200)
                self.assertEqual(request('GET', '/api/painel')[0], 403)
                self.assertEqual(request('GET', '/', headers={'Tailscale-User-Login': 'wrong'})[0], 403)
                headers = {'Tailscale-User-Login': server.login}
                for path in ('/', '/app.js', '/style.css'):
                    self.assertEqual(request('GET', path, headers=headers)[0], 200)
                self.assertEqual(request('GET', '/privado/dados.json', headers=headers)[0], 404)
                payment = record('pagamento', 100)
                payload = {'acao': 'criar', 'revisao': 0, 'lancamento': payment}
                self.assertEqual(request('POST', '/api/lancamentos', payload, headers)[0], 415)
                headers.update({'Content-Type': 'application/json', 'X-Painel': '1'})
                code, body = request('POST', '/api/lancamentos', payload, headers)
                self.assertEqual(code, 200)
                self.assertEqual(json.loads(body)['totais']['pagamento'], 100)
                changed = {**payload, 'acao': 'corrigir', 'lancamento': {**payment, 'centavos': 101}}
                self.assertEqual(request('POST', '/api/lancamentos', changed, headers)[0], 409)
                self.assertEqual(request('POST', '/api/lancamentos', {**changed, 'revisao': 1}, headers)[0], 200)
            finally:
                server.shutdown()
                thread.join()

    def test_private_socket_recovers_after_unclean_stop(self):
        path = Path(self.tmp.name) / 'painel.sock'
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as abandoned:
            abandoned.bind(str(path))

        with private_socket(path, Handler):
            self.assertTrue(path.is_socket())
            with self.assertRaises(BlockingIOError):
                with private_socket(path, Handler):
                    self.fail('Um segundo servidor não pode substituir o socket ativo.')

        self.assertFalse(path.exists())

    def test_private_socket_preserves_live_listener_and_other_files(self):
        path = Path(self.tmp.name) / 'painel.sock'
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen()
            with self.assertRaisesRegex(OSError, 'ouvindo'):
                with private_socket(path, Handler):
                    self.fail('O socket em uso deve ser preservado.')
            self.assertTrue(path.is_socket())

        path.unlink()
        path.write_text('preservar', encoding='utf-8')
        with self.assertRaisesRegex(OSError, 'não é um socket'):
            with private_socket(path, Handler):
                self.fail('Um arquivo regular deve ser preservado.')
        self.assertEqual(path.read_text(encoding='utf-8'), 'preservar')

    def test_restart_keeps_a_payment(self):
        script = Path(__file__).with_name('servidor.py')
        def start():
            proc = subprocess.Popen([sys.executable, '-u', str(script), '--local-test', '--data',
                                     str(self.data), '--port', '0'], stdout=subprocess.PIPE, text=True)
            port = int(proc.stdout.readline().strip().split(':')[-1])
            return proc, http.client.HTTPConnection('127.0.0.1', port, timeout=3)
        def stop(proc, conn):
            conn.close()
            proc.terminate()
            proc.wait(timeout=5)
            proc.stdout.close()
        payment = record('pagamento', 200)
        proc, conn = start()
        try:
            payload = {'acao': 'criar', 'revisao': 0, 'lancamento': payment}
            conn.request('POST', '/api/lancamentos', json.dumps(payload),
                         {'Content-Type': 'application/json', 'X-Painel': '1'})
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
        finally:
            stop(proc, conn)
        proc, conn = start()
        try:
            conn.request('GET', '/api/painel')
            self.assertEqual(json.load(conn.getresponse())['lancamentos'], [payment])
        finally:
            stop(proc, conn)

    def test_tcp_forward_uses_whois_and_restricts_http_host(self):
        with ThreadingHTTPServer(('127.0.0.1', 0), ForwardedHandler) as server:
            server.data, server.login = self.data, 'example@test.invalid'
            server.forward_hosts = {'100.64.0.1:8766'}
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                self.addCleanup(conn.close)

                def request(host):
                    conn.request('GET', '/api/painel', headers={
                        'Host': host, 'Tailscale-User-Login': server.login})
                    response = conn.getresponse()
                    response.read()
                    return response.status

                with patch('servidor.subprocess.run') as whois:
                    self.assertEqual(request('externo.example.invalid'), 403)
                    whois.assert_not_called()
                    whois.side_effect = subprocess.CalledProcessError(1, 'tailscale')
                    self.assertEqual(request('100.64.0.1:8766'), 403)
                    whois.side_effect = None
                    whois.return_value.stdout = b'{"UserProfile":{"LoginName":"outra@example.invalid"}}'
                    self.assertEqual(request('100.64.0.1:8766'), 403)
                    whois.return_value.stdout = b'{"UserProfile":{"LoginName":"example@test.invalid"}}'
                    self.assertEqual(request('100.64.0.1:8766'), 200)
                    command = whois.call_args.args[0]
                    self.assertEqual(command[1:4], ['whois', '--json', '--proto=tcp'])
                    self.assertRegex(command[4], r'^127\.0\.0\.1:[0-9]+$')
            finally:
                server.shutdown()
                thread.join()

    def test_direct_access_requires_identity_to_confirm_startup(self):
        with ThreadingHTTPServer(('127.0.0.1', 0), DirectTailnetHandler) as server:
            server.data, server.login = self.data, 'example@test.invalid'
            server.forward_hosts = {'100.64.0.1:8766'}
            server.verification = Path(self.tmp.name) / 'confirmado'
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch('servidor.subprocess.run') as whois:
                    conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=3)
                    self.addCleanup(conn.close)

                    def get(path):
                        conn.request('GET', path, headers={'Host': '100.64.0.1:8766'})
                        response = conn.getresponse()
                        response.read()
                        return response.status

                    whois.return_value.stdout = b'{"UserProfile":{"LoginName":"outra@example.invalid"}}'
                    self.assertEqual(get('/'), 403)
                    self.assertEqual(get('/healthz'), 200)
                    self.assertFalse(server.verification.exists())
                    whois.return_value.stdout = b'{"UserProfile":{"LoginName":"example@test.invalid"}}'
                    self.assertEqual(get('/api/painel'), 200)
                    self.assertFalse(server.verification.exists())
                    self.assertEqual(get('/'), 200)
                    self.assertTrue(server.verification.exists())
            finally:
                server.shutdown()
                thread.join()


if __name__ == '__main__':
    unittest.main()
