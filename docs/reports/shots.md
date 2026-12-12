# 镜头语法：6 种运镜 + 呼吸（`render.py` / `visuals.build_shots`）

> 归属：agent **shots** ｜ 交付物：`koubo/render.py`（镜头渲染部分）、`koubo/visuals.py`（只在 `build_shots` 里发参数）、本报告、自检产物 `projects/_selftest/shots/`
> 没动 `cards.py` / `pipeline.py` / `stock.py` / `segments.py` / `config.py`，没加依赖（只用 ffmpeg 自带滤镜），没 commit。
> 样本：`261126-剪映字幕太慢-我把口播全流程写成代码-df13`（knowledge / 抖音 9:16 / 31.2s / 9 镜）。

---

## 0. TL;DR

**改前**：9 个镜头的底片全是同一套——斜向渐变 + 一团柔光 + 细纹理 + `sin(t)` 轻微漂移，镜头之间只有色相不一样。抽帧看是 6 张几乎相同的渐变（`out/compare_film.png` 上排）。
**改后**：每个镜头由 `Shot.params` 驱动一种明确语法；底片多了一层"中景结构"（斜向柔光带），推拉/视差才有东西可动；章节头用黑边括住标题 + 单点扫光；落定后 0.4s 停住（呼吸）。

| 项 | 结果 |
|---|---|
| 新语法 | **6 种**（letterbox / push-in·pull-out / parallax / light-sweep / split / whip-pan）+ **hold 呼吸** |
| 向后兼容 | 老 `plan.json`（无新 key）→ 成片与改动前 **逐字节一致**（md5 相同，936 帧 SSIM 1.000000） |
| 单镜耗时 | 相对同类历史路径 **0.90–1.71×**（上限 1.71×，要求 ≤1.8×） |
| 整片耗时 | `--from render`（冷片段，3 轮交替）中位 **1.18×**（34.76s → 40.94s；最小比 **1.01×**，机器负载 50–70 时抖动大） |
| 确定性 | 12 个 case 各渲两次，**md5 全一致**（`out/report.json` → `deterministic: true`） |
| 链路冒烟 | 4 镜串一条底片（甩镜 + 黑边 + 扫光 + 视差同链）：sales / knowledge 都是 **284 帧 / 9.47s**，`smoke_chain.py` 通过 |
| 自检入口 | `./.venv/bin/python projects/_selftest/shots/make_samples.py`（样片 + 拼图 + md5 + 耗时） |

---

## 1. 改前到底差在哪（先说结论，再说做法）

`render.py::_bg_clip` 只有四个旋钮：`variant`（换气）、`bg_kind`（渐变/网格/纸纹）、`drift`（`sin(t)` 位移）、`punch`。而 `punch` 算出来的 `zoom` 变量**根本没拼进 filtergraph**（历史遗留，见 §7）——所以连"推一下"都没有。
`visuals.build_shots` 里的 `punch` 只对强调句开：那也只是写进 params 没人用。

于是成片的画面运动 = 一层或两层 `sin(t)` 位移 + 每镜换色相；`_plate_png` 的柔光团是静态 PNG 被放大，纹理是 1px 细点（压缩后基本看不见）。这不是"摄影"，这是"会呼吸的壁纸"。

改法分两层：
1. **底片要有可动的东西**：加一层中景结构（`_depth_png`，斜向柔光带 + 细斜线，按 variant 出 6 个变体、PIL 预生成缓存）。推拉才有参照、视差才有第二层。
2. **每个镜头一种语法**，全部由 `Shot.params` 的**新 key** 驱动；键不在就走历史代码（一行不改）。

---

## 2. 6 种语法：参数 / ffmpeg 实现 / 适用场景

| # | 语法 | `params` | 实现（纯 ffmpeg） | 用在哪 |
|---|---|---|---|---|
| 1 | **letterbox** 电影黑边 | `letterbox: "in" \| "in_out"` | 两条 `-f lavfi color=black:s=Wx{0.115h}` 输入，`overlay y='-bar*(1-f)'` / `y='h-bar*f'`，`f = smoothstep(min(t/0.3,1)) · smoothstep(min((dur-0.3-t)/0.3,1))`（0.3s 进出） | 开场、章节头（`in_out` 括住标题；`in` 给需要常驻黑边的手写 plan） |
| 2 | **push-in / pull-out** 推拉 | `move: "push_in" \| "pull_out"` | `zoompan z='1+0.06*(1.4p-0.4p²)'`，`p=min(on/F,1)`，`F=min(3s, t_end)·fps`：前段匀速、收尾 ease-out；pull-out 用 `1.06-0.06r` | 普通句交替（`plain_i%5`），强调句也走它 |
| 3 | **parallax** 2.5D 视差 | `move: "parallax"` | 底片+柔光（慢：`sin(0.105t)`，幅度 0.032W）× 中景结构（快 2.5 倍、反向：`sin(0.26t)`，幅度 0.058W），两层各自 `overlay eval=frame`，最后 `crop` 再做整机位漂移 | 无素材句的每第 5 镜；素材句的"照片卡"版（见 §3.3） |
| 4 | **light-sweep** 单点扫光 | `light: "sweep"`、`light_at` | 预生成一条 33% 白斜带 PNG（`_sweep_png`，高斯截面 + 两端收掉），`overlay x='-bw+(w+bw)*p'`，`p=clip((t-t0)/0.6)`，`enable='between(t,t0,t0+0.64)'` | **只在章节头**，全片 ≤3 次（`SWEEP_BUDGET`）；有黑边时 `light_at=0.34`，等黑边进来再扫 |
| 5 | **split-screen** 左图右底 | `layout: "split"` | 满幅底片（`_plate_png(w,h)`，渲染期不缩放）+ 素材 `scale/crop` 到 42%×52% 面板 + `alphamerge` 圆角遮罩（图片）/ 方角（视频）+ 框 PNG（1px 描边 + 内阴影 + 外投影）；`overlay x='mx-(pw+mx+24)*(1-ease(t/0.45))'` 左滑入场 | 素材句：对比、产品特写；右侧留底色给字幕/卡片 |
| 6 | **whip-pan** 甩镜 | `whip_out` / `whip_in`（由 visuals 按 `style.transition ∈ {whip, slide}` 决定） | `pad` 补出一幅画宽 → `crop x='shift*p'` 横移 55% → 三级 `avgblur sizeX=w/70,w/38,w/26:sizeY=1:enable=between(...)` 递增运动模糊；0.18s | 章节边界：前一镜甩出、章节头甩入（`fadeblack` 前的一拍速度） |
| + | **hold（呼吸）** | `hold: true` | 所有运动时钟从 `t` 换成 `min(t, dur-0.4)`；zoompan 用 `on/F_hold` 饱和 —— 一停全停（粒子噪声继续走，那是胶片颗粒） | 时长 ≥2.6s 的镜头、章节头、开场 |

样片 + 3 帧拼图：`out/overview.png`（每行一种语法）、`out/whip_timeline.png`（甩镜切点前后 8 帧）。
单个样片 `out/0*.mp4` 都是 3 秒 1080×1920/30fps。

---

## 3. `visuals.build_shots` 按"镜头意图"发参数

只改了 `build_shots` 里的调用 + 两个只服务镜头的私有函数（`_shot_grammar` / `_film_grammar`），卡片/叠加层/章节逻辑一行没动。

| 镜头是什么 | 发的语法 | 理由 |
|---|---|---|
| 开场第一镜 | `letterbox: in_out` + `move: push_in` + `hold` | 黑边把观众按进画面，再慢慢推近；开场 3 秒内不叠扫光（避免三个动作打架） |
| 章节头 | `letterbox: in_out` + `light: sweep`（预算内）+ `hold` | 一次单点光扫过，是"章节翻页"的视觉重音；不叠推拉 |
| 有素材的句子 | 交替 `layout: split` / `move: parallax`（`mat_i%2`） | 对比/特写给分屏（素材放得清楚），其余给 2.5D（同一张素材做纵深） |
| 普通句 | `move: (push_in, pull_out, push_in, pull_out, parallax)[plain_i%5]` | 推/拉交替——历史反馈全是"放慢/停留"，没有一次"太慢了"，所以不加频率，只加层次 |
| 时长 ≥2.6s / 强调句 / 章节头 | `hold: true` | 落定后 0.4s 静止（信息不吃运动） |
| 真人 A-roll（`kind=talking`） | 什么都不加 | 不裁脸、不推拉；口播镜头动的是人 |
| 章节边界 | `whip_in` / `whip_out`，仅当 `style.transition ∈ {whip, slide}` | 甩镜是"快"语法，fade/cut 风格的手写 plan 不会启用它 |

分配是确定性的（沿用 `rng` 的 seed + `plain_i`/`mat_i` 计数器），同一份稿子两次出片语法完全一致。

---

## 4. 兼容性：老 plan 逐字节不变

做法不是"尽量像"，是**分支隔离**：`_parse_motion()` 只有在 params 里出现新 key 时 `active=True`；`active=False` 时 `_bg_clip` / `_image_clip` / `_video_clip` 走**原来那段代码**（一个字都没改，包括 filtergraph 字符串）。

| 检查 | 结果 |
|---|---|
| 老 `plan.json`（无任何新 key）→ 新代码 vs 老代码（HEAD）整片 | `md5 1ac4b945de8874655cdd836b737d72a9` **完全相同**（改完所有优化后**重新跑过一次**，仍是这个 md5） |
| 逐帧 SSIM | **1.000000**（936 帧，0 帧 <0.99） |
| 老图片素材路径（`zoom_from/zoom_to`） | 无新 key → 走 `_image_clip` 老分支，SSIM 1.0（含在整片里） |
| 未知 key / 未知取值（如 `move: "dolly"`） | `_parse_motion` 静默丢弃 → 退化成历史渲染 |

复现：`make_grammar_plan.py` 造语法 plan，见 §6。

---

## 5. 性能

同一台机器、同时只跑一个测量、**交替**跑历史路径与新语法（机器负载 50–70，绝对值偏高，所以只看比值）。
单镜：1080×1920 / 30fps / 3.0s；历史路径与新语法**同一进程里交替跑** 3–4 轮取中位
（`make_samples.py` 会给每档耗时；交替法是本机负载 50–70 时唯一能用的比法）。

| 镜头 | 历史路径 | 新语法 | 比值 |
|---|---|---|---|
| 底片 + 黑边 | 4.65s | 4.81s（letterbox） | **1.03×** |
| 底片 + 推近 | 4.65s | 4.96s（push_in，含 zoompan） | **1.07×** |
| 底片 + 拉远 | 4.65s | 4.72s（pull_out） | **1.01×** |
| 底片 + 视差 | 4.65s | 4.67s（parallax） | **1.00×** |
| 章节头（黑边+扫光） | 4.65s | 5.52s | **1.19×** |
| 图片素材（Ken Burns） | 1.98s | 1.79s（split） | **0.90×** |
| 图片素材 → 视差卡 | 1.98s | 3.38s（parallax） | **1.71×** |
| 视频素材（铺满） | 1.01s | 1.59s（split） | **1.57×** |

不超预算的关键是**不在渲染期做重活**：中景结构、扫光带、面板遮罩/框、虚焦底片全部用 PIL 预生成成 PNG（一次，进 `assets/bg/` 缓存），渲染期只有 overlay；底片层直接出满幅（不做 scale），gblur 只在小图上做。

整片（`--from render`，9 镜 31.2s，清空 clips，3 轮交替）：

| 轮 | 改动前 | 改动后 |
|---|---|---|
| 1 | 32.91s | 40.94s |
| 2 | 34.76s | 33.20s |
| 3 | 35.45s | 41.12s |
| **中位** | **34.76s** | **40.94s → 1.18×**（最小比 1.01×） |

（这台机器当时 load 50–70，绝对值不可复现；比值稳定在 1.0–1.2×。要求和上限是 1.5×。）

---

## 6. 自检产物与复现

```
projects/_selftest/shots/
├── make_samples.py        # 6 语法样片 + 3 帧拼图 + md5 + 耗时 → out/report.json
├── make_overview.py       # 总览图（每行一种语法）+ 甩镜切点 8 帧
├── make_grammar_plan.py   # 老 plan → 只加语法参数（用于"只比语法"的改前/改后）
├── make_compare.py        # frames：同时间点上下对比图；ssim：逐帧 SSIM 汇总
├── smoke_chain.py         # 4 镜链路冒烟：甩镜+黑边+扫光+视差同链（sales/knowledge）
└── out/
    ├── 0*.mp4             # 各语法 3 秒样片（08_whip.mp4 是甩出+甩入拼起来的 3 秒）
    ├── *_sheet.png        # 每语法 0.4/1.5/2.75s 三帧
    ├── overview.png       # 6+2 语法总览
    ├── whip_timeline.png  # 甩镜 1.30→1.63s 八帧
    ├── chain_sales.mp4 / chain_sales_whip.png   # 链路冒烟与甩镜切点 8 帧
    ├── compare_film.png   # **改前/改后整片同时间点 6 帧**（含卡片字幕）
    ├── compare_shots.png  # 同上但只留底片（看运镜，不被卡片挡）
    ├── film_before.mp4 / film_after.mp4              # 31.2s 成片
    ├── film_before_video_only.mp4 / film_after_video_only.mp4
    └── report.json        # 每个 case 的耗时 / 字节数 / md5 / deterministic
```

```bash
# 1) 6 语法样片 + 拼图 + 确定性 + 耗时
./.venv/bin/python projects/_selftest/shots/make_samples.py
./.venv/bin/python projects/_selftest/shots/make_overview.py     # 总览图 + 甩镜八帧
./.venv/bin/python projects/_selftest/shots/smoke_chain.py       # 多语法同链冒烟

# 2) 改前/改后（只比语法：同一份 plan，只差 params）
./.venv/bin/python projects/_selftest/shots/make_grammar_plan.py <老plan.json> /tmp/grammar.json
#   改动前：git archive HEAD 到 /tmp/kb_base，把 /tmp/grammar.json 之外的原始 plan 放回去跑 --from render
#   改动后：同样 plan + 新代码跑 --from render
./.venv/bin/python projects/_selftest/shots/make_compare.py frames <before.mp4> <after.mp4> out/compare.png
./.venv/bin/python projects/_selftest/shots/make_compare.py ssim <a.mp4> <b.mp4>

# 3) 向后兼容：老 plan + 新代码 vs 老 plan + 老代码
#    md5 应完全相同；ssim 应 1.0/0 帧 <0.99
```

---

## 7. 已知不足 / 坑

1. **whip-pan 在平滑画面上"用力过猛但看不出来"**：底片是渐变时，横向位移几乎没有可辨识纹理，只剩 avgblur 的拖影；真正好看的场景是素材镜（有结构、有边缘）。低码率下三级 avgblur 的台阶会被压成"块状糊"，建议章节头用素材镜或把 `whip` 只留给 `sales` 这类高频风格。
2. **黑边与叠加层的关系**：`render_final` 的内装饰框（4.5% 边距）和进度条（`h-86`）落在黑边之内——效果上是"黑边上一条细框 + 一条强调色进度条"，不算错但略多余；如果后面 cards 线想统一，建议装饰框在黑边镜头里降透明度。
3. **分屏/视差卡 vs 居中卡片**：卡片锚点是居中（`_card_geometry` 默认 `center`），素材面板在左侧 42%，大卡片会压到面板上（玻璃卡半透明，读起来是"层叠"，但不算干净）。句子带大卡时建议走 `parallax` 而不是 `split`。
4. **抽象底片的"层次"是生成的**：中景结构是斜向柔光带（像光穿过百叶），不是实拍；它解决的是"渐变看不出运镜"，不等于"有摄影感"。真正的摄影感要靠素材镜（`split`/`parallax`）。
5. **`parallax` 只做了底片与图片素材**，视频素材没有视差（视频自带运动，硬叠两层反而乱）。
6. **`talking`（真人 A-roll）不启用新语法**：不裁脸、不推拉。口播模式下章节 cutaway 才会拿到语法。
7. **历史 `punch` 依旧是空操作**：`_bg_clip` 里算出的 `zoom` 从未拼进 filtergraph（老 bug）。为了让老 plan 逐字节不变，我**故意没修**；新写法用 `move` 取代它。要修就单独一次改动 + 重新验收 SSIM。
8. **分段渲染的时间轴漂移（既有问题）**：`render_base`/`segments` 的底片时间轴比 plan 时间整体提前约 1.2s（xfade 压短只补最后一镜），所以"第 N 秒该是哪一镜"和卡片/字幕的绝对时间本来就不严格对齐。语法的时间全在**镜头内**（`t` 从镜头头开始），不受影响。
9. **甩镜 + 黑边/扫光同镜**：这三段都往 filtergraph 里加输入，最初甩镜那段多算了一个输入序号 →
   同时开甩镜与黑边/扫光时 ffmpeg 报 `Invalid file index`。已修（甩镜不新增输入就不动序号），
   并用 `smoke_chain.py` 把四种语法串成一条底片冒烟，防止回归。
10. **hold 与其余动作的边界**：`hold` 只冻结运动时钟，黑边进出、扫光、面板入场仍按自己的时间走完（它们本来就是"事件"，不是"漂移"）。

---

## 8. 手写 plan 时怎么用（渲染器只看这些 key）

```jsonc
// 章节头：黑边括住 + 扫光 + 落定呼吸
{"kind": "bg", "params": {"letterbox": "in_out", "light": "sweep", "light_at": 0.34,
                          "hold": true, "variant": 2, "bg_kind": "mesh"}}

// 普通句推近（1.00→1.06，3 秒匀速 + ease-out）
{"kind": "bg", "params": {"move": "push_in", "hold": true}}

// 2.5D 视差（柔光慢 / 中景结构快 2.5 倍）
{"kind": "bg", "params": {"move": "parallax", "drift": "right"}}

// 素材特写：左 42% 面板 + 右侧留底色
{"kind": "image", "src": "…/photo.jpg", "params": {"layout": "split", "fit": "cover", "hold": true}}

// 素材 2.5D：照片卡快漂、虚焦底慢漂
{"kind": "video", "src": "…/clip.mp4", "params": {"move": "parallax", "src_start": 1.2}}

// 甩镜（前一镜甩出 / 后一镜甩入；只在 whip|slide 风格由 visuals 自动发）
{"kind": "bg", "params": {"whip_out": true}}
{"kind": "bg", "params": {"whip_in": true, "chapter_start": true}}
```

不认识的 key / 不认识的值 → 静默走历史渲染，不会报错、不会崩。
