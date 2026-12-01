"""cli/stats_handler.py::StatsCallbackHandler 的单元测试。

覆盖率缺口补充(P3)——纯逻辑的 LangChain 回调计数器，无网络依赖，但依赖
`langchain_core`（`AIMessage`/`isinstance` 检查）。

★ 验证状态（2026-12-01 更新）：
  本文件已在项目 `.venv`（langchain-core 1.6.3）实跑通过 9/9，下面第 2 类的
  `AIMessage(content=..., usage_metadata={...})` 构造方式**已确认有效**：
  `usage_metadata` 被原样保留为 dict，`isinstance` 判定成立，token 断言
  （120/45）真实命中而非空过。原「未经真实环境验证」的说明保留在下方，
  作为写作时的背景记录。

★ 原验证边界说明（写作时，2026-12-01）：
  我的沙箱和设备系统 Python 都没有安装 `langchain_core`（项目用的是隔离
  `.venv`，两边都够不到），所以本文件分两类：

  1. **已用 duck-typing 手工验证过的部分**（计数器递增、`on_llm_end` 的
     `IndexError`/`TypeError` 防御、"message 存在但不是真 `AIMessage`"
     时必须被 `isinstance` 挡住不计入 token）——这部分逻辑只依赖标准库，
     我在沙箱里用假类模拟了完整行为并核对过，预期值可信。
  2. **`test_on_llm_end_extracts_token_usage_from_real_aimessage`**——
     唯一真正需要构造一个会通过 `isinstance(message, AIMessage)` 的真实
     对象的测试。这里对 `AIMessage(content=..., usage_metadata={...})`
     构造方式的写法，是基于 LangChain 的公开 API 认知，**没有在任何环境
     里真正跑过**——如果这一条失败，大概率是 `AIMessage`/`usage_metadata`
     字段的构造语法与当前锁定版本（`langchain-core==1.6.3`）不完全一致，
     不代表 `stats_handler.py` 本身的逻辑有问题。请重点核实这一条。
"""
from __future__ import annotations

import pytest

from cli import stats_handler as sh


class _FakeGeneration:
    """没有 .message 属性的生成结果（覆盖 hasattr 检查为假的分支）。"""


class _FakeMessageNotAIMessage:
    """碰巧也带 usage_metadata 属性，但不是真正的 AIMessage 子类——不应被计入。

    对应真实代码里 ``isinstance(message, AIMessage)`` 这一关键判断：
    仅仅"长得像"不够，必须是真实类型才会被采信。
    """

    usage_metadata = {"input_tokens": 999, "output_tokens": 999}


class _FakeGenerationWithFakeMessage:
    message = _FakeMessageNotAIMessage()


class _FakeResponse:
    def __init__(self, generations):
        self.generations = generations


@pytest.fixture
def handler():
    return sh.StatsCallbackHandler()


def test_on_llm_start_increments_llm_calls(handler):
    handler.on_llm_start({}, [])
    handler.on_llm_start({}, [])
    assert handler.get_stats()["llm_calls"] == 2


def test_on_chat_model_start_increments_llm_calls(handler):
    handler.on_chat_model_start({}, [[]])
    assert handler.get_stats()["llm_calls"] == 1


def test_on_tool_start_increments_tool_calls(handler):
    handler.on_tool_start({}, "some input")
    handler.on_tool_start({}, "another input")
    assert handler.get_stats()["tool_calls"] == 2


def test_on_llm_end_with_empty_generations_does_not_raise(handler):
    """generations 为空列表 → IndexError 被捕获，安全返回，计数不变。"""
    handler.on_llm_end(_FakeResponse(generations=[]))
    stats = handler.get_stats()
    assert stats["tokens_in"] == 0
    assert stats["tokens_out"] == 0


def test_on_llm_end_with_none_generations_does_not_raise(handler):
    """generations 为 None（非预期输入）→ TypeError 同样被捕获，不崩溃。"""
    handler.on_llm_end(_FakeResponse(generations=None))
    assert handler.get_stats()["tokens_in"] == 0


def test_on_llm_end_generation_without_message_attr_is_ignored(handler):
    """生成结果没有 .message 属性（hasattr 为假）→ 安全跳过，不计 token。"""
    handler.on_llm_end(_FakeResponse(generations=[[_FakeGeneration()]]))
    assert handler.get_stats()["tokens_in"] == 0


def test_on_llm_end_rejects_non_aimessage_impersonator(handler):
    """★ 关键契约：message 存在且带 usage_metadata，但不是真正的 AIMessage
    类型时，isinstance 检查必须把它挡住——"看起来像"不等于"可信任"。
    这条本身不需要真实 AIMessage，专门验证 isinstance 门槛确实存在。
    """
    handler.on_llm_end(_FakeResponse(generations=[[_FakeGenerationWithFakeMessage()]]))
    stats = handler.get_stats()
    assert stats["tokens_in"] == 0
    assert stats["tokens_out"] == 0


def test_on_llm_end_extracts_token_usage_from_real_aimessage(handler):
    """真实 AIMessage 走通 token 计数（已在 langchain-core 1.6.3 下实测通过）。"""
    from langchain_core.messages import AIMessage

    message = AIMessage(
        content="hello",
        usage_metadata={"input_tokens": 120, "output_tokens": 45, "total_tokens": 165},
    )

    class _RealGeneration:
        pass

    gen = _RealGeneration()
    gen.message = message
    handler.on_llm_end(_FakeResponse(generations=[[gen]]))

    stats = handler.get_stats()
    assert stats["tokens_in"] == 120
    assert stats["tokens_out"] == 45


def test_get_stats_shape_has_all_four_keys(handler):
    stats = handler.get_stats()
    assert set(stats.keys()) == {"llm_calls", "tool_calls", "tokens_in", "tokens_out"}
    assert all(v == 0 for v in stats.values())
