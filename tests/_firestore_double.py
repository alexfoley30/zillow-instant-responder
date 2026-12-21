"""An in-memory stand-in for the Firestore client, for tests that need to see
what the ledger actually WROTE.

Not a fixture of invented data: it is a double for the one external service,
implementing only the client surface this codebase really uses -
document().create()/set()/get()/delete() and collection().where().limit()
.stream() - with the two behaviours the ledger's idempotency depends on:

  * create() on an existing document raises google.api_core AlreadyExists
    (ledger.py: "We never decide to send based on anything except winning
    that create")
  * SERVER_TIMESTAMP resolves to a real datetime at write time, so the
    48h content-hash window and the stale-thread ages are computable.

Tests put production-shaped documents in `.data` and read production-shaped
documents back out of it.
"""
from datetime import datetime, timezone

from firebase_admin import firestore
from google.api_core.exceptions import AlreadyExists


def _utcnow():
    return datetime.now(timezone.utc)


class _Snap:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return dict(self._data) if self._data is not None else None

    def get(self, field):
        return (self._data or {}).get(field)


class _DocRef:
    def __init__(self, db, collection, doc_id):
        self._db = db
        self._coll = collection
        self.id = doc_id

    @property
    def _bucket(self):
        return self._db.data.setdefault(self._coll, {})

    def create(self, data):
        if self.id in self._bucket:
            raise AlreadyExists(f"Document already exists: {self._coll}/{self.id}")
        self._bucket[self.id] = self._db._resolve(data)
        self._db.writes.append(("create", self._coll, self.id, dict(data)))

    def set(self, data, merge=False):
        resolved = self._db._resolve(data)
        if merge and self.id in self._bucket:
            self._bucket[self.id].update(resolved)
        else:
            self._bucket[self.id] = resolved
        self._db.writes.append(("set", self._coll, self.id, dict(data)))

    def update(self, data):
        self.set(data, merge=True)

    def get(self):
        return _Snap(self.id, self._bucket.get(self.id))

    def delete(self):
        self._bucket.pop(self.id, None)
        self._db.writes.append(("delete", self._coll, self.id, {}))


def _matches(doc, field, op, value):
    actual = doc.get(field)
    if op == "==":
        return actual == value
    if op == "in":
        return actual in value
    if op == "!=":
        return actual != value
    raise NotImplementedError(f"firestore double: unsupported operator {op!r}")


class _Query:
    def __init__(self, db, collection, filters=None, limit=None):
        self._db = db
        self._coll = collection
        self._filters = list(filters or [])
        self._limit = limit

    def where(self, field=None, op=None, value=None, filter=None):  # noqa: A002
        if filter is not None:
            field, op, value = filter.field_path, filter.op_string, filter.value
        return _Query(self._db, self._coll,
                      self._filters + [(field, op, value)], self._limit)

    def limit(self, n):
        return _Query(self._db, self._coll, self._filters, n)

    def stream(self):
        out = []
        for doc_id, doc in self._db.data.get(self._coll, {}).items():
            if all(_matches(doc, f, o, v) for f, o, v in self._filters):
                out.append(_Snap(doc_id, doc))
        return iter(out[:self._limit] if self._limit else out)

    def document(self, doc_id):
        return _DocRef(self._db, self._coll, doc_id)


class FakeFirestore:
    """`data` is {collection_name: {doc_id: {field: value}}}."""

    def __init__(self, data=None, now=None):
        self.data = {k: {i: dict(d) for i, d in v.items()}
                     for k, v in (data or {}).items()}
        self.now = now or _utcnow
        self.writes = []

    def collection(self, name):
        return _Query(self, name)

    def _resolve(self, data):
        stamped = self.now()
        return {k: (stamped if v is firestore.SERVER_TIMESTAMP else v)
                for k, v in data.items()}
