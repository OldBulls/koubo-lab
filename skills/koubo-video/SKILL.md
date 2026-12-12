---
name: koubo-video
description: 用「口播工坊 Koubo Studio」把文案做成口播短视频（配音/字幕/画面/封面/发布包），或排查成片问题、按反馈单步重跑。当用户要做口播视频、短视频、把稿子变成视频、做封面标题标签、准备多平台发布素材时使用。触发词：口播、口播工坊、koubo、做条视频、出片、字幕、封面、发布包、抖音/小红书/视频号/B站发视频。
---

# 口播工坊 · 做一条口播视频

仓库：**`koubo-lab`**（https://github.com/OldBulls/koubo-lab ，下称 `$K`，指你本地克隆后的根目录）。
所有命令用 `$K/.venv/bin/python`，在本目录执行。

## 一句话流程

```bash
cd $K
./.venv/bin/python -m koubo.cli make script.txt \
  --title "标题" --style knowledge --platform douyin \
  --watermark "账号名" [--talking-video 数字人.mp4] [--material ~/素材目录]
```

产物在 `projects/<id>/`：

| 文件 | 用途 |
|---|---|
| `out/final_<platform>.mp4` | 成片（1080x1920 或 1920x1080，-14 LUFS） |
| `out/cover_3x4.png` / `cover_9x16.png` / `cover_16x9.png` | 封面三版 |
| `out/subtitles.srt` / `subtitles.ass` | 字幕 |
| `publish/发布清单.md` | 每平台：点哪个链接、传哪个文件、贴哪段文案 |
| `publish/publish.json` | 结构化发布包（机器可读） |
| `plan.json` | 完整时间轴（可改后重跑） |

## 先看再改（必做）

1. `./.venv/bin/python -m koubo.cli list` 看有哪些项目、状态。
2. 看关键帧再决定改什么（不要盲改参数）：
   ```bash
   ffmpeg -y -v error -ss 3 -i projects/<id>/out/final_douyin.mp4 -frames:v 1 /tmp/f1.png
   ```
3. 看 `projects/<id>/typo.json`（断句/角色/关键词）和 `plan.json`（镜头/卡片/音效时间轴）。

## 常见返修

| 症状 | 改什么 | 怎么重跑 |
|---|---|---|
| 字幕太长/断行难看 | `plan.json` 里的 lines 或 `--style` 换字幕风格 | `run <id> --from render` |
| 画面太单调 | 加素材 `--material`，或换 `--style` | `run <id> --from visuals` |
| 配音不合适 | 换音色 `--voice`，语速 `--rate` | `run <id> --from tts` |
| 想要横屏版本 | `--extra-platform bilibili` | `run <id> --from render --extra-platform bilibili` |
| 只要封面/文案 | — | `run <id> --from cover` |
| 文案改了 | 编辑 `projects/<id>/script.txt` | `run <id> --from script` |

## 画质/智商两个开关

- **卡片动效**（默认开）：`plan.json` 里带 `_motion` 的卡会自动渲染多帧（数字滚动、逐条点亮）；不想要就把 `_motion` 删掉再 `run <id> --from visuals`。
- **LLM 语义编排**（默认关）：设 `KOUBO_LLM_BASE/KEY/MODEL` 后重跑 `--from visuals`，模型会决定每句配哪张卡、抽哪个关键词、每章叫什么；失败自动退回规则。产物缓存 `projects/<id>/plan_llm.json`。

## 用用户的录音（真人口播）

```bash
./.venv/bin/python -m koubo.cli make script.txt --recorded-audio /abs/path/rec.m4a --asr-model small
```

- 稿件必须和录音**内容一致**（对齐靠它纠错）；不一致会降级成"按字数比例"，字幕会偏。
- 默认会剪掉 ≥0.55s 的停顿和单独成词的口癖；`--no-cut` 保留原节奏。
- ASR 在独立 venv `.venv-asr`（py3.11 + faster-whisper），模型缓存在 `models/`；首次用会下载（small ≈ 464MB）。
- 验收：`./.venv/bin/python scripts/verify_recorded.py <项目id>` 会拿 fixture 真值对比句长误差。
- 现成测试素材：`projects/_selftest/recorded/recording.wav`（37s，带停顿和口癖）+ 真值 `truth.json`。

## 素材库 / B-roll

```bash
make script.txt --material ~/素材库          # 自动按台词配画面
koubo.stock --scan ~/素材库                  # 建索引（可加旁车 json 写 tags）
koubo.brollgen                               # 生成兜底抽象 B-roll（6 主题 × 2 画幅）
```
- 匹配是词面 + tag（旁车 `.json` 里写 `{"tags":["咖啡","桌面"]}` 最准），没有语义检索。
- 素材镜占比上限 45%，同素材 ≤2 次；不匹配就退回代码生成背景（不会硬塞无关画面）。

## 一条稿多画幅

```bash
make 稿子.txt --platforms douyin,xiaohongshu,bilibili
```
- 每个画幅重新排版（卡片 PNG 重出、字幕安全区重排），不是裁切；配音只跑一次。
- 发布包按平台分文件；封面自动出 9:16 / 3:4 / 16:9 三张。

## 增量重跑

改稿后正常 `run <id> --from script` 即可，它会自动复用没变的配音/卡片/镜头（实测改一句 41s，首次全量 86s）。
- 排查问题用 `--no-cache`；清缓存 `koubo cache --prune --keep-days 14`。
- 缓存是"内容寻址"：文本/参数没变就命中，与项目路径无关（配音/卡片可跨项目共享）。

## 动效引擎

默认 PNG 多帧（快）。要更顺的动效：项目 `options.motion_engine = "remotion"`（慢约 2.9×，需 `remotion/node_modules`）。
`./.venv/bin/python -m koubo.cardmotion` 可单独测一张卡。

## 分段渲染

默认开启（`options.segment_render`）。按章节切段，改一章只重编一章；失败自动退回整段。
排查时用 `"segment_render": false`。

## 动效素材库

```bash
koubo.motionlib --build <项目id>    # 预热该项目的动效卡（全局缓存）
koubo.motionlib --stats
```
- 配合 `options.motion_engine="remotion"`：预热后重跑/批量不再付每卡 14s。
- 混音与卡片/片段/段缓存都是内容寻址，改一句只重算受影响的部分。

## 卡片与镜头

- 卡片 26 个模板（`koubo.cards.list_templates()`），默认不带小标签、少用毛玻璃；新增 `number-hero` / `split-media` / `checklist` / `stat-pair` / `quote-card` / `ticker`。
- 镜头语法由 `Shot.params` 驱动：`letterbox` / `move` / `parallax` / `light` / `layout=split` / `whip` / `hold`；未识别的参数静默退化。
- B-roll 语义检索默认开（`KOUBO_SEMANTIC=0` 关）。

## 批量

```bash
koubo batch ~/稿子/ --platforms douyin,bilibili --jobs 2 --budget 480
```
- 跑过的自动跳过（稿子改动才重跑）；断点可续；单条失败重试 1 次后跳过。
- 报告在 `projects/_batch/<时间戳>/report.md`。

## 发布

```bash
./.venv/bin/python -m koubo.filler --platform douyin --project <id>
```
它只会**打开上传页、填好视频/封面/标题/正文/话题，不点发布**。国内平台（抖音/小红书/视频号/B站/快手）最后一下必须用户自己点。
如果填充失败（平台改版/未登录），退回读 `publish/发布清单.md` 手动发。

## 铁律

- 不要替用户点"发布"。不要尝试登录、绕过验证码。
- 不要让平台自动发布的脚本常驻；填完就结束。
- 每次改完必须实测（抽帧看图 / 看时长 / 看响度），别只看日志。
- 用户没给素材时，**代码生成的背景 + 卡片**就是默认方案，不要空等素材。
