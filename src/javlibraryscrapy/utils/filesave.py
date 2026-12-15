import logging

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
import re
from xml.sax.saxutils import escape
from pathlib import Path


def strip_text(text):
    if ":" in text:
        return text.split(":")[1].strip()
    return text


def split_text(text):
    """把 `A / B / C` 或 `A B C` 拆成列表，同时丢弃分隔符本身。

    JAVBus 的类别/演员是以 " / " 拼接的。旧实现只按空格切分，会把 " / "
    拆成独立的 "/" 条目，写进 NFO 后极空间展示类别时会拼出 ``///``。
    这里只把**两侧都有空白**的 "/" 当分隔符：`A/B` 这种标签内部的斜杠保留，
    再按空白拆开剩余内容并过滤空串。
    """
    if not text:
        return []
    parts = re.split(r"(?<=\s)/(?=\s)", text)
    tokens: list[str] = []
    for part in parts:
        tokens.extend(part.split())
    return tokens


def write_xml(nfo_filename: str | Path, content: dict):
    """将内容写入指定的 NFO 文件"""
    title = content.get("title", "")
    carid = content.get("carid", "")
    director = content.get("director", "")
    release_date = content.get("release_date", "")
    producer = content.get("producer", "")
    category = content.get("category", "")
    actors = content.get("actors", "")
    magnet = content.get("magnet", "")
    if not title or not carid:
        logging.warning("标题或车牌不能为空，无法生成 NFO 文件。")
        return
    # 解析字段
    nfo_title = title.strip()
    nfo_originaltitle = nfo_title
    nfo_director = strip_text(director)
    nfo_year = ""
    nfo_premiered = ""
    date_str = strip_text(release_date)
    # 尝试提取年份
    match = re.match(r"(\d{4})[-/](\d{2})[-/](\d{2})", date_str)
    if match:
        nfo_year = match.group(1)
        nfo_premiered = f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
    else:
        nfo_year = ""
        nfo_premiered = date_str
    nfo_release = nfo_premiered
    nfo_studio = strip_text(producer)
    nfo_id = carid
    nfo_num = carid
    nfo_genres = split_text(category)
    nfo_tags = nfo_genres
    nfo_actors = split_text(actors)
    nfo_plot = ""
    nfo_mpaa = "NC-17"
    nfo_customrating = "NC-17"
    nfo_countrycode = "JP"
    nfo_country = "日本"

    # 构建 nfo xml 内容
    xml_lines = [
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
        "<movie>",
        f"  <plot>{escape(nfo_plot)}</plot>",
        f"  <title>{escape(nfo_title)}</title>",
        f"  <originaltitle>{escape(nfo_originaltitle)}</originaltitle>",
        f"  <director>{escape(nfo_director)}</director>",
        f"  <year>{escape(nfo_year)}</year>",
        f"  <mpaa>{nfo_mpaa}</mpaa>",
        f"  <customrating>{nfo_customrating}</customrating>",
        f"  <countrycode>{nfo_countrycode}</countrycode>",
        f"  <premiered>{escape(nfo_premiered)}</premiered>",
        f"  <release>{escape(nfo_release)}</release>",
        f"  <country>{escape(nfo_country)}</country>",
        f"  <studio>{escape(nfo_studio)}</studio>",
        f"  <id>{escape(nfo_id)}</id>",
        f"  <num>{escape(nfo_num)}</num>",
    ]
    # 类别
    for g in nfo_genres:
        xml_lines.append(f"  <genre>{escape(g)}</genre>")
    for t in nfo_tags:
        xml_lines.append(f"  <tag>{escape(t)}</tag>")
    # 演员
    for actor in nfo_actors:
        xml_lines.append("  <actor>")
        xml_lines.append(f"    <name>{escape(actor)}</name>")
        xml_lines.append("    <type>Actor</type>")
        xml_lines.append("  </actor>")
    # 磁力链接
    if magnet:
        xml_lines.append(f"  <magnet>{escape(magnet)}</magnet>")
    xml_lines.append("</movie>")

    nfo_content = "\n".join(xml_lines)
    # nfo_filename = os.path.join(
    #     os.path.dirname(__file__), f"{carid} {nfo_title}.nfo"
    # )
    with open(nfo_filename, "w", encoding="utf-8") as f:
        f.write(nfo_content)
    logging.info(f"已写入 nfo 文件：{nfo_filename}")


def rename(old_name: Path, new_name: Path):
    """重命名文件"""
    if not old_name.exists():
        logging.error(f"文件 {old_name} 不存在，无法重命名。")
        return
    if old_name == new_name:
        logging.info(f"文件 {old_name} 已经是目标名称，无需重命名。")
        return
    if new_name.exists():
        logging.warning(f"目标文件 {new_name} 已存在，无法重命名。")
        return
    try:
        old_name.rename(new_name)
        logging.info(f"已将 {old_name.name} 重命名为 {new_name.name}")
    except Exception as e:
        logging.error(f"重命名文件失败：{e}")
