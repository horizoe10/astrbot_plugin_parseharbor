<div align="center">

<img src="https://gcore.jsdelivr.net/gh/horizoe10/astrbot_plugin_parseharbor@main/docs/images/logo.png" width="128" alt="解析港湾 ParseHarbor" />

# 解析港湾 ParseHarbor

**一条链接，整篇内容 · AstrBot 多平台链接解析插件**

<img src="https://img.shields.io/badge/version-1.2.0-7c3aed?style=for-the-badge" alt="version" />
<img src="https://img.shields.io/badge/AstrBot-3.4%2B-f97316?style=for-the-badge" alt="AstrBot" />
<img src="https://img.shields.io/badge/%E5%B9%B3%E5%8F%B0-20-0d9488?style=for-the-badge" alt="platforms" />
<img src="https://img.shields.io/badge/License-MIT-16a34a?style=for-the-badge" alt="license" />

</div>

<br />

## ✨ 亮点

<table>
  <tr>
    <td width="33%" valign="top"><b>🔗 全形态识别</b><br />文本、短链、分享卡片、QQ 官方消息结构都能提取链接</td>
    <td width="33%" valign="top"><b>📰 结构化文章</b><br />B站专栏、微博文章、微信公众号按原文顺序还原</td>
    <td width="33%" valign="top"><b>🖼️ 封面卡片</b><br />平台主色封面配白色内页，鸿蒙字体排版，长内容自动分页</td>
  </tr>
  <tr>
    <td width="33%" valign="top"><b>🎛️ 独立发送</b><br />卡片、正文、媒体、合并图片逐平台单独开关</td>
    <td width="33%" valign="top"><b>🧩 合并与拆图</b><br />连续图片合成长图，引用后 <code>/拆图</code> 取回原图</td>
    <td width="33%" valign="top"><b>🎞️ 媒体压缩</b><br />GIF 与视频按目标大小压缩，<code>/转gif</code> 一键生成动图</td>
  </tr>
</table>

## 🖼️ 效果预览

<table>
  <tr>
    <th width="33%">B站视频</th>
    <th width="33%">小黑盒文章</th>
    <th width="33%">微博动态</th>
  </tr>
  <tr>
    <td valign="top"><img src="https://gcore.jsdelivr.net/gh/horizoe10/astrbot_plugin_parseharbor@main/docs/images/card-video.jpg" width="100%" alt="B站视频卡片，封面图下是简介和热门评论" /></td>
    <td valign="top"><img src="https://gcore.jsdelivr.net/gh/horizoe10/astrbot_plugin_parseharbor@main/docs/images/card-article.jpg" width="100%" alt="小黑盒文章卡片，按原文顺序排小标题、引用、列表和图片" /></td>
    <td valign="top"><img src="https://gcore.jsdelivr.net/gh/horizoe10/astrbot_plugin_parseharbor@main/docs/images/card-post.jpg" width="100%" alt="微博动态卡片，四图宫格加一条转发" /></td>
  </tr>
</table>

<p align="center"><img src="https://gcore.jsdelivr.net/gh/horizoe10/astrbot_plugin_parseharbor@main/docs/images/platforms.jpg" width="100%" alt="20 个平台的卡片封面，各用平台主色" /></p>

## 🌐 支持平台

| 类别 | 平台 |
| :---: | --- |
| 📺 视频 | B站 · 抖音 · 快手 · 微信视频号 · AcFun |
| 🌍 海外 | YouTube · Metube · TikTok · Instagram · Twitter / X |
| 💬 社区 | 微博 · 小红书 · 小黑盒 · 知乎 · QQ空间 · NGA · 百度贴吧 |
| 📰 文章 | 微信公众号 · CPP 无差别同人站 |
| 🎵 音乐 | 网易云音乐 |

<sub>QQ空间与 Metube 默认关闭；Metube 需自建服务。部分平台需要在配置页填写 Cookies。从旧版本升级后，新增的百度贴吧要在配置页的“解析器”里点“添加”加入。</sub>

## 🚀 安装

1. 将 <code>astrbot_plugin_parseharbor</code> 目录放入 AstrBot 插件目录（通常是 <code>data/plugins/</code>）。
2. 确保系统已安装 **FFmpeg**，<code>ffmpeg</code> 与 <code>ffprobe</code> 都在 PATH 中。
3. 完整重启 AstrBot，在插件配置页按需启用平台。

## 🎛️ 发送开关

每个平台都有五个独立开关，输出顺序固定为 **卡片 → 正文 / 媒体**：

| 开关 | 作用 |
| --- | --- |
| 发送卡片 | 生成摘要或文章卡片 |
| 单独发送正文 | 另外发送文字内容，卡片中的正文不受影响 |
| 发送媒体 | 另外发送原图、视频、音频和文件 |
| 合并图片 | 把连续静态图片合成长图 |
| 有视频时不发卡片 | 解析到视频时直接发送视频，图文、动态和文章照常发送卡片 |

想让正文只放在卡片里、图片视频照常发送：开启 **发送卡片** 和 **发送媒体**，关闭 **单独发送正文**。

想让视频链接只回一条视频、图文和动态仍然回卡片，就在该平台开启 **有视频时不发卡片**，默认关闭。它需要 **发送卡片** 和 **发送媒体** 同时开着，视频下载失败或超出时长、大小限制时仍会补发卡片。

卡片里已经完整显示的图片（文章正文图片、动态的单张配图等）默认不再单独发送，需要原图时引用卡片发送 <code>/取图</code>。可在“发送方式”里关闭 **卡片里已有的图片不单独发送**。

B站、微博、小黑盒和百度贴吧的卡片末尾会附上最热门的三条评论，带点赞数和发布时间，每条评论最多带两条楼中楼，楼中楼也标出回复时间。正文和评论里的平台表情画成表情图。评论取不到时卡片照常发送。可在“发送方式”里关闭 **卡片末尾显示热门评论**。

## ⏱️ 解析限额

在配置页的 **解析限额** 分组里开启后，可以分别设置每个用户每小时、每天、每周、每月最多解析几次，填 0 表示这一档不限制。

- 按自然时段计数，分别在整点、每天 0 点、每周一 0 点和每月 1 日 0 点重置，时区跟随 AstrBot 设置。
- 同一用户在不同群聊和私聊中的次数合并计算。只有成功发出解析结果才计一次，指令不计数。
- 次数用完时 Bot 提示恢复时间，同一时段内只提示一次。
- **限额白名单** 填用户 ID（发送 <code>/sid</code> 查看 UID），也可以写成“平台ID:UID”。**管理员不受限额** 默认开启。

## ⌨️ 指令

| 指令 | 说明 |
| --- | --- |
| <code>/开启解析</code> · <code>/关闭解析</code> | 管理员开关当前会话的自动解析 |
| <code>/登录B站</code> | 管理员扫码获取 B站凭证 |
| <code>/转gif</code> | 引用一个视频，转换为 GIF |
| <code>/取图</code> | 引用插件发出的卡片，把卡片里的图片合成长图发回 |
| <code>/拆图</code> | 引用插件发出的合成图或卡片，逐张恢复原图 |

## 📜 致敬与许可

解析港湾致敬 **Zhalslar** 的 <code>astrbot_plugin_parser</code> 和 **fllesser** 的 <code>nonebot-plugin-parser</code>。从 <code>astrbot_plugin_parser</code> 迁移时先停用它再安装解析港湾，配置、Cookies、缓存和拆图记录会自动沿用。

卡片使用华为的 [HarmonyOS Sans SC](https://developer.huawei.com/consumer/cn/design/resource/)（鸿蒙字体）的 Regular、Medium 和 Bold 三个字重，版权归华为终端有限公司所有，按 HarmonyOS Sans Fonts License Agreement 随插件原样分发，协议全文见 <code>core/resources/fonts/HarmonyOS_Sans_LICENSE.txt</code>。卡片上的平台标志大多取自 [Simple Icons](https://github.com/simple-icons/simple-icons)（CC0 1.0）和 [Remix Icon](https://github.com/Remix-Design/RemixIcon)（Apache License 2.0），评论区的点赞图标也取自 Remix Icon，各标志的商标权归相应平台所有。

更新记录见 [CHANGELOG.md](https://github.com/horizoe10/astrbot_plugin_parseharbor/blob/main/CHANGELOG.md) · 以 [MIT License](https://github.com/horizoe10/astrbot_plugin_parseharbor/blob/main/LICENSE) 发布

