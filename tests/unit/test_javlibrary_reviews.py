"""JAVLibrary 评论抓取 / 过滤 / 排序的离线测试。"""

from __future__ import annotations

import html
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from javlibraryscrapy.scraping import javlibrary_reviews as reviews_module  # noqa: E402
from javlibraryscrapy.scraping.javlibrary_reviews import (  # noqa: E402
    ReviewEntry,
    ReviewFetchError,
    clean_review_text,
    comments_page_url,
    extract_movie_id_from_html,
    extract_movie_id_from_search_html,
    extract_movie_id_from_url,
    fetch_movie_reviews,
    filter_and_sort_entries,
    has_link,
    is_ad_review,
    is_link_only,
    parse_movie_meta,
    parse_page_count,
    parse_review_entries,
    reviews_page_url,
    search_url,
)


_VALID_SECTION_HTML = """
<html><body>
  <div id="video_title"><a href="/cn/javme3yq4u.html">MIDA-893 title</a></div>
  <div id="video_reviews"></div>
  <div id="video_comments"></div>
</body></html>
"""


class _FakeResponse:
    def __init__(self, text: str = "", *, status_code: int = 200, url: str = ""):
        self.text = text
        self.status_code = status_code
        self.url = url


class _FakeSession:
    """按 URL 返回固定响应的 curl_cffi Session 替身。"""

    def __init__(self, responder=None, **kwargs):
        self._responder = responder
        self.kwargs = kwargs
        self.timeouts = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url, *, timeout=None):
        self.timeouts.append(timeout)
        if self._responder is None:
            raise AssertionError("FakeSession 缺少 responder")
        return self._responder(url)


def _review_table(
    review_id: str,
    text: str,
    *,
    likes: int = 0,
    dislikes: int = 0,
    rating: str = "10",
    date: str = "2026-01-02 03:04:05",
    user: str = "alice",
    country: str = "中国",
    posts: int = 7,
) -> str:
    return f"""
<table id="review_{review_id}" class="review"><tr>
<td class='info'><a name='review_{review_id}'></a>
  <div class='rating10' title='{rating}'>&nbsp;</div>
  <div class='userid'><a href='user.php?u={user}'>{user}</a></div>
  <div class='nickname'><img src='../img/flags/cn.png' title='{country}' width='22' class='imageflag' /></div>
  <div class='userposts'>文章: <a href='userposts.php?u={user}'>{posts}</a></div>
</td>
<td class="t"><div class="text"></div><textarea style="display: none;" class="hidden">{html.escape(text)}</textarea></td>
<td class="scores"><table>
  <tr><td><span class="scoreup">{likes}</span></td><td class="arrows"><a class="arrowup">&nbsp;</a></td></tr>
  <tr><td><span class="scoredown">{dislikes}</span></td><td class="arrows"><a class="arrowdown">&nbsp;</a></td></tr>
</table></td>
</tr>
<tr><td class="date">{date}</td><td class="toolbar"></td><td class="scores"></td></tr>
</table>"""


def _comment_table(
    comment_id: str,
    text: str,
    *,
    likes: int = 0,
    dislikes: int = 0,
    date: str = "2026-01-02 03:04:05",
    user: str = "bob",
    country: str = "日本",
    posts: int = 3,
) -> str:
    return f"""
<table id="comment_{comment_id}" class="comment"><tr>
<td class='info'><a name='comment_{comment_id}'></a>
  <div class='commentid'>#{comment_id}</div>
  <div class='userid'><a href='user.php?u={user}'>{user}</a></div>
  <div class='nickname'><img src='../img/flags/jp.png' title='{country}' width='22' class='imageflag' /></div>
  <div class='userposts'>文章: <a href='userposts.php?u={user}'>{posts}</a></div>
</td>
<td class="t"><div class="text"></div><textarea style="display: none;" class="hidden">{html.escape(text)}</textarea></td>
<td class="scores"><table>
  <tr><td><span class="scoreup">{likes}</span></td><td class="arrows"><a class="arrowup">&nbsp;</a></td></tr>
  <tr><td><span class="scoredown">{dislikes}</span></td><td class="arrows"><a class="arrowdown">&nbsp;</a></td></tr>
</table></td>
</tr>
<tr><td class="date">{date}</td><td class="toolbar"></td><td class="scores"></td></tr>
</table>"""


def _entry(text: str, *, likes: int = 0, kind: str = "comment", idx: str = "1") -> ReviewEntry:
    return ReviewEntry(
        id=idx,
        kind=kind,
        text=clean_review_text(text),
        raw_text=text,
        likes=likes,
        date="2026-01-01 00:00:00",
    )


# --------------------------------------------------------------------------- #
# 解析
# --------------------------------------------------------------------------- #


def test_parse_review_entries_extracts_rating_and_scores():
    page = (
        "<div id='video_title'><a>JUR-890 标题</a></div>"
        "<div id='video_id'><table><tr><td class='text'>JUR-890</td></tr></table></div>"
        + _review_table("101", "这部片很好看", likes=9, dislikes=1, rating="8.5")
    )

    entries = parse_review_entries(page, "review")

    assert len(entries) == 1
    entry = entries[0]
    assert entry.id == "101"
    assert entry.kind == "review"
    assert entry.author == "alice"
    assert entry.country == "中国"
    assert entry.author_posts == 7
    assert entry.rating == 8.5
    assert entry.text == "这部片很好看"
    assert entry.likes == 9
    assert entry.dislikes == 1
    assert parse_movie_meta(page) == {"title": "JUR-890 标题", "code": "JUR-890"}


def test_parse_comment_entries_reads_textarea_bbcode_and_scores():
    page = _comment_table("202", "[b]好片[/b] 推荐", likes=17, dislikes=2, date="2026-02-03 04:05:06")

    entries = parse_review_entries(page, "comment")

    assert len(entries) == 1
    entry = entries[0]
    assert entry.id == "202"
    assert entry.kind == "comment"
    assert entry.rating is None
    assert entry.likes == 17
    assert entry.dislikes == 2
    assert entry.text == "好片 推荐"
    assert entry.date == "2026-02-03 04:05:06"


def test_parse_page_count_reads_last_page_link():
    page = """
    <div class="page_selector">
      <a class="page" href="/cn/videocomments.php?mode=2&v=abc&page=2">2</a>
      <a class="page last" href="/cn/videocomments.php?mode=2&v=abc&page=6">&gt;&gt;|</a>
    </div>"""

    assert parse_page_count(page) == 6
    assert parse_page_count("<div class='page_selector'></div>") == 1


# --------------------------------------------------------------------------- #
# 清洗 / 过滤
# --------------------------------------------------------------------------- #


def test_clean_review_text_removes_bbcode_without_eating_letters():
    # 回归：_BB_TAG_RE 里 b/i/u/s 等字母必须整体加括号，否则会误删正文的 i/s/u。
    assert clean_review_text("[b]FULL MOVIE[/b]") == "FULL MOVIE"
    assert clean_review_text("[color=#00ff00]好看[/color]") == "好看"
    assert clean_review_text("[url=https://x.com/a]下载[/url]") == "下载"
    assert clean_review_text("[img]https://x.com/a.jpg[/img] 评论") == "评论"


def test_clean_review_text_keeps_line_breaks_and_escaped_ampersand():
    assert clean_review_text("第一行\n第二行 &amp; 第三行") == "第一行\n第二行 & 第三行"


@pytest.mark.parametrize(
    "raw",
    [
        "magnet:?xt=urn:btih:abcdef",
        "https://example.com/file.mp4",
        "下载地址：https://example.com/a",
        "[url=https://example.com/a]点击下载[/url]",
        "magnet:?xt=urn:btih:abcdef 提取码：abcd",
        "[url=https://x.com/a][img]https://x.com/a.jpg[/img][/url]",
        "MIDA-893: https://example.com/a.mp4",
        "MIDA-893 1080P https://example.com/a.mp4",
        "MIDA-893 1080P 1.6G https://example.com/a.mp4",
        "中字无码LTX magnet:?xt=urn:btih:C94402A0F74CE41C1FC176E90ADA5F83F1B86175",
        "example.de",
        "spam.xyz/path",
        "Enjoy: https://example.com/a.mp4",
        "Here is the file: https://example.com/a.mp4",
        "下载地址：https://example.com/a （建议用迅雷）",
    ],
)
def test_link_only_detection_drops_only_link_comments(raw):
    assert has_link(raw)
    assert is_link_only(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "这部片很不错，推荐 https://example.com/a",
        "好片，演技在线",
        "magnet:?xt=urn:btih:abcdef 已下载，画质不错",
        "MIDA-893 is a great movie, highly recommended https://example.com/review",
        "I really enjoy this movie, recommended https://example.com/review",
    ],
)
def test_link_only_detection_keeps_comments_with_real_text(raw):
    assert not is_link_only(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "加微信 abc123 有福利",
        "看片神器，最新地址发布页",
        "[b][color=#00cc00]FULL MOVIE - NOT CORRUPT[/color][/b]",
        "[url=https://rapidgator.net/file/x]ONLINE & DOWNLOAD - https://k2s.cc/file/x[/url]",
        "High Quality Movies https://k2s.cc/file/x",
        "WATCH: https://keep2share.cc/file/x",
        "FULL MOV https://k2s.cc/file/x",
    ],
)
def test_obvious_ads_and_file_spam_are_dropped(raw):
    assert is_ad_review(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "这部片很好看，节奏不错",
        "根据前两部的经验我猜又脱光了",
        "I loved this movie, great performance.",
    ],
)
def test_real_comments_are_not_mistaken_for_ads(raw):
    assert not is_ad_review(raw)


@pytest.mark.parametrize(
    "raw",
    [
        # 点击下载 / 点击此处下载 / 点击链接下载 / 點擊進入下載
        "HD高清 * 1080P【点击下載 Click Here to Download】中文无码破解",
        "【點擊下載】\n\nMIDA-893 【1080P*高清無水印】",
        "✈✈✈ 點擊進入下載 MIDA-893\n\n【1080P超清】",
        "FHD * 高清無水印 MIDA-893\n\n【点击链接下载 Click Link Download】",
        "MIDA-893【無水印新片】\n\n【點擊此處下載 無損破解資源】",
        # 全英文 / 文件网盘 / 流媒体站广告
        "Download From Extmatrix:\nhttps://www.extmatrix.com/v2/files/LVSCJ05Y/MIDA-893-1080p.mp4.html",
        "Watch & download\n\nStreamtape\n\nIf there is any problem do let me know",
        "Watch or download MIDA-893-LTX (Uncensored Leaked):\n\nMEGA:\nhttps://ouo.io/jVwGOo7",
        "STREAMTAPE\n\nDOODSTREAM\n\nSTREAMING",
        "NItroflare\n\nhttps://nitroflare.com/view/C4477C0BBF2A1E2/MIDA-893.mp4",
        "FULL  MKV / MP4\n\nFilejoker.net\n\nhttps://filejoker.net/xc56d6pr58ek",
        "1080P *** NO WATERMARK***\n\nMIDA-893 【點擊進入下載】",
        "AI Reducing Mosaic\n\n-VINOVO-\n-LULUSTREAM-\n-MULTIUP-\n-CENSORED VER-",
        # 网盘 / 标题 + 链接
        "极速高清全速1.6G\nhttps://pan.xunlei.com/s/VP8eLrR9Fip0Rzzqt0-EOg7BA1?pwd=wfhr#",
        "MIDA-893:\nhttps://windfiles.com/share/393snc4cbe89cc\n\nView ALL My Posts",
        "MIDA-893:\nhttps://windfiles.com/share/393snc4cbe89cc",
        # 站内自我推广 / 拉人
        "已加入“跪着口能看到足底”系列 你来看我的主页 有一篇文章 包让你满意 也可以加我好友多分享",
        "Visit My Blog - Javxfun.com",
    ],
)
def test_reported_download_and_english_spam_is_filtered(raw):
    assert is_ad_review(raw) or is_link_only(raw)


@pytest.mark.parametrize(
    "raw",
    [
        "This movie is great. I loved the actress.",
        "The full movie was too long, but I enjoyed it.",
        "Watch this film, it's amazing.",
        "I downloaded this and enjoyed it.",
        "There is a casino scene in the story.",
        "Click here to see the actress profile.",
        "The quality is 1080p and the story is good.",
        "MIDA-893 is a great movie.",
        "我看了这篇文章，写得很中肯。",
    ],
)
def test_normal_comments_are_not_filtered(raw):
    assert not is_ad_review(raw)
    assert not is_link_only(raw)


def test_filter_and_sort_counts_and_likes_descending():
    entries = [
        _entry("普通评论", likes=2, idx="1"),
        _entry("加微信 abc123", likes=99, idx="2"),
        _entry("https://example.com/file.mp4", likes=50, idx="3"),
        _entry("高赞评论", likes=10, idx="4"),
        _entry("同赞较新", likes=10, idx="5"),
        _entry("   ", likes=8, idx="6"),
    ]
    entries[4].date = "2026-03-01 00:00:00"
    entries[3].date = "2026-02-01 00:00:00"

    kept, filtered = filter_and_sort_entries(entries)

    assert filtered == {"ads": 1, "link_only": 1, "empty": 1}
    assert [e.id for e in kept] == ["5", "4", "1"]
    assert [e.likes for e in kept] == [10, 10, 2]


# --------------------------------------------------------------------------- #
# URL / id
# --------------------------------------------------------------------------- #


def test_page_urls_are_built_from_mostwanted_base():
    base = "https://www.c99i.com/cn/vl_mostwanted.php"

    assert (
        reviews_page_url(base, "javme3yq4u", 2)
        == "https://www.c99i.com/cn/videoreviews.php?v=javme3yq4u&mode=2&page=2"
    )
    assert (
        comments_page_url(base, "javme3yq4u", 1)
        == "https://www.c99i.com/cn/videocomments.php?v=javme3yq4u&mode=2"
    )
    assert search_url(base, "JUR-890") == (
        "https://www.c99i.com/cn/vl_searchbyid.php?keyword=JUR-890"
    )


def _install_session(monkeypatch, responder):
    sessions = []

    def factory(**kwargs):
        session = _FakeSession(responder, **kwargs)
        sessions.append(session)
        return session

    monkeypatch.setattr(reviews_module.curl_requests, "Session", factory)
    return sessions


def test_extract_movie_id_from_url_and_html():
    assert extract_movie_id_from_url("https://www.c99i.com/cn/javme3yq4u.html") == "javme3yq4u"
    assert extract_movie_id_from_url("https://www.c99i.com/cn/videoreviews.php?v=x") == ""
    page = "<div id='video_title'><a href='/cn/javme3yq4u.html'>标题</a></div>"
    assert extract_movie_id_from_html(page) == "javme3yq4u"


def test_search_results_require_exact_code_match():
    page = """
    <div class="video" id="vid_javother001">
      <a href="/cn/javother0001.html"><div class="id">OTHER-001</div></a>
    </div>
    <div class="video" id="vid_javme3yq4u">
      <a href="/cn/javme3yq4u.html"><div class="id">MIDA-893</div></a>
    </div>"""

    # 不能直接取第一个 div.video，否则会拿错影片的评论。
    assert extract_movie_id_from_search_html(page, "OTHER-001") == "javother0001"
    assert extract_movie_id_from_search_html(page, "MIDA-893") == "javme3yq4u"
    assert extract_movie_id_from_search_html(page, "NOPE-999") == ""
    assert extract_movie_id_from_html(page) == ""


def test_fetch_session_ignores_environment_proxy(monkeypatch):
    """JAVLibrary 是否走代理只看 .env；不能被 HTTP_PROXY/HTTPS_PROXY 带跑。"""
    sessions = _install_session(monkeypatch, lambda url: _FakeResponse(_VALID_SECTION_HTML, url=url))

    result = fetch_movie_reviews(
        "JUR-890",
        base_url="https://www.c99i.com/cn/vl_mostwanted.php",
        movie_id="javme3yq4u",
        proxy="http://127.0.0.1:10808",
    )

    session = sessions[0]
    assert session.kwargs["trust_env"] is False
    assert session.kwargs["proxy"] == "http://127.0.0.1:10808"
    assert session.kwargs["impersonate"] == "chrome"
    assert session.kwargs["timeout"] == reviews_module.REQUEST_TIMEOUT_SECONDS
    assert all(t <= reviews_module.REQUEST_TIMEOUT_SECONDS for t in session.timeouts)
    assert result["total"] == 0


def test_fetch_movie_reviews_resolves_movie_from_search_results(monkeypatch):
    search_html = """
    <div class="video">
      <a href="/cn/javother0001.html"><div class="id">OTHER-001</div></a>
    </div>
    <div class="video">
      <a href="/cn/javme3yq4u.html"><div class="id">MIDA-893</div></a>
    </div>"""

    def responder(url):
        if "vl_searchbyid.php" in url:
            return _FakeResponse(search_html, url=url)
        return _FakeResponse(_VALID_SECTION_HTML, url=url)

    _install_session(monkeypatch, responder)

    result = fetch_movie_reviews(
        "MIDA-893",
        base_url="https://www.c99i.com/cn/vl_mostwanted.php",
        movie_id=None,
    )

    assert result["movie_id"] == "javme3yq4u"
    assert result["errors"] == []


def test_fetch_movie_reviews_rejects_challenge_pages(monkeypatch):
    _install_session(
        monkeypatch,
        lambda url: _FakeResponse(
            "<html><title>Just a moment...</title><body>Checking your browser</body></html>",
            url=url,
        ),
    )

    with pytest.raises(ReviewFetchError, match="非评论页面"):
        fetch_movie_reviews(
            "MIDA-893",
            base_url="https://www.c99i.com/cn/vl_mostwanted.php",
            movie_id="javme3yq4u",
        )


def test_fetch_movie_reviews_keeps_partial_empty_section(monkeypatch):
    def responder(url):
        if "videoreviews.php" in url:
            return _FakeResponse("blocked", status_code=403, url=url)
        return _FakeResponse(_VALID_SECTION_HTML, url=url)

    _install_session(monkeypatch, responder)

    result = fetch_movie_reviews(
        "MIDA-893",
        base_url="https://www.c99i.com/cn/vl_mostwanted.php",
        movie_id="javme3yq4u",
    )

    # 评论页失败，但文章页成功（0 条）时返回部分结果 + 错误，而不是抛异常。
    assert result["total"] == 0
    assert result["errors"]
    assert result["pages"]["reviews"]["fetched"] == 0
    assert result["pages"]["comments"]["fetched"] == 1
