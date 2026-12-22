"""
javlibraryscrapy.cli.move_videos 的单元测试：``move_large_file`` 的大小文件两个分支。

P0-4（docs/architecture-ux-review.md）的验收：用户在冲突提示里选「重命名后移动」后，
原目标文件字节不变、新名字的文件存在。≤100MB 的文件走独占创建 + 复制流；≥100MB
的走 robocopy。robocopy 一律用假的 ``subprocess.run`` 模拟（不依赖 Windows）；
本机有 robocopy 时另跑一条真实工具的冒烟。

运行：
    uv run pytest tests/unit/test_move_videos.py -v
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

# 把 src/ 加到 sys.path，方便直接 ``python -m`` 跑。
_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from javlibraryscrapy.cli import move_videos as mv  # noqa: E402


ORIGINAL = b"original-target-bytes"
SOURCE = b"small-source-bytes"


def _make_big_file(path: Path, mb: int = 101) -> int:
    """写一个 ≥100MB 的文件（seek 出来的，速度快，不真写满）；返回字节数。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    size = mb * 1024 * 1024
    with open(path, "wb") as f:
        f.seek(size - 1)
        f.write(b"\0")
    return size


def _make_source(path: Path, big: bool) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if big:
        _make_big_file(path)
    else:
        path.write_bytes(SOURCE)


def _fake_robocopy():
    """``subprocess.run`` 的替身：按 ``robocopy <src_dir> <dst_dir> <name> /MOV``
    的语义把文件搬进目标目录，返回码 1（robocopy 的「已复制」）。返回 ``(run, calls)``。"""
    calls = []

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        dst_dir = Path(cmd[2])
        dst_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(Path(cmd[1]) / cmd[3]), str(dst_dir / cmd[3]))
        return SimpleNamespace(returncode=1)

    return run, calls


def _only_files(folder: Path) -> list:
    return sorted(p.name for p in folder.iterdir())


@pytest.mark.parametrize("big", [False, True], ids=["small", "large"])
def test_rename_move_keeps_original_target_and_creates_new_name(big):
    """冲突时选「重命名后移动」：原目标字节不变、新名字存在且内容对、源文件已搬走。"""
    with tempfile.TemporaryDirectory() as td:
        src_dir, dst_dir = Path(td) / "src", Path(td) / "dst"
        dst_dir.mkdir()
        src = src_dir / "ABF-340.mp4"
        _make_source(src, big)
        src_bytes = src.stat().st_size if big else SOURCE
        original = dst_dir / "ABF-340.mp4"
        original.write_bytes(ORIGINAL)
        renamed = dst_dir / "ABF-340-C.mp4"

        with patch.object(mv.subprocess, "run", _fake_robocopy()[0]):
            assert mv.move_large_file(src, dst_dir, 1, 1, dst=renamed) is True

        assert original.read_bytes() == ORIGINAL, "原目标不能被改动（历史 bug：改名被丢弃后覆盖了它）"
        assert renamed.is_file() and not src.exists()
        if big:
            assert renamed.stat().st_size == src_bytes
        else:
            assert renamed.read_bytes() == src_bytes
        # robocopy 改名用的临时子目录必须收走
        assert _only_files(dst_dir) == ["ABF-340-C.mp4", "ABF-340.mp4"]
    print(f"✅ test_rename_move_keeps_original_target_and_creates_new_name[{big}]")


@pytest.mark.parametrize("big", [False, True], ids=["small", "large"])
def test_existing_target_is_never_overwritten(big):
    """目标已存在（没传 dst）→ 拒绝覆盖：目标字节不变、源文件保留、根本不调 robocopy。"""
    with tempfile.TemporaryDirectory() as td:
        src_dir, dst_dir = Path(td) / "src", Path(td) / "dst"
        dst_dir.mkdir()
        src = src_dir / "ABF-340.mp4"
        _make_source(src, big)
        existing = dst_dir / "ABF-340.mp4"
        existing.write_bytes(ORIGINAL)

        fake, calls = _fake_robocopy()
        with patch.object(mv.subprocess, "run", fake):
            assert mv.move_large_file(src, dst_dir, 1, 1) is False

        assert existing.read_bytes() == ORIGINAL
        assert src.is_file(), "拒绝覆盖时源文件必须留在原地"
        assert calls == [], "目标已存在时不应调用 robocopy"
    print(f"✅ test_existing_target_is_never_overwritten[{big}]")


def test_small_branch_cleans_partial_target_when_copy_fails():
    """小文件复制中途失败：只清自己写的半截目标，源文件完好。

    半截目标不清掉的话，下次会被当成「目标已存在」而直接拒绝。
    """
    with tempfile.TemporaryDirectory() as td:
        src_dir, dst_dir = Path(td) / "src", Path(td) / "dst"
        dst_dir.mkdir()
        src = src_dir / "ABF-340.mp4"
        _make_source(src, big=False)
        target = dst_dir / "ABF-340.mp4"

        def failing_copy(inp, out, *args, **kwargs):
            out.write(inp.read(5))
            raise OSError(28, "No space left on device")

        with patch.object(mv.shutil, "copyfileobj", failing_copy):
            assert mv.move_large_file(src, dst_dir, 1, 1) is False

        assert not target.exists(), "半截目标要清掉"
        assert src.read_bytes() == SOURCE
    print("✅ test_small_branch_cleans_partial_target_when_copy_fails")


def test_large_branch_robocopy_failure_keeps_source():
    """robocopy 严重失败（返回码 > 7）：源文件保留，目标目录里不留任何东西。"""
    with tempfile.TemporaryDirectory() as td:
        src_dir, dst_dir = Path(td) / "src", Path(td) / "dst"
        dst_dir.mkdir()
        src = src_dir / "ABF-340.mp4"
        size = _make_big_file(src)
        renamed = dst_dir / "ABF-340-C.mp4"

        with patch.object(mv.subprocess, "run", lambda cmd, **kw: SimpleNamespace(returncode=16)):
            assert mv.move_large_file(src, dst_dir, 1, 1, dst=renamed) is False

        assert src.stat().st_size == size
        assert not renamed.exists()
        assert list(dst_dir.iterdir()) == []
    print("✅ test_large_branch_robocopy_failure_keeps_source")


def test_large_branch_rename_conflict_keeps_file_in_temp_dir():
    """robocopy 搬成功但目标在途中被占用（改名失败）：文件留在临时目录，不丢也不覆盖。"""
    with tempfile.TemporaryDirectory() as td:
        src_dir, dst_dir = Path(td) / "src", Path(td) / "dst"
        dst_dir.mkdir()
        src = src_dir / "ABF-340.mp4"
        size = _make_big_file(src)
        renamed = dst_dir / "ABF-340-C.mp4"
        fake, _calls = _fake_robocopy()

        def run_then_occupy(cmd, **kwargs):
            result = fake(cmd, **kwargs)
            renamed.write_bytes(ORIGINAL)  # 搬完之后目标才出现
            return result

        with patch.object(mv.subprocess, "run", run_then_occupy):
            assert mv.move_large_file(src, dst_dir, 1, 1, dst=renamed) is False

        assert renamed.read_bytes() == ORIGINAL, "被占用的目标不能被覆盖"
        assert not src.exists(), "robocopy /MOV 已经把源搬走"
        leftovers = [p for p in dst_dir.iterdir() if p.is_dir()]
        assert len(leftovers) == 1 and leftovers[0].name.startswith(".movetmp_")
        assert (leftovers[0] / "ABF-340.mp4").stat().st_size == size
    print("✅ test_large_branch_rename_conflict_keeps_file_in_temp_dir")


@pytest.mark.skipif(shutil.which("robocopy") is None, reason="需要本机的 robocopy（Windows）")
@pytest.mark.xfail(
    strict=True,
    reason=(
        "move_large_file 的 robocopy 命令带 /Y，而 robocopy 没有这个开关：真实工具返回 "
        "16（无效参数），≥100MB 的文件在这个命令里一直搬不动。main 上就有的既有问题，"
        "这一轮只补测试不改代码；修好后本用例会 XPASS 并失败，提示去掉这个标记"
    ),
)
def test_large_branch_with_real_robocopy():
    """真实 robocopy 冒烟：命令行参数、/MOV、改名临时目录这套流程在真工具上走得通。"""
    with tempfile.TemporaryDirectory() as td:
        src_dir, dst_dir = Path(td) / "src", Path(td) / "dst"
        dst_dir.mkdir()
        src = src_dir / "ABF-340.mp4"
        size = _make_big_file(src)
        original = dst_dir / "ABF-340.mp4"
        original.write_bytes(ORIGINAL)
        renamed = dst_dir / "ABF-340-C.mp4"

        assert mv.move_large_file(src, dst_dir, 1, 1, dst=renamed) is True

        assert original.read_bytes() == ORIGINAL
        assert renamed.stat().st_size == size and not src.exists()
        assert _only_files(dst_dir) == ["ABF-340-C.mp4", "ABF-340.mp4"]
    print("✅ test_large_branch_with_real_robocopy")
