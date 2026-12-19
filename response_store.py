"""Bounded caller-scoped immutable response deltas; no images or credentials."""
from collections import OrderedDict
import json
import os
import threading
import time

from env_boot import load_project_env
from responses_errors import ResponseError

load_project_env()


def setting(name, default):
    try: return max(1, int(os.environ.get(name, default)))
    except ValueError: return default


class ResponseStore:
    def __init__(self, ttl=None, max_records=None, max_bytes=None, per_caller=None,
                 max_depth=None, max_history_bytes=None, clock=time.monotonic):
        self.ttl = ttl if ttl is not None else setting('RESPONSES_TTL', 1800)
        self.max_records = max_records if max_records is not None else setting('RESPONSES_MAX_RECORDS', 1000)
        self.max_bytes = max_bytes if max_bytes is not None else setting('RESPONSES_MAX_BYTES', 32 * 1024 * 1024)
        self.per_caller = per_caller if per_caller is not None else setting('RESPONSES_PER_CALLER', 100)
        self.max_depth = max_depth if max_depth is not None else setting('RESPONSES_MAX_DEPTH', 128)
        self.max_history_bytes = max_history_bytes if max_history_bytes is not None else setting('RESPONSES_MAX_HISTORY_BYTES', 4 * 1024 * 1024)
        self.clock, self._lock = clock, threading.RLock()
        self._records, self._bytes = OrderedDict(), 0

    def _remove(self, key):
        record = self._records.pop(key)
        self._bytes -= len(record[1])

    def _sweep(self):
        now = self.clock()
        for key, (expires, _) in list(self._records.items()):
            if expires <= now: self._remove(key)

    def get(self, scope, response_id):
        with self._lock:
            self._sweep()
            item = self._records.get((scope, response_id))
            if item is None:
                raise ResponseError('Response not found, expired, deleted or not accessible', 404, 'response_not_found', 'previous_response_id')
            return json.loads(item[1])

    def put(self, scope, response, parent, delta, account_id, fingerprint, files):
        if response.get('status') != 'completed':
            raise ResponseError('Only completed responses can be stored')
        value = {'response': response, 'parent': parent, 'delta': delta, 'account_id': account_id,
                 'fingerprint': fingerprint, 'files': files}
        raw = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
        delta_bytes = len(json.dumps(delta, ensure_ascii=False).encode())
        if len(raw) > self.max_bytes:
            raise ResponseError('Response exceeds the configured storage byte limit', 413)
        with self._lock:
            self._sweep()
            self.history(scope, parent, extra_depth=1, extra_bytes=delta_bytes)
            key = (scope, response['id'])
            if key in self._records: raise ResponseError('Response IDs are immutable', 409)
            protected = self._ancestor_keys(scope, parent)
            victims = self._eviction_plan(scope, protected, len(raw))
            if parent and any(item not in self._records or item in victims for item in protected):
                raise ResponseError('Parent history evicted by storage limits; resend complete input', 409, 'response_context_unavailable')
            remaining = len(self._records) - len(victims)
            remaining_bytes = self._bytes - sum(len(self._records[item][1]) for item in victims)
            remaining_owned = sum(1 for item in self._records if item[0] == scope and item not in victims)
            if (remaining_owned >= self.per_caller or remaining >= self.max_records
                    or remaining_bytes + len(raw) > self.max_bytes):
                raise ResponseError('Parent history evicted by storage limits; resend complete input', 409, 'response_context_unavailable')
            for item in victims:
                self._remove(item)
            self._records[key] = (self.clock() + self.ttl, raw)
            self._bytes += len(raw)

    def _ancestor_keys(self, scope, response_id):
        keys = []
        seen = set()
        while response_id:
            if response_id in seen:
                break
            seen.add(response_id)
            key = (scope, response_id)
            item = self._records.get(key)
            if item is None:
                break
            keys.append(key)
            response_id = json.loads(item[1]).get('parent')
        return keys

    def _eviction_plan(self, scope, protected, incoming_bytes):
        """Return records that must be dropped to fit ``incoming_bytes``.

        Ancestors in ``protected`` are never selected. The plan is computed
        without mutating ``self._records`` so a failed put can leave the
        store untouched.
        """
        protected = set(protected)
        victims = []
        remaining = OrderedDict(self._records)
        owned = [k for k in remaining if k[0] == scope]
        while len(owned) >= self.per_caller:
            victim = next((k for k in owned if k not in protected), None)
            if victim is None:
                break
            owned.remove(victim)
            victims.append(victim)
            remaining.pop(victim, None)
        remaining_bytes = self._bytes - sum(len(self._records[k][1]) for k in victims)
        while remaining and (len(remaining) >= self.max_records or remaining_bytes + incoming_bytes > self.max_bytes):
            victim = next((k for k in remaining if k not in protected), None)
            if victim is None:
                break
            victims.append(victim)
            remaining_bytes -= len(remaining[victim][1])
            remaining.pop(victim)
        return victims

    def history(self, scope, response_id, *, extra_depth=0, extra_bytes=0):
        with self._lock:
            chain, seen, size = [], set(), extra_bytes
            if size > self.max_history_bytes or extra_depth > self.max_depth:
                raise ResponseError('Response history exceeds configured limits', 413)
            while response_id:
                if response_id in seen or len(chain) + extra_depth >= self.max_depth:
                    raise ResponseError('Response history exceeds the configured depth', 413)
                seen.add(response_id)
                record = self.get(scope, response_id)
                delta = record['delta']
                size += len(json.dumps(delta, ensure_ascii=False).encode())
                if size > self.max_history_bytes:
                    raise ResponseError('Response history exceeds the configured byte limit', 413)
                chain.append(delta); response_id = record['parent']
            return [m for part in reversed(chain) for m in part]

    def delete(self, scope, response_id):
        with self._lock:
            self.get(scope, response_id)
            self._remove((scope, response_id))
        return {'id': response_id, 'object': 'response', 'deleted': True}
