#!/usr/bin/env python3
"""One bounded synthetic SSE request per model, with no output or key logging."""
import concurrent.futures
import http.client
import json
import os
import sys
import time
import uuid


def sample(address, model, *, max_tokens=2048, timeout=25):
    conn = http.client.HTTPConnection(address, timeout=timeout)
    headers = {'Content-Type': 'application/json', 'X-Session-Id': 'egress-pilot-' + uuid.uuid4().hex}
    if key := os.getenv('EGRESS_PROBE_TOKEN'):
        headers['Authorization'] = 'Bearer ' + key
    payload = {'model': model, 'stream': True, 'max_tokens': max_tokens,
               'messages': [{'role': 'user', 'content': 'Reply with exactly EGRESS-OK. Do not use tools.'}]}
    start = time.monotonic()
    row = {'model': model, 'http': None, 'first_text_s': None, 'done': False, 'finish': None}
    parts = []
    try:
        conn.request('POST', '/v1/chat/completions', json.dumps(payload), headers)
        resp = conn.getresponse()
        row['http'] = resp.status
        if resp.status == 200:
            for line in resp:
                if time.monotonic() - start > 50:
                    raise TimeoutError('probe deadline')
                if not line.startswith(b'data:'):
                    continue
                data = line[5:].strip()
                if data == b'[DONE]':
                    row['done'] = True
                    break
                event = json.loads(data)
                if event.get('error'):
                    row['sse_error'] = True
                for choice in event.get('choices', []):
                    content = choice.get('delta', {}).get('content')
                    if content:
                        if row['first_text_s'] is None:
                            row['first_text_s'] = round(time.monotonic() - start, 3)
                        parts.append(content)
                    row['finish'] = choice.get('finish_reason') or row['finish']
    except (OSError, ValueError, http.client.HTTPException) as err:
        row['error'] = type(err).__name__
    finally:
        conn.close()
    row['total_s'] = round(time.monotonic() - start, 3)
    row['exact'] = ''.join(parts).strip() == 'EGRESS-OK'
    row['passed'] = row['http'] == 200 and row['done'] and row['exact'] and row['finish'] == 'stop' and not row.get('sse_error')
    return row


if __name__ == '__main__':
    if len(sys.argv) != 4:
        sys.exit('usage: model-probe.py host:port model-a model-b')
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(lambda model: sample(sys.argv[1], model), sys.argv[2:]))
    for result in rows:
        print(json.dumps(result), flush=True)
    sys.exit(0 if all(row['passed'] for row in rows) else 1)
