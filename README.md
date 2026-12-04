# pairwise-pomodoro-background

## 领域

应用开发

## 主题

番茄钟后台计时与提醒

## 说明

计时按绝对时刻、暂停按累计扣减、状态按持久化。

## 目录

- `mobile/__init__.py`
- `mobile/pomodoro.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_pomodoro.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
