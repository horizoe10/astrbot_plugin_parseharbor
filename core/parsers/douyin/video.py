from random import choice
from typing import Any
from urllib.parse import parse_qs, urlparse

from msgspec import Struct, field

from ..base import ParseException


class Avatar(Struct):
    url_list: list[str] = field(default_factory=list)


class Author(Struct):
    nickname: str = ""
    avatar_thumb: Avatar | None = None
    avatar_medium: Avatar | None = None


class PlayAddr(Struct):
    uri: str | None = None
    url_list: list[str] = field(default_factory=list)


class Cover(Struct):
    url_list: list[str] = field(default_factory=list)


class Video(Struct):
    play_addr: PlayAddr = field(default_factory=PlayAddr)
    cover: Cover | None = None
    duration: int | float = 0


class Image(Struct):
    video: Video | None = None
    url_list: list[str] | None = None


class VideoData(Struct):
    create_time: int = 0
    author: Author = field(default_factory=Author)
    desc: str | None = ""
    images: list[Image] | None = None
    video: Video | None = None

    @property
    def image_entries(self) -> list[tuple[str | None, str | None]]:
        """按原顺序返回每张图片的 (静态图地址, 动图视频地址)。"""
        return [
            (
                choice(image.url_list) if image.url_list else None,
                choice(image.video.play_addr.url_list)
                if image.video and image.video.play_addr.url_list
                else None,
            )
            for image in self.images or []
        ]

    @property
    def video_url(self) -> str | None:
        if not self.video or not self.video.play_addr.url_list:
            return None
        return choice(self.video.play_addr.url_list).replace("playwm", "play")

    @property
    def play_token(self) -> str | None:
        if not self.video:
            return None

        play_addr = self.video.play_addr
        if play_addr.uri:
            return play_addr.uri

        for url in play_addr.url_list:
            query = parse_qs(urlparse(url).query)
            if video_id := query.get("video_id"):
                return video_id[0]
        return None

    @property
    def cover_url(self) -> str | None:
        if self.video and self.video.cover and self.video.cover.url_list:
            return choice(self.video.cover.url_list)
        return None

    @property
    def avatar_url(self) -> str | None:
        for avatar in (self.author.avatar_thumb, self.author.avatar_medium):
            if avatar and avatar.url_list:
                return choice(avatar.url_list)
        return None


class VideoInfoRes(Struct):
    item_list: list[VideoData] | None = None

    @property
    def video_data(self) -> VideoData:
        if not self.item_list:
            raise ParseException("can't find data in videoInfoRes", code="removed")
        return choice(self.item_list)


class VideoOrNotePage(Struct):
    video_info_res: VideoInfoRes = field(
        name="videoInfoRes", default_factory=VideoInfoRes
    )


class LoaderData(Struct):
    video_page: VideoOrNotePage | None = field(name="video_(id)/page", default=None)
    note_page: VideoOrNotePage | None = field(name="note_(id)/page", default=None)


class RouterData(Struct):
    loader_data: LoaderData = field(name="loaderData", default_factory=LoaderData)
    errors: dict[str, Any] | None = None

    @property
    def video_data(self) -> VideoData:
        if page := self.loader_data.video_page:
            return page.video_info_res.video_data
        elif page := self.loader_data.note_page:
            return page.video_info_res.video_data
        raise ParseException(
            "can't find video_(id)/page or note_(id)/page in router data",
            code="data_changed",
        )
