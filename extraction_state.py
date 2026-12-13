"""Reconnectable extraction snapshots, scoped to the authenticated user."""
from copy import deepcopy
from threading import RLock


class ExtractionState:
    def __init__(self):
        self._lock = RLock()
        self._users = {}

    def record(self, username, event, payload):
        if not username:
            return payload
        with self._lock:
            if event == 'process_update' and payload.get('type') == 'extraction':
                state = self._users.get(username)
                if not state or state['process']['id'] != payload['id']:
                    state = {'process': {}, 'logs': [], 'revision': 0}
                    self._users[username] = state
                state['process'] = deepcopy(payload)
                state['revision'] += 1
            elif event == 'extract_log' and username in self._users:
                state = self._users[username]
                state['revision'] += 1
                payload = dict(payload, sequence=state['revision'],
                               process_id=state['process']['id'])
                state['logs'].append(deepcopy(payload))
                state['logs'] = state['logs'][-200:]
            return payload

    def snapshot(self, username):
        with self._lock:
            return deepcopy(self._users.get(username))
