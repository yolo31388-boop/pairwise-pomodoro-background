import pytest
import mobile.pomodoro as mod

CASES = [
    ("pmo_absolute_clock", (1,)),
    ("pmo_pause_dedup", (1,)),
    ("pmo_round_snapshot", (1,)),
    ("pmo_long_break", (1,)),
    ("pmo_persist", (1,)),
    ("pmo_alert_compensate", (1,)),
    ("load_pomodoro", (1,)),
    ("build_pomodoro", (1,)),
    ("render_pomodoro", (1,)),
    ("validate_pomodoro", (1,)),
    ("metrics_pomodoro", (1,)),
    ("audit_pomodoro", (1,)),
    ("fallback_pomodoro", (1,)),
    ("determinism_pomodoro", (1,)),
    ("replay_pomodoro", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
