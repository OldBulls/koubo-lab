# 素材库 + 自动配 B-roll（agent: stock）

> 一句话：**丢一个素材文件夹进去，按台词自动配画面；不重复、不突兀；没有素材就用代码生成的可循环抽象 B-roll 兜底。**
>
> 交付：`koubo/stock.py`（索引/匹配/多样性/远程抓取）、`koubo/brollgen.py`（6 主题 × 2 画幅兜底素材）、
> `scripts/make_test_library.py`（30 个测试素材）、`assets/stock/`（素材）、本报告 +
> 自检产物在 `projects/_selftest/stock/`。
> **没有改** `visuals.py` / `render.py` / `pipeline.py` / `config.py` / `models.py`（接线由 lead 做，见 §9）。

状态：`./.venv/bin/python -m koubo.stock --selftest` **全绿**（0 失败），
一条命令跑完「造素材 → 建索引 → 缓存 → 1000 条性能基准 → 真实剧本配镜 → 生成 12 段兜底素材 → 无 key/mock 两种 fetch 路径」。

---

## 1. 索引结构

`stock.scan(dirs, cache_path=..., refresh=...)` 返回：

```json
{
  "version": 3,
  "built_at": "2026-11-27T03:5x:xx+08:00",
  "dirs": [".../assets/stock/test", ".../assets/stock/generated"],
  "items": [ { …见下表… } ],
  "warnings": [".../broken/fake_截图.png: 无法解码（坏文件）"],
  "stats": {"files": 30, "images": 17, "videos": 22, "skipped": 3,
            "cache_hits": 39, "fresh": 0, "elapsed_ms": 1726.1}
}
```

单个 item：

| 字段 | 含义 / 怎么来的 |
|---|---|
| `id` | `sha1(rel + size + mtime)[:12]`，稳定短 ID（匹配结果只带 ID，不塞长路径） |
| `path` / `rel` | 绝对路径 / 相对扫描根（展示用） |
| `kind` | `image` / `video`（按扩展名） |
| `width` `height` `duration` | 图片用 PIL；视频用 `ffprobe`（时长取 `format.duration`） |
| `aspect` | 归一化画幅：`9:16 / 16:9 / 3:4 / 4:3 / 1:1 …`（比例取对数最近） |
| `orientation` | `portrait / landscape / square`（画幅弱约束用） |
| `tags` | 排好序的 tag 列表（文件名 + 文件夹 + 旁车 + 画面特征） |
| `tags_weight` | `{tag: 权重}`，见 §2 |
| `mtime` `size` `sha1` | 缓存与去重用；`sha1` = **内容指纹**（前 256KB + 文件长度）——全量哈希对几百 MB 视频太慢，1000 个素材会超预算，同名同长文件必然同值 |
| `mean_rgb` `brightness` `saturation` `contrast` `tone` `dominant` | 画面统计（PIL 缩到 96px 采样） |
| `texty` | 疑似有文字/UI（高频边缘多 + 明暗结构明显 + 饱和度低） |
| `portrait` | 疑似有人（中心肤色像素占比高、且整帧不是一片暖色）——**不做人脸检测** |
| `quality` | 分辨率打分：短边 ≥1080 → 1.0；≥720 → .85；≥480 → .55；≥240 → .3；否则 .1 |
| `source` | `file` / `generated`（路径含 `generated`）/ `remote`（旁车带 source） |
| `sidecar` `sidecar_mtime` | 旁车 json 的 tags/title + mtime（旁车一改，缓存自动失效重算） |

**旁车 json**：`clip.mp4.json` 优先，也认手写的 `clip.json`；内容 `{"tags": [...], "title": "..."}`。
`scan` 两种命名都吃（`scripts/make_test_library.py` 与 `brollgen` 都写 `<文件名>.json`）。

**缓存**：`cache_path` 命中时按 `(size, mtime, sidecar_mtime)` 复用旧条目，只重算新增/改动文件；
`refresh=True` 全量重算；不传 `cache_path` 时用进程内 memo。缓存文件 43KB / 39 条。

---

## 2. 打标（tags_weight）

| 来源 | 权重 |
|---|---|
| 旁车 `tags`（人工写的，最可信） | **1.25** |
| 旁车 `title` / `description` 里抽出的词 | 1.1 |
| 文件名里的内容词 / ≤4 字短词 | 1.0 / 0.8 |
| 文件名里的中文 2-gram | 0.45 |
| 文件名里的英文词（去掉 `img/dsc/pixabay/含数字的哈希` 等） | 0.8 |
| 文件夹名（上一级 / 更上层） | 0.7 / 0.5 |
| 画面特征 | `暖色/冷色/暗/亮/有人像/文字/低饱和/高饱和` → 0.8~0.9 |

`CONTENT_LEXICON` 是素材侧的内容词表（吃喝/办公/运动/睡眠/钱/人像/数据… 约 130 词），
文件名或台词里出现就进 tag / 查询词——这是"词面匹配"的底座，不做向量检索。

---

## 3. 打分公式

台词（或任意 query）先变成加权词集合 `terms`：

| 查询词类型 | 权重 w_q |
|---|---|
| 内容词（`CONTENT_LEXICON` 命中） | 1.0 |
| 强调词（`Line.emph` / `script.EMPH_LEXICON`） | **1.2** |
| 视觉词（"暗一点"→`暗`、"科技"→`冷色`） | 0.9 |
| 英文词 | 0.9 |
| 其余中文 2-gram（排除停用 2-gram + 已被更长内容词覆盖的） | 0.5 |

```
hit   = Σ_term  w_q(term) × tags_weight(term) × idf_damped(term)          # 内容词 ×1.25 > 2-gram ×0.45
idf_damped(tag) = 0.55 + 0.45 × log(1 + N/c) / log(1 + N)                 # 万金油 tag 不刷分
score = hit
      + 画幅：同画幅 +0.60 ｜ 同朝向 +0.25 ｜ 朝向相反 −0.80
      + 分辨率：≥1080p +0.15 ｜ 短边 <480p −0.70（低分但保留，不删）
      + 视频时长够盖这句 +0.30（不够 −0.20；图片不加不减）
      + jitter ∈ [0, 0.02]      # sha1(seed|行号|item_id)，只用来打破并列，保证确定性
```

- `match(..., min_score=1.0)`：低于阈值返回 `None`（宁缺勿滥，避免硬凑）。
  工作点：**单条旁车内容 tag 命中 ≈ 1.14**；再叠画幅匹配 ≈ 1.7。
- `match` 返回命中的 item 再加三个说明字段：`score` / `reason`（人看的理由串）/ `matched`。
- `query` 可以传字符串，也可以直接传 `Line`（会额外用 `line.emph`）。

真实理由串长这样（自检里原样打印）：

```
命中 原价(1.25)、库存(1.09) = 2.34 ｜ 画幅同朝向 +0.25 ｜ 第 1 次使用
命中 枕头(1.25) = 1.25 ｜ 画幅 9:16 匹配 +0.6 ｜ 第 1 次使用
```

---

## 4. 多样性规则（`pick_for_lines`）

```python
pick_for_lines(lines, index, *, aspect, max_ratio=0.45, min_gap=6.0, seed=7)
# → [{"line_index", "item_id"|None, "score", "reason"}]  每句一条，None 也带理由
```

五条**硬约束**（全部在自检里断言）：

1. 同一素材全片 **≤ 2 次**；
2. 同一素材两次之间 **≥ `min_gap`(6s)**（按句子 start 计）；
3. **相邻两句不能是同一素材**；
4. 素材镜总数 **≤ `max_ratio`(45%) × 句数**，其余留给卡片/代码背景；
5. **连续素材镜 ≤ 2 个**（避免整段没有信息层）。

算法：先给每句算候选（取前 10，带分数与理由），再按 `(-score, 行号, id)` 全局贪心占坑，
占坑时逐条检查上述约束；占坑后再扫一遍"连续段 >2"的，把该段里分最低的那句让回去。
被拦下的句子会在 `reason` 里写清原因，例如：

- `与上次使用间隔 4.0s < 6s`
- `同一素材已用 2 次（上限 2）`
- `占比已达上限（4/4 = 45%）`
- `连续 2 个素材镜已到上限`
- `无匹配素材（台词没有命中任何内容词）`

**确定性**：随机只来自 `sha1(f"{seed}:{行号}:{item_id}")` 的 0~0.02 抖动，与集合/字典遍历顺序无关；
同 seed 同输入必然同结果（自检里跑两遍比对 item_id 序列）。换 seed 会换口味但不崩（自检：seed 7 vs 11 有 3 句不同）。

`stock.coverage(picks, lines)` 是给自检/调试用的统计（占比、同素材最多次数、最短间隔、最长连续段）。

---

## 5. 远程素材（可选，默认离线）

```python
def fetch(query, *, n=4, out_dir, provider="pixabay") -> FetchResult   # FetchResult 是 list[str] 子类
```

- **没有 `KOUBO_STOCK_KEY` 就立即返回空列表 + `reason`，一个字节的请求都不发**（自检覆盖）。
- 有 key 时：pixabay 先搜视频再退图片；pexels 同理（`Authorization` header）。下载到 `out_dir`，
  自动写旁车（`tags` 取自台词关键词，`source: provider`），索引即可收进来；
  设了 `KOUBO_STOCK_CACHE` 的话，下载完会顺手把 `out_dir` 并进那份索引缓存（自检已验证"新素材能被台词匹配，score 0.99"）。
- 任何网络异常都被吞掉，只落在 `reason` 里，**绝不阻断出片**。
- 自检只测两条路径：**无 key** 与 **本地 mock server**（`127.0.0.1` 上的假 Pixabay/Pexels + 假 mp4），不碰真实 API。
- 环境变量：`KOUBO_STOCK_KEY`（key）、`KOUBO_STOCK_API_BASE`（覆盖 API 根，pixabay 要带 `/api`，自检用它指向 mock）、`KOUBO_STOCK_CACHE`（下载后并入哪份索引缓存）。

---

## 6. 代码生成兜底素材（`brollgen.py`）

6 主题 × 2 画幅（1080×1920 / 1920×1080），h264 / 30fps / 10s / **首尾无缝可循环**，
写到 `assets/stock/generated/`，每段带 `.mp4.json` 旁车（tags 直接进索引参与台词匹配）。

| 主题 | tags（旁车） | 观感 / 运动 |
|---|---|---|
| `grid-pulse` | 科技 数据 系统 效率 网格 冷色 抽象 | 暗蓝底 + 细网格缓慢平移，一圈"波前"光从中心扫出去（前沿锐、尾巴长），带呼吸感 |
| `wave-lines` | 增长 趋势 流动 效率 曲线 抽象 | 14 条紫→粉的流线缓慢起伏交叉，像"增长曲线"底纹 |
| `particles-drift` | 氛围 呼吸 梦境 情绪 粒子 抽象 | 120 个金/青粒子沿整数圈斜向漂移 + 4 团散景，夜色尘埃感 |
| `gradient-mesh` | 高级 品牌 情绪 质感 色块 抽象 | 6 个色团（青/靛/琥珀/紫/墨绿/品红）缓慢游动成流体色块，一层侧上方柔光 |
| `data-bars` | 业绩 对比 库存 增长 数据 图表 抽象 | 13 根柱子呼吸式起落（升余弦，可循环）+ 描边高光 + 扫光，两根强调色 |
| `topo-rings` | 扩散 影响 层层递进 等高线 波纹 抽象 | 中心荡开的细等高线（被柔噪声揉成有机形状），青绿转金 |

**为什么能好看**（也是和"屏保"的区别）：

- 统一配方：**暗底 + 单一主色 + 一层辅色 + 大暗角 + 轻颗粒**，画面最高亮度压在 ~0.6，
  上面压卡片/字幕依然清晰（渲染完实测：均值亮度 20~90/255，p99 ~120~250）。
- **慢**：所有周期 = 片段时长（整数个周期），10 秒只走 1~3 个循环；位移量都按"整数个画布"设计，
  所以**首尾帧完全一致**（实测 6 个主题首尾帧差 = 0.00，对照"相隔 1 秒"的帧差 5~27）。
- **有层次**：暗角 + 侧上方柔光 + 前后不同速度的粒子/线，而不是一层平渐变。
- **实现**：数学只算在低分辨率画布上（1/3~1/4，如 1080×1920 → 360×640），PIL 放大 + ffmpeg `lanczos` 收尾；
  颗粒交给 ffmpeg 的 `noise` 滤镜（免费、逐帧不同）。单帧 10~20ms。

接口：

```python
def generate(kinds=None, *, out_dir="assets/stock/generated",
             sizes=None, seconds=10.0, force=False) -> list[str]
# generate.last_timings / generate.last_info 存本次（或上次实测）逐段耗时
def preview(kind, *, w=1080, h=1920, seconds=10.0, at=0.45) -> PIL.Image   # 调色/自检出单帧
def contact_sheet(paths, out_path, *, cols=4, at=0.45, timings=None) -> str # 抽帧联系表
```

已生成的 12 段耗时见 §8.4；`generate()` 会把耗时写进 `generated/_timings.json`，
再次运行时已存在的文件直接跳过（沿用上次实测），`force=True` 或 `--regen` 才重编码。

---

## 7. 自检怎么跑

```bash
# 一条命令全跑（约 2 分半；第二次跑因为跳过重编码会快很多）
./.venv/bin/python -m koubo.stock --selftest

# 只重建素材 / 只扫描 / 试匹配
./.venv/bin/python scripts/make_test_library.py --out assets/stock/test --force
./.venv/bin/python -m koubo.stock --scan assets/stock/test --cache projects/_selftest/stock/index.json
./.venv/bin/python -m koubo.stock --scan assets/stock/test --match "我想做一条关于睡眠枕头的视频"
./.venv/bin/python -m koubo.brollgen --kinds grid-pulse topo-rings --seconds 10
```

产物（`projects/_selftest/stock/`）：
`index.json`（索引缓存）、`picks.json`（真实剧本的逐句配镜结果）、`report.json`（所有耗时/断言）、
`selftest.log`（完整输出）、`_generated-sheet.png`（12 段联系表）、`perf/`（1000 个素材性能基准）、
`remote/`（mock 下载的素材）、`remote-index.json`（下载后自动并入的索引）、`mock/`（假 Pixabay 用的几段 mp4）。

---

## 8. 实测结果（本机 12 核 M 系，均为真实跑出来的数字）

### 8.1 测试素材库（`scripts/make_test_library.py`）

30 个媒体文件（+27 个旁车 json），一次造 20 秒左右（10 段视频是 ffmpeg 合成的）：
15 张图（咖啡/电脑/跑步/睡觉/钱/手机/白板/城市夜景/键盘/书/哑铃/做饭/日落/人像/仓库，
画幅含 9:16、16:9、3:4、4:3、1:1，其中仓库是刻意留的低分辨率样本）
+ 10 段视频（3~8 秒，横竖混排）
+ 5 个干扰项（截断 jpg / 假 png / 0 字节 mp4 / 4×4 / 320×240）。

### 8.2 扫描

| 场景 | 结果 |
|---|---|
| 30 个测试素材 + 12 段生成素材（39 条）首次建索引 | **1529.6 ms**（22 个视频的 ffprobe + 抽帧是大头；多轮实测 1250~3300ms，随机器负载浮动） |
| 同一批命中缓存 | **3.9 ms**（缓存 44 KB，复用 39/39） |
| 坏文件 | 3 条 `warn`，全部跳过不崩：`0 字节（坏文件）` ×1、`无法解码（坏文件）` ×2 |
| **1000 个素材**（240×135 jpg）首次扫描 | **1276.5 ms**（预算 <10s；多轮 1276~1460ms） |
| 1000 个素材命中缓存 | **38.5 ms**（预算 <0.2s；多轮 18~39ms） |

### 8.3 真实剧本配 B-roll（`projects/261126-这个枕头我劝你先别买-0806/plan.json` 的 10 句，`examples/03-sales.txt` 同文）

画幅 3:4（该项目的 platform 是小红书），seed=7：

| 时间 | 台词 | 选中素材 | 分数 | 理由 |
|---|---|---|---|---|
| 0.0s | 这个枕头，我劝你先别买。 | `bed_room_卧室睡觉.jpg` | 1.66 | 命中 枕头(1.25) ｜ 画幅同朝向 +0.25 ｜ 第 1 次使用 |
| 2.4s | 因为它真的会让你睡过头。 | — | 0 | 无匹配素材（台词没有命中任何内容词） |
| 4.0s | 第一，它是零压记忆棉… | — | 1.66 | **与上次使用间隔 4.0s < 6s**（多样性拦下） |
| 8.5s | 第二，枕套是凉的… | `bed_room_卧室睡觉.jpg` | 1.65 | 命中 枕套(1.25) ｜ 第 2 次使用 |
| 11.8s | 我连续用了二十一天… | — | 0 | 无匹配素材 |
| 14.7s | 第三，它能拆洗… | — | 0 | 无匹配素材 |
| 18.1s | 家里有小孩宠物也不怕。 | — | 0 | 无匹配素材 |
| 20.1s | 重点是价格，日常二百九十九… | `cash_钞票现金.jpg` | 1.65 | 命中 价格(1.25) ｜ 第 1 次使用 |
| 24.2s | 三百个库存，拍完恢复原价。 | `warehouse_仓库库存.jpg` | 2.75 | 命中 原价(1.25)、库存(1.09) ｜ 第 1 次使用 |
| 26.9s | 链接在左下角，闭眼入。 | — | 0 | 无匹配素材 |

约束检查：**4/10 句配到素材（占比 40% ≤ 45%）｜同一素材最多 2 次 ｜ 最短同素材间隔 8.5s ≥ 6s ｜ 连续素材镜 2 个 ≤ 2**。
同 seed 再跑一遍，item_id 序列完全一致；seed 11 有 3 句选择不同。

> 这 6 句没配到是**真实的信息缺口**：测试库里没有"宠物/小孩/拆洗/记忆棉细节"的素材，
> 这正是接线上应该回落到卡片/代码背景的地方，而不是硬凑一段不相干的画面。

### 8.4 生成兜底素材（12 段）

| 片段 | 生成耗时 | 体积 | 片段 | 生成耗时 | 体积 |
|---|---|---|---|---|---|
| grid-pulse_1080x1920 | 10.1s | 1.63MB | grid-pulse_1920x1080 | 13.1s | 1.60MB |
| wave-lines_1080x1920 | 10.5s | 1.65MB | wave-lines_1920x1080 | 9.5s | 2.21MB |
| particles-drift_1080x1920 | 12.7s | 2.40MB | particles-drift_1920x1080 | 12.4s | 2.38MB |
| gradient-mesh_1080x1920 | 7.9s | 2.99MB | gradient-mesh_1920x1080 | 7.1s | 3.62MB |
| data-bars_1080x1920 | 6.9s | 0.86MB | data-bars_1920x1080 | 9.9s | 0.82MB |
| topo-rings_1080x1920 | 10.6s | 0.93MB | topo-rings_1920x1080 | 15.9s | 0.90MB |

**12 段合计 126.7s，单段 6.9~15.9s（全部 <20s 预算）**，合计 26MB；
统一 1080p（或 1920×1080）/30fps/h264/10.00s，编码 `-preset superfast -crf 25` + 轻颗粒（`noise=alls=3:allf=t`）。
联系表（12 段 × 抽帧 45% 处，带逐段耗时）：

![12 段联系表](stock-generated-sheet.png)

6 个主题的竖屏单帧：

![6 主题单帧](stock-themes.png)
二次跑自检时已存在的片段直接跳过（沿用 `_timings.json` 里上次实测耗时），整条自检 14s 内跑完。

### 8.5 远程 fetch 两条路径

```
[5a] 无 key： ok=False 条数=0
     reason=未设置 KOUBO_STOCK_KEY，跳过联网抓取（离线模式：只用本地素材 + 代码生成兜底）
[5b] mock（127.0.0.1）：
     pixabay(mock)：ok=True 下载 3 个 → pixabay_xxx.mp4 …
     自动进索引：3 条 → remote-index.json
     新素材已进索引且可被台词匹配：是（score 0.982）
     pexels(mock)： ok=True 下载 2 个
```

---

## 9. 接线建议（给 lead，visuals.py 里怎么用）

```python
from . import stock, brollgen
from .config import project_dir

# 1) 索引：用户目录 + 生成素材目录一起扫，缓存放项目目录（projects/ 已 gitignore）
idx = stock.scan([*options.get("material_dirs", []), "assets/stock/generated"],
                 cache_path=str(project_dir(pid) / "stock-index.json"))

# 2) 每句配镜（os 画幅用 plan 的宽高算；Line 对象直接传）
picks = stock.pick_for_lines(plan.lines, idx,
                             aspect=stock.aspect_of(plan.width, plan.height),
                             seed=options.get("seed", 7))

# 3) build_shots 里：pick 到的句子用素材镜，其余照旧走 bg/卡片
for ln, pick in zip(plan.lines, picks):
    if pick["item_id"]:
        item = next(i for i in idx["items"] if i["id"] == pick["item_id"])
        shots.append(Shot(item["kind"], round(ln.start + 0.12, 3),
                          round(min(ln.end + 0.5, ln.start + pick_len), 3),
                          src=item["path"],
                          params={"cutaway": True, "src_start": 0.0}))
```

几个实践建议：

- **素材镜和卡片别抢**：把 `pick_for_lines` 的结果先给卡片/文字层预算，剩下再填 B-roll；
  或对 `pick["item_id"]` 为空的句子走原来的卡片逻辑（现状就支持）。
- **想优先用户素材、生成素材只兜底**：先对用户目录建索引跑一遍 `pick_for_lines`，
  剩下的空位再对生成素材索引跑一遍（`pick_for_lines` 只看传入的 index）；也可以直接把
  `source=="generated"` 的 item 在传给 `match` 前用 `exclude` 排除。
- **没有用户素材时**：`brollgen.generate()` 一次（12 段，已有则秒回），
  把 `assets/stock/generated` 加进扫描目录即可——这些片段带 tags（数据/增长/品牌/扩散…），
  所以像"数据、增长、品牌、影响"这类台词会自动配到画面上，比纯渐变有内容得多。
- **talking 视频模式**：`pick_for_lines` 目前不知道 talking 轨的 cutaway 密度，
  建议 talking 分支里把 `max_ratio` 调到 0.25 左右再调用，避免盖住人脸。
- 时间轴对齐：`Shot.kind` 用 `item["kind"]`（image/video）即可，`render.py` 已有 Ken Burns / 裁切逻辑；
  视频素材建议 `params["src_start"]` 取 `(hash(id+line_index) % max(0, item.duration - shot_len))`，避免每次都从 0 秒开始。

---

## 10. 已知不足

1. **匹配是词面匹配**：靠 `CONTENT_LEXICON` + 2-gram + 旁车 tag，没有语义/向量检索。
   台词说"枕头塌了"能配到枕头（tag 命中），说"它让我睡得更沉"配不到（"睡"不是 2-gram 也不是词）。
   解法：补词表 / 让用户写旁车 / 以后上 embedding——都不用改索引格式。
2. **画面特征很粗**：`portrait` 是肤色像素占比（15 张测试图里 1 张误判：哑铃图被判"有人像"）；
   `texty` 只对高对比 UI/字幕明显；视频只抽 1 帧（35% 处）算色调。不要求人脸检测，但也就这个精度。
3. **没有构图/语义理解**：不知道画面里到底是"咖啡"还是"木头桌子"，只信 tags。
4. **远程抓取只按 Pixabay/Pexels 的常见响应结构解析**（`hits[].videos.medium.url`、`videos[].video_files[].link`），
   **没有对真实 API 跑过**（铁律：不向真实外部 API 发请求），只在本地 mock 上验证了链路。
   真实 key 首次使用时请先小样本验证字段，`FetchResult.reason` 会带失败原因。
5. **5 条多样性约束是硬约束**，极端情况（句子全高度相关、素材很少）会导致"明明有素材却不配"——
   宁可少配也不重复，这是有意的取舍；想放宽就调 `max_ratio / min_gap / max_uses`。
6. **贪心不是全局最优**：全局按分数占坑，个别句子可能因为前一句占了唯一素材而空着。
7. **缓存靠 mtime+size+sidecar_mtime**：改文件内容但保持 mtime/size 会被漏（正常编辑不会）；
   旁车改动已经能自动失效。
8. **生成素材耗时受机器负载影响大**：最终一轮 6.9~15.9s/段；本机同时跑别的构建时曾测到 25.7s/段。
   12 段串行（并行会把机器压垮，宁可慢），单线程 numpy 渲染，没有再压榨。
9. 音频：生成素材**没有音轨**（`-an`），需要配 BGM 走 `audio.py`。

---

## 11. 要加的 `.gitignore` 行

素材是大文件，别进库（`scripts/make_test_library.py` 和 `koubo.brollgen` 一条命令就能重建）：

```gitignore
# 素材库：大文件不入库（用 scripts/make_test_library.py / koubo.brollgen 重建）
assets/stock/**/*.mp4
assets/stock/**/*.mov
assets/stock/**/*.jpg
assets/stock/**/*.jpeg
assets/stock/**/*.png
assets/stock/**/*.webp
# 测试素材的性能基准（1000 张小图）
projects/_selftest/stock/perf/
```

当前 `assets/stock/` 体积：`test/` 5.7MB（30 个媒体文件）、`generated/` 26MB（12 段 ×0.8~3.6MB + 旁车）。
保留入库的是：旁车 `*.json`（tags 是人工/代码产出的"内容"，很小，值得进库）、
`assets/stock/generated/_timings.json`（上次实测耗时）、`docs/reports/stock-*.png`（报告配图）。

---

## 12. 复现清单（全部离线）

```bash
cd <项目根目录>

# 1) 造 30 个测试素材（约 20s）
./.venv/bin/python scripts/make_test_library.py --out assets/stock/test --force

# 2) 建索引 / 命中缓存 / 试匹配
./.venv/bin/python -m koubo.stock --scan assets/stock/test --cache projects/_selftest/stock/index.json --refresh
./.venv/bin/python -m koubo.stock --scan assets/stock/test --cache projects/_selftest/stock/index.json
./.venv/bin/python -m koubo.stock --scan assets/stock/test --match "三百个库存，拍完恢复原价"

# 3) 生成 12 段兜底素材（首次约 2 分钟，之后秒回）
./.venv/bin/python -m koubo.brollgen --out assets/stock/generated
./.venv/bin/python -m koubo.brollgen --selftest      # 顺带出联系表

# 4) 全链路自检（造素材 + 索引 + 缓存 + 1000 条基准 + 配镜 + 生成 + fetch 两条路径）
./.venv/bin/python -m koubo.stock --selftest
echo "exit=$?"       # 0
```
