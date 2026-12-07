#!/usr/bin/env python3
"""Run an isolated Mihomo instance and break only its private first hop."""
import http.client
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parent
MIHOMO = os.getenv('MIHOMO', '/Applications/MeshDeck.app/Contents/Resources/bin/mihomo')
TARGET = 'https://www.gstatic.com/generate_204'
PRIMARY = ('127.0.0.1', int(os.getenv('EGRESS_PRIMARY_PORT', '18782')))
LAN_HOST = os.environ.get('EGRESS_LAN_HOST', '')


def pump(src, dst):
    try:
        while data := src.recv(65536):
            dst.sendall(data)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


class Hop(socketserver.ThreadingTCPServer):
    daemon_threads = True
    down = threading.Event()


class Forward(socketserver.BaseRequestHandler):
    def handle(self):
        if self.server.down.is_set():
            return
        with socket.create_connection(PRIMARY, 2) as upstream:
            t = threading.Thread(target=pump, args=(self.request, upstream))
            t.start()
            pump(upstream, self.request)
            t.join()


def main():
    try:
        lan_host = str(ipaddress.IPv4Address(LAN_HOST))
    except ValueError:
        sys.exit('set EGRESS_LAN_HOST to the authorized relay IPv4 address')
    with tempfile.TemporaryDirectory(prefix='egress-', dir=ROOT) as tmp, Hop(('127.0.0.1', 0), Forward) as hop:
        run = Path(tmp)
        token = secrets.token_hex(24)
        with socket.socket() as a, socket.socket() as b, socket.socket() as c:
            for s in (a, b, c):
                s.bind(('127.0.0.1', 0))
            ctl, lan, public = [s.getsockname()[1] for s in (a, b, c)]
        cfg = (ROOT / 'egress.example.yaml').read_text()
        for old, new in [('19386', ctl), ('19387', lan), ('19388', public), ('18782', hop.server_address[1]),
                         ('replace-before-starting', token), ('192.0.2.10', lan_host)]:
            cfg = cfg.replace(old, str(new))
        config = run / 'egress.yaml'
        config.touch(mode=0o600)
        config.write_text(cfg)
        thread = threading.Thread(target=hop.serve_forever)
        thread.start()
        with (run / 'mihomo.log').open('w') as log:
            proc = subprocess.Popen([MIHOMO, '-d', tmp, '-f', str(config)], stdout=log, stderr=log)
            try:
                def api(path, method='GET', body=None):
                    conn = http.client.HTTPConnection('127.0.0.1', ctl, timeout=5)
                    try:
                        conn.request(method, path, body=body, headers={
                            'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
                        res = conn.getresponse()
                        assert res.status == (200 if method == 'GET' else 204), res.status
                        return json.load(res) if method == 'GET' else None
                    finally:
                        conn.close()

                def selected():
                    return api('/proxies/public-failover')['now']

                def request(port, url):
                    p = subprocess.run(['curl', '-sS', '--noproxy', '', '--proxy', f'socks5h://127.0.0.1:{port}',
                                        '--connect-timeout', '2', '--max-time', '3', '-o', '/dev/null',
                                        '-w', '%{http_code} %{time_starttransfer} %{time_total}', url],
                                       capture_output=True, text=True, timeout=4)
                    status, first, total = p.stdout.split()
                    return {'http': int(status), 'first_s': float(first), 'total_s': float(total), 'curl': p.returncode}

                for _ in range(30):
                    try:
                        if selected() == 'tianjin-ssh-remote':
                            baseline = request(public, TARGET)
                            if baseline['http'] == 204:
                                break
                    except OSError:
                        pass
                    time.sleep(.2)
                else:
                    raise RuntimeError('primary failed initial HTTPS probe')
                lan_url = f'http://{lan_host}:8317/'
                internal = request(lan, lan_url)
                assert internal['http'] == 200, internal
                for port, url in [(public, lan_url), (lan, TARGET)]:
                    denied = request(port, url)
                    assert denied['http'] == 0 and denied['curl'] != 0, denied
                print(json.dumps({'primary': baseline, 'lan': internal, 'cross_route_denied': True}), flush=True)
                start = time.monotonic()
                hop.down.set()
                rows = []
                while time.monotonic() - start < 18:
                    before = selected()
                    row = dict(request(public, TARGET), selected_before=before, selected_after=selected(),
                               since_fault_s=round(time.monotonic() - start, 3))
                    rows.append(row)
                    if row['http'] == 204 and row['selected_before'] == row['selected_after'] == 'desktop-rules':
                        break
                    time.sleep(.2)
                else:
                    raise RuntimeError(f'no failover: {rows}')
                print(json.dumps({'fault_requests': rows, 'failures': sum(r['http'] != 204 for r in rows),
                                  'first_confirmed_backup_s': rows[-1]['since_fault_s']}), flush=True)
                hop.down.clear()
                start = time.monotonic()
                while time.monotonic() - start < 18:
                    if selected() == 'tianjin-ssh-remote' and request(public, TARGET)['http'] == 204:
                        print(json.dumps({'restored_primary_s': round(time.monotonic() - start, 3), 'same_pid': proc.pid}))
                        break
                    time.sleep(.25)
                else:
                    raise RuntimeError('primary never restored')
                # Reload a backup-only policy with no process restart, then roll back.
                backup_config = run / 'backup.yaml'
                backup_config.touch(mode=0o600)
                backup_config.write_text(cfg.replace('[tianjin-ssh-remote, desktop-rules]', '[desktop-rules]'))
                api('/configs?force=true', 'PUT', json.dumps({'path': str(backup_config)}))
                assert selected() == 'desktop-rules' and request(public, TARGET)['http'] == 204
                api('/configs?force=true', 'PUT', json.dumps({'path': str(config)}))
                assert selected() == 'tianjin-ssh-remote' and request(public, TARGET)['http'] == 204
                print(json.dumps({'hot_switch_and_rollback': True, 'same_pid': proc.pid}), flush=True)
            except Exception:
                for line in (run / 'mihomo.log').read_text().splitlines()[-12:]:
                    print(line)
                raise
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                hop.shutdown()
                thread.join()


if __name__ == '__main__':
    main()
