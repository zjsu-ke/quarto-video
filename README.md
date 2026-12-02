# quarto-video

将 Quarto 或 Reveal.js 的演讲者备注转成配音视频。输出 1080p MP4、独立 SRT、场景时间轴和检查结果。工具目录可以单独复制或安装，用于其他课件项目。

需要 Python 3.11+、Chromium 或 Chrome。渲染 `.qmd` 需要 Quarto，生成视频需要带 `libx264` 和 `libass` 的 FFmpeg 及 FFprobe。中文字幕需要已安装的中文字体，可用 `--subtitle-font` 指定字体名。

```bash
uv tool install .
quarto-video talk.qmd --output-dir build/talk
```

在本工具仓库根目录也可以直接运行。测试课件包含两页正文和三段讲稿，用 eSpeak 离线配音。

```bash
uv run --locked quarto-video examples/smoke.qmd --tts espeak --voice en \
  --split-parts --output-dir build/smoke
```

示例会在 `build/smoke/parts/01/` 和 `build/smoke/parts/02/` 各生成一支视频。第一页有两个片段状态，第二页使用普通备注。 [测试课件](examples/smoke.qmd)

用 Quarto 的 `.notes` 写讲稿。普通备注对应一个场景，配音时显示该页全部片段。

```markdown
---
title: "水循环"
format: revealjs
---

## 蒸发

液态水吸收热量后变成水蒸气。

::: {.notes}
我们先观察蒸发。水吸收热量，逐渐变成水蒸气。
:::
```

可用 `--prepare` 只提取备注和截图，在 `preparation.json` 中检查场景顺序。默认跳过无备注的页面，包含无备注的标题页。需要逐页检查时加 `--strict-notes`。在 `.notes` 内放多个 `.narration` 块即可把一页拆成多个场景。用 `data-fragment="-1"` 表示片段尚未出现，`"0"` 表示出现第一组片段，依次递增。用 `data-pause-after` 设置这一段配音后的额外停留秒数。

```markdown
## 水的两种状态 {data-video-part="01"}

::: {.fragment}
水蒸气冷却后凝结。
:::

:::: {.notes}
::: {.narration data-fragment="-1"}
水可以以液态或气态存在。
:::

::: {.narration data-fragment="0" data-pause-after="2"}
当水蒸气冷却时，它会凝结成小水滴。
:::
::::
```

加 `--split-parts` 后，带讲稿的页面按 `data-video-part` 分组，分别输出到 `parts/<标记>/video.mp4`。标记使用字母、数字、连字符或下划线，以字母或数字开头。默认把有讲稿的页面依次合成一段。

可直接输入已渲染的 HTML。课件引用了其他目录下的图片、样式或脚本时，用 `--site-root` 指定包含全部资源的目录。输入 `.qmd` 时会运行 Quarto 并使用课件所在项目的配置及构建钩子。

```bash
quarto-video _site/slides/talk.html --site-root _site --output-dir build/talk
quarto-video talk.qmd --prepare
quarto-video talk.qmd --voice zh-CN-YunyangNeural --rate +5%
quarto-video talk.qmd --tts espeak --voice zh
```

默认使用联网的 Edge TTS。讲稿文本会发送给语音服务，字幕根据语音返回的词边界对齐。可改用已安装的 eSpeak NG 完全离线配音，字幕时序为近似值。配音和编码片段按输入缓存，重跑时可以复用。输出目录还包含 `timeline.json`、`validation.json` 和 `last-frame.png`。独立字幕位于 `subtitle-export/narration.srt`，方便交给需要外挂字幕的平台。

在 Python 中可以通过 `quarto_video.reveal` 使用备注提取与截图，通过 `quarto_video.media` 使用配音、字幕和视频合成。现有 JavaScript 课程通过这些模块复用媒体处理。课程的专用演示、讲课与实践预算、任务卡和播放页仍由课程入口安排。
