"""``javlibraryscrapy.cli.fix_nfo_separators`` 的单元测试。

运行：
    uv run pytest tests/unit/test_fix_nfo_separators.py -v
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

from javlibraryscrapy.cli.fix_nfo_separators import (  # noqa: E402
    Stats,
    clean_nfo_text,
    fix_file,
)

BAD_NFO = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<movie>
  <title>T</title>
  <genre>美少女</genre>
  <genre>/</genre>
  <genre>中出</genre>
  <tag>美少女</tag>
  <tag>/</tag>
  <actor>
    <name>/</name>
    <type>Actor</type>
  </actor>
  <actor>
    <name>彩月七緒</name>
    <type>Actor</type>
  </actor>
</movie>
"""


def test_clean_removes_slash_genre_tag_and_actor():
    cleaned, removed = clean_nfo_text(BAD_NFO)
    assert removed == 3  # genre "/" + tag "/" + actor "/"
    assert "<genre>/</genre>" not in cleaned
    assert "<tag>/</tag>" not in cleaned
    assert "<name>/</name>" not in cleaned
    assert "<genre>美少女</genre>" in cleaned
    assert "<genre>中出</genre>" in cleaned
    assert "<name>彩月七緒</name>" in cleaned
    assert cleaned.startswith('<?xml version="1.0"')


def test_clean_keeps_legitimate_slashes_in_titles():
    text = "<movie>\n  <title>A / B</title>\n</movie>\n"
    cleaned, removed = clean_nfo_text(text)
    assert removed == 0
    assert cleaned == text


def test_clean_is_idempotent():
    cleaned, _ = clean_nfo_text(BAD_NFO)
    cleaned2, removed = clean_nfo_text(cleaned)
    assert removed == 0
    assert cleaned2 == cleaned


def test_fix_file_dry_run_does_not_modify(tmp_path):
    p = tmp_path / "movie.nfo"
    p.write_text(BAD_NFO, encoding="utf-8")
    stats = Stats()
    assert fix_file(p, apply=False, stats=stats) is True
    assert stats.changed == 1
    assert stats.entries_removed == 3
    assert p.read_text(encoding="utf-8") == BAD_NFO


def test_fix_file_apply_rewrites_atomically(tmp_path):
    p = tmp_path / "movie.nfo"
    p.write_text(BAD_NFO, encoding="utf-8")
    stats = Stats()
    assert fix_file(p, apply=True, stats=stats) is True
    text = p.read_text(encoding="utf-8")
    assert "<genre>/</genre>" not in text
    assert "<genre>美少女</genre>" in text
    assert not (tmp_path / "movie.nfo.tmp-fix").exists()


def test_fix_file_noop_on_clean_nfo(tmp_path):
    p = tmp_path / "movie.nfo"
    clean = "<movie>\n  <genre>美少女</genre>\n</movie>\n"
    p.write_text(clean, encoding="utf-8")
    stats = Stats()
    assert fix_file(p, apply=True, stats=stats) is False
    assert stats.changed == 0
    assert p.read_text(encoding="utf-8") == clean


def test_fix_file_keeps_hardlink_alias_in_sync(tmp_path):
    p = tmp_path / "movie.nfo"
    p.write_text(BAD_NFO, encoding="utf-8")
    alias = tmp_path / "alias.nfo"
    try:
        alias.hardlink_to(p)
    except OSError:
        return  # 文件系统不支持硬链接
    stats = Stats()
    assert fix_file(p, apply=True, stats=stats) is True
    text = alias.read_text(encoding="utf-8")
    assert "<genre>/</genre>" not in text
    assert "<genre>美少女</genre>" in text


def test_fix_file_invalid_utf8_records_error_and_continues(tmp_path):
    bad = tmp_path / "bad.nfo"
    bad.write_bytes(b"\xff\xfe<movie></movie>")
    stats = Stats()
    assert fix_file(bad, apply=True, stats=stats) is False
    assert stats.changed == 0
    assert len(stats.errors) == 1
