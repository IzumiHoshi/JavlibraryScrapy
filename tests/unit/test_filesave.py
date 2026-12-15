"""``javlibraryscrapy.utils.filesave`` 的单元测试。

重点回归：JAVBus 用 " / " 拼接类别/演员时，NFO 里不能出现独立的 "/" 条目，
否则极空间会把类别拼成 ``美少女 /// 中出``。

运行：
    uv run pytest tests/unit/test_filesave.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from javlibraryscrapy.utils.filesave import split_text, write_xml  # noqa: E402


def test_split_text_drops_slash_separators():
    assert split_text("美少女 / 中出 / 高画質") == ["美少女", "中出", "高画質"]


def test_split_text_keeps_legacy_space_separated_values():
    assert split_text("Drama Romance") == ["Drama", "Romance"]


def test_split_text_collapses_repeated_separators():
    assert split_text(" A  / / B ") == ["A", "B"]


def test_split_text_keeps_slashes_inside_labels():
    assert split_text("F/M / 中出 / A/B") == ["F/M", "中出", "A/B"]


def test_split_text_empty_input():
    assert split_text("") == []
    assert split_text(None) == []


def test_write_xml_genres_have_no_slash_entries(tmp_path):
    nfo_path = tmp_path / "ABF-340 Test.nfo"
    write_xml(
        nfo_path,
        {
            "title": "Test",
            "carid": "ABF-340",
            "category": "美少女 / 中出 / 高画質",
            "actors": "彩月七緒 / ダスッ!",
        },
    )
    content = nfo_path.read_text(encoding="utf-8")
    genres = [line.strip() for line in content.splitlines() if "<genre>" in line]
    actors = [line.strip() for line in content.splitlines() if "<name>" in line]
    assert genres == [
        "<genre>美少女</genre>",
        "<genre>中出</genre>",
        "<genre>高画質</genre>",
    ]
    assert actors == [
        "<name>彩月七緒</name>",
        "<name>ダスッ!</name>",
    ]
