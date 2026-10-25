"""上游 CLI「保存路径」守卫（2026-10-25 补）。

回归锁：`write_report_tree()` 会在给定路径下**直接摊出** `1_analysts/ 2_research/ …`。
2026-10-24 实测：提示处填 `D:\\` ⇒ 四个目录落在**盘根**（CLI 当时零校验）。
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from cli.utils import check_save_path


@pytest.mark.unit
class TestCheckSavePath:
    def test_empty_rejected(self):
        for raw in ("", "   ", '""'):
            path, err = check_save_path(raw)
            assert path is None and "不能为空" in err

    def test_drive_root_or_posix_root_rejected(self):
        """盘符根（D:\\）/ POSIX 根（/）必须拒绝 —— 这是 2026-10-24 的事故现场。"""
        anchor = Path(Path.cwd().anchor)
        path, err = check_save_path(str(anchor))
        assert path is None
        assert "请指定一个子目录" in err

    def test_system_dir_rejected(self):
        root = os.environ.get("SYSTEMROOT") if os.name == "nt" else "/etc"
        if not root:
            pytest.skip("本机无系统根目录可测")
        path, err = check_save_path(root)
        assert path is None
        assert "系统目录" in err

    def test_existing_file_rejected(self, tmp_path):
        f = tmp_path / "a.txt"
        f.write_text("x", encoding="utf-8")
        path, err = check_save_path(str(f))
        assert path is None and "不是目录" in err

    def test_normal_nested_path_accepted(self, tmp_path):
        target = tmp_path / "out" / "GOOG_20261025_140000"
        path, err = check_save_path(str(target))
        assert path is not None and err == ""
        assert path == target.resolve()

    def test_quotes_and_spaces_stripped(self, tmp_path):
        target = tmp_path / "reports"
        path, err = check_save_path(f'  "{target}"  ')
        assert path is not None and err == ""
        assert path == target.resolve()

    def test_existing_dir_accepted(self, tmp_path):
        """已存在的普通目录要能用（用户可能就是往里存）。"""
        path, err = check_save_path(str(tmp_path))
        assert path is not None and err == ""
