import re
from html import unescape
from itertools import islice
from re import Match
from typing import Any, ClassVar

import msgspec
from aiohttp import ClientSession, ClientTimeout, DummyCookieJar

from ..config import PluginConfig
from ..data import Author, HotComment, MediaContent
from ..document import DocumentBlock, ImageBlock, Inline, LinkInline, ParagraphBlock, RichDocument, TextInline, inline_text
from ..download import Downloader
from ..exception import ParseException
from .base import HOT_COMMENT_LIMIT, BaseParser, Platform, handle


class TiebaParser(BaseParser):
    """百度贴吧的帖子。帖子网页对没有登录的访问返回 403，这里读手机网页版的帖子接口"""

    platform: ClassVar[Platform] = Platform(name="tieba", display_name="贴吧")

    API_URL = "https://tieba.baidu.com/mg/p/getPbData"
    AVATAR_URL = "https://himg.bdimg.com/sys/portrait/item/{}"
    PAGE_SIZE = 30
    """一页的楼层数，热门评论在取回的楼层里按点赞数挑"""
    REMOVED_ERRNOS = frozenset({320002, 350008, 2820106})
    """帖子不存在或已被删除时接口返回的错误码"""

    # 正文片段的类型
    LINK, EMOTICON, MENTION, VIDEO, VOICE = 1, 2, 4, 5, 10
    IMAGES = frozenset({3, 11, 20})
    """图片、表情包和涂鸦，都带图片地址"""
    VIDEO_CREDIT = re.compile(r"\s*视频来自：\s*百度贴吧\s*$")
    """视频帖正文末尾自带的来源说明"""
    REPLY_PREFIX = re.compile(r"^回复 (@\S+) :")

    def __init__(self, config: PluginConfig, downloader: Downloader):
        super().__init__(config, downloader)
        self.mycfg = config.parser.tieba

    @property
    def session(self) -> ClientSession:
        """接口给带着访客 Cookie 的请求只返回前三楼，所以这个会话不保存 Cookie"""
        if self._session is None or self._session.closed:
            self._session = ClientSession(
                proxy=self.proxy,
                timeout=ClientTimeout(total=self.cfg.network.common_timeout),
                cookie_jar=DummyCookieJar(),
            )
        return self._session

    # https://tieba.baidu.com/p/9139479010?share=9105&fr=sharewise&see_lz=0
    # https://tieba.baidu.com/mo/q/m?kz=9139479010
    # https://jump2.bdimg.com/p/9139479010
    @handle("tieba.baidu.com", r"tieba\.baidu\.com/(?:p/|[^\s#]*?[?&]kz=)(?P<tid>\d+)")
    @handle("tiebac.baidu.com", r"tiebac\.baidu\.com/p/(?P<tid>\d+)")
    @handle("jump2.bdimg.com", r"jump2\.bdimg\.com/p/(?P<tid>\d+)")
    @handle("jump.bdimg.com", r"jump\.bdimg\.com/p/(?P<tid>\d+)")
    @handle("tieba.com/p/", r"tieba\.com/p/(?P<tid>\d+)")
    async def _parse(self, searched: Match[str]):
        tid = searched.group("tid")
        data = await self._fetch_page(tid)
        posts: list[dict[str, Any]] = data.get("post_list") or []
        first = next((post for post in posts if post.get("floor") == 1), None)
        if first is None:
            raise ParseException("贴吧接口没有返回一楼", code="data_changed")

        url = f"https://tieba.baidu.com/p/{tid}"
        title = unescape(str(first.get("title") or "")).strip() or None
        author = self._author(first.get("author") or {}, with_avatar=True)
        forum_name = (data.get("forum") or {}).get("name")
        items: list[dict[str, Any]] = first.get("content") or []
        has_more_posts = int((data.get("page") or {}).get("total_num") or 0) > len(posts)

        video_info = first.get("video_info") or {}
        document = None
        contents: list[MediaContent] = []
        text = None
        if video_url := video_info.get("video_url"):
            contents.append(
                self.create_video_content(video_url, video_info.get("thumbnail_url"), video_info.get("video_duration") or 0)
            )
            image_urls = [image_url for item in items if (image_url := self._image_url(item))]
            contents.extend(self.create_image_contents(image_urls))
            text = self.VIDEO_CREDIT.sub("", self._plain_text(items)) or None
        else:
            document = RichDocument(
                self._document_blocks(items), source_url=url, title=title, author=author.name, source_kind="tieba_thread"
            )
        return self.result(
            title=title,
            text=text,
            author=author,
            timestamp=first.get("time"),
            url=url,
            contents=contents,
            document=document,
            extra={"info": f"{forum_name}吧" if forum_name else None},
            comments=await self._hot_comments(tid, posts, has_more_posts=has_more_posts, video=bool(contents)),
            emotes=self._emotes(items),
        )

    async def _fetch_page(self, tid: str, *, by_heat: bool = False) -> dict[str, Any]:
        """帖子第一页，一楼排在最前面。by_heat 为真时后面的回复按热度排，否则按楼层排"""
        params = {"kz": tid, "pn": "1", "rn": str(self.PAGE_SIZE), "format": "json", "obj_param2": "chrome"}
        if by_heat:
            params["r"] = "2"
        async with self.session.get(self.API_URL, params=params, headers=self.ios_headers, allow_redirects=False) as resp:
            resp.raise_for_status()
            body = await resp.read()
        # 请求太密时接口返回空内容
        if resp.status != 200 or not body:
            raise ParseException("贴吧接口没有返回内容", code="rate_limited")
        payload = msgspec.json.decode(body)
        errno = payload.get("errno")
        if errno in self.REMOVED_ERRNOS:
            raise ParseException(f"贴吧帖子不可见: {payload.get('errmsg')}", code="removed")
        if errno != 0:
            raise ParseException(f"贴吧接口返回 {errno}: {payload.get('errmsg')}")
        return payload["data"]

    async def _hot_comments(
        self, tid: str, posts: list[dict[str, Any]], *, has_more_posts: bool, video: bool
    ) -> list[HotComment]:
        """点赞最多的几层回复。

        posts 是按楼层排的第一页。帖子不止一页时再按热度取一页，免得漏掉靠后的高赞楼层。
        按热度排的那一页在回复少的帖子里只有前三楼，所以两页合在一起挑。
        """

        async def pick() -> list[HotComment]:
            candidates = list(posts)
            if has_more_posts:
                candidates += (await self._fetch_page(tid, by_heat=True)).get("post_list") or []
            replies = {post["id"]: post for post in candidates if post.get("floor") != 1}
            ranked = sorted(replies.values(), key=lambda post: -self._likes(post))
            comments = (self._build_comment(post, is_floor=True) for post in ranked)
            return list(islice((comment for comment in comments if comment.text), HOT_COMMENT_LIMIT))

        return await self.hot_comments(pick, video=video)

    def _build_comment(self, post: dict[str, Any], *, is_floor: bool) -> HotComment:
        """一层回复或一条楼中楼。楼中楼只显示昵称，接口给它填的点赞数是所在楼层的，不取"""
        items = post.get("content") or []
        return HotComment(
            author=self._author(post.get("author") or {}, with_avatar=is_floor),
            text=self.REPLY_PREFIX.sub(r"回复 \1：", self._plain_text(items)),
            likes=self._likes(post) if is_floor else None,
            timestamp=post.get("time"),
            replies=[self._build_comment(sub, is_floor=False) for sub in post.get("sub_post_list") or []],
            emotes=self._emotes(items),
        )

    @staticmethod
    def _likes(post: dict[str, Any]) -> int:
        return int((post.get("agree") or {}).get("agree_num") or 0)

    def _author(self, user: dict[str, Any], *, with_avatar: bool) -> Author:
        name = user.get("show_nickname") or user.get("name_show") or user.get("name") or "贴吧用户"
        portrait = str(user.get("portrait") or "").split("?")[0]
        return self.create_author(name, self.AVATAR_URL.format(portrait) if with_avatar and portrait else None)

    def _image_url(self, item: dict[str, Any]) -> str | None:
        """图片片段的地址。小图的 origin_src 里填的不是地址，退回 src"""
        if item.get("type") not in self.IMAGES:
            return None
        candidates = (item.get(key) for key in ("origin_src", "src", "dynamic", "static"))
        return next((value for value in candidates if isinstance(value, str) and value.startswith("http")), None)

    def _item_text(self, item: dict[str, Any]) -> str:
        """一个正文片段的文字。图片和视频不占文字"""
        kind = item.get("type")
        if kind in self.IMAGES or kind == self.VIDEO:
            return ""
        if kind == self.EMOTICON:
            return f"[{item['c']}]" if item.get("c") else ""
        if kind == self.VOICE:
            return "[语音]"
        text = unescape(re.sub(r"<br\s*/?>", "\n", str(item.get("text") or "")))
        if kind == self.MENTION and text and not text.startswith("@"):
            return f"@{text}"
        return text

    def _plain_text(self, items: list[dict[str, Any]]) -> str:
        """把正文片段连成一段文字，图片的位置标成 [图片]"""
        parts = [" [图片]" if self._image_url(item) else self._item_text(item) for item in items]
        return "".join(parts).strip()

    def _emotes(self, items: list[dict[str, Any]]) -> dict[str, str]:
        """正文片段里的表情，键是 [笑眼] 这样的写法，值是表情图的地址"""
        return {
            f"[{item['c']}]": item["src"]
            for item in items
            if item.get("type") == self.EMOTICON and item.get("c") and str(item.get("src") or "").startswith("http")
        }

    def _document_blocks(self, items: list[dict[str, Any]]) -> list[DocumentBlock]:
        """一楼正文按原来的顺序排成段落和图片，文字每换一行另起一段"""
        blocks: list[DocumentBlock] = []
        inlines: list[Inline] = []

        def end_paragraph() -> None:
            if inline_text(inlines).strip():
                blocks.append(ParagraphBlock(list(inlines)))
            inlines.clear()

        for item in items:
            if image_url := self._image_url(item):
                end_paragraph()
                blocks.append(ImageBlock(self.create_image_contents([image_url])[0]))
                continue
            text = self._item_text(item)
            link = item.get("link")
            if item.get("type") == self.LINK and text and isinstance(link, str) and link.startswith("http"):
                inlines.append(LinkInline(text, link))
                continue
            for index, line in enumerate(text.split("\n")):
                if index:
                    end_paragraph()
                if line:
                    inlines.append(TextInline(line))
        end_paragraph()
        return blocks
