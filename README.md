# pairwise-pomodoro-background

## 领域

应用开发

## 主题

番茄钟后台计时与提醒

## 本次 Feedback 任务：番茄钟六项修复

用户反馈的六类缺陷与修复原则（均在 `mobile/pomodoro.py`，纯标准库、确定性实现，
演示统一以 `DEMO_EPOCH` 为基准时刻）：

| # | 缺陷现象 | 修复原则 | 入口函数（`f(1)` 跑确定性 demo） |
|---|---------|---------|--------------------------------|
| 1 | 切后台被系统冻结，25 分钟到点没提醒，回来发现只走了 3 分钟 | 计时按绝对时刻：剩余时间 = `deadline - now`，提醒挂绝对截止时刻 | `pmo_absolute_clock` |
| 2 | 暂停后恢复，倒计时按系统时间算，把暂停时长也算进去了 | 暂停按累计扣减：暂停冻结剩余，恢复时累计 `pause_accumulated` 并顺延 `deadline` | `pmo_pause_dedup` |
| 3 | 改了专注时长，运行中的一轮仍按旧时长走，结束时间对不上 | 参数按轮次快照：每轮开始对配置做快照，改动只影响下一轮，结束时刻与倒计时同源 | `pmo_round_snapshot` |
| 4 | 连续完成两轮后休息应 15 分钟，实现里一直 5 分钟 | 长休按轮次推导：每满 `long_break_every` 个专注轮，下一段休息为 15 分钟长休 | `pmo_long_break` |
| 5 | 手机重启后计时状态丢失，界面回到初始值 | 状态按持久化：绝对时刻 + 快照 + 暂停累计 + 轮次计数原子落盘，重启按文档恢复 | `pmo_persist` |
| 6 | 冻结期间提醒不响，唤醒后错过或迟到 | 提醒按调度补偿：迟到唤醒立即补发并记录迟到秒数，同一轮只响一次，重启重新挂载 | `pmo_alert_compensate` |

另有 9 个生命周期入口：`load_pomodoro` / `build_pomodoro` / `render_pomodoro` /
`validate_pomodoro` / `metrics_pomodoro` / `audit_pomodoro` / `fallback_pomodoro` /
`determinism_pomodoro` / `replay_pomodoro`。

核心可复用 API：`PomodoroConfig`（配置）、`PomodoroEngine`（状态机）、
`PomodoroStore` / `MemoryStore`（持久化）、`AlertScheduler`（绝对时刻提醒）、
`remaining_at` / `end_time_at`（绝对时刻推导）、`pause_timer` / `resume_timer`
（累计扣减）、`apply_config` / `snapshot_round`（轮次快照）、
`derive_break_phase`（长休推导）、`restore_engine`（重启恢复）。

## 目录

- `mobile/__init__.py`
- `mobile/pomodoro.py`：15 个入口实现（初始状态为 `NotImplementedError`）
- `tests/test_pomodoro.py`：15 个原始参数化契约用例
- `tests/test_pomodoro_fixes.py`：六项修复的行为回归（81 个用例）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q                        # 契约 + 行为回归，全部通过
python -m pytest tests/test_pomodoro.py -q # 原始契约 15 个用例
python3 mobile/pomodoro.py                 # 15 个入口逐条自检，全部 ok
python3 /home/zhangfeng/feedback/pomodoro_selfcheck/behavior_check.py  # 独立行为自检，59 项
```

初始状态：15 个原始用例全部失败。修复后全部通过。
