"""番茄钟六项修复的行为回归测试（与仓库自带契约测试互补）。"""

import json

import pytest

import mobile.pomodoro as p


# --------------------------------------------------------------------------- #
# 1. 计时按绝对时刻
# --------------------------------------------------------------------------- #

def test_absolute_clock_background_freeze_keeps_elapsed_time():
    r = p.pmo_absolute_clock(1)
    assert r["all_requirements_met"] is True
    assert r["fixed"]["remaining_on_wake"] == 0.0
    assert r["naive"]["remaining_seconds"] > 0.0, "旧实现冻结后误以为还剩 22 分钟"


def test_absolute_clock_alert_compensated_with_lateness():
    r = p.pmo_absolute_clock(1)
    alert = r["fixed"]["alert"]
    assert alert["fired"] is True
    assert alert["compensated"] is True
    assert alert["lateness_seconds"] == 2.0 * p.MINUTE
    assert r["fixed"]["alert_fired_once"] is True


def test_absolute_clock_remaining_is_deadline_minus_now():
    state = p.new_state(p.PomodoroConfig(), "focus", 1, p.DEMO_EPOCH)
    assert p.remaining_at(state, p.DEMO_EPOCH + 3 * p.MINUTE) == 22 * p.MINUTE
    # 跨过截止时刻后剩余为 0，而不是负数、也不会因“少 tick”而回弹。
    assert p.remaining_at(state, p.DEMO_EPOCH + 30 * p.MINUTE) == 0.0


@pytest.mark.parametrize("offset_minutes", [0, 3, 10, 24.5, 25, 40])
def test_absolute_clock_monotonic_remaining(offset_minutes):
    state = p.new_state(PomodoroConfig() if False else p.PomodoroConfig(), "focus", 1, p.DEMO_EPOCH)
    expected = max(0.0, 25 * p.MINUTE - offset_minutes * p.MINUTE)
    assert p.remaining_at(state, p.DEMO_EPOCH + offset_minutes * p.MINUTE) == expected


# --------------------------------------------------------------------------- #
# 2. 暂停按累计扣减
# --------------------------------------------------------------------------- #

def test_pause_freezes_and_resume_shifts_deadline():
    r = p.pmo_pause_dedup(1)
    assert r["all_requirements_met"] is True
    assert r["fixed"]["remaining_during_pause"] == 15 * p.MINUTE
    assert r["fixed"]["remaining_on_resume"] == 15 * p.MINUTE
    assert r["fixed"]["deadline_shift_seconds"] == 5 * p.MINUTE


def test_pause_seconds_not_counted_by_naive_path():
    r = p.pmo_pause_dedup(1)
    assert r["naive"]["remaining_on_resume"] == 10 * p.MINUTE
    assert r["fixed"]["remaining_on_resume"] > r["naive"]["remaining_on_resume"]


@pytest.mark.parametrize("paused_minutes", [1, 5, 12, 40])
def test_pause_accumulation_any_duration(paused_minutes):
    cfg = p.PomodoroConfig()
    state = p.new_state(cfg, "focus", 1, p.DEMO_EPOCH)
    state = p.pause_timer(state, p.DEMO_EPOCH + 10 * p.MINUTE)
    state = p.resume_timer(
        state, p.DEMO_EPOCH + (10 + paused_minutes) * p.MINUTE
    )
    assert p.remaining_at(state, p.DEMO_EPOCH + (10 + paused_minutes) * p.MINUTE) == 15 * p.MINUTE
    assert state["pause_accumulated"] == pytest.approx(paused_minutes * p.MINUTE)
    assert state["deadline"] - (p.DEMO_EPOCH + 25 * p.MINUTE) == pytest.approx(
        paused_minutes * p.MINUTE
    )


def test_multiple_pauses_accumulate():
    cfg = p.PomodoroConfig()
    state = p.new_state(cfg, "focus", 1, p.DEMO_EPOCH)
    for pause_at, duration in ((5 * p.MINUTE, 2 * p.MINUTE), (12 * p.MINUTE, 3 * p.MINUTE)):
        state = p.pause_timer(state, p.DEMO_EPOCH + pause_at)
        state = p.resume_timer(state, p.DEMO_EPOCH + pause_at + duration)
    assert state["pause_accumulated"] == 5 * p.MINUTE
    assert state["deadline"] == p.DEMO_EPOCH + 25 * p.MINUTE + 5 * p.MINUTE


def test_paused_timer_does_not_tick_down():
    cfg = p.PomodoroConfig()
    state = p.pause_timer(p.new_state(cfg, "focus", 1, p.DEMO_EPOCH), p.DEMO_EPOCH + 5 * p.MINUTE)
    assert p.remaining_at(state, p.DEMO_EPOCH + 5 * p.MINUTE) == 20 * p.MINUTE
    assert p.remaining_at(state, p.DEMO_EPOCH + 40 * p.MINUTE) == 20 * p.MINUTE


# --------------------------------------------------------------------------- #
# 3. 参数按轮次快照
# --------------------------------------------------------------------------- #

def test_round_snapshot_current_round_unchanged():
    r = p.pmo_round_snapshot(1)
    assert r["all_requirements_met"] is True
    assert r["fixed"]["round_1_snapshot_minutes"] == 25.0
    assert r["fixed"]["round_1_remaining_at_change"] == 15 * p.MINUTE
    assert r["fixed"]["round_1_end_time_view"] == r["fixed"]["round_1_deadline"]


def test_round_snapshot_next_round_uses_new_duration():
    r = p.pmo_round_snapshot(1)
    assert r["fixed"]["round_2_focus_minutes"] == 30.0
    assert r["fixed"]["round_2_duration_seconds"] == 30 * p.MINUTE


def test_round_snapshot_naive_end_time_mismatch():
    r = p.pmo_round_snapshot(1)
    assert r["naive"]["end_time_mismatch_seconds"] == 5 * p.MINUTE
    assert r["naive"]["remaining_shown"] > r["fixed"]["round_1_remaining_at_change"]


def test_config_change_applies_only_to_next_round_engine():
    cfg = p.PomodoroConfig()
    engine = p.PomodoroEngine(cfg)
    engine.start(p.DEMO_EPOCH)
    original_deadline = engine.state["deadline"]
    engine.set_config({
        "focus_minutes": 30,
        "short_break_minutes": 5,
        "long_break_minutes": 15,
        "long_break_every": 2,
    })
    # 当前轮：仍然是 25 分钟，结束时刻不变。
    assert engine.state["config_snapshot"]["focus_minutes"] == 25
    assert engine.state["deadline"] == original_deadline
    # 下一轮（当前轮结束后的休息，时长用短休 5 分钟；配置已被记录）。
    assert engine.state["config_latest"]["focus_minutes"] == 30
    finished = engine.complete(original_deadline)
    assert finished["next"]["phase"] == "short_break"
    assert finished["next"]["config_snapshot"]["focus_minutes"] == 30


# --------------------------------------------------------------------------- #
# 4. 长休按轮次推导
# --------------------------------------------------------------------------- #

def test_long_break_every_second_round_is_15_minutes():
    r = p.pmo_long_break(1)
    assert r["all_requirements_met"] is True
    events = r["fixed"]["events"]
    assert [e["break_phase"] for e in events] == [
        "short_break", "long_break", "short_break", "long_break", "short_break"
    ]
    assert events[1]["break_minutes"] == 15.0
    assert events[3]["break_minutes"] == 15.0


def test_naive_long_break_always_five_minutes():
    r = p.pmo_long_break(1)
    assert all(e["break_minutes"] == 5.0 for e in r["naive"]["events"])
    assert r["naive"]["always_short_break"] is True


@pytest.mark.parametrize("every", [1, 2, 3, 4])
def test_derive_break_phase_follows_every(every):
    cfg = p.PomodoroConfig.from_mapping({
        "focus_minutes": 25,
        "short_break_minutes": 5,
        "long_break_minutes": 15,
        "long_break_every": every,
    })
    kinds = [p.derive_break_phase(n, cfg) for n in range(1, 9)]
    assert [k for k in kinds if k == "long_break"] == [
        "long_break" for _ in range(8 // every)
    ]
    for n in range(1, 9):
        expected = "long_break" if n % every == 0 else "short_break"
        assert kinds[n - 1] == expected


# --------------------------------------------------------------------------- #
# 5. 状态按持久化
# --------------------------------------------------------------------------- #

def test_persist_restore_keeps_absolute_remaining(tmp_path):
    r = p.pmo_persist(1, path=tmp_path / "pomodoro.json")
    assert r["all_requirements_met"] is True
    assert r["fixed"]["remaining_delta_seconds"] == 0.0
    assert r["fixed"]["after_restore"]["remaining_seconds"] == 12 * p.MINUTE
    assert r["naive"]["remaining_seconds"] == 25 * p.MINUTE


def test_persist_document_contains_all_six_fields(tmp_path):
    r = p.pmo_persist(1, path=tmp_path / "pomodoro.json")
    document = json.loads((tmp_path / "pomodoro.json").read_text(encoding="utf-8"))
    assert document["deadline"] > 0
    assert document["config_snapshot"]["focus_minutes"] == 25
    assert document["pause_accumulated"] == 5 * p.MINUTE
    assert document["completed_focus_rounds"] == 0
    assert document["alert_scheduled_at"] == document["deadline"]
    assert document["fingerprint"] == r["fixed"]["saved_fingerprint"]


def test_persist_round_trip_after_config_change(tmp_path):
    cfg = p.PomodoroConfig()
    engine = p.PomodoroEngine(cfg, store=p.PomodoroStore(tmp_path / "pomodoro.json"))
    engine.start(p.DEMO_EPOCH)
    engine.set_config({
        "focus_minutes": 30,
        "short_break_minutes": 5,
        "long_break_minutes": 15,
        "long_break_every": 2,
    })
    engine.save(p.DEMO_EPOCH + 10 * p.MINUTE)
    restored = p.restore_engine(
        p.PomodoroStore(tmp_path / "pomodoro.json"),
        now=p.DEMO_EPOCH + 10 * p.MINUTE,
    )
    assert restored["restored"] is True
    assert restored["state"]["config_snapshot"]["focus_minutes"] == 25
    assert restored["state"]["config_latest"]["focus_minutes"] == 30
    assert restored["remaining_seconds"] == 15 * p.MINUTE


def test_persist_corrupted_file_raises_structured_error(tmp_path):
    path = tmp_path / "pomodoro.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(p.PomodoroError) as excinfo:
        p.PomodoroStore(path).load()
    assert excinfo.value.code == "store_corrupt"


# --------------------------------------------------------------------------- #
# 6. 提醒按调度补偿
# --------------------------------------------------------------------------- #

def test_alert_compensated_on_late_wake():
    r = p.pmo_alert_compensate(1)
    assert r["all_requirements_met"] is True
    assert r["fixed"]["lateness_seconds"] == 4 * p.MINUTE
    assert r["fixed"]["compensated"] is True
    assert r["fixed"]["event_count"] == 1


def test_alert_fires_only_once():
    scheduler = p.AlertScheduler(p.DEMO_EPOCH + 25 * p.MINUTE)
    first = scheduler.check(p.DEMO_EPOCH + 29 * p.MINUTE)
    second = scheduler.check(p.DEMO_EPOCH + 31 * p.MINUTE)
    assert first["fired"] is True
    assert second["fired"] is False and second["duplicate"] is True


def test_alert_restored_after_reboot_is_rescheduled():
    state = p.new_state(p.PomodoroConfig(), "focus", 1, p.DEMO_EPOCH)
    restored = p.restore_engine(state, now=p.DEMO_EPOCH + 30 * p.MINUTE)
    assert restored["alert_event"]["fired"] is True
    assert restored["overdue"] is True
    assert restored["alert_event"]["lateness_seconds"] == 5 * p.MINUTE


def test_alert_not_fired_before_deadline():
    scheduler = p.AlertScheduler(p.DEMO_EPOCH + 25 * p.MINUTE)
    early = scheduler.check(p.DEMO_EPOCH + 20 * p.MINUTE)
    assert early["fired"] is False and early["reason"] == "not_due"
    assert early["due_in_seconds"] == 5 * p.MINUTE


# --------------------------------------------------------------------------- #
# 生命周期入口
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("name", p.ENTRY_POINTS)
def test_each_entry_returns_ok_report(name):
    report = getattr(p, name)(1)
    assert isinstance(report, dict)
    assert report["ok"] is True
    assert report["all_requirements_met"] is True
    assert report["failed_checks"] == []


def test_report_supports_attribute_access():
    report = p.pmo_pause_dedup(1)
    assert report.principle == "pause_dedup"
    assert report.fixed.pause_accumulated == 5 * p.MINUTE


def test_validate_rejects_bad_configs():
    report = p.validate_pomodoro(1)
    assert report["valid_config"] is True
    assert all(item["rejected"] for item in report["bad_configs"])
    assert all(item["rejected"] for item in report["bad_states"])


def test_build_sequence_budget():
    report = p.build_pomodoro(1)
    # 4 轮专注 + 4 段休息，其中每 2 轮一次长休：4*25 + 2*5 + 2*15 = 140 分钟
    assert report["total_seconds"] == 140 * p.MINUTE
    assert report["long_break_positions"] == [2, 4]


def test_audit_runs_all_stages_in_order():
    report = p.audit_pomodoro(1)
    assert report["event_count"] == len(p.AUDIT_STAGES)
    assert [e["stage"] for e in report["events"]] == list(p.AUDIT_STAGES)


def test_fallback_scenarios_all_safe():
    report = p.fallback_pomodoro(1)
    assert report["all_safe"] is True
    assert len(report["outcomes"]) == len(p.FALLBACK_SCENARIOS)


def test_determinism_and_replay():
    det = p.determinism_pomodoro(1)
    rep = p.replay_pomodoro(1)
    assert det["deterministic"] is True
    assert rep["deterministic"] is True
    assert rep["step_matches"] == [True] * len(p.REPLAY_SCRIPT)


def test_metrics_aggregate_six_principles():
    report = p.metrics_pomodoro(1)
    assert report["principles"] == [
        "absolute_clock", "pause_dedup", "round_snapshot",
        "long_break", "persist", "alert_compensate",
    ]
    assert report["metrics"]["checks_failed"] == 0


def test_load_document_round_trip():
    report = p.load_pomodoro(1)
    assert report["json_round_trip"] is True
    assert report["view"]["phase"] == "short_break"
    assert report["state"]["completed_focus_rounds"] == 2


# --------------------------------------------------------------------------- #
# 引擎便利 API 与边界
# --------------------------------------------------------------------------- #

def test_engine_toggle_round_trip():
    engine = p.PomodoroEngine(p.PomodoroConfig())
    engine.start(p.DEMO_EPOCH)
    assert engine.toggle(p.DEMO_EPOCH + 10 * p.MINUTE)["status"] == "paused"
    resumed = engine.toggle(p.DEMO_EPOCH + 15 * p.MINUTE)
    assert resumed["status"] == "running"
    assert resumed["pause_accumulated"] == 5 * p.MINUTE


def test_engine_display_uses_snapshot_after_config_change():
    engine = p.PomodoroEngine(p.PomodoroConfig())
    engine.start(p.DEMO_EPOCH)
    engine.update_config(focus_minutes=40)
    view = engine.display(p.DEMO_EPOCH + 10 * p.MINUTE)
    assert view["display"] == "15:00", "当前轮仍是 25 分钟"
    assert view["config_snapshot"]["focus_minutes"] == 25
    assert view["config_latest"]["focus_minutes"] == 40


def test_paused_engine_never_fires_alert():
    engine = p.PomodoroEngine(p.PomodoroConfig())
    engine.start(p.DEMO_EPOCH)
    engine.pause(p.DEMO_EPOCH + 10 * p.MINUTE)
    view = engine.tick(p.DEMO_EPOCH + 60 * p.MINUTE)
    assert view["alert_event"]["fired"] is False
    assert view["alert_event"]["reason"] == "paused"
    assert view["remaining_seconds"] == 15 * p.MINUTE


def test_restore_paused_state_does_not_compensate():
    state = p.pause_timer(
        p.new_state(p.PomodoroConfig(), "focus", 1, p.DEMO_EPOCH),
        p.DEMO_EPOCH + 10 * p.MINUTE,
    )
    restored = p.restore_engine(state, now=p.DEMO_EPOCH + 60 * p.MINUTE)
    assert restored["alert_event"]["fired"] is False
    assert restored["overdue"] is False
    assert restored["remaining_seconds"] == 15 * p.MINUTE


def test_power_save_wake_same_result_as_tick():
    engine = p.PomodoroEngine(p.PomodoroConfig())
    engine.start(p.DEMO_EPOCH)
    a = engine.tick(p.DEMO_EPOCH + 30 * p.MINUTE, power_save=True)
    engine2 = p.PomodoroEngine(p.PomodoroConfig())
    engine2.start(p.DEMO_EPOCH)
    b = engine2.tick(p.DEMO_EPOCH + 30 * p.MINUTE)
    assert a["remaining_seconds"] == b["remaining_seconds"] == 0.0
    assert a["alert_event"]["fired"] is True
    assert a["alert_event"]["wake_source"] == "power_save_wakeup"
    assert abs(a["alert_event"]["lateness_seconds"] - 5 * p.MINUTE) < 1e-6


def test_double_complete_before_due_is_structured_error():
    state = p.new_state(p.PomodoroConfig(), "focus", 1, p.DEMO_EPOCH)
    with pytest.raises(p.PomodoroError) as excinfo:
        p.complete_round(state, p.DEMO_EPOCH + 10 * p.MINUTE)
    assert excinfo.value.code == "not_due"


def test_complete_paused_round_is_rejected():
    state = p.pause_timer(
        p.new_state(p.PomodoroConfig(), "focus", 1, p.DEMO_EPOCH),
        p.DEMO_EPOCH + 10 * p.MINUTE,
    )
    with pytest.raises(p.PomodoroError) as excinfo:
        p.complete_round(state, p.DEMO_EPOCH + 40 * p.MINUTE)
    assert excinfo.value.code == "paused"


def test_store_clear_and_cancel():
    store = p.MemoryStore()
    engine = p.PomodoroEngine(p.PomodoroConfig(), store=store)
    engine.start(p.DEMO_EPOCH)
    engine.save(p.DEMO_EPOCH)
    assert store.clear()["cleared"] is True
    assert store.load()["exists"] is False
    scheduler = p.AlertScheduler(p.DEMO_EPOCH + 25 * p.MINUTE)
    scheduler.cancel()
    assert scheduler.is_due(p.DEMO_EPOCH + 30 * p.MINUTE) is False
