import asyncio
import re
from re import Match
from typing import Any, ClassVar
from urllib.parse import urlparse

from bilibili_api import request_settings, select_client
from bilibili_api.comment import CommentResourceType, OrderType, get_comments
from bilibili_api.exceptions import (
    ArgsException,
    NetworkException,
    ResponseCodeException,
)
from bilibili_api.opus import Opus
from bilibili_api.video import Video, VideoCodecs, VideoQuality
from msgspec import convert

from astrbot.api import logger

from ...config import PluginConfig
from ...data import HotComment, ImageContent, MediaContent, Platform, LazyDownload
from ...document import ImageBlock, ParagraphBlock, RichDocument, TextInline
from ...exception import DownloadException, DurationLimitException
from ..base import (
    BaseParser,
    Downloader,
    ParseException,
    classify_http_status,
    handle,
)
from .login import BilibiliLogin

try:
    select_client("curl_cffi")
    request_settings.set("impersonate", "chrome131")
except Exception as e:
    raise ModuleNotFoundError(
        f"curl_cffi is required by bilibili parser but not installed: {e}"
    ) from e


BLOCKED_PCDN_DOMAINS = (
    "mcdn.bilivideo.com",
    "mcdn.bilivideo.cn",
    "szbdyd.com",
    "mountaintoys.cn",
    "nexusedgeio.com",
    "ahdohpiechei.com",
)


def _is_pcdn_url(url: str) -> bool:
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in BLOCKED_PCDN_DOMAINS)
    except Exception:
        return False


def _select_stream_url(stream, filter_pcdn: bool) -> str:
    original_url = stream.url
    if not filter_pcdn:
        return original_url
    backup_urls = getattr(stream, "backup_url", []) or []
    all_urls = [original_url] + backup_urls
    clean_urls = [u for u in all_urls if not _is_pcdn_url(u)]
    return clean_urls[0] if clean_urls else original_url


# B站接口错误码 → 用户可理解的失败分类
_REMOVED_CODES = {-404, 62002, 62004, 62012, 4101131, 4101147, 19002003}
_RATE_LIMITED_CODES = {-352, -412, -509, -799, -1200}
_LOGIN_CODES = {-101, -403, 87007, 87008}


def _translate_bilibili_error(exc: Exception) -> ParseException | None:
    if isinstance(exc, ResponseCodeException):
        if exc.code in _REMOVED_CODES:
            code = "removed"
        elif exc.code in _RATE_LIMITED_CODES:
            code = "rate_limited"
        elif exc.code in _LOGIN_CODES:
            code = "login_required"
        else:
            code = "parse_failed"
        return ParseException(f"B站接口返回 {exc.code}", code=code)
    if isinstance(exc, NetworkException):
        return ParseException(f"B站请求状态 {exc.status}", code=classify_http_status(exc.status))
    if isinstance(exc, ArgsException):
        return ParseException("B站链接参数无效", code="removed")
    return None


class BilibiliParser(BaseParser):
    # 平台信息
    platform: ClassVar[Platform] = Platform(name="bilibili", display_name="B站")

    def __init__(self, config: PluginConfig, downloader: Downloader):
        super().__init__(config, downloader)
        self.mycfg = config.parser.bilibili
        self.headers.update(
            {
                "Referer": "https://www.bilibili.com/",
                "Origin": "https://www.bilibili.com",
            }
        )

        self.video_quality = getattr(
            VideoQuality, str(self.mycfg.video_quality).upper(), VideoQuality._720P
        )
        self.video_codecs = [
            getattr(VideoCodecs, str(c).upper(), VideoCodecs.AVC)
            for c in (self.mycfg.video_codec_list or ["AVC"])
        ]
        self.login = BilibiliLogin(config)

    async def parse(self, keyword: str, searched: Match[str]):
        try:
            return await super().parse(keyword, searched)
        except Exception as exc:
            translated = _translate_bilibili_error(exc)
            if translated is None:
                raise
            raise translated from exc

    async def strict_title_lookup(self, title: str) -> str:
        """仅在卡片无可靠跳转时使用；严格规范化后必须唯一。"""
        def normalize(value: str) -> str:
            value = re.sub(r"\s+", " ", value).strip()
            value = re.sub(r"^(?:哔哩哔哩|bilibili)\s*[-—:：|]?\s*", "", value, flags=re.I)
            return value.rstrip(" -—_哔哩哔哩").strip()

        async with self.session.get(
            "https://api.bilibili.com/x/web-interface/search/type",
            params={"search_type": "video", "keyword": title, "page": 1},
            headers=self.headers,
        ) as response:
            if response.status >= 400:
                raise ParseException(
                    "B站标题反查请求失败", code=classify_http_status(response.status)
                )
            payload = await response.json()
        candidates = []
        wanted = normalize(title)
        for item in payload.get("data", {}).get("result", []) or []:
            candidate_title = re.sub(r"<[^>]+>", "", str(item.get("title", "")))
            bvid = item.get("bvid")
            if bvid and normalize(candidate_title) == wanted:
                candidates.append(str(bvid))
        unique = list(dict.fromkeys(candidates))
        if len(unique) != 1:
            raise ParseException("卡片标题无法严格唯一对应一个 B站视频")
        return unique[0]

    @handle("b23.tv", r"b23\.tv/[A-Za-z\d\._?%&+\-=/#]+")
    @handle("bili2233", r"bili2233\.cn/[A-Za-z\d\._?%&+\-=/#]+")
    async def _parse_short_link(self, searched: Match[str]):
        """解析短链"""
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url)

    @handle("BV", r"^(?P<bvid>BV[0-9a-zA-Z]{10})(?:\s)?(?P<page_num>\d{1,3})?$")
    @handle(
        "/BV",
        r"bilibili\.com(?:/video)?/(?P<bvid>BV[0-9a-zA-Z]{10})(?:\?p=(?P<page_num>\d{1,3}))?",
    )
    async def _parse_bv(self, searched: Match[str]):
        """解析视频信息"""
        bvid = str(searched.group("bvid"))
        page_num = int(searched.group("page_num") or 1)

        return await self.parse_video(bvid=bvid, page_num=page_num)

    @handle("bm", r"^bm(?P<bvid>BV[0-9a-zA-Z]{10})(?:\s(?P<page_num>\d{1,3}))?$")
    async def _parse_bv_bm(self, searched: Match[str]):
        bvid = searched.group("bvid")
        page = int(searched.group("page_num") or 1)
        _, a_url = await self.extract_download_urls(bvid=bvid, page_index=page - 1)
        if not a_url:
            raise ParseException("未找到音频链接", code="removed")
        audio = self.create_audio_content(a_url)
        return self.result(
            title=f"BiliBili_audio_{bvid}",
            contents=[audio],
            url=a_url,
        )

    @handle("av", r"^av(?P<avid>\d{6,})(?:\s)?(?P<page_num>\d{1,3})?$")
    @handle(
        "/av",
        r"bilibili\.com(?:/video)?/av(?P<avid>\d{6,})(?:\?p=(?P<page_num>\d{1,3}))?",
    )
    async def _parse_av(self, searched: Match[str]):
        """解析视频信息"""
        avid = int(searched.group("avid"))
        page_num = int(searched.group("page_num") or 1)

        return await self.parse_video(avid=avid, page_num=page_num)

    # 拜年纪、稍后再看、播放列表等页面通过 bvid 参数指向具体视频
    @handle(
        "bvid=",
        r"bilibili\.com/[^\s]*?[?&]bvid=(?P<bvid>BV[0-9a-zA-Z]{10})",
    )
    async def _parse_bvid_param(self, searched: Match[str]):
        return await self.parse_video(bvid=str(searched.group("bvid")))

    @handle(
        "/bangumi/play/",
        r"bilibili\.com/bangumi/play/(?P<kind>ep|ss)(?P<id>\d+)",
    )
    async def _parse_bangumi(self, searched: Match[str]):
        """解析番剧/影视：单集按对应视频解析，整季生成简介卡片。"""
        kind, sid = searched.group("kind"), searched.group("id")
        query = "ep_id" if kind == "ep" else "season_id"
        async with self.session.get(
            "https://api.bilibili.com/pgc/view/web/season",
            params={query: sid},
            headers=self.headers,
        ) as response:
            if response.status >= 400:
                raise ParseException(
                    f"番剧信息请求状态 {response.status}",
                    code=classify_http_status(response.status),
                )
            payload = await response.json(content_type=None)
        season = payload.get("result") if isinstance(payload, dict) else None
        if payload.get("code") != 0 or not isinstance(season, dict):
            raise ParseException(f"番剧接口返回 {payload.get('code')}", code="removed")

        season_title = str(season.get("title") or "")
        if kind == "ep":
            episode = next(
                (
                    ep for ep in season.get("episodes") or []
                    if str(ep.get("ep_id") or ep.get("id")) == sid and ep.get("bvid")
                ),
                None,
            )
            if episode is None:
                raise ParseException("番剧单集没有对应视频", code="removed")
            result = await self.parse_video(bvid=str(episode["bvid"]))
            show_title = str(episode.get("show_title") or episode.get("long_title") or "")
            result.title = " ".join(part for part in (season_title, show_title) if part) or result.title
            result.url = f"https://www.bilibili.com/bangumi/play/ep{sid}"
            return result

        contents: list[MediaContent] = []
        if cover := season.get("cover"):
            contents.append(
                ImageContent(
                    self.downloader.download_img(
                        str(cover), headers=self.headers, proxy=self.proxy
                    )
                )
            )
        episodes = season.get("episodes") or []
        rating = (season.get("rating") or {}).get("score")
        stats = [f"共 {len(episodes)} 集" if episodes else "", f"评分 {rating}" if rating else ""]
        evaluate = str(season.get("evaluate") or "").strip()
        text = "\n".join(part for part in (" · ".join(s for s in stats if s), evaluate) if part)
        up_info = season.get("up_info") or {}
        author = (
            self.create_author(str(up_info["uname"]), up_info.get("avatar"))
            if up_info.get("uname")
            else None
        )
        return self.result(
            url=f"https://www.bilibili.com/bangumi/play/ss{sid}",
            title=season_title or None,
            text=text or None,
            author=author,
            contents=contents,
        )

    @handle("/dynamic/", r"bilibili\.com/dynamic/(?P<dynamic_id>\d+)")
    @handle("t.bili", r"t\.bilibili\.com/(?P<dynamic_id>\d+)")
    async def _parse_dynamic(self, searched: Match[str]):
        """解析动态信息"""
        dynamic_id = int(searched.group("dynamic_id"))
        return await self.parse_dynamic(dynamic_id)

    @handle("live.bili", r"live\.bilibili\.com/(?:h5/|blanc/)?(?P<room_id>\d+)")
    async def _parse_live(self, searched: Match[str]):
        """解析直播信息"""
        room_id = int(searched.group("room_id"))
        return await self.parse_live(room_id)

    @handle("/favlist", r"favlist\?fid=(?P<fav_id>\d+)")
    async def _parse_favlist(self, searched: Match[str]):
        """解析收藏夹信息"""
        fav_id = int(searched.group("fav_id"))
        return await self.parse_favlist(fav_id)

    @handle("/read/", r"bilibili\.com/read/cv(?P<read_id>\d+)")
    async def _parse_read(self, searched: Match[str]):
        """解析专栏信息"""
        read_id = int(searched.group("read_id"))
        return await self.parse_read_with_opus(read_id)

    @handle("/opus/", r"bilibili\.com/opus/(?P<opus_id>\d+)")
    async def _parse_opus(self, searched: Match[str]):
        """解析图文动态信息"""
        opus_id = int(searched.group("opus_id"))
        return await self.parse_opus(opus_id)

    async def parse_video(
        self,
        *,
        bvid: str | None = None,
        avid: int | None = None,
        page_num: int = 1,
    ):
        """解析视频信息

        Args:
            bvid (str | None): bvid
            avid (int | None): avid
            page_num (int): 页码
        """

        from .video import AIConclusion, VideoInfo

        video = await self._get_video(bvid=bvid, avid=avid)
        # 转换为 msgspec struct
        video_info = convert(await video.get_info(), VideoInfo)
        # 获取简介
        text = f"简介: {video_info.desc}" if video_info.desc else None
        # up
        author = self.create_author(video_info.owner.name, video_info.owner.face)
        # 处理分 p
        page_info = video_info.extract_info_with_page(page_num)

        # 获取 AI 总结（默认提示）
        ai_summary = ""
        if self.login._credential:
            try:
                cid = await video.get_cid(page_info.index)
                ai_conclusion = await video.get_ai_conclusion(cid)
                ai_conclusion = convert(ai_conclusion, AIConclusion)
                ai_summary = ai_conclusion.summary
            except Exception:
                ai_summary = "哔哩哔哩 cookie 未配置或失效, 无法使用 AI 总结"

        url = f"https://bilibili.com/{video_info.bvid}"
        url += f"?p={page_info.index + 1}" if page_info.index > 0 else ""

        # 视频下载 task
        async def download_video():
            output_path = self.cfg.cache_dir / f"{video_info.bvid}-{page_num}.mp4"
            if output_path.exists():
                return output_path
            v_url, a_url = await self.extract_download_urls(
                video=video, page_index=page_info.index
            )
            if page_info.duration > self.cfg.max_duration:
                raise DurationLimitException
            if a_url is not None:
                return await self.downloader.download_av_and_merge(
                    v_url,
                    a_url,
                    output_path=output_path,
                    headers=self.headers,
                    proxy=self.proxy,
                )
            else:
                return await self.downloader.streamd(
                    v_url,
                    file_name=output_path.name,
                    headers=self.headers,
                    proxy=self.proxy,
                )

        video_task = LazyDownload(download_video)
        video_content = self.create_video_content(
            video_task,
            page_info.cover,
            page_info.duration,
        )

        return self.result(
            url=url,
            title=page_info.title,
            timestamp=page_info.timestamp,
            text=text,
            author=author,
            contents=[video_content],
            extra={"info": ai_summary},
            comments=await self._hot_comments(video.get_aid(), CommentResourceType.VIDEO.value, video=True),
        )

    async def parse_dynamic(self, dynamic_id: int):
        """解析动态信息

        Args:
            url (str): 动态链接
        """
        from bilibili_api.dynamic import Dynamic

        from .dynamic import DynamicData

        dynamic_ = Dynamic(dynamic_id, await self.login.credential)

        dynamic_info = convert(await dynamic_.get_info(), DynamicData).item
        major_info = dynamic_info.modules.major_info or {}
        # 图文动态的正文段落在 opus 接口里，按段落解析才能保留图片和文字的原顺序。
        if major_info.get("type") == "MAJOR_TYPE_OPUS":
            return await self.parse_opus(dynamic_id)
        author = self.create_author(dynamic_info.name, dynamic_info.avatar)

        # 下载图片
        contents: list[MediaContent] = []
        for image_url in dynamic_info.image_urls:
            img_task = self.downloader.download_img(
                image_url, headers=self.headers, proxy=self.proxy
            )
            contents.append(ImageContent(img_task))

        basic = dynamic_info.basic or {}
        return self.result(
            title=dynamic_info.title,
            text=dynamic_info.text,
            timestamp=dynamic_info.timestamp,
            author=author,
            contents=contents,
            comments=await self._hot_comments(basic.get("comment_id_str"), basic.get("comment_type")),
        )

    async def parse_opus(self, opus_id: int):
        """解析图文动态信息

        Args:
            opus_id (int): 图文动态 id
        """
        opus = Opus(opus_id, await self.login.credential)
        result = await self._parse_opus_obj(opus)
        result.url = f"https://www.bilibili.com/opus/{opus_id}"
        if result.document:
            result.document.source_url = result.url
        return result

    async def parse_read_with_opus(self, read_id: int):
        """解析专栏信息, 使用 Opus 接口
        Args:
            read_id (int): 专栏 id
        """
        from bilibili_api.article import Article

        credential = await self.login.credential
        # 专栏页会跳转到对应的 opus 页面。专栏详情接口容易返回 -352 风控，能拿到 opus id 时直接读取 opus。
        final_url = await self.get_final_url(f"https://www.bilibili.com/read/cv{read_id}")
        if matched := re.search(r"/opus/(\d+)", final_url):
            opus = Opus(int(matched.group(1)), credential)
        else:
            opus = await Article(read_id, credential).turn_to_opus()
        result = await self._parse_opus_obj(opus)
        result.url = f"https://www.bilibili.com/read/cv{read_id}"
        if result.document:
            result.document.source_url = result.url
            result.document.source_kind = "bilibili_article"
        return result

    async def _parse_opus_obj(self, bili_opus: Opus):
        """解析图文动态信息
        Args:
            opus_id (int): 图文动态 id
        Returns:
            ParseResult: 解析结果
        """
        from .opus import ImageNode, OpusItem, TextNode

        opus_info = await bili_opus.get_info()
        if not isinstance(opus_info, dict):
            raise ParseException("获取图文动态信息失败", code="data_changed")
        # 转换为结构体
        opus_data = convert(opus_info, OpusItem)
        logger.debug(f"opus_data: {opus_data}")
        author = self.create_author(*opus_data.name_avatar)
        document = RichDocument(
            title=opus_data.title,
            author=opus_data.name_avatar[0],
            source_kind="bilibili_opus",
        )
        # 按顺序处理图文内容（参考 parse_read 的逻辑）
        contents: list[MediaContent] = []
        current_text = ""
        for node in opus_data.gen_text_img():
            if isinstance(node, ImageNode):
                if current_text.strip():
                    document.blocks.append(
                        ParagraphBlock([TextInline(current_text.strip())])
                    )
                image = self.create_image_contents([node.url])[0]
                document.blocks.append(ImageBlock(image, node.alt, node.alt))
                contents.append(
                    self.create_graphics_content(
                        node.url, current_text.strip(), node.alt
                    )
                )
                current_text = ""
            elif isinstance(node, TextNode):
                current_text += node.text
        if current_text.strip():
            document.blocks.append(ParagraphBlock([TextInline(current_text.strip())]))
        basic = opus_info["item"].get("basic") or {}
        return self.result(
            title=opus_data.title,
            author=author,
            timestamp=opus_data.timestamp,
            contents=contents,
            text=current_text.strip(),
            document=document,
            comments=await self._hot_comments(basic.get("comment_id_str"), basic.get("comment_type")),
            emotes=opus_data.emotes,
        )

    async def _hot_comments(self, oid: int | str | None, type_: int | None, *, video: bool = False) -> list[HotComment]:
        """按热度取评论区最前面的几条。

        oid 和 type_ 是评论区的编号和类型。视频的评论区编号是 av 号，动态和专栏的写在详情的 basic 里。
        video 表示这是视频稿件，平台设置成直接发视频时不取评论。
        """

        async def fetch() -> list[HotComment]:
            credential = await self.login.credential
            data = await get_comments(int(oid), CommentResourceType(type_), 1, OrderType.LIKE, credential)
            return [self._build_comment(reply, with_avatar=True) for reply in data.get("replies") or []]

        return await self.hot_comments(fetch, video=video)

    def _build_comment(self, reply: dict[str, Any], *, with_avatar: bool) -> HotComment:
        """评论接口返回的一条评论。楼中楼只显示昵称，不下载头像。表情的写法和图片地址在 content.emote 里"""
        member, content = reply["member"], reply["content"]
        text = content["message"]
        if content.get("pictures"):
            text = f"{text} [图片]".strip()
        return HotComment(
            author=self.create_author(member["uname"], member["avatar"] if with_avatar else None),
            text=text,
            likes=reply.get("like"),
            timestamp=reply.get("ctime"),
            replies=[self._build_comment(sub, with_avatar=False) for sub in reply.get("replies") or []],
            emotes={code: emote["url"] for code, emote in (content.get("emote") or {}).items() if emote.get("url")},
        )

    async def parse_live(self, room_id: int):
        """解析直播信息

        Args:
            room_id (int): 直播 id

        Returns:
            ParseResult: 解析结果
        """
        from bilibili_api.live import LiveRoom

        from .live import RoomData

        room = LiveRoom(room_display_id=room_id, credential=await self.login.credential)
        info_dict = await room.get_room_info()

        room_data = convert(info_dict, RoomData)
        contents: list[MediaContent] = []
        # 下载封面
        if cover := room_data.cover:
            cover_task = self.downloader.download_img(
                cover, headers=self.headers, proxy=self.proxy
            )
            contents.append(ImageContent(cover_task))

        # 下载关键帧
        if keyframe := room_data.keyframe:
            keyframe_task = self.downloader.download_img(
                keyframe, headers=self.headers, proxy=self.proxy
            )
            contents.append(ImageContent(keyframe_task))

        author = self.create_author(room_data.name, room_data.avatar)

        url = f"https://www.bilibili.com/blackboard/live/live-activity-player.html?enterTheRoom=0&cid={room_id}"
        return self.result(
            url=url,
            title=room_data.title,
            text=room_data.detail,
            contents=contents,
            author=author,
        )

    async def parse_favlist(self, fav_id: int):
        """解析收藏夹信息

        Args:
            fav_id (int): 收藏夹 id

        Returns:
            list[GraphicsContent]: 图文内容列表
        """
        from bilibili_api.favorite_list import get_video_favorite_list_content

        from .favlist import FavData

        # 只会取一页，20 个
        fav_dict = await get_video_favorite_list_content(fav_id)

        if fav_dict["medias"] is None:
            raise ParseException("收藏夹内容为空, 或被风控", code="access_limited")

        favdata = convert(fav_dict, FavData)

        return self.result(
            title=favdata.title,
            timestamp=favdata.timestamp,
            author=self.create_author(favdata.info.upper.name, favdata.info.upper.face),
            contents=[
                self.create_graphics_content(fav.cover, fav.desc)
                for fav in favdata.medias
            ],
        )

    async def _get_video(
        self, *, bvid: str | None = None, avid: int | None = None
    ) -> Video:
        """解析视频信息

        Args:
            bvid (str | None): bvid
            avid (int | None): avid
        """
        if avid:
            return Video(aid=avid, credential=await self.login.credential)
        elif bvid:
            return Video(bvid=bvid, credential=await self.login.credential)
        else:
            raise ParseException("avid 和 bvid 至少指定一项")

    async def extract_download_urls(
        self,
        video: Video | None = None,
        *,
        bvid: str | None = None,
        avid: int | None = None,
        page_index: int = 0,
    ) -> tuple[str, str | None]:
        """解析视频下载链接

        Args:
            bvid (str | None): bvid
            avid (int | None): avid
            page_index (int): 页索引 = 页码 - 1
        """

        from bilibili_api.video import (
            AudioStreamDownloadURL,
            MP4StreamDownloadURL,
            VideoDownloadURLDataDetecter,
            VideoStreamDownloadURL,
        )

        if video is None:
            video = await self._get_video(bvid=bvid, avid=avid)

        # 获取下载数据
        download_url_data = await video.get_download_url(page_index=page_index)
        # Normalize hvc1 streams so bilibili-api can recognize them as HEV.
        for video_data in download_url_data.get("dash", {}).get("video", []):
            codecs = video_data.get("codecs", "")
            if isinstance(codecs, str) and codecs.startswith("hvc1"):
                video_data["codecs"] = f"hev,{codecs}"
        detecter = VideoDownloadURLDataDetecter(download_url_data)
        streams = detecter.detect_best_streams(
            video_max_quality=self.video_quality,
            codecs=self.video_codecs,
            no_dolby_video=True,
            no_hdr=True,
        )
        dash_data = download_url_data.get("dash") or {}
        if not streams:
            raise DownloadException("未找到可下载的视频流（可能是所选编码无对应流）")
        video_stream = streams[0]
        filter_pcdn = bool(getattr(self.mycfg, "block_pcdn", False))
        if isinstance(video_stream, MP4StreamDownloadURL):
            return _select_stream_url(video_stream, filter_pcdn), None
        if not isinstance(video_stream, VideoStreamDownloadURL):
            raise DownloadException("未找到可下载的视频流")
        logger.debug(
            f"视频流质量: {video_stream.video_quality.name}, 编码: {video_stream.video_codecs}"
        )

        audio_stream = streams[1] if len(streams) > 1 else None
        if not isinstance(audio_stream, AudioStreamDownloadURL):
            return _select_stream_url(video_stream, filter_pcdn), None
        logger.debug(f"音频流质量: {audio_stream.audio_quality.name}")
        return _select_stream_url(video_stream, filter_pcdn), _select_stream_url(
            audio_stream, filter_pcdn
        )
