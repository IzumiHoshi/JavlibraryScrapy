"""
使用 Scrapling 框架重写的 JAVBus 爬虫
Scrapling: https://github.com/D4Vinci/Scrapling
功能：从 JAVBus 网站爬取视频信息并生成 NFO 文件
"""

import logging
from pathlib import Path
from typing import List, Dict, Any, Optional
import os
from urllib.parse import urlparse
from dotenv import load_dotenv
from javlibraryscrapy.scraping.compat import AsyncBrowserSession
import asyncio
import requests

from javlibraryscrapy.utils.car import javbuscar
from javlibraryscrapy.utils.fanart import split_poster_from_fanart
from javlibraryscrapy.utils.filesave import write_xml, strip_text, split_text, rename
from javlibraryscrapy.utils.nfo import nfo_path_for_folder

load_dotenv()

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


class JavbusSpider:
    """
    使用 Scrapling AsyncDynamicSession 的 JAVBus 爬虫

    示例：
        spider = JavbusSpider(root_dir=Path('D:\\Videos'))
        asyncio.run(spider.crawl_and_process(car_list))
    """

    def __init__(self, root_dir: Optional[Path] = None):
        """
        初始化爬虫

        Args:
            root_dir: 根目录路径
        """
        self.root_dir = Path(root_dir) if root_dir else Path.cwd()
        # javbus_url：拼接视频页 URL 用（带尾斜杠）
        # javbus_base_url：拼接相对封面 / 樣品 URL 用（不带尾斜杠）
        # 两个值都从同一个 JAVBUS_URL 派生（避免两个变量手动同步）
        url = os.getenv("JAVBUS_URL", "https://www.javbus.com").rstrip("/")
        self.javbus_url = url + "/"
        self.javbus_base_url = url

        self.movie_info_list = []
        # 代理：开关 + PROXY 都得有值才实际启用；只控制 JAVBus 详情抓取
        # （JAVLibrary 镜像走 PROXY_JAVLIBRARY_ENABLED，控制台 / Gallery 互不干扰）
        self.proxy_enabled = (
            os.getenv("PROXY_JAVBUS_ENABLED", "False").lower() == "true"
        )
        self.proxy = os.getenv("PROXY", None) if self.proxy_enabled else None
        
        # Scrapling 会话配置
        self.load_dom = os.getenv("SCRAPLING_LOAD_DOM", "true").lower() == "true"
        self.network_idle = os.getenv("SCRAPLING_NETWORK_IDLE", "true").lower() == "true"
        self.disable_resources = os.getenv("SCRAPLING_DISABLE_RESOURCES", "true").lower() == "true"
        self.headless = os.getenv("SCRAPLING_HEADLESS", "true").lower() == "true"
        self.timeout = int(os.getenv("SCRAPLING_TIMEOUT", "30000"))
        
        # 请求头配置
        self.user_agent = os.getenv("USER_AGENT", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
        
        # 下载配置
        self.download_timeout = int(os.getenv("DOWNLOAD_TIMEOUT", "10"))
        self.verify_ssl = os.getenv("VERIFY_SSL", "False").lower() == "true"

        # javbus_base_url 已在 __init__ 上方从 JAVBUS_URL 派生（不再单独读 JAVBUS_BASE_URL）

    def _extract_magnet_link(self, response) -> Optional[str]:
        """
        从页面中提取磁力链接，优先级：
        1. 高清且带字幕 (HD with subtitle)
        2. 高清 (HD)
        3. 普通 (standard)

        Args:
            response: Scrapling Response 对象

        Returns:
            磁力链接或 None
        """
        try:
            # JAVBus 页面不一定给磁力链接加 link-magnet class，优先使用旧选择器，
            # 找不到时回退到 href 属性选择器。
            links = response.css('a.link-magnet[href^="magnet:"]')
            selector_name = 'a.link-magnet[href^="magnet:"]'
            if not links:
                links = response.css('a[href^="magnet:"]')
                selector_name = 'a[href^="magnet:"]'

            logger.info(
                "磁力解析：选择器 %s 找到 %d 个候选，页面 URL=%s",
                selector_name,
                len(links),
                getattr(response, "url", "(未知)"),
            )

            # 定义优先级
            hd_subtitle = None
            hd_only = None
            standard = None
            unique_magnets: set[str] = set()

            for link in links:
                magnet_url = (link.attrib.get("href") or "").strip()
                if not magnet_url.lower().startswith("magnet:"):
                    continue
                if magnet_url in unique_magnets:
                    continue
                unique_magnets.add(magnet_url)

                # 高清/字幕标记在同一行的其它 a 标签上，不在磁力链接自身文本中。
                row = link.xpath("../..")
                row_text = " ".join(row.css("a::text").getall())
                row_titles = " ".join(row.css("a::attr(title)").getall())
                link_text = f"{row_text} {row_titles}".strip().upper()

                is_hd = "HD" in link_text or "高清" in link_text
                has_subtitle = "字幕" in link_text or "SUBTITLES" in link_text

                logger.debug(
                    "磁力候选：%s，HD=%s，字幕=%s，行文本=%r，标题=%r",
                    magnet_url[:100],
                    is_hd,
                    has_subtitle,
                    row_text.strip(),
                    row_titles.strip(),
                )

                # 根据优先级分类
                if is_hd and has_subtitle and not hd_subtitle:
                    hd_subtitle = magnet_url
                elif is_hd and not hd_only:
                    hd_only = magnet_url
                elif not standard:
                    standard = magnet_url

            result = hd_subtitle or hd_only or standard
            logger.info(
                "磁力解析结果：去重后 %d 个，HD+字幕=%s，HD=%s，普通=%s，最终=%s",
                len(unique_magnets),
                bool(hd_subtitle),
                bool(hd_only),
                bool(standard),
                "已获取" if result else "无",
            )
            if result:
                logger.info(f"已获取磁力链接：{result[:100]}...")
            else:
                logger.warning(
                    "磁力解析为空：请检查页面是否使用了其它链接格式；"
                    "普通 a 标签数量=%d",
                    len(response.css("a")),
                )
            return result

        except Exception as e:
            logger.exception("提取磁力链接失败：%s", e)
            return None

    async def parse(self, response) -> Dict[str, Any]:
        """
        解析电影页面

        Args:
            response: Scrapling Response 对象（继承自 Selector）

        Returns:
            电影信息字典
        """
        try:
            # 从 URL 提取车牌 ID
            car_id = response.url.rstrip("/").split("/")[-1]

            # # 保存 HTML 到文件用于 debug
            # debug_file = self.root_dir / f"{car_id}_debug.html"
            # try:
            #     # 获取实际的 HTML 内容
            #     if hasattr(response, 'html'):
            #         # Response 对象可能有 html 属性
            #         html_content = response.html
            #     elif hasattr(response, 'body'):
            #         # 或者有 body 属性（字节形式）
            #         html_content = response.body.decode('utf-8', errors='ignore') if isinstance(response.body, bytes) else response.body
            #     else:
            #         # 最后尝试直接转换为字符串
            #         html_content = response.text if hasattr(response, 'text') else str(response.get())

            #     with open(debug_file, 'w', encoding='utf-8') as f:
            #         f.write(html_content)
            #     logger.info(f"已保存调试 HTML 文件：{debug_file}")
            # except Exception as debug_err:
            #     logger.warning(f"无法保存调试文件：{debug_err}")

            # 提取页面标题
            title = response.css("div.container > h3::text").get()
            if title:
                title = title.replace(car_id, "").strip()
                title = title.split("\\")[0].strip()
                title = title.split("/")[0].strip()
            else:
                title = ""

            # 在 info div 中提取元数据
            info_section = response.css("div.info")

            # 提取发行日期
            release_date = ""
            for p in info_section.css("p"):
                header_text = p.css("span.header::text").get()
                if header_text and "發行日期" in header_text:
                    # 获取 span.header 后面的文本节点
                    all_text = "".join(p.css("::text").getall())
                    release_date = all_text.replace("發行日期:", "").strip()
                    break

            # 提取制作商（在 <a> 标签中）
            producer = ""
            for p in info_section.css("p"):
                header_text = p.css("span.header::text").get()
                if header_text and "製作商" in header_text:
                    producer = p.css("a::text").get() or ""
                    break

            # 提取发行商
            publisher = ""
            for p in info_section.css("p"):
                header_text = p.css("span.header::text").get()
                if header_text and "發行商" in header_text:
                    publisher = p.css("a::text").get() or ""
                    break

            # 提取类别 - 从 <a> 标签获取所有类别
            category_links = info_section.css("span.genre > label > a::text").getall()
            # 过滤掉空值和清理数据
            category_links = [c.strip() for c in category_links if c.strip()]
            category = " / ".join(category_links) if category_links else ""

            # 提取演员 - 查找 star-name 或直接在 genre 中查找
            actor_links = info_section.css("span.genre > a::text").getall()
            actors = " / ".join(actor_links) if actor_links else ""

            # 获取封面图片 URL，处理相对路径
            cover_img_url = response.css(
                "div.movie > div.screencap > a > img::attr(src)"
            ).get()
            cover_path = None

            if cover_img_url:
                # 如果是相对 URL，转换为绝对 URL
                if not cover_img_url.startswith("http"):
                    if cover_img_url.startswith("/"):
                        base_url = self.javbus_base_url
                        cover_img_url = base_url + cover_img_url
                    else:
                        base_url = self.javbus_base_url + "/"
                        cover_img_url = base_url + cover_img_url

                cover_path = await self.download_cover(cover_img_url, car_id)

            # 樣品圖像（div#sample-waterfall > a.sample-box[href]）
            # JAVBus 把樣品縮略圖放在 <img> src，但完整 URL 在父 <a> 的 href（DMM CDN）
            sample_urls: List[str] = []
            for href in response.css("#sample-waterfall a.sample-box::attr(href)").getall():
                if not href:
                    continue
                href = href.strip()
                if href.lower().startswith("http"):
                    sample_urls.append(href)
                elif href.startswith("//"):
                    # protocol-relative URL：补 scheme（JAVBus 自己走 https）
                    scheme = urlparse(self.javbus_base_url).scheme or "https"
                    sample_urls.append(f"{scheme}:{href}")
                elif href.startswith("/"):
                    sample_urls.append(self.javbus_base_url + href)

            # 提取磁力链接
            magnet_link = self._extract_magnet_link(response)

            logger.info(f"页面标题：{title}")
            logger.info(f"發行日期：{strip_text(release_date)}")
            logger.info(f"製作商：{strip_text(producer)}")
            logger.info(f"發行商：{strip_text(publisher)}")
            logger.info(f"類別：{split_text(category)}")
            logger.info(f"演員：{split_text(actors)}")

            movie_info = {
                "title": title,
                "carid": car_id,
                "cover": cover_path,
                "release_date": release_date,
                "director": producer,  # 使用 producer 作为 director
                "producer": producer,
                "publisher": publisher,
                "category": category,
                "actors": actors,
                "magnet": magnet_link,
                "samples": sample_urls,
            }

            return movie_info

        except Exception as e:
            logger.error(f"解析页面失败：{e}")
            return {}

    async def download_cover(self, img_url: str, car_id: str) -> Optional[Path]:
        """
        异步下载封面图片

        Args:
            img_url: 图片 URL
            car_id: 车牌 ID

        Returns:
            保存的图片路径或 None
        """
        try:
            temp_path = self.root_dir / f"{car_id}.png"

            if temp_path.exists():
                logger.info(f"文件 {temp_path.name} 已存在，跳过下载。")
                return temp_path

            # 添加完整的请求头，包含 Referer，否则 JAVBus 会返回 403
            headers = {
                "User-Agent": self.user_agent,
                "Referer": f"{self.javbus_url}{car_id}",
                "Accept": "image/webp,image/apng,image/*,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Cache-Control": "no-cache",
                "Pragma": "no-cache",
            }

            # 使用 requests 进行同步下载，支持代理
            response = requests.get(
                img_url,
                headers=headers,
                timeout=self.download_timeout,
                proxies=(
                    {"http": self.proxy, "https": self.proxy} if self.proxy else None
                ),
                verify=self.verify_ssl,
            )
            response.raise_for_status()

            # 保存图片
            with open(temp_path, "wb") as f:
                f.write(response.content)

            logger.info(f"已下载封面：{temp_path.name}")
            return temp_path

        except Exception as e:
            logger.error(f"下载封面失败 - URL: {img_url}, 错误: {e}")
            return None

    def download_samples(
        self, sample_urls: List[str], car_id: str
    ) -> List[Path]:
        """
        同步下载樣品圖像到 ``self.root_dir``，返回保存的路径列表。

        每张樣品落地为 ``<root_dir>/<car_id>_sample_NNN.jpg``（与 cover 临时文件
        同目录，由 caller 负责移动/清理）。已存在的文件跳过（幂等）。

        Args:
            sample_urls: parse() 提取的樣品 URL 列表
            car_id: 车牌（用于文件命名 + Referer 头）

        Returns:
            成功保存的 Path 列表（顺序与输入一致；失败的 URL 不在结果里）
        """
        if not sample_urls:
            return []
        paths: List[Path] = []
        for idx, url in enumerate(sample_urls, start=1):
            dest = self.root_dir / f"{car_id}_sample_{idx:03d}.jpg"
            if dest.exists():
                logger.debug(f"樣品 {dest.name} 已存在，跳过下载")
                paths.append(dest)
                continue
            try:
                headers = {
                    "User-Agent": self.user_agent,
                    "Referer": f"{self.javbus_url}{car_id}",
                    "Accept": "image/webp,image/apng,image/*,*/*;q=0.8",
                }
                response = requests.get(
                    url,
                    headers=headers,
                    timeout=self.download_timeout,
                    proxies=(
                        {"http": self.proxy, "https": self.proxy}
                        if self.proxy
                        else None
                    ),
                    verify=self.verify_ssl,
                )
                response.raise_for_status()
                dest.write_bytes(response.content)
                paths.append(dest)
                logger.debug(
                    f"已下载樣品：{dest.name}（{len(response.content)} bytes）"
                )
            except Exception as e:
                logger.warning(
                    f"下载樣品 {idx} 失败 - URL: {url[:80]}, 错误: {e}"
                )
        if paths:
            logger.info(
                f"樣品下载完成：{car_id} 共 {len(paths)}/{len(sample_urls)} 张"
            )
        return paths

    async def crawl_and_process(self, car_list: List[tuple], session=None):
        """
        爬取并处理电影信息，使用会话保持浏览器连接

        Args:
            car_list: 车牌列表，格式为 [(car_id, video_path), ...]
            session: 可选外部 AsyncDynamicSession（不接管生命周期，让 caller
                负责 ``async with``）。传入时复用：避免每部都重建 Chromium
                session（每部省 3-5 秒，1157 部约节省 1 小时）。
        """
        if session is not None:
            # 复用外部 session（caller 负责生命周期）
            await self._crawl_car_list(car_list, session)
            return

        logger.info(
            "创建 JAVBus 会话：代理=%s，load_dom=%s，network_idle=%s，"
            "disable_resources=%s，headless=%s，timeout=%sms",
            self.proxy or "未启用",
            self.load_dom,
            self.network_idle,
            self.disable_resources,
            self.headless,
            self.timeout,
        )
        # 单独运行时自己管理 session 生命周期
        async with AsyncBrowserSession(
            load_dom=self.load_dom,
            network_idle=self.network_idle,
            disable_resources=self.disable_resources,
            proxy=self.proxy,
            headless=self.headless,
            timeout=self.timeout,
        ) as session:
            await self._crawl_car_list(car_list, session)

    async def _crawl_car_list(
        self, car_list: List[tuple], session: "AsyncBrowserSession"
    ):
        """共用循环：从 JAVBus 抓页 + 解析 + process_movie（每部 try/except 隔离）。"""
        for car_id, video_path in car_list:
            url = f"{self.javbus_url}{car_id}"
            logger.info(f"正在爬取：{url}")

            try:
                # 使用会话获取页面
                page = await session.fetch(url)
                logger.info(
                    "页面响应：车牌=%s，类型=%s，URL=%s，HTML长度=%s",
                    car_id,
                    type(page).__name__,
                    getattr(page, "url", "(未知)"),
                    len(getattr(page, "html", "") or ""),
                )
                logger.info(
                    "页面结构统计：车牌=%s，磁力链接=%d，旧 class 选择器=%d，全部 a 标签=%d",
                    car_id,
                    len(page.css('a[href^="magnet:"]')),
                    len(page.css("a.link-magnet")),
                    len(page.css("a")),
                )

                # 解析页面
                movie_info = await self.parse(page)
                logger.info(
                    "解析完成：车牌=%s，标题=%r，磁力=%s",
                    car_id,
                    movie_info.get("title", ""),
                    "已提取" if movie_info.get("magnet") else "为空",
                )
                movie_info["path"] = video_path

                self.movie_info_list.append(movie_info)

                # 处理电影信息
                await self.process_movie(movie_info)

            except Exception as e:
                logger.error(f"爬取失败 - 车牌: {car_id}, 错误: {e}")
                continue

    async def process_movie(self, info: Dict[str, Any]):
        """
        处理单个电影的信息和文件

        Args:
            info: 电影信息字典
        """
        try:
            if not info.get("title") or not info.get("carid"):
                logger.warning("标题或车牌为空，跳过处理")
                return

            filename_prefix = f"{info['carid']} {info['title'].strip()}"
            save_dir = self.root_dir / filename_prefix
            save_dir.mkdir(parents=True, exist_ok=True)

            # 重命名视频文件
            video_path = Path(info["path"])
            if video_path.exists():
                new_video_name = f"{filename_prefix}{video_path.suffix}"
                new_video_path = save_dir / new_video_name
                rename(video_path, new_video_path)

            # 生成 NFO 文件（与视频同名，如 ``ABF-340 标题.nfo``）
            nfo_filename = nfo_path_for_folder(save_dir)
            write_xml(nfo_filename, info)

            # 处理封面图片
            cover = info.get("cover", "")
            if cover:
                cover_filename = save_dir / f"fanart.png"
                rename(cover, cover_filename)
                split_poster_from_fanart(cover_filename, save_dir / f"poster.png")

            logger.info(f"完成处理：{filename_prefix}")

        except Exception as e:
            logger.error(
                f"处理电影失败 - 车牌: {info.get('carid', 'unknown')}, 错误: {e}"
            )


async def main():
    """主函数"""
    root_dir = input("请输入视频目录路径：").strip()
    root_dir = Path(root_dir).resolve()

    if not root_dir.exists():
        logger.error(f"目录 {root_dir} 不存在")
        return

    logger.info("开始查找车牌...")
    cars = javbuscar(root_dir)

    if not cars:
        logger.warning("未找到任何车牌")
        return

    logger.info(f"找到 {len(cars)} 个车牌")
    for car_id, path in cars:
        logger.info(f"车牌：{car_id}, 路径：{path}")

    # 创建爬虫实例
    spider = JavbusSpider(root_dir=root_dir)

    # 配置 User-Agent 和代理
    proxy_enabled = os.getenv("PROXY_JAVBUS_ENABLED", "False").lower() == "true"
    if proxy_enabled:
        proxy_url = os.getenv("PROXY", "")
        logger.info(f"启用代理...{proxy_url}")
        # Scrapling 会自动处理代理

    # 爬取并处理
    await spider.crawl_and_process(cars)

    logger.info(f"共处理 {len(spider.movie_info_list)} 部电影")
    input("请按 Enter 键继续...")


if __name__ == "__main__":
    asyncio.run(main())
