"""`_wrap_derived.py` —— 把派生脚本 stdout 包成 md 代码块。

它只有 21 行，但内含一个**自校验**（把生成的 md 反向剥出来，必须与原始输出逐字节一致），
说明作者在意「包装过程不得改动内容」。本文件锁住这个契约，同时记录一处已实测的脆弱点。

⚠️ 已实测的行为边界（见下方 xfail 用例）：自校验只在源文件**恰好以一个换行结尾**时通过。
   源文件无尾换行或有两个尾换行时 `assert back == raw` 失败，抛
   `AssertionError: roundtrip mismatch`。调用方传的是 `_derive_ndx.py` 的 stdout，
   若那边末尾多/少一个换行，本脚本会崩且错误信息不指向真因。
"""
from __future__ import annotations

import pytest

from wb_analysis import _wrap_derived as wd


def _write(tmp_path, text: str):
    src = tmp_path / "src.txt"
    src.write_text(text, encoding="utf-8")
    return src, tmp_path / "dst.md"


@pytest.mark.unit
def test_output_has_header_and_fenced_block(tmp_path):
    src, dst = _write(tmp_path, "line1\nline2\n")
    wd.wrap_derived(src, dst)

    out = dst.read_text(encoding="utf-8")
    assert out.startswith("# NDX 派生指标")
    assert "```\nline1\nline2\n```\n" in out


@pytest.mark.unit
def test_roundtrip_keeps_content_byte_identical(tmp_path):
    """剥回代码块必须与原始 stdout 逐字节一致 —— 这是脚本内置的不变量。"""
    src, dst = _write(tmp_path, "指标A: 1.23\n指标B: -0.45\n")
    wd.wrap_derived(src, dst)

    out = dst.read_text(encoding="utf-8")
    back = out.split("```\n", 1)[1].rsplit("\n```", 1)[0] + "\n"
    assert back == src.read_text(encoding="utf-8")


@pytest.mark.unit
def test_main_requires_two_arguments(tmp_path):
    assert wd.main([]) == 2
    assert wd.main([str(tmp_path / "only_one")]) == 2


@pytest.mark.unit
def test_main_wraps_given_paths(tmp_path):
    src, dst = _write(tmp_path, "content\n")
    assert wd.main([str(src), str(dst)]) == 0
    assert dst.exists()


@pytest.mark.unit
@pytest.mark.xfail(strict=True, reason="已知脆弱点：源文件无尾换行时自校验失败（back 会补一个换行）")
def test_source_without_trailing_newline_currently_fails(tmp_path):
    src, dst = _write(tmp_path, "line1\nline2")
    wd.wrap_derived(src, dst)


@pytest.mark.unit
@pytest.mark.xfail(strict=True, reason="已知脆弱点：源文件有两个尾换行时 rstrip 丢空行，自校验失败")
def test_source_with_extra_trailing_newline_currently_fails(tmp_path):
    src, dst = _write(tmp_path, "line1\nline2\n\n")
    wd.wrap_derived(src, dst)
