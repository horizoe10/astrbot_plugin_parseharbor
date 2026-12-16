from datetime import datetime
from re import Match, sub
from time import time
from typing import Any, ClassVar

import msgspec
from aiohttp import ClientError
from bs4 import BeautifulSoup, Tag
from msgspec import Struct

from ..config import PluginConfig
from ..cookie import CookieJar
from ..data import HotComment, MediaContent
from ..document import (
    DividerBlock,
    HeadingBlock,
    ImageBlock,
    ListBlock,
    ParagraphBlock,
    QuoteBlock,
    RichDocument,
    TextInline,
)
from ..download import Downloader
from .base import BaseParser, ParseException, Platform, classify_http_status, handle


class WeiBoParser(BaseParser):
    # 平台信息
    platform: ClassVar[Platform] = Platform(name="weibo", display_name="微博")

    def __init__(self, config: PluginConfig, downloader: Downloader):
        super().__init__(config, downloader)
        self.mycfg = config.parser.weibo
        self.headers.update(
            {
                "accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                    "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.9"
                ),
                "referer": "https://weibo.com/",
            }
        )
        self.cookiejar = CookieJar(config, self.mycfg, domain="weibo.com")
        if self.cookiejar.cookies_str:
            self.headers["cookie"] = self.cookiejar.cookies_str

    # https://weibo.com/tv/show/1034:5007449447661594?mid=5007452630158934
    @handle("weibo.com/tv", r"weibo\.com/tv/show/\d{4}:\d+\?mid=(?P<mid>\d+)")
    async def _parse_weibo_tv(self, searched: Match[str]):
        mid = str(searched.group("mid"))
        weibo_id = self._mid2id(mid)
        return await self.parse_weibo_id(weibo_id)

    # https://video.weibo.com/show?fid=1034:5145615399845897
    @handle("video.weibo", r"video\.weibo\.com/show\?fid=(?P<fid>\d+:\d+)")
    async def _parse_video_weibo(self, searched: Match[str]):
        fid = str(searched.group("fid"))
        return await self.parse_fid(fid)

    # https://m.weibo.cn/status/5234367615996775
    # https://m.weibo.cn/detail/4976424138313924
    # https://m.weibo.cn/{uid}\d+/{wid}[0-9a-zA-Z]+/qq
    @handle("m.weibo.cn", r"weibo\.cn/(?:status|detail|\d+)/(?P<wid>[0-9a-zA-Z]+)")
    # https://weibo.com/7207262816/P5kWdcfDe
    @handle("weibo.com", r"weibo\.com/\d+/(?P<wid>[0-9a-zA-Z]+)")
    async def _parse_m_weibo_cn(self, searched: Match[str]):
        wid = str(searched.group("wid"))
        return await self.parse_weibo_id(wid)

    # https://mapp.api.weibo.cn/fx/233911ddcc6bffea835a55e725fb0ebc.html
    @handle("mapp.api.weibo", r"mapp\.api\.weibo\.cn/fx/[A-Za-z\d]+\.html")
    async def _parse_mapp_api_weibo(self, searched: Match[str]):
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url)

    # https://weibo.com/ttarticle/p/show?id=2309404962180771742222
    # https://weibo.com/ttarticle/x/m/show#/id=2309404962180771742222
    @handle("weibo.com/ttarticle", r"id=(?P<id>\d+)")
    # https://card.weibo.com/article/m/show/id/2309404962180771742222
    @handle("weibo.com/article", r"/id/(?P<id>\d+)")
    async def _parse_article(self, searched: Match[str]):
        _id = searched.group("id")
        return await self.parse_article(_id)

    async def parse_article(self, _id: str):
        class UserInfo(Struct):
            screen_name: str
            profile_image_url: str

        class Data(Struct):
            url: str
            title: str
            content: str
            userinfo: UserInfo
            create_at_unix: int

        class Detail(Struct):
            code: str | int
            msg: str
            data: Data | None = None

        # 当前头条文章页使用 GET 接口。旧 POST 接口会把有效的新式文章 ID
        # 判为无效，并返回整数错误码；Detail.code 同时兼容成功响应的字符串码
        # 和失败响应的整数码，确保错误响应也能进入受控处理。
        url = "https://weibo.com/ttarticle/x/m/aj/detail"
        params = {"id": _id}

        async with self.session.get(
            url=url,
            params=params,
            headers=self.headers,
        ) as resp:
            if resp.status >= 400:
                raise ClientError(f"article API {resp.status} {resp.reason}")
            detail = msgspec.json.decode(await resp.read(), type=Detail)

        if str(detail.code) != "100000" or detail.msg != "success":
            reason = detail.msg.strip() or "微博服务返回异常"
            raise ParseException(
                f"微博文章获取失败：{reason}。Bot 已停止处理该响应，请确认文章仍公开后重试。"
            )
        if detail.data is None:
            raise ParseException(
                "微博文章获取失败：服务没有返回文章正文。Bot 未生成空卡片，请稍后重试。"
            )

        data = detail.data

        soup = BeautifulSoup(data.content, "html.parser")
        contents: list[MediaContent] = []
        document = RichDocument(
            source_url=data.url,
            title=data.title,
            author=data.userinfo.screen_name,
            source_kind="weibo_article",
        )
        text_buffer: list[str] = []

        for element in soup.find_all(["p", "img"]):
            if not isinstance(element, Tag):
                continue

            if element.name == "p":
                text = element.get_text(strip=True)
                # 去除零宽空格
                text = text.replace("\u200b", "")
                if text:
                    text_buffer.append(text)
            elif element.name == "img":
                src = element.get("src")
                if isinstance(src, str):
                    text = "\n\n".join(text_buffer)
                    contents.append(self.create_graphics_content(src, text=text))
                    text_buffer.clear()

        self._map_article_dom(soup, document.blocks)

        author = self.create_author(
            data.userinfo.screen_name,
            data.userinfo.profile_image_url,
        )

        end_text = "\n\n".join(text_buffer) if text_buffer else None

        return self.result(
            url=data.url,
            title=data.title,
            author=author,
            timestamp=data.create_at_unix,
            text=end_text,
            contents=contents,
            document=document,
        )

    def _map_article_dom(self, parent: Tag | BeautifulSoup, out: list) -> None:
        """按 DOM 树顺序映射微博文章，不再用 p/img 扁平列表作为文档真源。"""
        for child in parent.children:
            if not isinstance(child, Tag):
                continue
            name = child.name.lower()
            if name in {"script", "style", "form", "iframe"}:
                continue
            if name in {"div", "section", "article", "main"}:
                self._map_article_dom(child, out)
            elif name in {"h1", "h2", "h3", "h4", "h5", "h6"}:
                text = child.get_text(" ", strip=True).replace("\u200b", "")
                if text:
                    out.append(HeadingBlock(int(name[1]), [TextInline(text)]))
            elif name == "p":
                text = child.get_text(" ", strip=True).replace("\u200b", "")
                if text:
                    out.append(ParagraphBlock([TextInline(text)]))
                for image in child.find_all("img"):
                    self._append_article_image(image, out)
            elif name == "img":
                self._append_article_image(child, out)
            elif name == "figure":
                # 新版头条文章把图片放在 figure 里，图注在 figcaption。
                caption_tag = child.find("figcaption")
                caption = caption_tag.get_text(" ", strip=True) if caption_tag else None
                for image in child.find_all("img"):
                    self._append_article_image(image, out, caption or None)
            elif name == "blockquote":
                nested: list = []
                self._map_article_dom(child, nested)
                out.append(QuoteBlock(nested))
            elif name in {"ul", "ol"}:
                items = []
                for item in child.find_all("li", recursive=False):
                    text = item.get_text(" ", strip=True)
                    if text:
                        items.append([ParagraphBlock([TextInline(text)])])
                if items:
                    out.append(ListBlock(name == "ol", items))
            elif name == "hr":
                out.append(DividerBlock())

    def _append_article_image(self, image: Tag, out: list, caption: str | None = None) -> None:
        src = image.get("data-src") or image.get("src")
        if isinstance(src, str) and src.startswith(("https://", "http://")):
            out.append(
                ImageBlock(
                    self.create_image_contents([src])[0],
                    image.get("alt"),
                    caption or image.get("title"),
                )
            )

    async def parse_fid(self, fid: str):
        """
        解析带 fid 的微博视频
        """

        req_url = f"https://h5.video.weibo.com/api/component?page=/show/{fid}"
        headers = {
            "Referer": f"https://h5.video.weibo.com/show/{fid}",
            "Content-Type": "application/x-www-form-urlencoded",
            **self.headers,
        }
        post_content = 'data={"Component_Play_Playinfo":{"oid":"' + fid + '"}}'

        async with self.session.post(
            req_url,
            data=post_content,
            headers=headers,
        ) as resp:
            if resp.status >= 400:
                raise ClientError(f"video API {resp.status} {resp.reason}")
            json_data = await resp.json()

        data = json_data.get("data", {}).get("Component_Play_Playinfo", {})
        if not data:
            raise ParseException("Component_Play_Playinfo 数据为空")
        # 提取作者
        user = data.get("reward", {}).get("user", {})
        author_name, avatar, description = (
            user.get("name", "未知"),
            user.get("profile_image_url"),
            user.get("description"),
        )
        author = self.create_author(author_name, avatar, description)

        # 提取标题和文本
        title, text = data.get("title", ""), data.get("text", "")
        if text:
            text = sub(r"<[^>]*>", "", text)
            text = text.replace("\n\n", "").strip()

        # 获取封面
        cover_url = data.get("cover_image")
        if cover_url:
            cover_url = "https:" + cover_url

        # 获取视频下载链接
        contents = []
        video_url_dict = data.get("urls")
        if video_url_dict and isinstance(video_url_dict, dict):
            # stream_url码率最低，urls中第一条码率最高
            first_mp4_url: str = next(iter(video_url_dict.values()))
            video_url = "https:" + first_mp4_url
        else:
            video_url = data.get("stream_url")

        if video_url:
            contents.append(self.create_video_content(video_url, cover_url))

        # 时间戳
        timestamp = data.get("real_date")

        return self.result(
            title=title,
            text=text,
            author=author,
            contents=contents,
            timestamp=timestamp,
        )

    async def parse_weibo_id(self, weibo_id: str):
        """解析微博 id (无 Cookie + 伪装 XHR + 不跟随重定向)"""
        headers = {
            **self.headers,
            "accept": "application/json, text/plain, */*",
            "referer": f"https://m.weibo.cn/detail/{weibo_id}",
            "origin": "https://m.weibo.cn",
            "x-requested-with": "XMLHttpRequest",
            "mweibo-pwa": "1",
            "sec-fetch-site": "same-origin",
            "sec-fetch-mode": "cors",
            "sec-fetch-dest": "empty",
        }

        # 加时间戳参数，减少被缓存/规则命中的概率
        ts = int(time() * 1000)
        url = f"https://m.weibo.cn/statuses/show?id={weibo_id}&_={ts}"

        # 关键：不带 cookie、不跟随重定向（避免二跳携 cookie）
        async with self.session.get(
            url=url,
            headers=headers,
            allow_redirects=False,
        ) as resp:
            if resp.status != 200:
                if resp.status in (403, 418):
                    raise ParseException(
                        f"被风控拦截（{resp.status}），可尝试更换 UA/Referer 或稍后重试",
                        code="rate_limited",
                    )
                raise ParseException(
                    f"获取数据失败 {resp.status} {resp.reason}",
                    code=classify_http_status(resp.status),
                )

            ctype = resp.headers.get("content-type", "")
            if "application/json" not in ctype:
                # 未登录访客或风控时微博返回 HTML 页面
                raise ParseException(
                    f"获取数据失败 content-type is not application/json (got: {ctype})",
                    code="access_limited",
                )
            # 响应体必须在 aiohttp 上下文生命周期内读取。
            raw_body = await resp.read()

        weibo_data = msgspec.json.decode(raw_body, type=WeiboResponse).data

        result = self.build_weibo_data(weibo_data)
        result.comments = await self.hot_comments(
            lambda: self._fetch_hot_comments(weibo_data.id, headers), video=result.is_video
        )
        return result

    async def _fetch_hot_comments(self, status_id: str | int | None, headers: dict[str, str]) -> list[HotComment]:
        """m.weibo.cn 的热门评论流，每条评论自带最前面的几条楼中楼"""
        params = {"id": str(status_id), "mid": str(status_id), "max_id_type": "0"}
        url = "https://m.weibo.cn/comments/hotflow"
        async with self.session.get(url, params=params, headers=headers, allow_redirects=False) as resp:
            payload = msgspec.json.decode(await resp.read())
        # 还没有评论的微博不带 data
        items = (payload.get("data") or {}).get("data") or []
        return [self._build_comment(item, with_avatar=True) for item in items]

    def _build_comment(self, item: dict[str, Any], *, with_avatar: bool) -> HotComment:
        """热门评论流里的一条评论。楼中楼只显示昵称，不下载头像"""
        soup = BeautifulSoup(item["text"], "html.parser")
        emotes = self._emotes(soup)
        for image in soup.find_all("img"):
            # 表情是图片，对应的文字写在 alt 里
            image.replace_with(image.get("alt") or "")
        for line_break in soup.find_all("br"):
            line_break.replace_with("\n")
        text = soup.get_text()
        if item.get("pic"):
            text = f"{text} [图片]".strip()
        user = item["user"]
        created_at = datetime.strptime(item["created_at"], "%a %b %d %H:%M:%S %z %Y")
        return HotComment(
            author=self.create_author(user["screen_name"], user.get("profile_image_url") if with_avatar else None),
            text=text,
            likes=item.get("like_count"),
            timestamp=int(created_at.timestamp()),
            # 没有楼中楼时这个字段是 false
            replies=[self._build_comment(sub_item, with_avatar=False) for sub_item in item.get("comments") or []],
            emotes=emotes,
        )

    @staticmethod
    def _emotes(soup: BeautifulSoup) -> dict[str, str]:
        """微博表情是 alt 写着 [doge] 这类文字的小图，取出写法和图片地址"""
        return {
            image["alt"]: image["src"]
            for image in soup.find_all("img")
            if str(image.get("alt") or "").startswith("[") and image.get("src")
        }

    def build_weibo_data(self, data: "WeiboData"):
        contents = []

        # 添加视频内容
        if video_url := data.video_url:
            cover_url = data.cover_url
            contents.append(self.create_video_content(video_url, cover_url))

        # 添加图片内容
        if image_urls := data.image_urls:
            contents.extend(self.create_image_contents(image_urls))

        # 构建作者
        author = self.create_author(data.display_name, data.user.profile_image_url)
        repost = None
        if data.retweeted_status:
            repost = self.build_weibo_data(data.retweeted_status)

        return self.result(
            title=data.title,
            text=data.text_content,
            author=author,
            contents=contents,
            timestamp=data.timestamp,
            url=data.url,
            repost=repost,
            emotes=self._emotes(BeautifulSoup(data.text, "html.parser")),
        )

    def _base62_encode(self, number: int) -> str:
        """将数字转换为 base62 编码"""
        alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
        if number == 0:
            return "0"

        result = ""
        while number > 0:
            result = alphabet[number % 62] + result
            number //= 62

        return result

    def _mid2id(self, mid: str) -> str:
        """将微博 mid 转换为 id"""
        from math import ceil

        mid = str(mid)[::-1]  # 反转输入字符串
        size = ceil(len(mid) / 7)  # 计算每个块的大小
        result = []

        for i in range(size):
            # 对每个块进行处理并反转
            s = mid[i * 7 : (i + 1) * 7][::-1]
            # 将字符串转为整数后进行 base62 编码
            s = self._base62_encode(int(s))
            # 如果不是最后一个块并且长度不足4位，进行左侧补零操作
            if i < size - 1 and len(s) < 4:
                s = "0" * (4 - len(s)) + s
            result.append(s)

        result.reverse()  # 反转结果数组
        return "".join(result)  # 将结果数组连接成字符串


class LargeInPic(Struct):
    url: str


class Pic(Struct):
    url: str
    large: LargeInPic


class Urls(Struct):
    mp4_720p_mp4: str | None = None
    mp4_hd_mp4: str | None = None
    mp4_ld_mp4: str | None = None

    def get_video_url(self) -> str | None:
        return self.mp4_720p_mp4 or self.mp4_hd_mp4 or self.mp4_ld_mp4 or None


class PagePic(Struct):
    url: str


class PageInfo(Struct):
    title: str | None = None
    urls: Urls | None = None
    page_pic: PagePic | None = None


class User(Struct):
    id: int
    screen_name: str
    """用户昵称"""
    profile_image_url: str
    """头像"""


class WeiboData(Struct):
    user: User
    text: str
    # source: str  # 如 微博网页版
    # region_name: str | None = None

    bid: str
    created_at: str
    """发布时间 格式: `Thu Oct 02 14:39:33 +0800 2025`"""

    id: str | int | None = None
    """数字编号，取评论时用"""
    status_title: str | None = None
    pics: list[Pic] | None = None
    page_info: PageInfo | None = None
    retweeted_status: "WeiboData | None" = None  # 转发微博

    @property
    def title(self) -> str | None:
        return self.page_info.title if self.page_info else None

    @property
    def display_name(self) -> str:
        return self.user.screen_name

    @property
    def text_content(self) -> str:
        # 将 <br /> 转换为 \n
        text = self.text.replace("<br />", "\n")
        # 表情图换成 alt 里 [doge] 这样的写法
        text = sub(r"<img[^>]*?\balt=[\"']?(\[[^\"'\]]*\])[^>]*>", r"\1", text)
        # 去除 html 标签
        text = sub(r"<[^>]*>", "", text)
        return text

    @property
    def cover_url(self) -> str | None:
        if self.page_info is None:
            return None
        if self.page_info.page_pic:
            return self.page_info.page_pic.url
        return None

    @property
    def video_url(self) -> str | None:
        if self.page_info and self.page_info.urls:
            return self.page_info.urls.get_video_url()
        return None

    @property
    def image_urls(self) -> list[str]:
        if self.pics:
            return [x.large.url for x in self.pics]
        return []

    @property
    def url(self) -> str:
        return f"https://weibo.com/{self.user.id}/{self.bid}"

    @property
    def timestamp(self) -> int:
        from time import mktime, strptime

        create_at = strptime(self.created_at, "%a %b %d %H:%M:%S %z %Y")
        return int(mktime(create_at))


class WeiboResponse(Struct):
    ok: int
    data: WeiboData
