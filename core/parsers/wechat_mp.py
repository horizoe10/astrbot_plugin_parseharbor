from __future__ import annotations

import asyncio
import hashlib
import html
import ipaddress
import re
import socket
import uuid
from io import BytesIO
from pathlib import Path
from re import Match
from typing import ClassVar
from urllib.parse import urljoin, urlparse, urlunparse

import json5
from aiohttp import ClientError, ClientTimeout
from bs4 import BeautifulSoup, Comment, NavigableString, Tag
from PIL import Image as PILImage
from astrbot.api import logger

from ..data import ImageContent, LazyDownload, Platform
from ..document import (
    DividerBlock, EmphasisInline, HeadingBlock, ImageBlock, LinkInline,
    ListBlock, ParagraphBlock, QuoteBlock, RichDocument, StrikeInline,
    StrongInline, TextInline, UnsupportedBlock, iter_delivery_blocks, block_text,
)
from ..exception import DownloadException, ParseException
from ..http import read_bounded_response
from .base import BaseParser, handle


class WeChatMpParser(BaseParser):
    platform: ClassVar[Platform] = Platform(name="wechat_mp", display_name="微信公众号")
    ALLOWED_HOSTS = {"mp.weixin.qq.com"}
    ALLOWED_IMAGE_HOSTS = {"mp.weixin.qq.com", "mmbiz.qpic.cn", "mmbiz.qlogo.cn"}
    MAX_HTML_BYTES = 16 * 1024 * 1024
    MAX_STATIC_DATA_BYTES = 2 * 1024 * 1024
    MAX_BLOCKS = 500
    MAX_IMAGES = 100
    MAX_PIXELS = 40_000_000
    # 微信人机验证页没有可见提示文字，只能通过页面脚本识别。
    VERIFY_MARKERS = ("secitptpage/template/verify", "cap_appid", "环境异常", "访问频繁", "验证码", "去验证")
    _MIGRATION = re.compile(r"""transferTargetLink\s*=\s*['"]([^'"]+)['"]""")
    PAGE_USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    )
    # 只分词，不执行表达式。字符串作为完整 token，数值处理不会改写正文。
    _TOKENS = re.compile(
        r'''\s+|//[^\n]*|/\*[\s\S]*?\*/|"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|[A-Za-z_$][\w$]*|-?\d+(?:\.\d+)?|[^\s]'''
    )

    def __init__(self, config, downloader):
        super().__init__(config, downloader)
        self.mycfg = config.parser.wechat_mp
        self.wechat_cookie = (self.mycfg.cookies or "").strip()

    @handle("mp.weixin.qq.com", r'https://mp\.weixin\.qq\.com/s(?:/[-\w]+(?:\?[^\s<>"\]]*)?|\?[^\s<>"\]]+)')
    async def _parse_article(self, searched: Match[str]):
        url = self._normalize_url(searched.group(0).rstrip(".,，。)"))
        try:
            body, final_url = await self._fetch(url)
            # 原账号迁移后，旧链接只剩跳转页；跟随一次到新账号的同一文章。
            if target := self._migration_target(body):
                logger.info("公众号已迁移，读取迁移后的文章")
                body, final_url = await self._fetch(target)
        except (ClientError, OSError, TimeoutError) as exc:
            raise ParseException("公众号请求失败", code="network") from exc
        return self._parse_html(body, final_url)

    @classmethod
    def _migration_target(cls, body: bytes) -> str | None:
        text = body.decode("utf-8", errors="replace")
        if "账号已迁移" not in text and "公众号已迁移" not in text:
            return None
        matched = cls._MIGRATION.search(text)
        if not matched:
            return None
        target = html.unescape(matched.group(1)).strip()
        if target.startswith("http://"):
            target = "https://" + target[len("http://"):]
        return cls._normalize_url(target)

    @classmethod
    def _normalize_url(cls, url: str) -> str:
        parsed = urlparse(html.unescape(url))
        if (parsed.scheme != "https" or (parsed.hostname or "").lower() not in cls.ALLOWED_HOSTS
                or parsed.username or parsed.password or parsed.port not in {None, 443}):
            raise ParseException("公众号目标不安全", code="unsafe_target")
        return urlunparse(("https", parsed.hostname.lower(), parsed.path, "", parsed.query, ""))

    @classmethod
    async def _validate_target(cls, url: str, *, image: bool = False) -> None:
        parsed = urlparse(url)
        allowed = cls.ALLOWED_IMAGE_HOSTS if image else cls.ALLOWED_HOSTS
        if (parsed.scheme != "https" or (parsed.hostname or "").lower() not in allowed
                or parsed.username or parsed.password or parsed.port not in {None, 443}):
            raise ParseException("公众号目标不安全", code="unsafe_target")
        records = await asyncio.get_running_loop().getaddrinfo(
            parsed.hostname, 443, type=socket.SOCK_STREAM,
        )
        if not records or any(not ipaddress.ip_address(record[4][0]).is_global for record in records):
            raise ParseException("公众号目标不是公网地址", code="unsafe_target")

    async def _fetch(self, url: str) -> tuple[bytes, str]:
        headers = {
            "User-Agent": self.PAGE_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Referer": "https://mp.weixin.qq.com/",
        }
        if self.wechat_cookie:
            headers["Cookie"] = self.wechat_cookie
        current = url
        for _ in range(6):
            await self._validate_target(current)
            async with self.session.get(current, headers=headers, allow_redirects=False) as response:
                if response.status in {301, 302, 303, 307, 308}:
                    target = response.headers.get("Location")
                    if not target:
                        raise ParseException("重定向缺少目标", code="network")
                    if "captcha" in urlparse(target).path:
                        # 微信对非微信客户端的部分链接要求人机验证，插件不绕过验证。
                        raise ParseException("微信要求人机验证", code="access_limited")
                    current = self._normalize_url(urljoin(current, target))
                    continue
                if response.status >= 400:
                    code = "access_limited" if response.status in {401, 403, 429} else "network"
                    logger.warning(f"公众号获取失败 status={response.status} code={code}")
                    raise ParseException("公众号请求状态异常", code=code)
                body = await read_bounded_response(response, self.MAX_HTML_BYTES)
                logger.info(
                    f"公众号页面已读完 status={response.status} bytes={len(body)} "
                    f"source={hashlib.sha256(url.encode()).hexdigest()[:12]}"
                )
                return body, current
        raise ParseException("公众号重定向次数过多", code="unsafe_target")

    def _parse_html(self, body: bytes, url: str):
        soup = BeautifulSoup(body.decode("utf-8", errors="replace"), "html.parser")
        content = soup.select_one("#js_content")
        title_node, author_node = soup.select_one("#activity-name"), soup.select_one("#js_name")
        if content is not None:
            document = RichDocument(
                source_url=url,
                title=title_node.get_text(" ", strip=True) if title_node else None,
                author=author_node.get_text(" ", strip=True) if author_node else None,
                source_kind="wechat_mp",
            )
            self._append_children(content, document.blocks, url)
            if any(isinstance(b, ImageBlock) or block_text(b).strip() for b in iter_delivery_blocks(document.blocks)):
                return self._document_result(document)

        page_text = soup.get_text(" ", strip=True)
        raw_text = body.decode("utf-8", errors="replace")
        # 无有效正文时先区分访问限制，不以页面摘要冒充正文。
        if "请登录" in page_text or any(token in raw_text for token in self.VERIFY_MARKERS):
            raise ParseException("微信验证或访问限制", code="access_limited")
        if any(token in page_text for token in ("已被发布者删除", "违规无法查看", "内容不存在", "原账号已回收")):
            raise ParseException("微信内容不可见", code="removed")
        result = self._parse_static_article_data(soup, url)
        if result is not None:
            return result
        raise ParseException("完整页面缺少正文结构", code="missing_content")

    def _document_result(self, document: RichDocument):
        # 超长文章保留开头部分并提示查看原文，避免整篇失败。
        kept, leaves, images = [], 0, 0
        for block in document.blocks:
            block_leaves = list(iter_delivery_blocks([block]))
            block_images = sum(isinstance(leaf, ImageBlock) for leaf in block_leaves)
            if leaves + len(block_leaves) > self.MAX_BLOCKS or images + block_images > self.MAX_IMAGES:
                kept.append(ParagraphBlock([TextInline("（原文较长，后续内容已省略，请打开原文查看）")]))
                logger.info(f"公众号正文已截断 kept_blocks={leaves} kept_images={images}")
                break
            kept.append(block)
            leaves += len(block_leaves)
            images += block_images
        document.blocks = kept
        logger.info(f"公众号结构已解析 kind={document.source_kind} blocks={leaves} images={images}")
        return self.result(
            url=document.source_url, title=document.title, document=document,
            author=self.create_author(document.author) if document.author else None,
        )

    @classmethod
    def _static_fields(cls, source: str) -> dict:
        if len(source.encode("utf-8")) > cls.MAX_STATIC_DATA_BYTES:
            raise ParseException("静态对象超限", code="response_too_large")
        tokens = [m.group() for m in cls._TOKENS.finditer(source)
                  if not m.group().isspace() and not m.group().startswith(("//", "/*"))]
        if not tokens or tokens[0] != "{":
            return {}
        selected = {"title", "nick_name", "content_noencode", "desc", "picture_page_info_list", "item_show_type"}
        result, index = {}, 1
        while index < len(tokens) and tokens[index] != "}":
            key = tokens[index]
            if key.startswith(("'", '"')):
                key = json5.loads(key)
            index += 1
            if index >= len(tokens) or tokens[index] != ":":
                raise ParseException("静态对象键无效", code="invalid_static_data")
            index += 1
            start, stack = index, []
            while index < len(tokens):
                token = tokens[index]
                if not stack and token in {",", "}"}:
                    break
                if token in {"{", "[", "("}:
                    stack.append({"{": "}", "[": "]", "(": ")"}[token])
                    if len(stack) > 64:
                        raise ParseException("静态数据嵌套过深", code="invalid_static_data")
                elif token in {"}", "]", ")"}:
                    if not stack or stack.pop() != token:
                        raise ParseException("静态数据括号不匹配", code="invalid_static_data")
                index += 1
            if index == len(tokens) or stack:
                raise ParseException("静态对象不完整", code="invalid_static_data")
            if key in selected:
                if key in result:
                    raise ParseException("静态字段重复", code="invalid_static_data")
                value_tokens = tokens[start:index]
                normalized, pos = [], 0
                while pos < len(value_tokens):
                    token = value_tokens[pos]
                    if (re.fullmatch(r"['\"]-?\d+(?:\.\d+)?['\"]", token)
                            and value_tokens[pos + 1:pos + 3] == ["*", "1"]):
                        normalized.append(token[1:-1])
                        pos += 3
                    else:
                        normalized.append(token)
                        pos += 1
                try:
                    result[key] = json5.loads(" ".join(normalized))
                except (ValueError, TypeError, RecursionError) as exc:
                    raise ParseException("静态字段不是受支持字面量", code="invalid_static_data") from exc
            if tokens[index] == ",":
                index += 1
        return result

    def _parse_static_article_data(self, soup: BeautifulSoup, url: str):
        for script in soup.find_all("script"):
            source = script.string or script.get_text()
            marker = re.search(r"\bwindow\.cgiDataNew\s*=\s*(?=\{)", source)
            if marker is None:
                continue
            fields = self._static_fields(source[marker.end():])
            # desc 仅在已确认的图片消息/文字消息中是正文，普通文章不使用摘要代替全文。
            kind = fields.get("item_show_type")
            if str(kind) not in {"8", "10"}:
                raise ParseException("不是支持的微信图片或文字消息", code="unsupported_page")
            text = fields.get("content_noencode") or fields.get("desc") or ""
            pictures = fields.get("picture_page_info_list") or []
            if not isinstance(text, str) or not isinstance(pictures, list):
                raise ParseException("静态内容类型异常", code="invalid_static_data")
            if len(pictures) > self.MAX_IMAGES:
                raise ParseException("图片过多", code="response_too_large")
            title, author = fields.get("title"), fields.get("nick_name")
            document = RichDocument(
                source_url=url, source_kind="wechat_mp_picture" if str(kind) == "8" else "wechat_mp_text",
                title=html.unescape(title) if isinstance(title, str) else None,
                author=html.unescape(author) if isinstance(author, str) else None,
            )
            # 图片消息页面先轮播图片，再显示正文；保持列表中原有图片顺序。
            for picture in pictures:
                if isinstance(picture, dict) and isinstance(picture.get("cdn_url"), str):
                    self._append_image_url(picture["cdn_url"], document.blocks, url)
            for paragraph in re.split(r"\n\s*\n", html.unescape(text)):
                if paragraph.strip():
                    document.blocks.append(ParagraphBlock([TextInline(paragraph.strip())]))
            return self._document_result(document) if document.blocks else None
        return None

    def _append_children(self, parent: Tag, out: list, base_url: str, depth: int = 0) -> None:
        if depth > 64:
            raise ParseException("正文嵌套过深", code="response_too_large")
        pending = []

        def flush():
            if pending:
                paragraph = ParagraphBlock(list(pending))
                # 微信排版常用空段落和 <br> 留白，不计为正文块。
                if block_text(paragraph).strip():
                    out.append(paragraph)
                pending.clear()

        for child in parent.children:
            if isinstance(child, Comment):
                continue
            if isinstance(child, NavigableString):
                value = re.sub(r"\s+", " ", str(child))
                if value.strip():
                    pending.append(TextInline(value))
                continue
            if not isinstance(child, Tag):
                continue
            name = child.name.lower()
            if name in {"script", "style", "form", "input", "button", "object", "embed"}:
                continue
            if name == "br":
                pending.append(TextInline("\n"))
                continue
            if name == "img":
                flush()
                src = child.get("data-src") or child.get("data-original") or child.get("src")
                if isinstance(src, str):
                    self._append_image_url(src, out, base_url, child.get("alt"))
                continue
            if name in {"video", "audio", "iframe", "mpvoice", "mp-video"}:
                flush()
                out.append(UnsupportedBlock("请查看原文中的嵌入媒体", base_url))
                continue
            if name == "hr":
                flush()
                out.append(DividerBlock())
                continue
            inline_tag = name in {"a", "span", "strong", "b", "em", "i", "s", "del"}
            if inline_tag and not child.find(["img", "video", "audio", "iframe", "p", "div", "section"]):
                nested = []
                self._append_children(child, nested, base_url, depth + 1)
                inlines = [node for block in nested if isinstance(block, ParagraphBlock) for node in block.inlines]
                if name in {"strong", "b"}: pending.append(StrongInline(inlines))
                elif name in {"em", "i"}: pending.append(EmphasisInline(inlines))
                elif name in {"s", "del"}: pending.append(StrikeInline(inlines))
                elif name == "a":
                    href = urljoin(base_url, str(child.get("href") or ""))
                    pending.append(LinkInline(child.get_text(" ", strip=True), href if urlparse(href).scheme in {"http", "https"} else None))
                else: pending.extend(inlines)
                continue
            flush()
            nested = []
            if name in {"ul", "ol"}:
                items = []
                for li in child.find_all("li", recursive=False):
                    item = []
                    self._append_children(li, item, base_url, depth + 1)
                    items.append(item)
                out.append(ListBlock(name == "ol", items))
            else:
                self._append_children(child, nested, base_url, depth + 1)
                if name == "blockquote":
                    out.append(QuoteBlock(nested))
                elif re.fullmatch(r"h[1-6]", name):
                    out.extend(HeadingBlock(int(name[1]), b.inlines) if isinstance(b, ParagraphBlock) else b for b in nested)
                else:
                    out.extend(nested)
        flush()

    def _append_image_url(self, src: str, out: list, base_url: str, alt=None) -> None:
        url = urljoin(base_url, html.unescape(src.strip()))
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in self.ALLOWED_IMAGE_HOSTS:
            out.append(UnsupportedBlock("此图片地址不受支持，请查看原文", base_url))
            return
        out.append(ImageBlock(ImageContent(LazyDownload(lambda: self._download_image_safely(url, base_url))), alt if isinstance(alt, str) else None))

    @classmethod
    def _image_suffix(cls, raw: bytes) -> str:
        with PILImage.open(BytesIO(raw)) as image:
            suffix = {"JPEG": ".jpg", "PNG": ".png", "GIF": ".gif", "WEBP": ".webp"}.get(image.format)
            if suffix is None or image.width * image.height > cls.MAX_PIXELS:
                raise ValueError("图片格式或像素不受支持")
            image.verify()
        with PILImage.open(BytesIO(raw)) as image:
            frames = int(getattr(image, "n_frames", 1))
            if frames * image.width * image.height > 200_000_000:
                raise ValueError("动画总像素超限")
            for index in range(frames):
                image.seek(index)
                image.load()
        return suffix

    async def _download_image_safely(self, url: str, article_url: str) -> Path:
        current = url
        headers = {"User-Agent": self.PAGE_USER_AGENT, "Accept": "image/webp,image/png,image/jpeg,image/gif", "Referer": "https://mp.weixin.qq.com/"}
        try:
            for _ in range(6):
                await self._validate_target(current, image=True)
                async with self.session.get(current, headers=headers, allow_redirects=False,
                                            timeout=ClientTimeout(total=self.cfg.network.download_timeout)) as response:
                    if response.status in {301, 302, 303, 307, 308}:
                        location = response.headers.get("Location")
                        if not location:
                            raise DownloadException("图片重定向缺少目标")
                        current = urljoin(current, location)
                        continue
                    if response.status >= 400:
                        raise DownloadException(f"图片下载 HTTP {response.status}")
                    if not response.headers.get("content-type", "").lower().startswith("image/"):
                        raise DownloadException("图片响应类型无效")
                    raw = await read_bounded_response(response, self.cfg.max_size)
                try:
                    suffix = await asyncio.to_thread(self._image_suffix, raw)
                except (OSError, ValueError, EOFError, PILImage.DecompressionBombError) as exc:
                    raise ParseException("图片解码验证失败", code="image_invalid") from exc
                target = self.cfg.cache_dir / f"wx_{hashlib.sha256(raw).hexdigest()}{suffix}"
                temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
                # 同步短原子写入，不会因取消线程任务而遗留半文件。
                try:
                    temporary.write_bytes(raw)
                    temporary.replace(target)
                finally:
                    temporary.unlink(missing_ok=True)
                return target
            raise DownloadException("公众号图片重定向次数过多")
        except (ClientError, OSError, TimeoutError, ParseException) as exc:
            raise DownloadException("公众号图片获取失败，请查看原文") from exc
