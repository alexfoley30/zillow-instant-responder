"""A Firestore stand-in faithful enough to test the ledger's gates for real.

The ledger's whole idempotency story rests on Firestore semantics the existing
tests never exercise: every responder test monkeypatches `reserve_send` to
return "acquired", so THE send lock ("no lock, no send. Ever." - ledger
docstring) has never run in a test. Same for `claim_content_hash` and
`takeover_send`.

What this emulates, and why each piece matters here:

* ``create()`` raises :class:`AlreadyExists` when the document exists. That is
  the idempotency primitive the ledger is built on.
* ``SERVER_TIMESTAMP`` resolves to a real aware-UTC ``datetime`` at write
  time, the way Firestore resolves it server-side, so the TTL arithmetic in
  ``reserve_send`` / ``claim_content_hash`` runs on real datetimes.
* ``Increment`` resolves against the stored value, so `attempts` counts.
* ``set(..., merge=True)`` merges; ``merge=False`` replaces the document.
* Transactions buffer writes and apply them on commit, and expose enough of
  the private protocol (``_begin``/``_commit``/``_rollback``/``_max_attempts``)
  that the REAL ``firestore.transactional`` decorator drives them - the
  decorator is not stubbed out.
* ``where()`` accepts both the keyword ``FieldFilter`` form (the ledger's
  thread queries) and the positional form (its label/stale-doc sweeps).

Documents are plain dicts, so a test can assert on exactly what the
production code wrote.
"""

import copy
from datetime import datetime, timezone

from firebase_admin import firestore
from google.api_core.exceptions import AlreadyExists


def _resolve(value, previous):
    """Apply Firestore's write-time sentinels the way the server would."""
    if value is firestore.SERVER_TIMESTAMP:
        return datetime.now(timezone.utc)
    if isinstance(value, firestore.Increment):
        return (previous or 0) + value.value
    return value


def _apply(target: dict, patch: dict) -> dict:
    for key, value in patch.items():
        target[key] = _resolve(value, target.get(key))
    return target


class FakeSnapshot:
    def __init__(self, doc_id, data):
        self.id = doc_id
        self.reference = None
        self._data = data

    @property
    def exists(self):
        return self._data is not None

    def to_dict(self):
        return copy.deepcopy(self._data) if self._data is not None else None

    def get(self, field):
        if self._data is None:
            raise KeyError(field)
        return self._data.get(field)


class FakeDocRef:
    def __init__(self, store: dict, doc_id: str):
        self._store = store
        self.id = doc_id

    def create(self, data: dict):
        if self.id in self._store:
            raise AlreadyExists(f"document {self.id} already exists")
        self._store[self.id] = _apply({}, data)

    def get(self, transaction=None):
        return FakeSnapshot(self.id, self._store.get(self.id))

    def set(self, data: dict, merge: bool = False):
        if merge:
            _apply(self._store.setdefault(self.id, {}), data)
        else:
            self._store[self.id] = _apply({}, data)

    def update(self, data: dict):
        if self.id not in self._store:
            raise KeyError(self.id)
        _apply(self._store[self.id], data)

    def delete(self):
        self._store.pop(self.id, None)


def _matches(data: dict, field, op, value) -> bool:
    actual = data.get(field)
    if op == "==":
        return actual == value
    if op == "in":
        return actual in value
    if op == "<":
        return actual is not None and actual < value
    if op == ">":
        return actual is not None and actual > value
    raise NotImplementedError(f"fake Firestore has no operator {op!r}")


class FakeQuery:
    def __init__(self, store: dict, conditions=(), limit=None):
        self._store = store
        self._conditions = list(conditions)
        self._limit = limit

    def where(self, field=None, op=None, value=None, filter=None):  # noqa: A002
        if filter is not None:
            # FieldFilter keeps its arguments on private attributes; the
            # public pb form is what the real client serializes.
            field = getattr(filter, "field_path", None)
            op = getattr(filter, "op_string", None)
            value = getattr(filter, "value", None)
        return FakeQuery(self._store, self._conditions + [(field, op, value)],
                         self._limit)

    def limit(self, n):
        return FakeQuery(self._store, self._conditions, n)

    def stream(self, transaction=None):
        out = []
        for doc_id, data in list(self._store.items()):
            if all(_matches(data, *c) for c in self._conditions):
                out.append(FakeSnapshot(doc_id, copy.deepcopy(data)))
            if self._limit is not None and len(out) >= self._limit:
                break
        return iter(out)

    def document(self, doc_id):
        return FakeDocRef(self._store, doc_id)


class FakeTransaction:
    """Buffers writes until commit, like a real Firestore transaction.

    The private members are what ``firestore.transactional`` drives; keeping
    them means the real decorator wraps ``takeover_send``'s body in the test.
    """

    _read_only = False
    _max_attempts = 5

    def __init__(self):
        self._id = None
        self._writes = []

    def _clean_up(self):
        self._writes = []
        self._id = None

    def _begin(self, retry_id=None):
        self._id = b"fake-txn"

    def _commit(self):
        for ref, patch in self._writes:
            ref.update(patch)
        self._writes = []
        self._id = None
        return []

    def _rollback(self):
        self._writes = []
        self._id = None

    def update(self, ref, patch):
        self._writes.append((ref, patch))

    def set(self, ref, patch, merge=False):
        self._writes.append((ref, patch))


class FakeFirestore:
    """``collections`` maps a collection name to {doc_id: document dict}."""

    def __init__(self, collections: dict = None):
        self.collections = {k: copy.deepcopy(v)
                            for k, v in (collections or {}).items()}

    def collection(self, name):
        return FakeQuery(self.collections.setdefault(name, {}))

    def transaction(self):
        return FakeTransaction()

    def doc(self, collection, doc_id):
        """The raw stored document, for assertions."""
        return self.collections.get(collection, {}).get(doc_id)

    def ids(self, collection):
        return sorted(self.collections.get(collection, {}))


def install(monkeypatch, ledger, collections: dict = None) -> FakeFirestore:
    """Point the ledger at a fresh fake Firestore and hand it back."""
    db = FakeFirestore(collections)
    monkeypatch.setattr(ledger, "init_db", lambda: db)
    return db
