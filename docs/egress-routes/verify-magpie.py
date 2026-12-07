#!/usr/bin/env python3
"""Verify named Magpie provider proxies in an isolated HOME, without account discovery."""
import contextlib
import http.client
import http.server
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('model_probe', ROOT / 'model-probe.py')
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class Upstream(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.rfile.read(int(self.headers['Content-Length']))
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        for content, finish in [('EGRESS-OK', None), ('', 'stop')]:
            chunk = {'id': 'fixture', 'object': 'chat.completion.chunk', 'model': 'fixture',
                     'choices': [{'index': 0, 'delta': {'content': content}, 'finish_reason': finish}]}
            self.wfile.write(('data: ' + json.dumps(chunk) + '\n\n').encode())
        self.wfile.write(b'data: [DONE]\n\n')

    def log_message(self, *_):
        pass


class Ingress(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.received.append(self.path)
        conn = http.client.HTTPConnection('127.0.0.1', self.server.upstream, timeout=5)
        try:
            conn.request('POST', '/v1/chat/completions', self.rfile.read(int(self.headers['Content-Length'])),
                         {'Content-Type': 'application/json'})
            res = conn.getresponse()
            self.send_response(res.status)
            self.send_header('Content-Type', 'text/event-stream')
            self.end_headers()
            self.wfile.write(res.read())
        finally:
            conn.close()

    def log_message(self, *_):
        pass


@contextlib.contextmanager
def listener(handler):
    with http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def write_json(path, value):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'w') as handle:
        json.dump(value, handle)


@contextlib.contextmanager
def gateway(providers, proxies):
    binary = os.environ['EGRESS_MAGPIE_BIN']
    with tempfile.TemporaryDirectory(prefix='magpie-egress-') as tmp:
        home = Path(tmp)
        config = home / '.config' / 'magpie'
        config.mkdir(parents=True)
        write_json(config / 'providers.json', {'providers': providers})
        write_json(config / 'settings.json', {'proxy': 'direct', 'noAccountDiscovery': True, 'proxies': proxies})
        address = f'127.0.0.1:{port()}'
        # Do not inherit provider variables, desktop HOME, or credentials.
        env = {'HOME': tmp, 'XDG_CONFIG_HOME': str(config.parent), 'XDG_CACHE_HOME': str(home / '.cache'),
               'XDG_DATA_HOME': str(home / '.local' / 'share'), 'XDG_STATE_HOME': str(home / '.local' / 'state'),
               'PATH': '/usr/bin:/bin', 'MAGPIE_ADDR': address, 'MAGPIE_NO_ACCOUNTS': '1'}
        with (home / 'serve.log').open('w') as log:
            proc = subprocess.Popen([binary, 'serve'], cwd=tmp, env=env, stdout=log, stderr=log)
            try:
                for _ in range(50):
                    if proc.poll() is not None:
                        raise RuntimeError(f'isolated Magpie exited {proc.returncode}')
                    conn = http.client.HTTPConnection(address, timeout=.4)
                    try:
                        conn.request('GET', '/v1/models')
                        res = conn.getresponse()
                        if res.status == 200:
                            ids = {m['id'] for m in json.load(res)['data']}
                            if all(f"{p['id']}/{p['models'][0]}" in ids for p in providers):
                                break
                    except OSError:
                        pass
                    finally:
                        conn.close()
                    time.sleep(.15)
                else:
                    raise RuntimeError('isolated Magpie did not list the requested providers')
                yield address
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()


def main():
    with listener(Upstream) as upstream, listener(Ingress) as lan, listener(Ingress) as public:
        for ingress in (lan, public):
            ingress.upstream = upstream.server_port
            ingress.received = []
        # Reserved DNS names make an accidental direct request fail; only the
        # matching ingress can send it to the local fixture.
        providers = [{'id': name, 'name': name, 'chat': f'http://{name}.invalid/v1',
                      'key': 'local-fixture-only', 'models': ['fixture'], 'noModels': True,
                      'proxy': f'@egress-{name}'}
                     for name in ('lan', 'public')]
        proxies = [{'id': f'egress-{name}', 'name': name, 'url': f'http://127.0.0.1:{server.server_port}'}
                   for name, server in [('lan', lan), ('public', public)]]
        with gateway(providers, proxies) as addr:
            for name, expected, other in [('lan', lan, public), ('public', public, lan)]:
                before = len(other.received)
                result = probe.sample(addr, name + '/fixture')
                routed = expected.received == [f'http://{name}.invalid/v1/chat/completions']
                isolated = len(other.received) == before
                print(json.dumps(dict(result, named_proxy=f'@egress-{name}', selected_ingress=routed,
                                      other_ingress_unchanged=isolated, upstream='local-fixture')), flush=True)
                if not (result['passed'] and routed and isolated):
                    raise SystemExit('named proxy did not reach the intended ingress')


if __name__ == '__main__':
    main()
