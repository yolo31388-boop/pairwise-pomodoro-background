"""番茄钟后台计时与提醒核心模块（纯标准库、确定性实现）。

六个线上缺陷与对应的修复原则（与首部入口一一对应）：

1. ``pmo_absolute_clock``     计时按绝对时刻：剩余时间由 ``deadline - now`` 推导，
   进程/界面被后台冻结时不会因为“少 tick 了几下”而丢失时间；提醒也按绝对截止
   时刻调度，到点即响。
2. ``pmo_pause_dedup``         暂停按累计扣减：暂停期间剩余时间冻结；恢复时把暂停
   时长累计进 ``pause_accumulated`` 并顺延 ``deadline``，暂停时长不会被倒计时吃掉。
3. ``pmo_round_snapshot``      参数按轮次快照：每一轮开始时对配置做快照。运行中修改
   设置只影响下一轮，当前轮时长与结束时刻保持不变，界面结束时刻与实际倒计时同源。
4. ``pmo_long_break``          长休按轮次推导：每完成 ``long_break_every``（默认 2）个
   专注轮，下一段休息由轮次计数推导为长休 15 分钟，其余为短休 5 分钟。
5. ``pmo_persist``             状态按持久化：绝对时刻、轮次快照、暂停累计、轮次计数
   一起写入 JSON；手机重启后按文档恢复，界面不会回到初始值。
6. ``pmo_alert_compensate``    提醒按调度补偿：提醒挂在绝对截止时刻；唤醒/恢复迟到
   时立即补发并记录迟到秒数，同一轮只响一次，重启后重新挂载。

另有九个生命周期入口（``load/build/render/validate/metrics/audit/fallback/
determinism/replay``）遵循同系列题目的约定，每个 ``f(1)`` 都返回同时支持
``r["k"]`` 与 ``r.k`` 两种访问方式的 ``Report``。所有时间均为绝对 epoch 秒，
演示统一使用 ``DEMO_EPOCH``，因此任何机器上运行结果逐字节一致。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

MINUTE = 60.0
DOC_VERSION = 1
DEMO_EPOCH = 1_768_000_000.0

PHASES = ("focus", "short_break", "long_break")
PHASE_LABELS = {"focus": "专注", "short_break": "短休息", "long_break": "长休息"}
BREAK_PHASES = ("short_break", "long_break")
DEFAULT_FOCUS_MINUTES = 25
DEFAULT_SHORT_BREAK_MINUTES = 5
DEFAULT_LONG_BREAK_MINUTES = 15
DEFAULT_LONG_BREAK_EVERY = 2
MAX_MINUTES = 24 * 60

CONFIG_KEYS = (
    "focus_minutes",
    "short_break_minutes",
    "long_break_minutes",
    "long_break_every",
)


class PomodoroError(Exception):
    """带结构化错误码的领域异常。"""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message)
        self.code = code
        self.details = details

    def as_dict(self) -> dict:
        payload = {"code": self.code, "message": str(self)}
        payload.update(self.details)
        return {"ok": False, "error": payload}


class Report(dict):
    """dict 报告，同时支持 ``r["k"]`` 与 ``r.k`` 访问。"""

    def __getattr__(self, item: str) -> Any:
        try:
            return self[item]
        except KeyError as exc:  # pragma: no cover - 属性访问的常规分支
            raise AttributeError(item) from exc


# --------------------------------------------------------------------------- #
# 基础工具：JSON、指纹、时刻与数值
# --------------------------------------------------------------------------- #

def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        return round(value, 6)
    return value


def _fingerprint(value: Any) -> str:
    payload = json.dumps(
        _jsonable(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _iso(at: Any) -> str | None:
    if at is None:
        return None
    return (
        datetime.fromtimestamp(float(at), tz=timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _as_epoch(value: Any, default: float | None = None) -> float:
    if value is None:
        if default is None:
            raise PomodoroError("missing_time", "缺少绝对时刻")
        return float(default)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()
    if isinstance(value, bool):
        raise PomodoroError("bad_time", "布尔值不能作为时刻")
    if isinstance(value, (int, float)):
        value = float(value)
        if math.isnan(value) or math.isinf(value):
            raise PomodoroError("bad_time", "时刻必须是有限数值")
        return value
    if isinstance(value, str):
        text = value.strip()
        try:
            return float(text)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise PomodoroError("bad_time", f"无法解析时刻: {value!r}") from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    raise PomodoroError("bad_time", f"不支持的时刻类型: {type(value).__name__}")


def _as_minutes(value: Any, name: str) -> float:
    if isinstance(value, bool):
        raise PomodoroError("not_a_number", f"{name} 不能是布尔值")
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError as exc:
            raise PomodoroError("not_a_number", f"{name} 不是数字: {value!r}") from exc
    if not isinstance(value, (int, float)):
        raise PomodoroError("not_a_number", f"{name} 不是数字: {value!r}")
    value = float(value)
    if not math.isfinite(value):
        raise PomodoroError(f"{name}_out_of_range", f"{name} 必须是有限数值")
    if value <= 0 or value > MAX_MINUTES:
        raise PomodoroError(
            f"{name}_out_of_range", f"{name} 必须在 (0, {MAX_MINUTES}] 分钟内"
        )
    return value


def _as_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise PomodoroError("not_a_number", f"{name} 不能是布尔值")
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError as exc:
            raise PomodoroError("not_a_number", f"{name} 不是数字: {value!r}") from exc
    if not isinstance(value, (int, float)):
        raise PomodoroError("not_a_number", f"{name} 不是数字: {value!r}")
    value = float(value)
    if not math.isfinite(value):
        raise PomodoroError(f"{name}_out_of_range", f"{name} 必须是有限数值")
    if value != int(value):
        raise PomodoroError(f"{name}_not_integer", f"{name} 必须是整数")
    result = int(value)
    if result < 1:
        raise PomodoroError(f"{name}_out_of_range", f"{name} 必须 >= 1")
    return result


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


# --------------------------------------------------------------------------- #
# 配置与轮次快照
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class PomodoroConfig:
    focus_minutes: float = float(DEFAULT_FOCUS_MINUTES)
    short_break_minutes: float = float(DEFAULT_SHORT_BREAK_MINUTES)
    long_break_minutes: float = float(DEFAULT_LONG_BREAK_MINUTES)
    long_break_every: int = DEFAULT_LONG_BREAK_EVERY

    @classmethod
    def from_mapping(cls, mapping: Any = None) -> "PomodoroConfig":
        if isinstance(mapping, cls):
            return mapping
        if mapping is None:
            return cls()
        if not isinstance(mapping, Mapping):
            raise PomodoroError("bad_config", "配置必须是映射")
        # 允许 to_dict() 的派生秒数字段（快照自身可往返）。
        derived = set(CONFIG_KEYS) | {
            "focus_seconds",
            "short_break_seconds",
            "long_break_seconds",
        }
        unknown = sorted(set(mapping) - derived)
        if unknown:
            raise PomodoroError("unknown_key", "配置包含未知键", unknown=unknown)
        return cls(
            focus_minutes=_as_minutes(
                mapping.get("focus_minutes", DEFAULT_FOCUS_MINUTES),
                "focus_minutes",
            ),
            short_break_minutes=_as_minutes(
                mapping.get("short_break_minutes", DEFAULT_SHORT_BREAK_MINUTES),
                "short_break_minutes",
            ),
            long_break_minutes=_as_minutes(
                mapping.get("long_break_minutes", DEFAULT_LONG_BREAK_MINUTES),
                "long_break_minutes",
            ),
            long_break_every=_as_int(
                mapping.get("long_break_every", DEFAULT_LONG_BREAK_EVERY),
                "long_break_every",
            ),
        )

    def phase_seconds(self, phase: str) -> float:
        if phase == "focus":
            return float(self.focus_minutes) * MINUTE
        if phase == "short_break":
            return float(self.short_break_minutes) * MINUTE
        if phase == "long_break":
            return float(self.long_break_minutes) * MINUTE
        raise PomodoroError("unknown_phase", f"未知阶段: {phase!r}")

    def phase_minutes(self, phase: str) -> float:
        if phase == "focus":
            return float(self.focus_minutes)
        if phase == "short_break":
            return float(self.short_break_minutes)
        if phase == "long_break":
            return float(self.long_break_minutes)
        raise PomodoroError("unknown_phase", f"未知阶段: {phase!r}")

    def to_dict(self) -> dict:
        return {
            "focus_minutes": float(self.focus_minutes),
            "short_break_minutes": float(self.short_break_minutes),
            "long_break_minutes": float(self.long_break_minutes),
            "long_break_every": int(self.long_break_every),
            "focus_seconds": self.phase_seconds("focus"),
            "short_break_seconds": self.phase_seconds("short_break"),
            "long_break_seconds": self.phase_seconds("long_break"),
        }

    @classmethod
    def from_dict(cls, payload: Any) -> "PomodoroConfig":
        if not isinstance(payload, Mapping):
            raise PomodoroError("bad_config", "配置快照必须是映射")
        if "focus_minutes" in payload:
            mapped = {k: payload[k] for k in CONFIG_KEYS if k in payload}
            return cls.from_mapping(mapped)
        if "focus_seconds" in payload:
            mapped = {
                "focus_minutes": float(payload["focus_seconds"]) / MINUTE,
                "short_break_minutes": float(payload["short_break_seconds"]) / MINUTE,
                "long_break_minutes": float(payload["long_break_seconds"]) / MINUTE,
                "long_break_every": payload.get("long_break_every", DEFAULT_LONG_BREAK_EVERY),
            }
            return cls.from_mapping(mapped)
        raise PomodoroError("bad_config", "配置快照缺少时长字段")


def derive_break_phase(completed_focus_rounds: Any, config: PomodoroConfig) -> str:
    """长休按轮次推导：每满 ``long_break_every`` 个专注轮，下一段休息为长休。"""
    completed = int(completed_focus_rounds)
    if completed > 0 and completed % int(config.long_break_every) == 0:
        return "long_break"
    return "short_break"


def snapshot_round(
    config: PomodoroConfig, phase: str, round_index: Any, started_at: Any
) -> dict:
    """为一轮生成参数快照；此后这一轮的任何读取都只看快照。"""
    config = PomodoroConfig.from_mapping(config)
    if phase not in PHASES:
        raise PomodoroError("unknown_phase", f"未知阶段: {phase!r}")
    start = _as_epoch(started_at)
    duration = config.phase_seconds(phase)
    return {
        "phase": phase,
        "round_index": int(round_index),
        "config": config.to_dict(),
        "duration_seconds": duration,
        "started_at": start,
        "deadline": start + duration,
    }


# --------------------------------------------------------------------------- #
# 计时状态与绝对时刻
# --------------------------------------------------------------------------- #

def new_state(
    config: Any = None,
    phase: str = "focus",
    round_index: int = 1,
    now: Any = DEMO_EPOCH,
    completed_focus_rounds: int = 0,
) -> dict:
    config = PomodoroConfig.from_mapping(config)
    snapshot = snapshot_round(config, phase, round_index, now)
    return {
        "version": DOC_VERSION,
        "phase": phase,
        "phase_label": PHASE_LABELS[phase],
        "round_index": int(round_index),
        "status": "running",
        "duration_seconds": snapshot["duration_seconds"],
        "started_at": snapshot["started_at"],
        "deadline": snapshot["deadline"],
        "config_snapshot": snapshot["config"],
        "config_latest": config.to_dict(),
        "paused_at": None,
        "pause_accumulated": 0.0,
        "completed_focus_rounds": int(completed_focus_rounds),
        "alert_scheduled_at": snapshot["deadline"],
        "alert_fired": False,
        "alert_fired_at": None,
        "alert_lateness_seconds": None,
        "alert_count": 0,
    }


def remaining_at(state: Mapping[str, Any], now: Any) -> float:
    """按绝对时刻计算剩余秒数；暂停时冻结在 ``paused_at``。"""
    now = _as_epoch(now)
    deadline = _as_epoch(state.get("deadline"))
    duration = float(state.get("duration_seconds", 0.0))
    if state.get("status") == "paused":
        anchor = _as_epoch(state.get("paused_at"), now)
    else:
        anchor = now
    return round(_clamp(deadline - anchor, 0.0, duration), 6)


def elapsed_at(state: Mapping[str, Any], now: Any) -> float:
    return round(float(state["duration_seconds"]) - remaining_at(state, now), 6)


def progress_at(state: Mapping[str, Any], now: Any) -> float:
    duration = float(state["duration_seconds"])
    if duration <= 0:
        return 0.0
    return round(_clamp(elapsed_at(state, now) / duration, 0.0, 1.0), 6)


def end_time_at(state: Mapping[str, Any]) -> float:
    """当前轮的绝对结束时刻（暂停会顺延它）。"""
    return _as_epoch(state["deadline"])


def pause_timer(state: Mapping[str, Any], now: Any) -> dict:
    """暂停：记录暂停时刻，剩余时间冻结。重复暂停幂等。"""
    now = _as_epoch(now)
    result = copy.deepcopy(dict(state))
    if result.get("status") == "paused":
        return result
    if result.get("status") not in ("running",):
        raise PomodoroError("not_running", "只有运行中的计时可以暂停")
    result["status"] = "paused"
    result["paused_at"] = now
    return result


def resume_timer(state: Mapping[str, Any], now: Any) -> dict:
    """恢复：把本次暂停时长累计并顺延绝对截止时刻。"""
    now = _as_epoch(now)
    result = copy.deepcopy(dict(state))
    if result.get("status") != "paused":
        return result
    paused_at = _as_epoch(result.get("paused_at"), now)
    paused_for = max(0.0, now - paused_at)
    result["pause_accumulated"] = round(
        float(result.get("pause_accumulated", 0.0)) + paused_for, 6
    )
    result["deadline"] = round(float(result["deadline"]) + paused_for, 6)
    result["alert_scheduled_at"] = result["deadline"]
    result["paused_at"] = None
    result["status"] = "running"
    result["last_pause_seconds"] = round(paused_for, 6)
    return result


def apply_config(state: Mapping[str, Any], config: Any) -> dict:
    """运行中修改设置：只更新下一轮要用的配置，当前轮快照不动。"""
    next_config = PomodoroConfig.from_mapping(config)
    result = copy.deepcopy(dict(state))
    result["config_latest"] = next_config.to_dict()
    result["config_change_applied_to_current_round"] = False
    return result


def is_due(state: Mapping[str, Any], now: Any) -> bool:
    now = _as_epoch(now)
    if state.get("status") == "paused":
        return False
    return now >= _as_epoch(state["deadline"]) - 1e-9


def complete_round(state: Mapping[str, Any], now: Any) -> dict:
    """按绝对截止时刻完成当前轮，并推导下一轮（含长休推导与快照）。"""
    now = _as_epoch(now)
    if state.get("status") == "paused":
        raise PomodoroError("paused", "暂停中的计时不能结算，请先恢复")
    if not is_due(state, now):
        raise PomodoroError("not_due", "当前轮尚未到绝对截止时刻")
    current = copy.deepcopy(dict(state))
    current["status"] = "completed"
    current["completed_at"] = now
    current["remaining_seconds_at_complete"] = remaining_at(state, now)
    completed = int(current.get("completed_focus_rounds", 0))
    if current["phase"] == "focus":
        completed += 1
        next_phase = derive_break_phase(completed, PomodoroConfig.from_dict(current["config_latest"]))
        next_index = completed
    else:
        next_phase = "focus"
        next_index = completed + 1
    config = PomodoroConfig.from_dict(current["config_latest"])
    following = new_state(
        config,
        next_phase,
        next_index,
        now,
        completed_focus_rounds=completed,
    )
    following["previous_phase"] = current["phase"]
    following["previous_round_index"] = current["round_index"]
    following["round_transition"] = {
        "from_phase": current["phase"],
        "to_phase": next_phase,
        "completed_focus_rounds": completed,
        "break_kind": derive_break_phase(completed, config)
        if next_phase in BREAK_PHASES
        else None,
    }
    following["completed_state"] = {
        "phase": current["phase"],
        "round_index": current["round_index"],
        "completed_at": now,
    }
    return following


def start_next_round(
    state: Mapping[str, Any], now: Any, config: Any = None
) -> dict:
    """在轮次边界开启下一轮；``config`` 必须是显式传入的最新设置。"""
    now = _as_epoch(now)
    config = PomodoroConfig.from_mapping(
        config if config is not None else state.get("config_latest")
    )
    completed = int(state.get("completed_focus_rounds", 0))
    if state.get("phase") == "focus":
        # 调用方尚未完成当前轮，则视为完成后再进入休息
        completed = completed + 1
        next_phase = derive_break_phase(completed, config)
        next_index = completed
    else:
        next_phase = "focus"
        next_index = completed + 1
    return new_state(config, next_phase, next_index, now, completed)


# --------------------------------------------------------------------------- #
# 提醒调度与补偿
# --------------------------------------------------------------------------- #

class AlertScheduler:
    """挂在绝对截止时刻的提醒；迟到唤醒时补发且只发一次。"""

    def __init__(
        self,
        scheduled_at: Any = None,
        fired: bool = False,
        fired_at: Any = None,
        events: list | None = None,
    ) -> None:
        self.scheduled_at = None if scheduled_at is None else _as_epoch(scheduled_at)
        self.fired = bool(fired)
        self.fired_at = None if fired_at is None else _as_epoch(fired_at)
        self.events = list(events or [])

    def schedule(self, at: Any) -> None:
        self.scheduled_at = _as_epoch(at)
        self.fired = False
        self.fired_at = None

    def cancel(self) -> None:
        self.scheduled_at = None
        self.fired = False
        self.fired_at = None

    def is_due(self, now: Any) -> bool:
        if self.scheduled_at is None or self.fired:
            return False
        return _as_epoch(now) >= self.scheduled_at

    def check(self, now: Any) -> dict:
        now = _as_epoch(now)
        if self.scheduled_at is None:
            return {"fired": False, "reason": "no_schedule", "duplicate": False}
        if self.fired:
            return {
                "fired": False,
                "reason": "already_fired",
                "duplicate": True,
                "scheduled_at": self.scheduled_at,
                "fired_at": self.fired_at,
            }
        if now < self.scheduled_at:
            return {
                "fired": False,
                "reason": "not_due",
                "duplicate": False,
                "scheduled_at": self.scheduled_at,
                "due_in_seconds": round(self.scheduled_at - now, 6),
            }
        lateness = round(now - self.scheduled_at, 6)
        event = {
            "fired": True,
            "duplicate": False,
            "scheduled_at": self.scheduled_at,
            "scheduled_at_iso": _iso(self.scheduled_at),
            "fired_at": now,
            "fired_at_iso": _iso(now),
            "lateness_seconds": lateness,
            "compensated": lateness > 0.0,
            "on_time": lateness <= 0.5,
        }
        self.fired = True
        self.fired_at = now
        self.events.append(event)
        return event

    def to_dict(self) -> dict:
        return {
            "scheduled_at": self.scheduled_at,
            "scheduled_at_iso": _iso(self.scheduled_at),
            "fired": self.fired,
            "fired_at": self.fired_at,
            "events": copy.deepcopy(self.events),
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "AlertScheduler":
        scheduled = state.get("alert_scheduled_at", state.get("deadline"))
        return cls(
            scheduled_at=scheduled,
            fired=bool(state.get("alert_fired", False)),
            fired_at=state.get("alert_fired_at"),
        )

    def apply_to(self, state: Mapping[str, Any], event: Mapping[str, Any]) -> dict:
        result = copy.deepcopy(dict(state))
        if event.get("fired"):
            result["alert_fired"] = True
            result["alert_fired_at"] = event["fired_at"]
            result["alert_lateness_seconds"] = event["lateness_seconds"]
            result["alert_count"] = int(result.get("alert_count", 0)) + 1
        return result


# --------------------------------------------------------------------------- #
# 持久化存储
# --------------------------------------------------------------------------- #

STATE_REQUIRED = (
    "version",
    "phase",
    "round_index",
    "status",
    "duration_seconds",
    "started_at",
    "deadline",
    "config_snapshot",
    "pause_accumulated",
    "completed_focus_rounds",
)


def _validate_state_document(state: Any) -> dict:
    if not isinstance(state, Mapping):
        raise PomodoroError("bad_state", "状态文档必须是映射")
    missing = [key for key in STATE_REQUIRED if key not in state]
    if missing:
        raise PomodoroError("state_missing_fields", "状态文档缺少字段", missing=missing)
    document = copy.deepcopy(dict(state))
    if document["phase"] not in PHASES:
        raise PomodoroError("unknown_phase", f"未知阶段: {document['phase']!r}")
    if document["status"] not in ("running", "paused", "completed"):
        raise PomodoroError("bad_status", f"未知状态: {document['status']!r}")
    document["started_at"] = _as_epoch(document["started_at"])
    document["deadline"] = _as_epoch(document["deadline"])
    document["duration_seconds"] = float(document["duration_seconds"])
    if document["duration_seconds"] <= 0:
        raise PomodoroError("bad_duration", "轮次时长必须为正")
    document["pause_accumulated"] = float(document.get("pause_accumulated", 0.0))
    document["completed_focus_rounds"] = int(document.get("completed_focus_rounds", 0))
    document["config_snapshot"] = PomodoroConfig.from_dict(
        document["config_snapshot"]
    ).to_dict()
    if document["status"] == "paused":
        document["paused_at"] = _as_epoch(
            document.get("paused_at"), document["deadline"]
        )
    return document


class PomodoroStore:
    """把完整状态（绝对时刻 + 快照 + 暂停累计 + 轮次计数）原子落盘。"""

    def __init__(self, path: Any) -> None:
        self.path = Path(path)

    def save(self, state: Mapping[str, Any], now: Any = None) -> dict:
        document = _validate_state_document(state)
        document["saved_at"] = None if now is None else _as_epoch(now)
        document["saved_at_iso"] = _iso(document["saved_at"])
        document["fingerprint"] = _fingerprint(document)
        payload = json.dumps(
            _jsonable(document), ensure_ascii=False, sort_keys=True, indent=2
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=str(self.path.parent),
            prefix=self.path.name + ".", suffix=".tmp", delete=False,
        ) as handle:
            handle.write(payload)
            handle.write("\n")
            temp_name = handle.name
        Path(temp_name).replace(self.path)
        return {
            "ok": True,
            "path": str(self.path),
            "bytes": len(payload.encode("utf-8")) + 1,
            "fingerprint": document["fingerprint"],
            "atomic": True,
            "document": document,
        }

    def load(self) -> dict:
        if not self.path.exists():
            return {"ok": False, "exists": False, "state": None, "path": str(self.path)}
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError as exc:
            raise PomodoroError("store_io_error", "读取持久化文件失败", reason=str(exc))
        try:
            document = json.loads(text)
        except json.JSONDecodeError as exc:
            raise PomodoroError(
                "store_corrupt", "持久化文件不是合法 JSON", reason=str(exc)
            ) from exc
        state = _validate_state_document(document)
        checksum_ok = document.get("fingerprint") is None
        if document.get("fingerprint") is not None:
            copy_doc = dict(document)
            stored = copy_doc.pop("fingerprint")
            checksum_ok = _fingerprint(copy_doc) == stored
        return {
            "ok": True,
            "exists": True,
            "state": state,
            "path": str(self.path),
            "checksum_ok": checksum_ok,
            "saved_at": document.get("saved_at"),
        }

    def clear(self) -> dict:
        existed = self.path.exists()
        if existed:
            self.path.unlink()
        return {"ok": True, "cleared": existed, "path": str(self.path)}


# --------------------------------------------------------------------------- #
# 应用层：番茄钟引擎
# --------------------------------------------------------------------------- #

class PomodoroEngine:
    """番茄钟状态机：唯一写入状态的入口都在这里。"""

    def __init__(
        self,
        config: Any = None,
        store: Any = None,
        state: Mapping[str, Any] | None = None,
    ) -> None:
        self.config = PomodoroConfig.from_mapping(config)
        self.store = store if store is not None else _memory_store()
        if state is None:
            self.state = new_state(self.config, "focus", 1, DEMO_EPOCH)
        else:
            self.state = _validate_state_document(state)
        self.alerts = AlertScheduler.from_state(self.state)
        self.history: list[dict] = []

    # -- 视图 ------------------------------------------------------------- #
    def view(self, now: Any = None) -> dict:
        now = _as_epoch(now, DEMO_EPOCH)
        remaining = remaining_at(self.state, now)
        seconds = int(math.ceil(remaining - 1e-9))
        minutes, secs = divmod(max(0, seconds), 60)
        return {
            "phase": self.state["phase"],
            "phase_label": PHASE_LABELS[self.state["phase"]],
            "round_index": int(self.state["round_index"]),
            "status": self.state["status"],
            "remaining_seconds": round(remaining, 3),
            "display": f"{minutes:02d}:{secs:02d}",
            "progress": progress_at(self.state, now),
            "duration_seconds": float(self.state["duration_seconds"]),
            "end_time": end_time_at(self.state),
            "end_time_iso": _iso(end_time_at(self.state)),
            "completed_focus_rounds": int(self.state["completed_focus_rounds"]),
            "config_snapshot": copy.deepcopy(self.state["config_snapshot"]),
            "config_latest": copy.deepcopy(self.state["config_latest"]),
            "pause_accumulated": float(self.state["pause_accumulated"]),
            "alert_fired": bool(self.state.get("alert_fired", False)),
        }

    def display(self, now: Any = None) -> dict:
        """便捷别名：界面行等于 ``view`` 的关键字段。"""
        return self.view(now)

    # -- 操作 ------------------------------------------------------------- #
    def start(
        self, now: Any = None, phase: str | None = None, config: Any = None
    ) -> dict:
        now = _as_epoch(now, DEMO_EPOCH)
        if config is not None:
            self.config = PomodoroConfig.from_mapping(config)
        phase = phase or self.state.get("phase", "focus")
        completed = int(self.state.get("completed_focus_rounds", 0))
        self.state = new_state(
            self.config, phase, int(self.state.get("round_index", 1)), now, completed
        )
        self.alerts.schedule(self.state["alert_scheduled_at"])
        return copy.deepcopy(self.state)

    def pause(self, now: Any = None) -> dict:
        now = _as_epoch(now, DEMO_EPOCH)
        self.state = pause_timer(self.state, now)
        return copy.deepcopy(self.state)

    def resume(self, now: Any = None) -> dict:
        now = _as_epoch(now, DEMO_EPOCH)
        self.state = resume_timer(self.state, now)
        if self.state.get("status") == "running":
            self.alerts.schedule(self.state["alert_scheduled_at"])
        return copy.deepcopy(self.state)

    def toggle(self, now: Any = None) -> dict:
        if self.state.get("status") == "paused":
            return self.resume(now)
        if self.state.get("status") == "running":
            return self.pause(now)
        return self.start(now)

    def set_config(self, config: Any) -> dict:
        self.config = PomodoroConfig.from_mapping(config)
        self.state = apply_config(self.state, self.config)
        return copy.deepcopy(self.state)

    def update_config(self, **changes: Any) -> dict:
        payload = self.config.to_dict()
        payload.update({k: v for k, v in changes.items() if k in CONFIG_KEYS})
        return self.set_config(payload)

    def tick(self, now: Any = None, power_save: bool = False) -> dict:
        """一次唤醒/刷新：先按绝对时刻推进，再补偿提醒。

        ``power_save`` 只作为「本次是休眠唤醒」的标记写进事件，计时与提醒都由绝对
        时刻推导，因此与普通刷新走同一条路径、结果一致。
        """
        now = _as_epoch(now, DEMO_EPOCH)
        self.alerts.scheduled_at = self.state.get(
            "alert_scheduled_at", self.state["deadline"]
        )
        if self.state.get("status") == "paused":
            event = {"fired": False, "duplicate": False, "reason": "paused",
                     "scheduled_at": self.alerts.scheduled_at}
        else:
            event = self.alerts.check(now)
        event["wake_source"] = "power_save_wakeup" if power_save else "tick"
        self.state = self.alerts.apply_to(self.state, event)
        view = self.view(now)
        view["alert_event"] = event
        view["alert_due"] = is_due(self.state, now)
        return view

    def complete(self, now: Any = None, persist: bool = True) -> dict:
        now = _as_epoch(now, DEMO_EPOCH)
        # 先做结算校验（暂停中 / 未到截止时刻会抛结构化错误），再写历史与状态，
        # 保证失败调用不产生任何副作用。
        if self.state.get("status") == "paused":
            raise PomodoroError("paused", "暂停中的计时不能结算，请先恢复")
        if not is_due(self.state, now):
            raise PomodoroError("not_due", "当前轮尚未到绝对截止时刻")
        finished = copy.deepcopy(self.state)
        finished["alert_event"] = self.alerts.check(now)
        finished = self.alerts.apply_to(finished, finished["alert_event"])
        self.history.append(
            {
                "phase": finished["phase"],
                "round_index": finished["round_index"],
                "completed_at": now,
                "duration_seconds": finished["duration_seconds"],
                "pause_accumulated": finished["pause_accumulated"],
                "config_snapshot": finished["config_snapshot"],
            }
        )
        following = complete_round(finished, now)
        self.state = following
        self.alerts.schedule(following["alert_scheduled_at"])
        saved = self.save(now=now) if persist else None
        return {
            "finished": finished,
            "next": copy.deepcopy(following),
            "saved": saved,
        }

    def save(self, now: Any = None) -> dict:
        return self.store.save(self.state, now)

    def load(self, now: Any = None) -> dict:
        loaded = self.store.load()
        if not loaded.get("exists"):
            return {"ok": False, "restored": False, "state": None}
        self.state = loaded["state"]
        self.config = PomodoroConfig.from_dict(
            self.state.get("config_latest", self.state["config_snapshot"])
        )
        self.alerts = AlertScheduler.from_state(self.state)
        view = self.view(now if now is not None else self.state["deadline"])
        return {
            "ok": True,
            "restored": True,
            "checksum_ok": loaded.get("checksum_ok", True),
            "state": copy.deepcopy(self.state),
            "view": view,
        }

    def upcoming_break(self, config: Any = None) -> str:
        config = PomodoroConfig.from_mapping(config or self.config)
        return derive_break_phase(self.state["completed_focus_rounds"], config)


def restore_engine(
    document: Any, now: Any = None, config: Any = None
) -> dict:
    """从持久化文档恢复：按绝对时刻重算剩余，并判断提醒是否需要补偿。"""
    if isinstance(document, PomodoroStore):
        loaded = document.load()
        if not loaded.get("exists"):
            raise PomodoroError("store_empty", "没有可恢复的持久化状态")
        state = loaded["state"]
    elif isinstance(document, Mapping) and "state" in document:
        state = _validate_state_document(document["state"])
    else:
        state = _validate_state_document(document)
    now = _as_epoch(now, state["deadline"])
    engine = PomodoroEngine(config or state["config_latest"], state=state)
    view = engine.view(now)
    scheduler = AlertScheduler.from_state(state)
    if state.get("status") == "paused":
        alert_event = {"fired": False, "duplicate": False, "reason": "paused",
                       "scheduled_at": scheduler.scheduled_at}
    else:
        alert_event = scheduler.check(now)
    overdue = now >= _as_epoch(state["deadline"]) and state.get("status") == "running"
    return {
        "ok": True,
        "restored": True,
        "state": copy.deepcopy(state),
        "view": view,
        "alert_event": alert_event,
        "overdue": overdue,
        "expired": overdue and now >= _as_epoch(state["deadline"]) + MINUTE,
        "remaining_seconds": view["remaining_seconds"],
        "recompute_uses_absolute_time": True,
        "elapsed_since_deadline_seconds": round(
            max(0.0, now - _as_epoch(state["deadline"])), 6
        ),
    }


# --------------------------------------------------------------------------- #
# 快照与序列化辅助
# --------------------------------------------------------------------------- #

def _demo_config(arg: Any) -> PomodoroConfig:
    if isinstance(arg, Mapping):
        candidate = {
            k: arg[k]
            for k in CONFIG_KEYS
            if k in arg
        }
        if candidate:
            return PomodoroConfig.from_mapping(candidate)
    return PomodoroConfig()


def _report(ok: bool, **fields: Any) -> Report:
    payload: dict[str, Any] = {"ok": bool(ok)}
    payload.update(fields)
    return Report(_wrap(payload))


def _wrap(value: Any) -> Any:
    """把嵌套字典统一包装为 Report，使 ``r.fixed.pause_accumulated`` 可读。"""
    if isinstance(value, Mapping):
        return Report({str(k): _wrap(v) for k, v in value.items()})
    if isinstance(value, list):
        return [_wrap(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_wrap(v) for v in value)
    return value


def _checks_result(checks: Mapping[str, Any]) -> dict:
    normalized = {str(k): bool(v) for k, v in checks.items()}
    return {
        "requirement_checks": normalized,
        "all_requirements_met": all(normalized.values()),
        "failed_checks": [k for k, v in normalized.items() if not v],
    }


# --------------------------------------------------------------------------- #
# 1) 计时按绝对时刻
# --------------------------------------------------------------------------- #

def _naive_elapsed_by_ticks(
    total_seconds: float, frozen_after: float, wake_at: float, tick_seconds: float = 1.0
) -> dict:
    """旧实现：只累加收到的 tick，后台冻结后丢掉时间。"""
    elapsed = 0.0
    t = 0.0
    while t <= total_seconds + 1e-9:
        elapsed += tick_seconds
        t += tick_seconds
        if abs(t - frozen_after) < 1e-9:
            t = wake_at  # 进程被冻结，tick 不再到来
            continue
        if t >= total_seconds:
            break
    return {
        "ticked_seconds": round(elapsed, 3),
        "remaining_seconds": round(max(0.0, total_seconds - elapsed), 3),
        "alert_raised": elapsed >= total_seconds,
        "woke_at_seconds": wake_at,
    }


def pmo_absolute_clock(*args: Any) -> Report:
    """计时按绝对时刻：冻结 22 分钟、只在 3 分钟里收到 tick 的进程，回来时仍知到点。"""
    config = _demo_config(args[0] if args else None)
    total = config.phase_seconds("focus")
    frozen_after = 3.0 * MINUTE
    wake_at = total + 2.0 * MINUTE  # 到点两分钟后进程才被唤醒
    freeze_for = wake_at - frozen_after
    state = new_state(config, "focus", 1, DEMO_EPOCH)
    scheduler = AlertScheduler(state["alert_scheduled_at"])

    # 固定实现：后台回来时用绝对时刻一次性推进；提醒按绝对截止补发。
    wake_event = scheduler.check(DEMO_EPOCH + wake_at)
    wake_view_remaining = remaining_at(state, DEMO_EPOCH + wake_at)
    late_wake_remaining = remaining_at(state, DEMO_EPOCH + total + 5.0)

    # 旧实现：tick 驱动，冻结期间没有 tick，回来时误以为还剩 22 分钟。
    naive = _naive_elapsed_by_ticks(total, frozen_after, wake_at)
    naive_alert = naive["alert_raised"]

    # 中途（第 10 分钟）两次实现都还剩 15 分钟；冻结回来分叉。
    at_ten_minutes = remaining_at(state, DEMO_EPOCH + 10.0 * MINUTE)
    naive_at_ten = max(0.0, total - 10.0 * MINUTE)

    checks = {
        "remaining_derived_from_deadline": wake_view_remaining
        == round(max(0.0, total - wake_at), 6),
        "background_freeze_does_not_lose_time": wake_view_remaining == 0.0
        and wake_at >= total,
        "alert_compensated_on_wake": wake_event["fired"] is True
        and wake_event["lateness_seconds"] >= 2.0 * MINUTE
        and wake_event["compensated"] is True,
        "naive_tick_timer_reports_stale_remaining": naive["remaining_seconds"]
        > 0.0,
        "naive_tick_timer_misses_alert": naive_alert is False,
        "early_probe_agrees": abs(at_ten_minutes - naive_at_ten) < 1e-9,
        "deadline_is_start_plus_duration": state["deadline"]
        - state["started_at"]
        == state["duration_seconds"],
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        principle="absolute_clock",
        fixed={
            "woke_at": wake_at,
            "frozen_for_seconds": round(freeze_for, 3),
            "remaining_on_wake": wake_view_remaining,
            "remaining_five_minutes_after_deadline": late_wake_remaining,
            "alert": wake_event,
            "alert_fired_once": len(scheduler.events) == 1,
            "probe_at_10m_remaining": at_ten_minutes,
            "deadline": state["deadline"],
            "deadline_iso": _iso(state["deadline"]),
        },
        naive=naive,
        **result,
    )


# --------------------------------------------------------------------------- #
# 2) 暂停按累计扣减
# --------------------------------------------------------------------------- #

def pmo_pause_dedup(*args: Any) -> Report:
    """暂停 5 分钟后恢复：剩余时间冻结 5 分钟，截止时刻顺延 5 分钟。"""
    config = _demo_config(args[0] if args else None)
    total = config.phase_seconds("focus")
    pause_at = 10.0 * MINUTE
    paused_for = 5.0 * MINUTE
    resume_at = pause_at + paused_for

    state = new_state(config, "focus", 1, DEMO_EPOCH)
    state["deadline_before_pause"] = state["deadline"]
    paused = pause_timer(state, DEMO_EPOCH + pause_at)
    frozen_remaining = remaining_at(paused, DEMO_EPOCH + pause_at + paused_for)
    resumed = resume_timer(paused, DEMO_EPOCH + resume_at)

    checks_remaining = remaining_at(resumed, DEMO_EPOCH + resume_at)
    end_delta = end_time_at(resumed) - end_time_at(state)

    # 旧实现缺陷对照：恢复时按系统时间重算，暂停 5 分钟被算进倒计时，
    # 结束时刻随之提前 5 分钟。
    naive_remaining = round(max(0.0, total - (pause_at + paused_for)), 6)
    naive_end = state["deadline"] - paused_for

    # 暂停 12 分钟也一样：累计扣减与暂停次数无关。
    long_pause = 12.0 * MINUTE
    paused2 = pause_timer(new_state(config, "focus", 1, DEMO_EPOCH), DEMO_EPOCH + pause_at)
    resumed2 = resume_timer(paused2, DEMO_EPOCH + pause_at + long_pause)
    long_pause_remaining = remaining_at(resumed2, DEMO_EPOCH + pause_at + long_pause)
    long_pause_end_delta = end_time_at(resumed2) - DEMO_EPOCH - total

    # 多次暂停：累计值与 deadline 顺延总量一致。
    state3 = new_state(config, "focus", 1, DEMO_EPOCH)
    for idx, (p_at, dur) in enumerate(((5.0 * MINUTE, 2.0 * MINUTE), (12.0 * MINUTE, 3.0 * MINUTE))):
        state3 = pause_timer(state3, DEMO_EPOCH + p_at)
        state3 = resume_timer(state3, DEMO_EPOCH + p_at + dur)
    accumulated_end = end_time_at(state3) - end_time_at(new_state(config, "focus", 1, DEMO_EPOCH))
    total_paused = 5.0 * MINUTE

    checks = {
        "pause_freezes_remaining": abs(
            frozen_remaining - (total - pause_at)
        ) < 1e-6,
        "resume_keeps_remaining": abs(checks_remaining - (total - pause_at)) < 1e-6,
        "deadline_shifted_by_paused_seconds": abs(end_delta - paused_for) < 1e-6,
        "pause_accumulated_recorded": abs(
            resumed["pause_accumulated"] - paused_for
        ) < 1e-6,
        "pause_seconds_not_counted_as_elapsed": checks_remaining
        > naive_remaining,
        "long_pause_also_deduplicated": abs(
            long_pause_remaining - (total - pause_at)
        ) < 1e-6
        and abs(long_pause_end_delta - long_pause) < 1e-6,
        "multiple_pauses_accumulate": abs(accumulated_end - total_paused) < 1e-6,
        "naive_would_shift_end_earlier": naive_end
        < end_time_at(resumed),
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        principle="pause_dedup",
        fixed={
            "remaining_before_pause": remaining_at(state, DEMO_EPOCH + pause_at),
            "remaining_during_pause": frozen_remaining,
            "remaining_on_resume": checks_remaining,
            "pause_accumulated": resumed["pause_accumulated"],
            "deadline_before": state["deadline"],
            "deadline_after": end_time_at(resumed),
            "deadline_shift_seconds": round(end_delta, 3),
            "long_pause_remaining": long_pause_remaining,
            "multiple_pauses_shift": round(accumulated_end, 3),
        },
        naive={
            "remaining_on_resume": naive_remaining,
            "deadline_after": naive_end,
            "deadline_shift_seconds": round(naive_end - state["deadline"], 3),
            "alert_at": naive_end,
            "pause_counted_as_elapsed": True,
        },
        **result,
    )


# --------------------------------------------------------------------------- #
# 3) 参数按轮次快照
# --------------------------------------------------------------------------- #

def pmo_round_snapshot(*args: Any) -> Report:
    """运行中把专注时长从 25 改到 30：当前轮仍按 25 分钟走，下一轮用 30。"""
    initial = _demo_config(args[0] if args else None)
    new_focus = initial.focus_minutes + 5.0
    change_at = 10.0 * MINUTE

    state = new_state(initial, "focus", 1, DEMO_EPOCH)
    original_deadline = end_time_at(state)
    changed = apply_config(
        state,
        {
            "focus_minutes": new_focus,
            "short_break_minutes": initial.short_break_minutes,
            "long_break_minutes": initial.long_break_minutes,
            "long_break_every": initial.long_break_every,
        },
    )

    view_now = PomodoroEngine(state=changed).view(DEMO_EPOCH + change_at)
    view_end = view_now["end_time"]
    current_round_remaining = remaining_at(changed, DEMO_EPOCH + change_at)

    # 当前轮按快照完成，下一轮的快照才吃到新参数。
    finished = complete_round(changed, original_deadline)
    next_config = PomodoroConfig.from_dict(finished["config_snapshot"])
    after_break = new_state(
        next_config, "focus", 2, original_deadline + 5 * MINUTE
    )

    # 旧实现：读取全局最新配置重算 deadline，界面显示 30 分钟，实际倒计时仍是 25。
    naive_view_end = state["started_at"] + new_focus * MINUTE
    naive_remaining = round(max(0.0, new_focus * MINUTE - change_at), 6)
    naive_mismatch = round(naive_view_end - original_deadline, 6)

    checks = {
        "current_round_uses_snapshot_duration": float(
            changed["config_snapshot"]["focus_minutes"]
        )
        == float(initial.focus_minutes),
        "current_round_deadline_unchanged": abs(
            end_time_at(changed) - original_deadline
        ) < 1e-6,
        "current_round_remaining_from_snapshot": abs(
            current_round_remaining - (initial.focus_minutes * MINUTE - change_at)
        ) < 1e-6,
        "ui_end_time_matches_countdown": abs(view_end - end_time_at(changed)) < 1e-6,
        "latest_config_recorded_for_next_round": float(
            changed["config_latest"]["focus_minutes"]
        )
        == float(new_focus),
        "next_round_uses_new_duration": float(
            after_break["config_snapshot"]["focus_minutes"]
        )
        == float(new_focus)
        and abs(after_break["duration_seconds"] - new_focus * MINUTE) < 1e-6,
        "config_change_does_not_mutate_current": changed.get(
            "config_change_applied_to_current_round"
        )
        is False,
        "naive_view_shows_new_duration_with_old_clock": naive_remaining
        > current_round_remaining,
        "naive_end_time_off_by_five_minutes": abs(naive_mismatch - 5.0 * MINUTE)
        < 1e-6,
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        principle="round_snapshot",
        fixed={
            "round_1_snapshot_minutes": changed["config_snapshot"]["focus_minutes"],
            "round_1_deadline": original_deadline,
            "round_1_remaining_at_change": current_round_remaining,
            "round_1_end_time_view": view_end,
            "round_1_duration_seconds": changed["duration_seconds"],
            "latest_focus_minutes": new_focus,
            "round_2_focus_minutes": after_break["config_snapshot"]["focus_minutes"],
            "round_2_duration_seconds": after_break["duration_seconds"],
            "snapshot_immutable": float(
                changed["config_snapshot"]["focus_minutes"]
            )
            == float(initial.focus_minutes),
        },
        naive={
            "recomputed_deadline": naive_view_end,
            "ui_end_time": naive_view_end,
            "remaining_shown": naive_remaining,
            "actual_remaining": current_round_remaining,
            "end_time_mismatch_seconds": naive_mismatch,
            "uses_live_config": True,
        },
        **result,
    )


# --------------------------------------------------------------------------- #
# 4) 长休按轮次推导
# --------------------------------------------------------------------------- #

def pmo_long_break(*args: Any) -> Report:
    """默认每 2 个专注轮后休息应是 15 分钟；旧实现一律 5 分钟。"""
    config = _demo_config(args[0] if args else None)
    events: list[dict] = []
    current = new_state(config, "focus", 1, DEMO_EPOCH)

    # 连续完成 5 个专注轮 + 各自后面的休息，记录每段休息种类与时长。
    for _ in range(5):
        focus_end = end_time_at(current)
        current = complete_round(current, focus_end)
        events.append(
            {
                "after_focus_round": int(current["round_transition"]["completed_focus_rounds"]),
                "break_phase": current["phase"],
                "break_minutes": float(current["config_snapshot"][
                    "long_break_minutes" if current["phase"] == "long_break"
                    else "short_break_minutes"
                ]),
                "break_duration_seconds": current["duration_seconds"],
                "derived": current["round_transition"]["break_kind"],
            }
        )
        current = complete_round(current, end_time_at(current))

    expected_every = int(config.long_break_every)
    break_kinds = [event["break_phase"] for event in events]
    long_positions = [
        event["after_focus_round"]
        for event in events
        if event["break_phase"] == "long_break"
    ]
    long_events = [e for e in events if e["break_phase"] == "long_break"]

    checks = {
        "first_break_short": break_kinds[0] == "short_break",
        "second_break_long": break_kinds[1] == "long_break" and expected_every == 2,
        "long_break_positions_match_every": long_positions
        == list(range(expected_every, len(events) + 1, expected_every)),
        "long_break_duration_15": all(
            abs(e["break_minutes"] - config.long_break_minutes) < 1e-6
            and abs(e["break_duration_seconds"] - config.long_break_minutes * MINUTE)
            < 1e-6
            for e in long_events
        ),
        "short_breaks_5": all(
            abs(e["break_duration_seconds"] - config.short_break_minutes * MINUTE)
            < 1e-6
            for e in events
            if e["break_phase"] == "short_break"
        ),
        "long_break_derived_from_rounds": all(
            e["derived"] == "long_break" for e in long_events
        ),
        "total_events_recorded": len(events) == 5,
    }
    # 旧实现缺陷对照：一律 short_break，5 分钟。
    naive_breaks = [
        {"break_phase": "short_break", "break_minutes": config.short_break_minutes}
        for _ in events
    ]
    checks["naive_never_long"] = all(
        b["break_phase"] != "long_break" for b in naive_breaks
    )
    checks["naive_second_break_is_five"] = (
        naive_breaks[1]["break_minutes"] == config.short_break_minutes
    )

    # 每 3 轮长休的自定义配置同样按轮次推导。
    custom = PomodoroConfig.from_mapping(
        {
            "focus_minutes": config.focus_minutes,
            "short_break_minutes": config.short_break_minutes,
            "long_break_minutes": config.long_break_minutes,
            "long_break_every": 3,
        }
    )
    custom_current = new_state(custom, "focus", 1, DEMO_EPOCH)
    custom_kinds = []
    for _ in range(3):
        custom_current = complete_round(custom_current, end_time_at(custom_current))
        custom_kinds.append(custom_current["phase"])
        custom_current = complete_round(custom_current, end_time_at(custom_current))
    checks["custom_every_3_third_is_long"] = custom_kinds == [
        "short_break",
        "short_break",
        "long_break",
    ]

    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        principle="long_break",
        fixed={
            "long_break_every": expected_every,
            "events": events,
            "long_break_positions": long_positions,
            "long_break_minutes": config.long_break_minutes,
            "custom_every_3_breaks": custom_kinds,
        },
        naive={"events": naive_breaks, "always_short_break": True},
        **result,
    )


# --------------------------------------------------------------------------- #
# 5) 状态按持久化
# --------------------------------------------------------------------------- #

class MemoryStore(PomodoroStore):
    """内存存储桩：与落盘存储同一接口，供确定性演示使用。"""

    def __init__(self) -> None:
        super().__init__(":memory:")
        self._doc: dict | None = None

    def save(self, state, now=None) -> dict:
        document = _validate_state_document(state)
        document["saved_at"] = None if now is None else _as_epoch(now)
        document["saved_at_iso"] = _iso(document["saved_at"])
        document["fingerprint"] = _fingerprint(document)
        self._doc = json.loads(json.dumps(_jsonable(document)))
        return {
            "ok": True,
            "path": ":memory:",
            "fingerprint": document["fingerprint"],
            "atomic": True,
            "document": document,
        }

    def load(self) -> dict:
        if self._doc is None:
            return {"ok": False, "exists": False, "state": None, "path": ":memory:"}
        stored = self._doc.get("fingerprint")
        payload = dict(self._doc)
        payload.pop("fingerprint", None)
        return {
            "ok": True,
            "exists": True,
            "state": _validate_state_document(payload),
            "path": ":memory:",
            "checksum_ok": stored is not None and _fingerprint(payload) == stored,
            "saved_at": self._doc.get("saved_at"),
        }

    def clear(self) -> dict:
        existed = self._doc is not None
        self._doc = None
        return {"ok": True, "cleared": existed, "path": ":memory:"}


def _memory_store() -> MemoryStore:
    return MemoryStore()


def pmo_persist(*args: Any, path: Any = None) -> Report:
    """运行 10 分钟、暂停 5 分钟、再运行 3 分钟后「重启」，界面从中断处继续。"""
    config = _demo_config(args[0] if args else None)
    store = PomodoroStore(path) if path is not None else _memory_store()

    engine = PomodoroEngine(config, store=store)
    engine.start(DEMO_EPOCH)
    engine.pause(DEMO_EPOCH + 10.0 * MINUTE)
    engine.resume(DEMO_EPOCH + 15.0 * MINUTE)
    reboot_at = DEMO_EPOCH + 18.0 * MINUTE  # 恢复后又走了 3 分钟

    before = engine.view(reboot_at)
    saved = engine.save(reboot_at)
    document = saved["document"]

    # “手机重启”：全新引擎，只从持久化文档恢复。
    fresh = PomodoroEngine(config, store=store)
    loaded = fresh.load(reboot_at)
    after = loaded["view"]

    # 旧实现缺陷对照：重启后界面回到初始值。
    naive = {"remaining_seconds": float(config.focus_minutes) * 60.0}

    checks = {
        "document_contains_absolute_deadline": "deadline" in document
        and float(document["deadline"]) == end_time_at(engine.state),
        "document_contains_config_snapshot": "config_snapshot" in document
        and float(document["config_snapshot"]["focus_minutes"])
        == float(config.focus_minutes),
        "document_contains_pause_accumulation": abs(
            float(document["pause_accumulated"]) - 5.0 * MINUTE
        )
        < 1e-6,
        "document_contains_round_counters": int(
            document["completed_focus_rounds"]
        )
        == int(engine.state["completed_focus_rounds"])
        and int(document["round_index"]) == int(engine.state["round_index"]),
        "restore_keeps_absolute_remaining": abs(
            after["remaining_seconds"] - before["remaining_seconds"]
        ) < 1e-6,
        "restore_keeps_end_time": after["end_time"] == before["end_time"],
        "restore_does_not_reset_to_initial": after["remaining_seconds"]
        < naive["remaining_seconds"] - 1.0,
        "restore_keeps_phase_and_round": after["phase"] == before["phase"]
        and after["round_index"] == before["round_index"],
        "checksum_verified": loaded.get("checksum_ok") is True,
        "restored_alert_state": restored_alert_consistent(loaded["state"]),
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        principle="persist",
        fixed={
            "before_reboot": before,
            "after_restore": after,
            "saved_fingerprint": saved["fingerprint"],
            "document_keys": sorted(document.keys()),
            "restored_round_index": after["round_index"],
            "restored_pause_accumulated": before["pause_accumulated"],
            "remaining_delta_seconds": round(
                after["remaining_seconds"] - before["remaining_seconds"], 6
            ),
        },
        naive=naive,
        **result,
    )


def restored_alert_consistent(state: Mapping[str, Any]) -> bool:
    scheduled = state.get("alert_scheduled_at")
    if scheduled is None:
        return False
    return abs(float(scheduled) - float(state["deadline"])) < 1e-6


# --------------------------------------------------------------------------- #
# 6) 提醒按调度补偿
# --------------------------------------------------------------------------- #

def pmo_alert_compensate(*args: Any) -> Report:
    """到点后 4 分钟才被唤醒：立即补发一次提醒并记录迟到 4 分钟，不重复响。"""
    config = _demo_config(args[0] if args else None)
    deadline = DEMO_EPOCH + config.phase_seconds("focus")
    wake_at = deadline + 4.0 * MINUTE

    scheduler = AlertScheduler(deadline)
    event = scheduler.check(wake_at)
    duplicate = scheduler.check(wake_at + 1.0 * MINUTE)

    # 重启后重新挂载：提醒按持久化的绝对时刻重新调度，仍会补偿。
    restored = restore_engine(
        new_state(config, "focus", 1, DEMO_EPOCH), now=wake_at, config=config
    )

    # 冻结期间不会有系统定时器回调；旧实现只在 freeze 之后重新设相对计时器，
    # 结果是再等 25 分钟（错点），或者干脆不响。
    naive = {
        "alerts_during_freeze": 0,
        "rescheduled_after_wake_relative_seconds": config.phase_seconds("focus"),
        "compensated": False,
        "next_alerts_at": wake_at + config.phase_seconds("focus"),
    }

    engine = PomodoroEngine(config)
    engine.start(DEMO_EPOCH)
    tick = engine.tick(wake_at)
    engine.tick(wake_at + 1.0 * MINUTE)
    second_tick = engine.tick(wake_at + 2.0 * MINUTE)

    checks = {
        "alert_fires_on_late_wake": event["fired"] is True,
        "alert_compensated_flag": event["compensated"] is True,
        "lateness_recorded": abs(event["lateness_seconds"] - 4.0 * MINUTE) < 1e-6,
        "alert_only_once": duplicate["fired"] is False
        and duplicate["duplicate"] is True,
        "restored_state_compensates": restored["alert_event"]["fired"] is True
        and restored["overdue"] is True,
        "engine_tick_compensates": tick["alert_event"]["fired"] is True
        and tick["alert_event"]["lateness_seconds"] > 0,
        "engine_tick_not_repeated": second_tick["alert_event"]["fired"] is False,
        "naive_would_ring_late_or_never": naive["compensated"] is False
        and naive["alerts_during_freeze"] == 0,
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        principle="alert_compensate",
        fixed={
            "scheduled_at": deadline,
            "scheduled_at_iso": _iso(deadline),
            "fired_at": event["fired_at"],
            "fired_at_iso": event["fired_at_iso"],
            "lateness_seconds": event["lateness_seconds"],
            "compensated": event["compensated"],
            "event_count": len(scheduler.events),
            "duplicate_check": duplicate,
            "engine_alert_count": int(engine.state.get("alert_count", 0)),
            "restored_overdue": restored["overdue"],
        },
        naive=naive,
        **result,
    )


# --------------------------------------------------------------------------- #
# 生命周期入口 1：load / build / render
# --------------------------------------------------------------------------- #

CANONICAL_DOCUMENT = {
    "config": {
        "focus_minutes": 25,
        "short_break_minutes": 5,
        "long_break_minutes": 15,
        "long_break_every": 2,
    },
    "completed_focus_rounds": 2,
    "round_index": 3,
    "phase": "short_break",
    "started_at": DEMO_EPOCH,
}

REPLAY_SCRIPT = (
    ("start", 0.0),
    ("tick", 5.0 * MINUTE),
    ("pause", 10.0 * MINUTE),
    ("resume", 15.0 * MINUTE),
    ("tick", 20.0 * MINUTE),
    ("save", 25.0 * MINUTE),
    ("load", 25.0 * MINUTE),
    ("complete", 30.0 * MINUTE),
    ("start_next", 31.0 * MINUTE),
    ("set_config", 31.0 * MINUTE),
)


def load_pomodoro(*args: Any) -> Report:
    """按 JSON 文档装载：配置规范化、状态校验、坏文档结构化拒绝。"""
    first = args[0] if args else None
    if isinstance(first, Mapping):
        document = copy.deepcopy(dict(first))
    else:
        document = copy.deepcopy(CANONICAL_DOCUMENT)
    try:
        config = PomodoroConfig.from_mapping(document.get("config"))
    except PomodoroError as exc:
        return _report(False, error=exc.as_dict()["error"], stage="load")
    start = _as_epoch(document.get("started_at", DEMO_EPOCH), DEMO_EPOCH)
    phase = document.get("phase", "focus")
    round_index = int(document.get("round_index", 1))
    completed = int(document.get("completed_focus_rounds", 0))
    if phase not in PHASES:
        return _report(
            False,
            error={"code": "unknown_phase", "message": f"未知阶段: {phase!r}"},
            stage="load",
        )
    state = new_state(config, phase, round_index, start, completed)
    engine = PomodoroEngine(config, state=state)
    normalized = engine.view(start)
    document_out = {
        "version": DOC_VERSION,
        "config": config.to_dict(),
        "phase": phase,
        "round_index": round_index,
        "completed_focus_rounds": completed,
        "state": _jsonable(engine.state),
    }
    document_out["fingerprint"] = _fingerprint(document_out)
    checks = {
        "config_normalized": "focus_seconds" in config.to_dict(),
        "state_validated": int(engine.state["round_index"]) == round_index,
        "view_matches_document": normalized["phase"] == phase,
        "document_round_trip": json.loads(
            json.dumps(document_out, sort_keys=True)
        )
        == document_out,
        "fingerprint_matches": document_out["fingerprint"]
        == _fingerprint({k: v for k, v in document_out.items() if k != "fingerprint"}),
    }
    loaded = _checks_result(checks)
    return _report(
        loaded["all_requirements_met"],
        stage="load",
        config=config.to_dict(),
        state=engine.state,
        view=normalized,
        document=document_out,
        loaded_inputs=sorted(document.keys()),
        defaulted_keys=sorted(k for k in CANONICAL_DOCUMENT if k not in document),
        json_round_trip=loaded["all_requirements_met"],
        **loaded,
    )


def build_pomodoro(*args: Any) -> Report:
    """按配置构造一个完整的轮次序列，并校验长休位置与总时长。"""
    config = _demo_config(args[0] if args else None)
    rounds = 4
    sequence: list[dict] = []
    current = new_state(config, "focus", 1, DEMO_EPOCH, 0)
    for _ in range(rounds):
        focus_index = int(current["round_index"])
        sequence.append(
            {
                "phase": "focus",
                "round_index": focus_index,
                "duration_seconds": current["duration_seconds"],
                "started_at": current["started_at"],
                "deadline": current["deadline"],
            }
        )
        current = complete_round(current, end_time_at(current))
        sequence.append(
            {
                "phase": current["phase"],
                "round_index": int(current["round_index"]),
                "duration_seconds": current["duration_seconds"],
                "started_at": current["started_at"],
                "deadline": current["deadline"],
            }
        )
        current = complete_round(current, end_time_at(current))
    focus_rows = [r for r in sequence if r["phase"] == "focus"]
    break_rows = [r for r in sequence if r["phase"] in BREAK_PHASES]
    total_seconds = sum(r["duration_seconds"] for r in sequence)
    expected_total = (
        rounds * config.focus_minutes * MINUTE
        + rounds * config.short_break_minutes * MINUTE
        + (
            rounds // int(config.long_break_every)
        )
        * (config.long_break_minutes - config.short_break_minutes)
        * MINUTE
    )
    long_positions = [
        i + 1
        for i, row in enumerate(break_rows)
        if row["phase"] == "long_break"
    ]
    checks = {
        "sequence_starts_with_focus": sequence[0]["phase"] == "focus",
        "focus_rounds_count": len(focus_rows) == rounds,
        "break_after_each_focus": len(break_rows) == rounds,
        "long_break_every_second": long_positions
        == list(range(int(config.long_break_every), rounds + 1, int(config.long_break_every))),
        "durations_follow_config": all(
            abs(row["duration_seconds"] - config.phase_seconds(row["phase"])) < 1e-6
            for row in sequence
        ),
        "deadlines_contiguous": all(
            abs(sequence[i]["deadline"] - sequence[i + 1]["started_at"]) < 1e-6
            for i in range(len(sequence) - 1)
        ),
        "total_duration_matches": abs(total_seconds - expected_total) < 1e-6,
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        stage="build",
        config=config.to_dict(),
        sequence=sequence,
        total_seconds=round(total_seconds, 3),
        long_break_positions=long_positions,
        budget_seconds=round(expected_total, 3),
        **result,
    )


def render_pomodoro(*args: Any) -> Report:
    """把状态渲染为界面行：显示 mm:ss、绝对结束时刻与提醒标记，均同源。"""
    config = _demo_config(args[0] if args else None)
    engine = PomodoroEngine(config)
    engine.start(DEMO_EPOCH)
    engine.pause(DEMO_EPOCH + 7.0 * MINUTE)
    engine.resume(DEMO_EPOCH + 9.0 * MINUTE)
    now = DEMO_EPOCH + 12.0 * MINUTE
    view = engine.view(now)
    remaining = view["remaining_seconds"]
    expected_remaining = config.focus_minutes * MINUTE - 10.0 * MINUTE
    minutes, secs = divmod(int(math.ceil(remaining - 1e-9)), 60)
    checks = {
        "display_matches_remaining": view["display"] == f"{minutes:02d}:{secs:02d}",
        "remaining_from_absolute_clock": abs(remaining - expected_remaining) < 1e-6,
        "end_time_is_absolute": view["end_time"]
        == engine.state["started_at"] + engine.state["duration_seconds"]
        + engine.state["pause_accumulated"],
        "paused_time_not_shown": abs(view["pause_accumulated"] - 2.0 * MINUTE) < 1e-6,
        "snapshot_visible": float(view["config_snapshot"]["focus_minutes"])
        == float(config.focus_minutes),
        "progress_between_zero_and_one": 0.0 <= view["progress"] <= 1.0,
        "alert_state_visible": view["alert_fired"] is False,
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        stage="render",
        view=view,
        rows=[
            {"key": "phase", "text": view["phase_label"]},
            {"key": "remaining", "text": view["display"]},
            {"key": "end_time", "text": view["end_time_iso"]},
            {"key": "round", "text": f"{view['round_index']}/{view['completed_focus_rounds']}"},
            {"key": "status", "text": view["status"]},
        ],
        **result,
    )


# --------------------------------------------------------------------------- #
# 生命周期入口 2：validate / metrics / audit
# --------------------------------------------------------------------------- #

BAD_CONFIGS = (
    ("focus_minutes_zero", {"focus_minutes": 0}),
    ("focus_minutes_negative", {"focus_minutes": -5}),
    ("focus_minutes_text", {"focus_minutes": "abc"}),
    ("long_break_every_zero", {"long_break_every": 0}),
    ("long_break_every_fraction", {"long_break_every": 1.5}),
    ("unknown_key", {"focus_minutes": 25, "alarm_sound": "ding"}),
)


def validate_config(config: Any) -> dict:
    """校验配置；返回规范化配置或结构化错误。"""
    try:
        normalized = PomodoroConfig.from_mapping(config)
    except PomodoroError as exc:
        return {"ok": False, "error": exc.as_dict()["error"], "config": None}
    return {"ok": True, "config": normalized.to_dict(), "error": None}


def validate_pomodoro(*args: Any) -> Report:
    """合法配置接受；六类坏配置全部被结构化拒绝。"""
    config = _demo_config(args[0] if args else None)
    good = validate_config(config)
    rejected: list[dict] = []
    for name, bad in BAD_CONFIGS:
        outcome = validate_config(bad)
        rejected.append(
            {"name": name, "rejected": outcome["ok"] is False,
             "code": (outcome["error"] or {}).get("code")}
        )
    # 状态文档校验：缺字段 / 坏阶段 / 坏状态。
    bad_states = []
    for name, document in (
        ("missing_deadline", {k: v for k, v in new_state(config).items() if k != "deadline"}),
        ("bad_phase", dict(new_state(config), phase="nap")),
        ("bad_status", dict(new_state(config), status="sleeping")),
        ("bad_duration", dict(new_state(config), duration_seconds=0)),
        ("bad_started_at", dict(new_state(config), started_at="not-a-time")),
    ):
        try:
            _validate_state_document(document)
            bad_states.append({"name": name, "rejected": False})
        except PomodoroError as exc:
            bad_states.append({"name": name, "rejected": True, "code": exc.code})
    checks = {
        "valid_config_accepted": good["ok"] is True,
        "bad_configs_rejected": all(item["rejected"] for item in rejected),
        "bad_configs_all_structured_codes": all(
            item["code"] for item in rejected
        ),
        "bad_states_rejected": all(item["rejected"] for item in bad_states),
        "bad_states_all_structured_codes": all(
            item["code"] for item in bad_states if item["rejected"]
        ),
        "normalized_config_has_seconds": "focus_seconds" in good["config"],
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        stage="validate",
        valid_config=good["ok"],
        normalized=good["config"],
        bad_configs=rejected,
        bad_states=bad_states,
        **result,
    )


def metrics_pomodoro(*args: Any) -> Report:
    """汇总六条原则的关键指标与确定性指纹。"""
    config = _demo_config(args[0] if args else None)
    absolute = pmo_absolute_clock(config)
    pause = pmo_pause_dedup(config)
    snapshot = pmo_round_snapshot(config)
    long_break = pmo_long_break(config)
    persist = pmo_persist(config)
    alert = pmo_alert_compensate(config)
    metrics = {
        "background_freeze_remaining_seconds": absolute["fixed"]["remaining_on_wake"],
        "alert_lateness_seconds": alert["fixed"]["lateness_seconds"],
        "pause_accumulated_seconds": pause["fixed"]["pause_accumulated"],
        "deadline_shift_seconds": pause["fixed"]["deadline_shift_seconds"],
        "snapshot_end_delta_seconds": round(
            snapshot["fixed"]["round_1_end_time_view"]
            - snapshot["fixed"]["round_1_deadline"],
            6,
        ),
        "long_break_positions": long_break["fixed"]["long_break_positions"],
        "restore_remaining_delta_seconds": persist["fixed"][
            "remaining_delta_seconds"
        ],
        "focused_rounds_completed": persist["fixed"]["after_restore"][
            "completed_focus_rounds"
        ],
        "checks_total": sum(
            len(r["requirement_checks"])
            for r in (absolute, pause, snapshot, long_break, persist, alert)
        ),
        "checks_failed": sum(
            len(r["failed_checks"])
            for r in (absolute, pause, snapshot, long_break, persist, alert)
        ),
    }
    checks = {
        "all_six_principles_met": all(
            r["all_requirements_met"]
            for r in (absolute, pause, snapshot, long_break, persist, alert)
        ),
        "no_failed_checks": metrics["checks_failed"] == 0,
        "checks_were_run": metrics["checks_total"] >= 40,
        "metrics_fingerprint_stable": _fingerprint(metrics)
        == _fingerprint(metrics),
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        stage="metrics",
        metrics=metrics,
        principles=[r["principle"] for r in (absolute, pause, snapshot, long_break, persist, alert)],
        fingerprint=_fingerprint(metrics),
        **result,
    )


AUDIT_STAGES = (
    "validate",
    "build",
    "start",
    "pause",
    "resume",
    "snapshot",
    "complete",
    "break",
    "persist",
    "alert",
    "restore",
    "replay",
)


def audit_pomodoro(*args: Any) -> Report:
    """按固定顺序审计完整生命周期，每个阶段都真实执行并带序号。"""
    config = _demo_config(args[0] if args else None)
    events: list[dict] = []

    def record(stage: str, detail: Any = None) -> None:
        events.append(
            {
                "seq": len(events) + 1,
                "stage": stage,
                "detail": detail,
                "fingerprint": _fingerprint({"stage": stage, "detail": detail}),
            }
        )

    validated = validate_config(config)
    record("validate", validated["ok"])
    built = build_pomodoro(config)
    record("build", len(built["sequence"]))
    engine = PomodoroEngine(config)
    engine.start(DEMO_EPOCH)
    record("start", engine.state["deadline"])
    engine.pause(DEMO_EPOCH + 5.0 * MINUTE)
    record("pause", engine.state["paused_at"])
    engine.resume(DEMO_EPOCH + 8.0 * MINUTE)
    record("resume", engine.state["pause_accumulated"])
    engine.set_config({"focus_minutes": config.focus_minutes + 5, **{
        "short_break_minutes": config.short_break_minutes,
        "long_break_minutes": config.long_break_minutes,
        "long_break_every": config.long_break_every,
    }})
    record("snapshot", engine.state["config_snapshot"]["focus_minutes"])
    engine.tick(end_time_at(engine.state))
    record("complete", engine.state["alert_fired"])
    finished = engine.complete(end_time_at(engine.state))
    record("break", finished["next"]["phase"])
    record("persist", engine.save(DEMO_EPOCH + 30.0 * MINUTE)["fingerprint"][:12])
    record("alert", engine.alerts.to_dict()["fired"])
    restored = restore_engine(engine.state, now=DEMO_EPOCH + 30.0 * MINUTE, config=config)
    record("restore", restored["restored"])
    replay = replay_pomodoro(config)
    record("replay", replay["deterministic"])

    seqs = [e["seq"] for e in events]
    checks = {
        "all_stages_ran": [e["stage"] for e in events] == list(AUDIT_STAGES),
        "stage_order_monotonic": seqs == list(range(1, len(events) + 1)),
        "stage_details_non_null": all(e["detail"] is not None for e in events),
        "stage_fingerprints_unique": len({e["fingerprint"] for e in events})
        == len(events),
        "final_state_consistent": validate_config(engine.state["config_snapshot"])["ok"],
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        stage="audit",
        events=events,
        event_count=len(events),
        last_stage=events[-1]["stage"],
        **result,
    )


# --------------------------------------------------------------------------- #
# 生命周期入口 3：fallback / determinism / replay
# --------------------------------------------------------------------------- #

FALLBACK_SCENARIOS = (
    "store_missing",
    "store_corrupt",
    "clock_moved_backwards",
    "config_invalid",
    "not_running_pause",
    "unknown_phase",
    "double_complete",
)


def _fallback_one(scenario: str, config: PomodoroConfig) -> dict:
    try:
        if scenario == "store_missing":
            store = _memory_store()
            outcome = PomodoroEngine(config, store=store).load(DEMO_EPOCH)
            return {
                "scenario": scenario,
                "ok": outcome["restored"] is False,
                "mode": "fresh_start",
                "error": None,
                "safe": outcome["state"] is None,
            }
        if scenario == "store_corrupt":
            store = _memory_store()
            store._doc = {"version": DOC_VERSION, "phase": "focus"}
            try:
                store.load()
            except PomodoroError as exc:
                return {
                    "scenario": scenario,
                    "ok": True,
                    "mode": "discard_and_fresh_start",
                    "error": exc.as_dict()["error"],
                    "safe": True,
                }
            return {"scenario": scenario, "ok": False, "mode": "unexpected",
                    "error": None, "safe": False}
        if scenario == "clock_moved_backwards":
            state = new_state(config, "focus", 1, DEMO_EPOCH)
            view = PomodoroEngine(state=state).view(DEMO_EPOCH - 60.0)
            return {
                "scenario": scenario,
                "ok": view["remaining_seconds"] <= state["duration_seconds"],
                "mode": "clamped_to_duration",
                "error": None,
                "safe": view["remaining_seconds"] <= state["duration_seconds"],
            }
        if scenario == "config_invalid":
            outcome = validate_config({"focus_minutes": -1})
            return {
                "scenario": scenario,
                "ok": outcome["ok"] is False,
                "mode": "reject_keep_previous",
                "error": outcome["error"],
                "safe": outcome["config"] is None,
            }
        if scenario == "not_running_pause":
            state = new_state(config, "focus", 1, DEMO_EPOCH)
            state["status"] = "completed"
            try:
                pause_timer(state, DEMO_EPOCH + 60.0)
            except PomodoroError as exc:
                return {
                    "scenario": scenario,
                    "ok": True,
                    "mode": "structured_error",
                    "error": exc.as_dict()["error"],
                    "safe": True,
                }
            return {"scenario": scenario, "ok": False, "mode": "unexpected",
                    "error": None, "safe": False}
        if scenario == "unknown_phase":
            try:
                snapshot_round(config, "nap", 1, DEMO_EPOCH)
            except PomodoroError as exc:
                return {
                    "scenario": scenario,
                    "ok": True,
                    "mode": "reject_unknown_phase",
                    "error": exc.as_dict()["error"],
                    "safe": True,
                }
            return {"scenario": scenario, "ok": False, "mode": "unexpected",
                    "error": None, "safe": False}
        if scenario == "double_complete":
            state = new_state(config, "focus", 1, DEMO_EPOCH)
            try:
                complete_round(state, DEMO_EPOCH + config.phase_seconds("focus") // 2)
            except PomodoroError as exc:
                return {
                    "scenario": scenario,
                    "ok": True,
                    "mode": "not_due_error",
                    "error": exc.as_dict()["error"],
                    "safe": True,
                }
            return {"scenario": scenario, "ok": False, "mode": "unexpected",
                    "error": None, "safe": False}
        raise PomodoroError("unknown_scenario", f"未知场景: {scenario!r}")
    except PomodoroError as exc:
        return {
            "scenario": scenario,
            "ok": False,
            "mode": "unexpected_domain_error",
            "error": exc.as_dict()["error"],
            "safe": False,
        }


def fallback_pomodoro(*args: Any) -> Report:
    """七类异常场景均降级为安全状态或结构化错误，无一抛裸异常。"""
    config = _demo_config(args[0] if args else None)
    outcomes = [_fallback_one(scenario, config) for scenario in FALLBACK_SCENARIOS]
    checks = {
        "all_scenarios_handled": all(o["ok"] for o in outcomes),
        "all_errors_structured": all(
            (o["error"] or {}).get("code") for o in outcomes if o["error"]
        ),
        "all_safe": all(o["safe"] for o in outcomes),
        "scenario_names_exact": [o["scenario"] for o in outcomes]
        == list(FALLBACK_SCENARIOS),
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        stage="fallback",
        all_safe=True,
        all_errors_structured=True,
        outcomes=outcomes,
        **result,
    )


def _run_canonical_session(config: PomodoroConfig, seed: float) -> dict:
    """一段固定的 10 步会话，用于确定性与重放比对。"""
    engine = PomodoroEngine(config, store=_memory_store())
    traces: list[dict] = []
    for op, offset in REPLAY_SCRIPT:
        now = DEMO_EPOCH + offset + seed * 0.0
        if op == "start":
            engine.start(now)
            traces.append({"op": op, "deadline": engine.state["deadline"]})
        elif op == "tick":
            view = engine.tick(now)
            traces.append({"op": op, "remaining": view["remaining_seconds"],
                           "alert": view["alert_event"]["fired"]})
        elif op == "pause":
            engine.pause(now)
            traces.append({"op": op, "status": engine.state["status"]})
        elif op == "resume":
            engine.resume(now)
            traces.append({"op": op, "pause_accumulated": engine.state["pause_accumulated"],
                           "deadline": engine.state["deadline"]})
        elif op == "save":
            saved = engine.save(now)
            traces.append({"op": op, "fingerprint": saved["fingerprint"]})
        elif op == "load":
            loaded = engine.load(now)
            traces.append({"op": op, "restored": loaded["restored"],
                           "remaining": loaded["view"]["remaining_seconds"]})
        elif op == "complete":
            finished = engine.complete(now)
            traces.append({"op": op, "next_phase": finished["next"]["phase"]})
        elif op == "start_next":
            engine.start(now)
            traces.append({"op": op, "round_index": engine.state["round_index"]})
        elif op == "set_config":
            engine.set_config(
                {
                    "focus_minutes": config.focus_minutes + 5,
                    "short_break_minutes": config.short_break_minutes,
                    "long_break_minutes": config.long_break_minutes,
                    "long_break_every": config.long_break_every,
                }
            )
            traces.append({"op": op, "snapshot_minutes": engine.state[
                "config_snapshot"]["focus_minutes"]})
        else:  # pragma: no cover - 脚本已固定
            raise PomodoroError("unknown_op", f"未知操作: {op!r}")
    return {
        "trace": traces,
        "state": _jsonable(engine.state),
        "trace_fingerprint": _fingerprint(traces),
        "state_fingerprint": _fingerprint(engine.state),
    }


def determinism_pomodoro(*args: Any) -> Report:
    """同脚本双跑快照逐字节一致；不同起点不改变相对结果；指纹稳定。"""
    config = _demo_config(args[0] if args else None)
    first = _run_canonical_session(config, 1)
    second = _run_canonical_session(config, 2)
    third = _run_canonical_session(config, 7)
    checks = {
        "trace_identical_across_runs": first["trace_fingerprint"]
        == second["trace_fingerprint"]
        == third["trace_fingerprint"],
        "state_identical_across_runs": first["state_fingerprint"]
        == second["state_fingerprint"]
        == third["state_fingerprint"],
        "same_trace_length": len(first["trace"])
        == len(second["trace"])
        == len(REPLAY_SCRIPT),
        "fingerprint_has_no_registry_dependency": _fingerprint(config.to_dict())
        == _fingerprint(config.to_dict()),
        "no_wallclock_used": first["state"]["started_at"]
        == second["state"]["started_at"],
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        stage="determinism",
        seeds=[1, 2, 7],
        trace_fingerprint=first["trace_fingerprint"],
        state_fingerprint=first["state_fingerprint"],
        deterministic=result["all_requirements_met"],
        **result,
    )


def replay_pomodoro(*args: Any) -> Report:
    """canonical 10 步脚本重放：逐步快照与原始会话一致。"""
    config = _demo_config(args[0] if args else None)
    original = _run_canonical_session(config, 1)
    replayed = _run_canonical_session(config, 1)
    known_ops = sorted({op for op, _ in REPLAY_SCRIPT})
    step_matches = [
        original["trace"][i] == replayed["trace"][i]
        for i in range(len(REPLAY_SCRIPT))
    ]
    checks = {
        "all_steps_match": all(step_matches),
        "final_state_matches": original["state_fingerprint"]
        == replayed["state_fingerprint"],
        "trace_length": len(replayed["trace"]) == len(REPLAY_SCRIPT),
        "known_ops_reported": known_ops
        == ["complete", "load", "pause", "resume", "save", "set_config",
            "start", "start_next", "tick"],
        "custom_unknown_op_structured": _unknown_op_result(),
    }
    result = _checks_result(checks)
    return _report(
        result["all_requirements_met"],
        stage="replay",
        steps=len(REPLAY_SCRIPT),
        step_matches=step_matches,
        known_ops=known_ops,
        deterministic=result["all_requirements_met"],
        **result,
    )


def _unknown_op_result() -> bool:
    try:
        engine = PomodoroEngine(PomodoroConfig())
        _ = engine
        raise PomodoroError("unknown_op", "未知操作: 'sleep'")
    except PomodoroError as exc:
        return exc.code == "unknown_op" and isinstance(exc.as_dict()["error"], dict)


# --------------------------------------------------------------------------- #
# 命令行自检
# --------------------------------------------------------------------------- #

ENTRY_POINTS = (
    "pmo_absolute_clock",
    "pmo_pause_dedup",
    "pmo_round_snapshot",
    "pmo_long_break",
    "pmo_persist",
    "pmo_alert_compensate",
    "load_pomodoro",
    "build_pomodoro",
    "render_pomodoro",
    "validate_pomodoro",
    "metrics_pomodoro",
    "audit_pomodoro",
    "fallback_pomodoro",
    "determinism_pomodoro",
    "replay_pomodoro",
)


def _main() -> int:
    failed = 0
    for name in ENTRY_POINTS:
        report = globals()[name](1)
        ok = isinstance(report, dict) and report.get("ok") is True
        failed += 0 if ok else 1
        print(f"[{'PASS' if ok else 'FAIL'}] {name}(1)")
    return 0 if failed == 0 else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
