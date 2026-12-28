"""In-memory stand-in for the Firestore client `ledger.py` talks to.

The ledger's whole job is idempotency, and the primitive it leans on is
documented in its own module docstring: "Firestore document create() is
atomic: it raises AlreadyExists if the doc exists. We never decide to send
based on anything except winning that create." Stubbing `reserve_send` or
`claim_content_hash` out of a test (what every existing responder test does,
reasonably, since they are testing something else) means that primitive has
never actually been exercised. This fake exists so it can be.

It implements only the surface the ledger uses, and keeps the semantics the
ledger's correctness depends on:

  * `document(id).create(data)` raises google.api_core AlreadyExists when the
    document is already there, and is otherwise a whole-document write.
  * `set(data, merge=True)` patches; `set(data)` replaces.
  * SERVER_TIMESTAMP resolves to a real datetime at WRITE time, from an
    injectable clock, the way the server stamps it. Advancing the clock
    between writes is how these tests make a reservation grow stale.
  * `Increment(n)` is applied against the stored value, not the client's.
  * A transaction buffers its writes and applies them at commit, so a
    transactional read sees pre-write state.

No persistence, no indexes, no contention: `where()` filters in Python. The
queries the ledger issues are single-field by design (see the comment on
`stale_reserved_docs`), so that is faithful enough for these tests.
"""

from datetime import datetime, timedelta, timezone

from google.api_core.exceptions import AlreadyExists
from google.cloud.firestore_v1.transforms import SERVER_TIMESTAMP, Increment


class Clock:
    """A movable UTC now, shared by the fake db and the code under test."""

    def __init__(self, start: datetime):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs):
        self.now = self.now + timedelta(**kwargs)
        return self.now


class _Snapshot:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self.exists = data is not None
        self._data = data

    def to_dict(self):
        return dict(self._data) if self._data is not None else None

    def get(self, field):
        if self._data is None:
            raise KeyError(field)
        return self._data.get(field)


class _DocRef:
    def __init__(self, store, path, clock):
        self._store = store
        self.path = path
        self.id = path.rsplit("/", 1)[1]
        self._clock = clock

    # -- value resolution -------------------------------------------------
    def _resolve(self, data, existing):
        out = {}
        for key, value in data.items():
            if value is SERVER_TIMESTAMP:
                out[key] = self._clock()
            elif isinstance(value, Increment):
                out[key] = (existing or {}).get(key, 0) + value.value
            else:
                out[key] = value
        return out

    # -- writes -----------------------------------------------------------
    def create(self, data):
        if self.path in self._store:
            raise AlreadyExists(f"document already exists: {self.path}")
        self._store[self.path] = self._resolve(data, None)

    def set(self, data, merge=False):
        existing = self._store.get(self.path)
        resolved = self._resolve(data, existing)
        if merge and existing is not None:
            existing.update(resolved)
        else:
            self._store[self.path] = resolved

    def delete(self):
        self._store.pop(self.path, None)

    # -- reads ------------------------------------------------------------
    def get(self, transaction=None):
        data = self._store.get(self.path)
        return _Snapshot(self.id, dict(data) if data is not None else None)


class _Query:
    def __init__(self, store, prefix, clock, conditions=(), limit=None):
        self._store = store
        self._prefix = prefix
        self._clock = clock
        self._conditions = list(conditions)
        self._limit = limit

    def where(self, field=None, op=None, value=None, filter=None):  # noqa: A002
        if filter is not None:
            field, op, value = filter.field_path, filter.op_string, filter.value
        return _Query(self._store, self._prefix, self._clock,
                      self._conditions + [(field, op, value)], self._limit)

    def limit(self, n):
        return _Query(self._store, self._prefix, self._clock,
                      self._conditions, n)

    def stream(self):
        out = []
        for path, data in list(self._store.items()):
            if not path.startswith(self._prefix):
                continue
            if all(_matches(data, c) for c in self._conditions):
                out.append(_Snapshot(path.rsplit("/", 1)[1], dict(data)))
            if self._limit is not None and len(out) >= self._limit:
                break
        return iter(out)


def _matches(data, condition):
    field, op, value = condition
    actual = data.get(field)
    if op == "==":
        return actual == value
    if op == "in":
        return actual in value
    if op == ">":
        return actual is not None and actual > value
    if op == "<":
        return actual is not None and actual < value
    raise NotImplementedError(f"fake firestore: operator {op!r}")


class _Collection(_Query):
    def __init__(self, store, name, clock):
        super().__init__(store, name + "/", clock)
        self._name = name

    def document(self, doc_id):
        return _DocRef(self._store, f"{self._name}/{doc_id}", self._clock)


class _Transaction:
    """Buffers writes until commit, so reads inside see pre-write state."""

    _read_only = False
    _max_attempts = 5

    def __init__(self, db):
        self._db = db
        self._id = None
        self._writes = []

    def _clean_up(self):
        self._writes = []
        self._id = None

    def _begin(self, retry_id=None):
        self._id = b"fake-txn"

    def _commit(self):
        for ref, data in self._writes:
            ref.set(data, merge=True)
        self._writes = []
        self._id = None
        return []

    def _rollback(self):
        self._writes = []
        self._id = None

    def update(self, ref, data):
        self._writes.append((ref, data))

    def set(self, ref, data, merge=False):
        self._writes.append((ref, data))


class FakeFirestore:
    def __init__(self, clock=None):
        self.store = {}
        self.clock = clock or Clock(datetime(2026, 12, 1, 17, 0, tzinfo=timezone.utc))

    def collection(self, name):
        return _Collection(self.store, name, self.clock)

    def transaction(self):
        return _Transaction(self)

    # -- test conveniences -------------------------------------------------
    def doc(self, path):
        """Raw stored dict for a 'collection/id' path, or None."""
        data = self.store.get(path)
        return dict(data) if data is not None else None

    def ids(self, collection):
        return sorted(p.rsplit("/", 1)[1] for p in self.store
                      if p.startswith(collection + "/"))


def install(monkeypatch, ledger, clock=None):
    """Point `ledger` at a fresh fake db and clock. Returns the FakeFirestore.

    `ledger._now` is redirected to the same clock so the module's TTL and
    window arithmetic moves with the timestamps the fake writes.
    """
    db = FakeFirestore(clock)
    monkeypatch.setattr(ledger, "init_db", lambda: db)
    monkeypatch.setattr(ledger, "_now", db.clock)
    return db


__all__ = ["Clock", "FakeFirestore", "install"]
