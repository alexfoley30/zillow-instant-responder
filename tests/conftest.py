import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(autouse=True)
def _no_live_gate_code_lookup(monkeypatch):
    """gate_code_for reads the fact sheet from Firestore; offline that read hangs.
    Tests never need a live gate code (test_gate_code covers the parse + copy)."""
    import responder
    monkeypatch.setattr(responder, "gate_code_for", lambda address: None)
