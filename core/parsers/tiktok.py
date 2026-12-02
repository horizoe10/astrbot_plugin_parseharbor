import re
import json
from typing import ClassVar
import aiohttp
from yt_dlp.utils import DownloadError, UnsupportedError

from ..config import PluginConfig
from ..cookie import CookieJar
from ..data import Author, Platform, VideoContent
from ..download import Downloader
from ..exception import ParseException
from ..http import read_bounded_response
from .base import BaseParser, handle


class TikTokParser(BaseParser):
    # 平台信息
    platform: ClassVar[Platform] = Platform(name="tiktok", display_name="TikTok")

    def __init__(self, config: PluginConfig, downloader: Downloader):
        super().__init__(config, downloader)
        self.headers.update(
            {"Origin": "https://www.tiktok.com", "Referer": "https://www.tiktok.com/"}
        )
        self.mycfg = config.parser.tiktok
        self.cookiejar = CookieJar(config, self.mycfg, "tiktok.com")

    async def _parse_photo_tikwm(self, url: str):
        """通过 TikWM 解析照片集；沿用平台会话的超时和代理。"""
        try:
            async with self.session.get(
                "https://www.tikwm.com/api/", params={"url": url},
                headers=self.headers, proxy=self.proxy,
            ) as resp:
                resp.raise_for_status()
                res = json.loads(await read_bounded_response(resp, 4 * 1024 * 1024))
            if not isinstance(res, dict) or res.get("code") != 0:
                return None
            data = res.get("data")
            if not isinstance(data, dict):
                return None
            images = data.get("images")
            if not isinstance(images, list):
                return None
            images = [u for u in images if isinstance(u, str) and u.startswith(("https://", "http://"))]
            if not images:
                return None
            if len(images) > 200:
                raise ParseException("TikTok 图集图片数量超过上限")
            author = data.get("author")
            if not isinstance(author, dict):
                author = {}
            return self.result(
                title=data.get("title") or "TikTok 图文",
                author=Author(name=author.get("nickname") or author.get("unique_id") or "TikTok User"),
                contents=self.create_image_contents(images, headers=self.headers),
                timestamp=data.get("create_time") or 0,
            )
        except (aiohttp.ClientError, TimeoutError, ValueError, ParseException):
            return None

    @handle("tiktok.com", r"(www|vt|vm)\.tiktok\.com/[A-Za-z0-9._?%&+\-=/#@]*")
    async def _parse(self, searched: re.Match[str]):
        # 从匹配对象中获取原始URL
        url, prefix = searched.group(0), searched.group(1)

        if not url.startswith("http"):
            url = f"https://{url}"

        # 修复点：只要是 vt/vm 短链或包含 /t/ 路径的分享短链，一律先还原为最终跳转后的长链接
        if prefix in ("vt", "vm") or "/t/" in url:
            redirected_url = await self.get_redirect_url(url)
            if redirected_url:
                url = redirected_url

        # 1. 跳转后的实际链接若包含 /photo/，使用图文接口解析
        if "/photo/" in url:
            photo_result = await self._parse_photo_tikwm(url)
            if photo_result:
                return photo_result

        # 2. 普通视频解析逻辑
        try:
            video_info = await self.downloader.ytdlp_extract_info(
                url,
                cookiefile=self.cookiejar.cookie_file,
                headers=self.headers,
                proxy=self.proxy,
            )

            # 下载封面和视频
            cover = self.downloader.download_img(
                url=video_info.thumbnail, headers=self.headers, proxy=self.proxy
            )
            video = self.downloader.ytdlp_download_video(
                url,
                cookiefile=self.cookiejar.cookie_file,
                headers=self.headers,
                proxy=self.proxy,
                format="best",
            )

            return self.result(
                title=video_info.title,
                author=Author(name=video_info.channel),
                contents=[VideoContent(video, cover, duration=video_info.duration)],
                timestamp=video_info.timestamp,
            )

        except (DownloadError, UnsupportedError, ParseException):
            # 3. 如果 yt-dlp 提取失败，降级尝试图文解析兜底
            photo_result = await self._parse_photo_tikwm(url)
            if photo_result:
                return photo_result
            raise
