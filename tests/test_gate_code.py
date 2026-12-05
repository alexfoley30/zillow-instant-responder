import rules
import templates as T


def test_gate_code_parsed_from_fact_sheet():
    md = "- Gate code (community gate): #1234 (owner text)\n- Pets: all"
    assert rules.gate_code(md) == "#1234"
    assert rules.gate_code("no code here") is None
    assert rules.gate_code(None) is None


def test_reminder_and_confirmation_carry_gate_code():
    r = T.showing_reminder_soon("Ashley", "4627 E Night Glow Dr", "Monday at 11:00 AM",
                                "Alex Foley", gate_code="#1234")
    assert "Gate code: #1234" in r
    c = T.booking_confirmation("Ashley", "4627 E Night Glow Dr", "Monday at 11:00 AM",
                               "Alex Foley", gate_code="#1234")
    assert "Gate code: #1234" in c and "You're all set" in c


def test_no_gate_line_without_code():
    r = T.showing_reminder_soon("Ashley", "1 Main St", "Monday", "Alex Foley")
    assert "Gate code" not in r and "   1 Main St\n\nI'll meet you there" in r
    c = T.booking_confirmation("Ashley", "1 Main St", "Monday", "Alex Foley")
    assert "(Arizona time)\n\nI'll meet you there" in c
