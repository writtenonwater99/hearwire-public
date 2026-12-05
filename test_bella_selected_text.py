"""Exercise a phone read through the HTTP handler, origin inbox and restricted reply broker."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
import sqlite3
import subprocess
import time
from urllib.parse import urlencode

import relay_broker
import t3_adapter
import talkback
from suite_support import wait_until
from test_hub import api, json_reply, legacy_hub
from test_relay_broker import invocation


def test_selected_text_across_http_and_restricted_relay(api, tmp_path, monkeypatch):
    origin, thread = 'desktop', 't-history'
    sessions = [dict(origin=origin, thread=tid, at=time.time(), agent='codex', t3=True)
                for tid in (thread, 't-other')]
    monkeypatch.setattr(api.hub, 'live_sessions', lambda: sessions)
    monkeypatch.setenv('T3CODE_HOME', str(tmp_path))
    userdata = tmp_path / 'userdata'
    userdata.mkdir()
    dbpath = userdata / 'statev2.sqlite'
    prefix = 'A' * 4100
    public = [prefix + 'older reply', prefix + 'B' * 60000]
    items = [dict(role='assistant', messageId=f'm:{i}', text='<think>secret</think>' + body)
             for i, body in enumerate(public)]
    with closing(sqlite3.connect(dbpath)) as db:
        db.executescript('''
            CREATE TABLE orchestration_v2_projection_threads(thread_id,deleted_at);
            INSERT INTO orchestration_v2_projection_threads VALUES ('t-history', NULL), ('t-other', NULL);
            CREATE TABLE orchestration_v2_projection_messages(message_id,role,payload_json,thread_id);
            CREATE TABLE orchestration_v2_projection_turn_items(payload_json,thread_id,type);
        ''')
        for item in [*items, dict(role='assistant', messageId='tool-only', text='internal')]:
            mid = item['messageId']
            db.execute('INSERT INTO orchestration_v2_projection_messages VALUES(?,?,?,?)',
                       (mid, item['role'], json.dumps(item), thread))
            db.execute('INSERT INTO orchestration_v2_projection_turn_items VALUES(?,?,?)',
                       (json.dumps(dict(messageId=mid)), thread, 'dynamic_tool' if mid == 'tool-only' else 'assistant_message'))
        db.commit()
    monkeypatch.setattr(t3_adapter, 'command', lambda: ['fixture'])
    monkeypatch.setattr(t3_adapter, 'cli_snapshot', lambda *args: (dict(thread=dict(threadId=thread), messages=items), ''))

    inbox = tmp_path / 'inbox.jsonl'
    seen = set()

    def pending():
        if inbox.exists():
            for line in inbox.read_bytes().splitlines():
                record = json.loads(line)
                if record['id'] not in seen:
                    return record

    def get(path, status=200, *, legacy=False):
        with ThreadPoolExecutor(1) as pool:
            response = pool.submit(api, 'GET', path)
            request = wait_until(pending, timeout=5)
            seen.add(request['id'])
            record = json.loads(relay_broker.inbox_line(origin, request))
            if legacy:
                record.pop('expandable')
            answer = talkback.handle(record, origin)
            broker = invocation(tmp_path, 'hearwire-relay-v1 reply')
            if record['kind'] == 'thread_text' and 'text' in answer['data']:
                forged = dict(answer, data=dict(answer['data'], id='different'))
                assert subprocess.run(**broker, input=json.dumps(forged).encode(), timeout=10).returncode
            subprocess.run(**broker, input=json.dumps(answer).encode(), timeout=10, check=True)
            return json_reply(response.result(), status)

    path = f'/v1/thread?origin={origin}&thread={thread}'
    snapshot = get(path + '&expandable=1')['messages']
    assert len(snapshot) == 2 and all(row['hasMore'] is True for row in snapshot)
    assert snapshot[0]['text'] == snapshot[1]['text'] == 'A' * 3999 + '…'
    assert 'hasMore' not in get(path + '&expandable=1', legacy=True)['messages'][0]
    assert 'id' not in get(path)['messages'][0]

    def select(row, tid=thread, mid=None):
        return '/v1/thread/message?' + urlencode(dict(origin=origin, thread=tid, message=mid or row['id'],
                                                      revision=row['textRevision']))

    # Even an item no longer present in the latest snapshot is still addressable.
    items.pop(0)
    for index, row in enumerate(snapshot):
        assert get(select(row)) == dict(origin=origin, thread=thread, id=row['id'], textRevision=row['textRevision'],
                                        role='assistant', text=public[index][:64000], truncated=index == 1)
    assert get(select(snapshot[0], 't-other'), 404)['code'] == 'not_found'
    assert get(select(snapshot[0], mid='tool-only'), 404)['code'] == 'not_found'
    with closing(sqlite3.connect(dbpath)) as db:
        db.execute('UPDATE orchestration_v2_projection_messages SET payload_json=? WHERE message_id=?',
                   (json.dumps(dict(text=public[0] + ' changed')), snapshot[0]['id']))
        db.commit()
    assert get(select(snapshot[0]), 409)['code'] == 'message_changed'
    with closing(sqlite3.connect(dbpath)) as db:
        db.execute('UPDATE orchestration_v2_projection_threads SET deleted_at=1 WHERE thread_id=?', (thread,))
        db.commit()
    assert get(select(snapshot[1]), 404)['code'] == 'not_found'
    assert api('GET', select(snapshot[0]), token='bad').status == 401
    assert json_reply(api('GET', select(snapshot[0]) + '&path=secret'), 400)['code'] == 'invalid_input'
