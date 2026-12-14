"""A faithful in-memory stand-in for the Firestore client ledger.py talks to.

Only the behaviours the ledger actually depends on, and each one matching the
real client rather than a convenient simplification — because every gate in
ledger.py is built on exact client semantics:

  * document().create() raises AlreadyExists and writes NOTHING (that raise is
    the idempotency primitive the send lock is built on)
  * DocumentSnapshot.get(field) raises KeyError for a missing field
  * SERVER_TIMESTAMP is resolved at write time, the way the server does, so a
    doc read back carries a real datetime to compare against
  * Increment(n) resolves against the stored value
  * set(merge=True) merges, set() replaces
  * where(filter=FieldFilter(...)) actually filters

Seed docs with explicit datetimes ("this doc was reserved 40 minutes ago");
anything written during the test gets a resolved server timestamp.
"""

from datetime import datetime, timezone

from google.api_core.exceptions import AlreadyExists
from google.cloud.firestore_v1.transforms import Increment, Sentinel


def _resolve(fields, existing):
    out = {}
    for k, v in fields.items():
        if isinstance(v, Sentinel):
            out[k] = datetime.now(timezone.utc)
        elif isinstance(v, Increment):
            out[k] = (existing or {}).get(k, 0) + v.value
        else:
            out[k] = v
    return out


class Snapshot:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data
        self.exists = data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None

    def get(self, field):
        if self._data is None or field not in self._data:
            raise KeyError(field)
        return self._data[field]


class DocRef:
    def __init__(self, store, path):
        self._store = store
        self._path = path

    @property
    def id(self):
        return self._path.split("/", 1)[1]

    def create(self, fields):
        if self._path in self._store:
            raise AlreadyExists(self._path)
        self._store[self._path] = _resolve(fields, None)

    def get(self, transaction=None):
        return Snapshot(self.id, self._store.get(self._path))

    def set(self, fields, merge=False):
        base = self._store.get(self._path, {}) if merge else {}
        self._store[self._path] = {**base, **_resolve(fields, base)}

    def update(self, fields):
        base = self._store[self._path]
        self._store[self._path] = {**base, **_resolve(fields, base)}

    def delete(self):
        self._store.pop(self._path, None)


class Query:
    def __init__(self, store, collection, filters=()):
        self._store = store
        self._collection = collection
        self._filters = tuple(filters)

    def where(self, *args, filter=None):  # noqa: A002 - matches the real API
        f = filter if filter is not None else args[0]
        return Query(self._store, self._collection, self._filters + (f,))

    def limit(self, n):
        return self

    def stream(self):
        prefix = self._collection + "/"
        for path, data in list(self._store.items()):
            if not path.startswith(prefix):
                continue
            if all(self._matches(f, data) for f in self._filters):
                yield Snapshot(path[len(prefix):], data)

    @staticmethod
    def _matches(f, data):
        value = data.get(f.field_path)
        if f.op_string == "==":
            return value == f.value
        if f.op_string == "in":
            return value in f.value
        raise NotImplementedError(f.op_string)


class Collection(Query):
    def document(self, doc_id):
        return DocRef(self._store, f"{self._collection}/{doc_id}")


class Transaction:
    """Enough of a Transaction for the real @firestore.transactional decorator
    to drive it, so the production code under test runs through the real
    wrapper and not a bypass."""

    _read_only = False
    _max_attempts = 1

    def __init__(self, store, fail_on_commit=None):
        self._store = store
        self._id = b"tx"
        self.committed = False
        self.rolled_back = False
        self._fail_on_commit = fail_on_commit

    def _clean_up(self):
        pass

    def _begin(self, retry_id=None):
        self._id = b"tx"

    def _commit(self):
        if self._fail_on_commit is not None:
            raise self._fail_on_commit
        self.committed = True
        return []

    def _rollback(self):
        self.rolled_back = True

    def update(self, ref, fields):
        ref.update(fields)


class FakeDB:
    def __init__(self, docs=None, fail_on_commit=None):
        # {"collection/doc_id": {...}} with real datetimes already in place.
        self.docs = dict(docs or {})
        self._fail_on_commit = fail_on_commit
        self.transactions = []

    def collection(self, name):
        return Collection(self.docs, name)

    def transaction(self):
        tx = Transaction(self.docs, self._fail_on_commit)
        self.transactions.append(tx)
        return tx


def install(monkeypatch, ledger, docs=None, fail_on_commit=None):
    """Point ledger.init_db at a FakeDB and hand it back."""
    db = FakeDB(docs, fail_on_commit)
    monkeypatch.setattr(ledger, "init_db", lambda: db)
    return db
