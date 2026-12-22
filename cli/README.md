# cli/ —— 上游命令行界面

**上游自带的 CLI**（`python -m cli.main`，由根目录 `start.bat` → `run_tradingagents.ps1` 调用）。

⚠️ 它跑的是**上游那套 LLM agent 链**，而本项目已弃用该链路（不付 LLM API 费）。
⇒ **日常分析不要用这里**；跑分析看 `docs/PROJECT_MAP.md` 的流程。
本仓库已于 2026-10-24 断开上游跟踪，保留本目录主要用于维持 `pip install .` 入口与上游回归测试兼容（版权署名需保留）。
