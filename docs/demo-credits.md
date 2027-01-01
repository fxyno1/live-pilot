# Live Pilot demo / 演示说明

The [full recording](live-pilot-search.gif) shows one continuous 59.43-second run with Chrome and a blank Notepad document already open. The recorder submitted one prompt. Live Pilot searched Wikipedia, scrolled, retried two blocked clicks by activating Notepad, and wrote the note. The [close-up](live-pilot-typing.gif) crops the same footage at normal speed.

[完整实录](live-pilot-search.gif)全长 59.43 秒。录制前已打开 Chrome 和空白记事本。录制工具提交一条指令，Live Pilot 自行搜索、滚动查阅，两次点击被遮挡后激活记事本，再写入笔记。[打字特写](live-pilot-typing.gif)取自同一次录屏，保留原速。

**Input and verification.** The model supplied the text in one tool call. A local development build delivered it to Notepad character by character over 27.93 seconds. The recording shows 250 characters and the article’s elevation (3,776.24 m) and URL. The note was left unsaved as requested. Pilot marked the run unverified.

**输入与核对。** 模型一次提交完整文本，本地开发版在 27.93 秒内逐字写入记事本。画面显示共 250 个字符，海拔 3,776.24 米和来源链接与词条相符。按指令未保存。自动校验状态为未验证，以上核对依据为录屏。

## Sources / 画面来源

- [Mount Fuji](https://en.wikipedia.org/wiki/Mount_Fuji) by [Wikipedia contributors](https://en.wikipedia.org/w/index.php?title=Mount_Fuji&action=history), [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/).
- [View of Mount Fuji from Ōwakudani](https://commons.wikimedia.org/wiki/File:View_of_Mount_Fuji_from_%C5%8Cwakudani_20211202.jpg) by Suicasmo, [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/).
- [Japan natural location map](https://commons.wikimedia.org/wiki/File:Japan_natural_location_map_with_side_map_of_the_Ryukyu_Islands.jpg) by Alexrk2, [CC BY-SA 3.0](https://creativecommons.org/licenses/by-sa/3.0/).

The recording shows these works as rendered on Wikipedia, cropped to the demo windows and resized for GIF playback. Third-party content retains its original licenses. The repository's Apache 2.0 license covers the project code.

## Browser searches / 浏览器搜索

Each recording starts with a fresh Chrome profile on the site’s homepage. The recorder submits one text prompt to Live Pilot. The GIF and MP4 show the same run at normal speed, including page loads and retries.

每次录制从独立的 Chrome 窗口和网站首页开始。录制工具向 Live Pilot 提交一条文字指令，之后由它自行操作。动图和视频来自同一次录屏，原速保留页面加载和重试过程。

- [Google Search](https://www.google.com/) → [Mars Moons, NASA Science](https://science.nasa.gov/mars/moons/) · 21 s. The page and imagery appear in the context of the search. NASA does not endorse this project.
- [Python documentation](https://docs.python.org/3/) → [itertools.count](https://docs.python.org/3/library/itertools.html#itertools.count) · 38 s. Python documentation © Python Software Foundation. [License and acknowledgments](https://docs.python.org/3/license.html).
