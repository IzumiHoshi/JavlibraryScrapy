"""JAVLibrary 影片评论抓取 + 过滤 + 按点赞排序。

JAVLibrary 每部影片有两类「评论」：

* ``videoreviews.php``：带评分的「使用者评论」（``table.review``）。
* ``videocomments.php``：带顶/踩的「使用者文章」（``table.comment``）。

两类条目共用同一套字段（作者、日期、正文、``scoreup`` / ``scoredown``），
只是文章没有评分。本模块把两类都抓下来合并，过滤明显的广告 / 纯链接 /
纯图片 / 空评论，最后严格按 ``scoreup`` 从高到低排序。

正文在服务端 HTML 里是 ``<textarea class="hidden">`` 的内容（带 BBCode），
点赞数是 ``span.scoreup``，点踩数是 ``span.scoredown``。
"""

from __future__ import annotations

import html
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, Iterable, List, Literal, Optional, Tuple
from urllib.parse import quote, urlencode, urljoin, urlsplit

from curl_cffi import requests as curl_requests
from scrapling.parser import Selector

# 每类页面最多抓多少页。评论页每页 20 条，10 页 ≈ 200 条；防止某部超热门
# 影片有上百页时，一次点击把画廊/代理拖住。抓取结果会标明是否截断。
MAX_PAGES_PER_SECTION = 10

# 每次翻页之间的短暂间隔（秒），避免连续请求被站点限速。
PAGE_DELAY_SECONDS = 0.25

# 单次请求超时 + 整次评论抓取总时限。评论页通常 1~6 秒能抓完；给单页
# 20 秒、整体 90 秒，避免站点变慢时一个请求占住线程几分钟。
REQUEST_TIMEOUT_SECONDS = 20
MAX_FETCH_SECONDS = 90

_MOVIE_ID_RE = re.compile(r"^[a-z0-9]{4,32}$", re.I)
_SEARCH_URL = "vl_searchbyid.php"
_REVIEWS_URL = "videoreviews.php"
_COMMENTS_URL = "videocomments.php"
_ALL_LANG_MODE = "2"

SectionKind = Literal["review", "comment"]

# --------------------------------------------------------------------------- #
# 错误类型
# --------------------------------------------------------------------------- #


class ReviewFetchError(RuntimeError):
    """抓取 / 解析 JAVLibrary 评论失败。"""


class MovieNotFoundError(ReviewFetchError):
    """JAVLibrary 上找不到该车牌对应的影片页。"""


# --------------------------------------------------------------------------- #
# 正文清洗 / 广告过滤
# --------------------------------------------------------------------------- #


# 只识别常见的 URL 字符，避免把正文里的中文标点 / 中文评价一起吞掉。
_URL_CHARS = r"A-Za-z0-9\-._~:/?#@!$&*+,;=%"
_URL_RE = re.compile(
    rf"(?:"
    rf"magnet:\?[{_URL_CHARS}]+"
    rf"|(?:https?|ftp|ed2k|thunder)://[{_URL_CHARS}]+"
    rf"|www\.[{_URL_CHARS}]+"
    # 裸域名不固定 TLD 白名单，否则 example.de 这类广告会漏掉；TLD 只要求
    # 2~24 位字母，避免把 1080p.mp4 之类的文件名当成域名。
    rf"|\b(?:[a-z0-9](?:[a-z0-9-]{{0,61}}[a-z0-9])?\.)+[a-z]{{2,24}}\b"
    rf"(?:/[{_URL_CHARS}]*)?"
    rf")",
    re.I,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

# BBCode：只处理站点常用的标签，像 [JUR-890] 这种正文保留。
_BB_TAG_NAMES = (
    r"b|i|u|s|color|size|font|quote|spoiler|center|left|right|code|url|img|"
    r"list|\*|table|tr|td|sup|sub|hr"
)
_BB_TAG_RE = re.compile(rf"\[/?(?:{_BB_TAG_NAMES})(?:=[^\]]*)?\]", re.I)
_BB_IMG_RE = re.compile(r"\[img(?:=[^\]]*)?\].*?\[/img\]", re.I | re.S)
_BB_URL_RE = re.compile(r"\[url(?:=([^\]]*))?\](.*?)\[/url\]", re.I | re.S)

# 提取码 / 访问码之类的「链接附属信息」。匹配后整段去掉，否则链接评论会
# 因为多了一个 4 位提取码被误判成「有正文」。
_CODE_RE = re.compile(
    r"(?:提取码|提取碼|访问码|訪問碼|解压码|解壓碼|密码|密碼|"
    r"pwd|password|passcode|access\s*code|extraction\s*code|"
    r"code\s*[:：=])\s*[:：=]?\s*[A-Za-z0-9]{2,16}",
    re.I,
)

# 车牌 / 清晰度 / 文件大小 / 文件后缀本身不是「评论正文」。只发
# ``MIDA-893: https://filehost/...`` 或 ``MIDA-893 1080P`` 的评论仍然是纯链接广告。
_CODE_TOKEN_RE = re.compile(
    r"\b[A-Za-z]{2,12}[-_]?\d{2,5}(?:[-_][A-Za-z0-9]+)?\b",
    re.I,
)
_MEDIA_TOKEN_RE = re.compile(
    r"\b(?:\d{3,4}p|4k|8k|60fps|h\.?26[45]|x26[45]|fhd|uhd|hd|sd|ltx|"
    r"mp4|mkv|avi|wmv|mov|rar|zip|7z|torrent|srt)\b",
    re.I,
)
_SIZE_TOKEN_RE = re.compile(
    r"\b\d+(?:\.\d+)?\s*(?:gb|mb|tb|g|m)\b",
    re.I,
)

# 判断「除了链接还剩什么」时，先把这些下载/链接说明词清掉。
_CJK_LABELS = [
    "下载地址", "下载链接", "下載地址", "下載鏈接", "下载页面", "下載頁面",
    "磁力链接", "磁力鏈接", "种子链接", "種子鏈接", "网盘地址", "網盤地址",
    "在线观看", "在線觀看", "免费观看", "免費觀看", "高清完整版", "完整版",
    "高速下载", "高速下載", "免费下载", "免費下載", "资源下载", "資源下載",
    "种子下载", "種子下載", "磁力下载", "网盘下载", "云盘下载", "电影下载",
    "视频下载", "影片下载", "点击下载", "點擊下載", "点击进入", "點擊進入",
    "点击查看", "点击观看", "立即下载", "立即下載", "立即观看", "立即觀看",
    "查看资源", "获取资源", "资源获取", "资源地址", "观看地址", "觀看地址",
    "播放地址", "最新地址", "永久地址", "备用地址", "備用地址", "发布页",
    "發布頁", "下载", "下載", "磁力", "种子", "種子", "地址", "链接", "鏈接",
    "资源", "資源", "提取码", "提取碼", "密码", "密碼", "访问码", "訪問碼",
    "复制", "複製", "点击", "點擊", "点此", "點此", "打开", "打開",
    "这里", "這裡", "免费", "免費", "高清", "在线", "在線", "观看", "觀看",
    "官网", "官網", "网站", "網站", "网址", "網址", "域名", "客服",
    "群组", "群組", "进群", "進群", "加群", "视频", "視頻", "影片",
    "电影", "電影", "字幕", "中文字幕", "无码", "無碼", "有码", "有碼",
    "未删减", "未刪減", "蓝光", "藍光", "超清", "在线看", "在線看",
    "免费看", "免費看", "这部影片", "這部影片", "这部视频", "这部", "這部",
    "本片", "该片", "該片", "此片", "此影片",
    "点击此处下载", "点击此处", "点击链接下载", "点击链接", "点击进入下载",
    "点击进入", "点击这里", "点此下载", "点此进入", "无水印", "無水印",
    "无码破解", "無碼破解", "高清无码", "高清無碼", "破解资源", "破解版",
    "资源主页", "新作推荐", "每日新片", "资源搜索引擎", "极速", "全速",
    "超清", "无损", "無損", "中字", "建议用迅雷", "建议使用迅雷", "推荐用迅雷",
    "推荐使用迅雷", "请用迅雷", "迅雷下载", "迅雷", "建议用", "建议使用",
    "推荐用", "推荐使用",
]

_LATIN_LABELS = [
    "full movie mp4", "full movie hd", "full movie", "full movies", "full video",
    "full videos", "full hd", "fullhd", "high quality movies", "high quality movie",
    "high quality", "high speed download", "high speed", "online & download",
    "online and download", "file completed", "completed not corrupt", "not corrupt",
    "update mp4", "daily update", "new popular daily update", "new popular",
    "hot_hd", "hot hd", "free download", "free watch", "watch online",
    "click download", "click to download", "direct download", "download now",
    "download", "downloads", "watch", "watching", "online", "streaming", "stream",
    "free", "movie", "movies", "video", "videos", "link", "links", "url", "click",
    "here", "copy", "open", "password", "passcode", "pwd", "code", "extract code",
    "extraction code", "magnet", "torrent", "file", "files", "mp4", "hd",
    "quality", "speed", "latest", "update", "new", "popular", "daily", "part",
    "parts", "complete", "completed", "not", "corrupt", "please", "full",
    "version", "subtitle", "subtitles", "eng sub", "chs", "cht", "rapidgator",
    "keep2share", "k2s", "rg.to", "pixho.st",
    "click here to download", "click link download", "click here", "download from",
    "download links", "download link", "streamtape", "doodstream", "lulustream",
    "multiup", "nitroflare", "filejoker", "extmatrix", "windfiles", "mega",
    "ouo.io", "preview", "screenshot", "no watermark", "reducing mosaic",
    "censored", "uncensored", "leaked", "mkv", "rar", "zip", "7z", "1080p",
    "720p", "2160p", "4k", "fhd", "uhd", "sd", "streaming", "view all my posts",
    "ltx", "here is the file", "here's the file", "here’s the file",
    "here is the video", "here is the link", "here is a link", "here you go",
    "here you are", "check this out", "check it out", "enjoy", "link below",
    "file below", "file here", "download below", "click the link",
    "use this link", "use the link", "here is", "here's",
]
_CJK_LABEL_RE = re.compile(
    "|".join(re.escape(x) for x in sorted(_CJK_LABELS, key=len, reverse=True)),
    re.I,
)
_LATIN_LABEL_RE = re.compile(
    r"(?<![a-z0-9])(?:"
    + "|".join(re.escape(x) for x in sorted(_LATIN_LABELS, key=len, reverse=True))
    + r")(?![a-z0-9])",
    re.I,
)

# 明显的广告 / 引流话术：命中任意一条就丢弃，不依赖是否带链接。
_HARD_AD_RE = re.compile(
    r"(?:"
    # 联系方式
    r"(?:加|添加|联系|咨询|私聊|私信)(?:我|客服|店主)?\s*"
    r"(?:微信|威信|薇信|vx|v信|qq|扣扣|电报|tg|telegram|whatsapp)"
    r"|(?:微信|威信|薇信|vx|v信|qq|扣扣|电报|tg|telegram|whatsapp)"
    r"(?:号|群|群聊|频道)?\s*[:：=]\s*[a-z0-9_\-+@]{3,}"
    r"|(?:最新|永久|备用|防失联)(?:地址|网址|域名|发布页|入口)"
    r"|扫码|二维码|看片神器|成人网站|色情网站|博彩|菠菜|赌场|下注|投注"
    r"|返水|返佣|首存|送彩金|日赚|月入过万|稳赚|刷单|招代理|代理加盟"
    r"|约炮|楼凤|包养|外围|付费资源|会员群|福利群|资源群|免费看片"
    r"|高清无码|无码流出|付费视频|售卖资源|出售资源|购买资源|网址收藏"
    r"|域名发布|发布页"
    # 英文 / 日文引流
    r"|join\s*telegram|telegram\s*channel|promo\s*code|make\s*money|earn\s*money"
    r"|work\s*from\s*home|t\.me/|whatsapp|discount\s*code"
    r"|無料ダウンロード|副業|稼げる|今すぐ登録|登録はこちら|無料視聴|line@"
    # 点击 / 立即下载 / 资源站行动号召（中英文）。这些不像「正常讨论」，
    # 命中就直接判定广告，不要求必须附带链接。
    r"|(?:点击|點擊|点此|點此|点击此处|點擊此處|点击这里|點擊這裡|点击链接|點擊鏈接|点击进入|點擊進入|立即|马上|馬上|即刻|高速|极速|極速|全速|免费|免費|一键|一鍵|直接)[^\n]{0,12}(?:下载|下載|进入|進入|观看|觀看|播放|获取|獲取|领取|領取)"
    r"|(?:在线观看|在線觀看|免费观看|免費觀看|在线看片|在線看片|免费看片|免費看片)"
    r"|(?:click|tap)\s*(?:here|the\s+link|link|below)?\s*(?:to\s*)?(?:download|watch|stream|view|play|access|get)"
    r"|(?:watch|stream)\s*(?:&|and|or)\s*(?:download|stream|watch)"
    r"|(?:無水印|无水印|無碼破解|无码破解|高清無碼|高清无码|無碼流出|无码流出|reducing\s+mosaic|censored\s+ver|uncensored\s+leaked|no\s+watermark)"
    # 站内拉人 / 自我推广
    r"|我的(?:主页|空間|空间|頻道|频道|博客|文章)|看我的(?:主页|空間|空间|頻道|频道|博客|文章)"
    r"|加我好友|加好友|点我头像|點頭像|点头像|进我主页|進我主頁|包你满意|包讓你滿意"
    r"|(?:check|visit)\s+(?:out\s+)?my\s+(?:profile|page|blog|channel|account)"
    r"|follow\s+me|view\s+all\s+my\s+posts"
    r")",
    re.I,
)

# 资源搬运 / 文件分享机器人常用的广告信号。单独一个可能是正常讨论，
# 但命中两个，或「带链接 + 命中一个」就按明显广告处理。
_SPAM_SIGNAL_RE = re.compile(
    r"(?:"
    r"full\s*mov(?:ie|ies)?\b|full\s*videos?\b|full\s*hd\b"
    r"|not\s*corrupt|file\s*completed|file\s*not\s*corrupt|completed\s*not\s*corrupt"
    r"|high\s*quality\s*movies?|high\s*speed\s*download|high\s*speed"
    r"|online\s*(?:&|and)\s*download|watch\s*online|free\s*download|free\s*video"
    r"|daily\s*update|new\s*popular|update\s*mp4|hot[_ ]?hd|latest\s*update"
    r"|new\s*update|click\s*(?:to\s*)?download|direct\s*download|download\s*now"
    r"|video\s*download|movie\s*download|mp4\s*download|fast\s*download"
    r"|hd\s*quality|no\s*buffering"
    r"|watch\s*:|download\s*:|rapidgator|keep2share|k2s\.cc|rg\.to|pixho\.st"
    r"|download\s+from\b|download\s+links?\b|download\s+here\b|download\s+now\b"
    r"|full\s*(?:mkv|mp4)\b"
    r"|streamtape|doodstream|lulustream|multiup|nitroflare|filejoker|extmatrix"
    r"|windfiles|ouo\.io|\bmega\s*:|mediafire|1fichier|filefactory|turbobit"
    r"|katfile|mixdrop|upstream|vidoza|ddownload|clicknupload|dropapk|filefox"
    r"|filespace|fboom|hitfile"
    r"|pan\.xunlei\.com|pan\.quark\.cn|pan\.baidu\.com|aliyundrive|alipan"
    r"|123pan|115\.com"
    # 这些词在正常影评里也可能出现（比如提到赌场剧情、演员的 OnlyFans），
    # 只有带链接或同时命中多个信号时才当广告，避免误杀普通英文评论。
    r"|onlyfans|casino|betting|affiliate|viagra|cialis"
    r")",
    re.I,
)


def clean_review_text(raw: str) -> str:
    """把服务端 textarea 里的 BBCode 转成可读纯文本。

    保留换行；去掉颜色 / 加粗等标签。``[img]...[/img]`` 整段移除（图片
    评论会被过滤掉），``[url=...]label[/url]`` 只保留 label。
    """
    s = html.unescape(raw or "")
    s = _BB_IMG_RE.sub("", s)
    s = _BB_URL_RE.sub(lambda m: m.group(2) or "", s)
    s = _BB_TAG_RE.sub("", s)
    s = re.sub(r"<br\s*/?>", "\n", s, flags=re.I)
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def has_link(raw: str) -> bool:
    """正文是否包含可点击的链接 / 磁力 / 图片地址 / BBCode 链接。"""
    if not raw:
        return False
    s = html.unescape(raw)
    return bool(
        _URL_RE.search(s)
        or _BB_URL_RE.search(s)
        or _BB_IMG_RE.search(s)
    )


def _strip_link_markup(raw: str) -> str:
    """去掉链接本身，保留链接说明文字，供「是否纯链接」判断。"""
    s = html.unescape(raw or "")
    s = _BB_IMG_RE.sub(" ", s)
    # [url=href]label[/url] → label；[url]href[/url] → href（随后被 URL 正则清掉）
    s = _BB_URL_RE.sub(lambda m: f" {m.group(2) or ''} ", s)
    s = _URL_RE.sub(" ", s)
    s = _EMAIL_RE.sub(" ", s)
    s = _BB_TAG_RE.sub(" ", s)
    return s


def is_link_only(raw: str) -> bool:
    """评论是否「只发了一个磁力 / 下载链接」（可带提取码、点此下载等说明）。

    要求正文必须真的包含链接。去掉链接、提取码和常见下载说明词之后，
    若没有剩下任何文字（只算字母 / 数字 / 汉字 / 假名），就判定为纯链接。
    """
    if not has_link(raw):
        return False
    s = _strip_link_markup(raw)
    s = _CODE_RE.sub(" ", s)
    s = _CODE_TOKEN_RE.sub(" ", s)
    s = _MEDIA_TOKEN_RE.sub(" ", s)
    s = _SIZE_TOKEN_RE.sub(" ", s)
    s = _CJK_LABEL_RE.sub(" ", s)
    s = _LATIN_LABEL_RE.sub(" ", s)
    remaining = re.sub(r"[\W_]+", "", s, flags=re.UNICODE)
    return remaining == ""


def is_ad_review(raw: str) -> bool:
    """明显广告：联系方式 / 引流话术，或媒体资源搬运机器人的组合信号。"""
    if not raw:
        return False
    s = html.unescape(raw)
    if _HARD_AD_RE.search(s):
        return True
    signals = [m.group(0) for m in _SPAM_SIGNAL_RE.finditer(s)]
    if not signals:
        return False
    if len(signals) >= 2:
        return True
    # 只有一个信号：必须是带链接的短评论才按广告处理，避免误伤正常长评。
    if has_link(s) and len(clean_review_text(s)) <= 500:
        return True
    return False


# --------------------------------------------------------------------------- #
# 数据模型
# --------------------------------------------------------------------------- #


@dataclass
class ReviewEntry:
    """单条评论 / 文章。``raw_text`` 只用于过滤，不对外返回。"""

    id: str
    kind: SectionKind
    author: str = ""
    country: str = ""
    author_posts: int = 0
    rating: Optional[float] = None
    text: str = ""
    likes: int = 0
    dislikes: int = 0
    date: str = ""
    source_url: str = ""
    raw_text: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "author": self.author,
            "country": self.country,
            "author_posts": self.author_posts,
            "rating": self.rating,
            "text": self.text,
            "likes": self.likes,
            "dislikes": self.dislikes,
            "date": self.date,
            "source_url": self.source_url,
        }


@dataclass
class SectionFetchResult:
    """一类页面（评论或文章）的抓取结果。"""

    entries: List[ReviewEntry] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    pages_fetched: int = 0
    pages_total: int = 0
    meta: Dict[str, str] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# HTML 解析
# --------------------------------------------------------------------------- #


def _get_text(node: Any, selector: str) -> str:
    """取 CSS 文本，兼容 TextHandler / None，并去掉首尾空白。"""
    try:
        val = node.css(selector).get()
    except Exception:  # noqa: BLE001 - Scrapling 内部解析异常不应打断整页
        return ""
    if val is None:
        return ""
    return str(val).strip()


def _get_all_text(node: Any, selector: str) -> str:
    try:
        vals = node.css(selector).getall()
    except Exception:  # noqa: BLE001
        return ""
    return "".join(str(v) for v in vals).strip()


def _to_int(value: str, default: int = 0) -> int:
    m = re.search(r"-?\d+", value or "")
    return int(m.group(0)) if m else default


def _to_float(value: str) -> Optional[float]:
    m = re.search(r"-?\d+(?:\.\d+)?", value or "")
    if not m:
        return None
    number = float(m.group(0))
    if not math.isfinite(number):
        return None
    return number


def parse_review_entries(html_content: str | Any, kind: SectionKind) -> List[ReviewEntry]:
    """解析一个评论页里的 ``table.review`` 或 ``table.comment``。"""
    if kind not in ("review", "comment"):
        raise ValueError("kind must be 'review' or 'comment'")
    selector = Selector(html_content) if isinstance(html_content, str) else html_content
    tables = selector.css(f"table.{kind}")
    entries: List[ReviewEntry] = []
    for table in tables:
        table_id = str(table.attrib.get("id", "") or "")
        prefix = f"{kind}_"
        entry_id = table_id[len(prefix):] if table_id.startswith(prefix) else ""
        if not entry_id:
            entry_id = re.sub(r"^#", "", _get_text(table, ".commentid::text"))

        raw = _get_all_text(table, "td.t textarea::text")
        if not raw:
            raw = _get_all_text(table, "td.t div.text::text")
        if not raw:
            raw = _get_all_text(table, "td.t::text")
        text = clean_review_text(raw)

        rating_text = _get_text(table, ".rating10::attr(title)")
        entries.append(
            ReviewEntry(
                id=entry_id,
                kind=kind,
                author=_get_text(table, ".userid a::text") or _get_text(table, ".userid::text"),
                country=_get_text(table, ".nickname img::attr(title)"),
                author_posts=_to_int(_get_text(table, ".userposts a::text")),
                rating=_to_float(rating_text) if kind == "review" else None,
                text=text,
                likes=_to_int(_get_text(table, "span.scoreup::text")),
                dislikes=_to_int(_get_text(table, "span.scoredown::text")),
                date=_get_text(table, "td.date::text"),
                raw_text=raw,
            )
        )
    return entries


def parse_movie_meta(html_content: str | Any) -> Dict[str, str]:
    """解析影片标题 / 识别码（详情页、评论页都可用）。"""
    selector = Selector(html_content) if isinstance(html_content, str) else html_content
    title = _get_text(selector, "#video_title a::text")
    if not title:
        title = _get_text(selector, "#video_title .text::text")
    code = _get_text(selector, "#video_id td.text::text")
    return {"title": title, "code": code}


def parse_page_count(html_content: str | Any) -> int:
    """从分页器的最后一页链接读总页数；没有分页器返回 1。"""
    selector = Selector(html_content) if isinstance(html_content, str) else html_content
    last_href = selector.css("a.page.last::attr(href)").get()
    candidates: List[str] = []
    if last_href:
        candidates.append(str(last_href))
    candidates.extend(str(h) for h in selector.css("a.page::attr(href)").getall())
    max_page = 1
    for href in candidates:
        m = re.search(r"(?:[?&]|&amp;)page=(\d+)", href)
        if m:
            max_page = max(max_page, int(m.group(1)))
    return max_page


# --------------------------------------------------------------------------- #
# URL / 车牌辅助
# --------------------------------------------------------------------------- #


def _endpoint_url(base_url: str, endpoint: str, *, movie_id: str = "", page: int = 1) -> str:
    params: List[Tuple[str, str]] = []
    if movie_id:
        params.append(("v", movie_id))
        params.append(("mode", _ALL_LANG_MODE))
        if page > 1:
            params.append(("page", str(page)))
    elif page > 1:
        params.append(("page", str(page)))
    query = urlencode(params)
    base = urljoin(base_url, endpoint)
    return f"{base}?{query}" if query else base


def reviews_page_url(base_url: str, movie_id: str, page: int = 1) -> str:
    return _endpoint_url(base_url, _REVIEWS_URL, movie_id=movie_id, page=page)


def comments_page_url(base_url: str, movie_id: str, page: int = 1) -> str:
    return _endpoint_url(base_url, _COMMENTS_URL, movie_id=movie_id, page=page)


def search_url(base_url: str, code: str) -> str:
    return f"{urljoin(base_url, _SEARCH_URL)}?keyword={quote(code)}"


_SECTION_ORDER: Tuple[SectionKind, ...] = ("review", "comment")
_SECTION_URL_BUILDERS: Dict[SectionKind, Any] = {
    "review": reviews_page_url,
    "comment": comments_page_url,
}
_SECTION_MARKERS: Dict[SectionKind, str] = {
    "review": "#video_reviews",
    "comment": "#video_comments",
}
_SECTION_PAGE_KEYS: Dict[SectionKind, str] = {
    "review": "reviews",
    "comment": "comments",
}
_SECTION_LABELS: Dict[SectionKind, str] = {
    "review": "评论",
    "comment": "文章",
}


def extract_movie_id_from_url(url: str) -> str:
    """从 ``/cn/javme3yq4u.html`` 提取 JAVLibrary 影片 id。"""
    path = urlsplit(url or "").path
    m = re.search(r"/([a-z0-9]{4,32})\.html$", path, re.I)
    if not m:
        return ""
    movie_id = m.group(1).lower()
    return movie_id if _MOVIE_ID_RE.fullmatch(movie_id) else ""


def extract_movie_id_from_html(html_content: str | Any) -> str:
    """从影片详情页的标题链接 / canonical 里找影片 id。"""
    selector = Selector(html_content) if isinstance(html_content, str) else html_content
    hrefs: List[str] = []
    hrefs.extend(str(h) for h in selector.css("#video_title a::attr(href)").getall())
    hrefs.extend(str(h) for h in selector.css('link[rel="canonical"]::attr(href)').getall())
    for href in hrefs:
        movie_id = extract_movie_id_from_url(href)
        if movie_id:
            return movie_id
    return ""


def extract_movie_id_from_search_html(html_content: str | Any, code: str) -> str:
    """从搜索结果页里找到「识别码与请求完全一致」的影片 id。

    多结果搜索页不能直接取第一个 ``div.video``，否则可能返回另一部影片的
    评论。这里逐个结果比对 ``div.id``，没有精确匹配就返回空串。
    """
    selector = Selector(html_content) if isinstance(html_content, str) else html_content
    target = (code or "").strip().upper()
    if not target:
        return ""
    for item in selector.css("div.video"):
        result_code = _get_text(item, "div.id::text").strip().upper()
        if result_code != target:
            continue
        href = item.css("a::attr(href)").get()
        movie_id = extract_movie_id_from_url(str(href or ""))
        if movie_id:
            return movie_id
    return ""


# --------------------------------------------------------------------------- #
# 过滤 + 排序
# --------------------------------------------------------------------------- #


def filter_and_sort_entries(
    entries: Iterable[ReviewEntry],
) -> Tuple[List[ReviewEntry], Dict[str, int]]:
    """过滤广告 / 纯链接 / 空评论，并按点赞降序返回。

    过滤统计固定包含 ``ads`` / ``link_only`` / ``empty`` 三个 key。
    排序：``likes`` 降序；同赞数按日期降序；再按评论 id 降序，保证稳定。
    """
    kept: List[ReviewEntry] = []
    filtered = {"ads": 0, "link_only": 0, "empty": 0}
    for entry in entries:
        raw = entry.raw_text or entry.text
        if is_ad_review(raw):
            filtered["ads"] += 1
            continue
        if is_link_only(raw):
            filtered["link_only"] += 1
            continue
        if not entry.text.strip():
            filtered["empty"] += 1
            continue
        kept.append(entry)

    def _sort_key(entry: ReviewEntry) -> Tuple[int, str, int]:
        try:
            numeric_id = int(entry.id)
        except (TypeError, ValueError):
            numeric_id = 0
        return (entry.likes, entry.date or "", numeric_id)

    kept.sort(key=_sort_key, reverse=True)
    return kept, filtered


# --------------------------------------------------------------------------- #
# 网络抓取
# --------------------------------------------------------------------------- #


def _remaining_seconds(deadline: float) -> float:
    return deadline - time.monotonic()


def _fetch_page(session: Any, url: str, *, deadline: float) -> Any:
    remaining = _remaining_seconds(deadline)
    if remaining <= 1:
        raise ReviewFetchError("JAVLibrary 抓取超过总时限")
    response = session.get(url, timeout=min(REQUEST_TIMEOUT_SECONDS, remaining))
    status = getattr(response, "status_code", None)
    if status is not None and int(status) >= 400:
        raise ReviewFetchError(f"JAVLibrary 返回 HTTP {status}：{url}")
    return response


def _response_html(response: Any) -> str:
    return str(getattr(response, "text", "") or "")


def _validate_section_page(html_content: str, kind: SectionKind) -> None:
    """确认当前响应确实是影片评论/文章页，而不是验证、维护或封禁页。

    这类页面通常 HTTP 200，但缺少 ``#video_reviews`` / ``#video_comments``
    和 ``#video_title``，如果不校验会被当成「0 条评论」缓存 30 分钟。
    """
    selector = Selector(html_content)
    marker = _SECTION_MARKERS[kind]
    if not selector.css(marker) and not selector.css("#video_title"):
        raise ReviewFetchError("JAVLibrary 返回了非评论页面（可能被验证/维护页拦截）")


def _resolve_movie_id(session: Any, base_url: str, code: str, deadline: float) -> str:
    """通过 ``vl_searchbyid.php`` 找到影片 id；精确车牌通常会 302 到详情页。"""
    response = _fetch_page(session, search_url(base_url, code), deadline=deadline)
    movie_id = extract_movie_id_from_url(str(getattr(response, "url", "") or ""))
    if movie_id:
        return movie_id
    html = _response_html(response)
    movie_id = extract_movie_id_from_html(html)
    if movie_id:
        return movie_id
    movie_id = extract_movie_id_from_search_html(html, code)
    if movie_id:
        return movie_id
    raise MovieNotFoundError(f"JAVLibrary 上找不到车牌 {code} 的影片页")


def _fetch_section(
    session: Any,
    base_url: str,
    movie_id: str,
    kind: SectionKind,
    max_pages: int,
    deadline: float,
) -> SectionFetchResult:
    """抓取一类页面（评论或文章）。

    第一页失败会抛出异常；后续页失败保留已抓到的内容，并把错误记到
    ``SectionFetchResult.errors`` 里。超过整体 deadline 后停止翻页，避免
    慢站点把请求拖上几分钟。
    """
    url_builder = _SECTION_URL_BUILDERS[kind]
    first_url = url_builder(base_url, movie_id, 1)
    first = _fetch_page(session, first_url, deadline=deadline)
    first_html = _response_html(first)
    _validate_section_page(first_html, kind)
    meta = parse_movie_meta(first_html)
    total_pages = parse_page_count(first_html)
    target_pages = min(total_pages, max(1, max_pages))
    entries = parse_review_entries(first_html, kind)
    errors: List[str] = []
    pages_fetched = 1

    for page in range(2, target_pages + 1):
        remaining = _remaining_seconds(deadline)
        if remaining <= 1:
            errors.append("抓取超过总时限，停止继续翻页")
            break
        if PAGE_DELAY_SECONDS > 0:
            time.sleep(min(PAGE_DELAY_SECONDS, max(0.0, remaining - 1)))
        try:
            response = _fetch_page(
                session, url_builder(base_url, movie_id, page), deadline=deadline
            )
            html = _response_html(response)
            _validate_section_page(html, kind)
            entries.extend(parse_review_entries(html, kind))
            pages_fetched += 1
        except Exception as exc:  # noqa: BLE001
            errors.append(f"第 {page} 页抓取失败：{exc}")
            # 后续页大概率同样失败，直接停，避免一直等超时。
            break
    return SectionFetchResult(
        entries=entries,
        errors=errors,
        pages_fetched=pages_fetched,
        pages_total=total_pages,
        meta=meta,
    )


def _convert_sections_to_payload(
    *,
    code: str,
    movie_id: str,
    movie_title: str,
    movie_code: str,
    reviews: List[ReviewEntry],
    comments: List[ReviewEntry],
    errors: List[str],
    page_info: Dict[str, Dict[str, Any]],
    source_urls: Dict[str, str],
) -> Dict[str, Any]:
    # 两类页面偶尔会重叠（例如详情页同时包含评论和文章），按 (kind, id)
    # 去重。若评论页 / 文章页里出现同 id 的条目，也只保留一份。
    deduped: Dict[Tuple[str, str], ReviewEntry] = {}
    for entry in [*reviews, *comments]:
        page_key = _SECTION_PAGE_KEYS[entry.kind]
        entry.source_url = f"{source_urls[page_key]}#{entry.kind}_{entry.id}"
        key = (entry.kind, entry.id or entry.text)
        if key not in deduped:
            deduped[key] = entry

    raw_entries = list(deduped.values())
    kept, filtered = filter_and_sort_entries(raw_entries)
    kind_counts = {"review": 0, "comment": 0}
    for entry in kept:
        kind_counts[entry.kind] = kind_counts.get(entry.kind, 0) + 1

    return {
        "ok": True,
        "code": code,
        "movie_id": movie_id,
        "movie_title": movie_title,
        "movie_code": movie_code or code,
        "items": [entry.to_dict() for entry in kept],
        "total": len(kept),
        "raw_total": len(raw_entries),
        "filtered": filtered,
        "counts": kind_counts,
        "pages": page_info,
        "source_urls": source_urls,
        "errors": errors,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
    }


def fetch_movie_reviews(
    code: str,
    *,
    base_url: str,
    movie_id: Optional[str] = None,
    movie_title: str = "",
    proxy: Optional[str] = None,
    max_pages: int = MAX_PAGES_PER_SECTION,
    max_total_seconds: float = MAX_FETCH_SECONDS,
) -> Dict[str, Any]:
    """抓取一部影片的全部评论/文章，过滤并按点赞排好序。

    ``movie_id`` 可从 wanted JSON 的 ``id`` 字段直接传入；缺失时走
    ``vl_searchbyid.php?keyword=<code>`` 查询。
    """
    code_norm = (code or "").strip().upper()
    if not code_norm:
        raise ReviewFetchError("车牌为空")
    movie_id = (movie_id or "").strip().lower()
    if movie_id and not _MOVIE_ID_RE.fullmatch(movie_id):
        movie_id = ""
    deadline = time.monotonic() + max(1.0, float(max_total_seconds))

    # 显式 trust_env=False：JAVLibrary 是否走代理只由 .env 的
    # PROXY_JAVLIBRARY_ENABLED 决定，不能被系统/终端里的 HTTP_PROXY、
    # HTTPS_PROXY 覆盖（Windows 系统代理走 Clash 时 c99i.com 会返回 403，
    # 而它直连是 200）。需要代理时由调用方传 proxy 参数。
    with curl_requests.Session(
        impersonate="chrome",
        trust_env=False,
        proxy=proxy,
        timeout=REQUEST_TIMEOUT_SECONDS,
    ) as session:
        if not movie_id:
            movie_id = _resolve_movie_id(session, base_url, code_norm, deadline)

        errors: List[str] = []
        section_entries: Dict[SectionKind, List[ReviewEntry]] = {
            kind: [] for kind in _SECTION_ORDER
        }
        pages: Dict[str, Dict[str, Any]] = {}
        meta_title = movie_title
        meta_code = ""
        # 用「这一分区是否成功拿到页面」判断整体是否失败；不能看返回条目
        # 是否非空，否则成功的空评论页会被当成失败。
        section_ok: Dict[SectionKind, bool] = {
            kind: False for kind in _SECTION_ORDER
        }

        for kind in _SECTION_ORDER:
            page_key = _SECTION_PAGE_KEYS[kind]
            try:
                result = _fetch_section(
                    session, base_url, movie_id, kind, max_pages, deadline
                )
                errors.extend(result.errors)
                section_ok[kind] = True
                section_entries[kind] = result.entries
                if result.meta.get("title") and not meta_title:
                    meta_title = result.meta["title"]
                if result.meta.get("code") and not meta_code:
                    meta_code = result.meta["code"]
                pages[page_key] = {
                    "fetched": result.pages_fetched,
                    "total": result.pages_total,
                    "truncated": result.pages_total > result.pages_fetched,
                }
            except Exception as exc:  # noqa: BLE001
                error_text = f"{_SECTION_LABELS[kind]}抓取失败：{exc}"
                errors.append(error_text)
                pages[page_key] = {
                    "fetched": 0,
                    "total": 0,
                    "truncated": False,
                }

        if not any(section_ok.values()):
            raise ReviewFetchError("；".join(errors) or "JAVLibrary 评论抓取失败")

        if not meta_code:
            meta_code = code_norm

        source_urls = {
            _SECTION_PAGE_KEYS[kind]: _SECTION_URL_BUILDERS[kind](
                base_url, movie_id, 1
            )
            for kind in _SECTION_ORDER
        }
        return _convert_sections_to_payload(
            code=code_norm,
            movie_id=movie_id,
            movie_title=meta_title,
            movie_code=meta_code,
            reviews=section_entries["review"],
            comments=section_entries["comment"],
            errors=errors,
            page_info=pages,
            source_urls=source_urls,
        )
