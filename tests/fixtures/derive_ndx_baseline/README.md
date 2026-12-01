# `derive_ndx` 基准输出夹具

用于 `tests/test_wb_derive_ndx_baseline.py`：把 `wb_analysis/_derive_ndx.py::derive()`
当前的完整 stdout 钉住，作为拆分/改动前的安全网。

## 文件来源

| 文件 | 来源 |
|---|---|
| `NDX_2026-11-09.md` | `reports/NDX/NDX_20261109_113631/_source.zip` 内 `evidence/NDX_2026-11-09.md` |
| `NDX_2026-11-09.json` | 同一封存包内 `evidence/NDX_2026-11-09.json` |
| `erp_history_sp500.json` | `wb_analysis/_cache/erp_history_sp500.json` 的**定版快照**（2026-12-01 复制） |
| `expected_stdout.txt` | 用上述三者跑 `derive("NDX", "2026-11-09", ev_dir=…)` 得到的 stdout（4695 字符 / 99 行） |

## 两条必须知道的约束

1. **不能改为运行时从 `_source.zip` 动态抽取**：`reports/` 在 `.gitignore` 里，
   干净克隆没有封存包，测试会在新机器上直接失败。故固化在此。
2. **ERP 缓存必须用这份快照，不能读项目真实的 `wb_analysis/_cache/`**：
   该缓存随每月 `--append` 增长，而 ERP 分位按全部历史计算 ⇒ 基准会在某个月份
   无征兆变红。注意 `derive()` 的 ERP 路径取的是模块常量 `EV.parent / "_cache"`，
   **不跟随 `ev_dir` 参数**，所以测试必须同时 `monkeypatch.setattr(模块, "EV", 临时evidence目录)`。

## 一处刻意的偏差

`NDX_2026-11-09.md` 在原封存包里是 CRLF，此处已归一为 LF（项目规范要求工作区文本为 LF）。
`derive()` 用 `read_text()` 读取，会做全域换行归一，因此**解析结果与基准输出均不受影响**。

## 更新基准的正确姿势

仅在**确认改动是预期行为变化**时才更新：
1. 跑测试看 diff，确认每一处差异都是你想要的变化；
2. 重新生成 `expected_stdout.txt`（不要手改）；
3. 在提交信息里说明为什么变。
