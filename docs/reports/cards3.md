# 卡片 v3 · 会动、跟着语音走的中间态（active / partial / render_frames）

> 路线：**不引入 Remotion / 视频模型 / 新依赖**，只用「同一张卡渲多帧 PNG → ffmpeg 按时间切帧叠加」。
> 改动文件：`koubo/cards.py`、`assets/cards/cards.css`、`assets/cards/cards.js`、
> `assets/cards/templates/{steps,flow,bullets,timeline,proscons,metric}.html`、本报告。
> 没动 `config.py` / `models.py` / 其他模块；没 pip install；没 git commit。

---

## 1. 交付的三个接口

### 1.1 `data.active`（逐条点亮）

支持模板：`steps` / `flow` / `bullets` / `timeline` / `proscons`。

```python
render_card("steps", {"items": [...], "active": 2}, width=880, style_key="knowledge", out_path="a.png")
```

- 类型 `int`，0-based；`-1`（默认）＝ 全部正常，**输出与加这个参数之前逐像素一致**。
- `proscons` 的编号顺序：**先左栏（不值）后右栏（值）**，即 `active=0..n_left-1` 在左栏，
  `active=n_left..` 在右栏。口播按"先把缺点讲完再讲优点"念，调用方按这个扁平下标算时间点即可。
- 兜底（自检里 7/7 真跑过）：

| 输入 | 行为 |
|---|---|
| 缺失 / `None` / `-1` | 不点亮（最终态） |
| `-3` 等负数 | 不点亮 |
| `"不是数字"` / `NaN` | 不点亮 + 一条告警 |
| `2.7` | `floor` → `2`（方便直接喂时间轴算出来的浮点） |
| `99`（越界） | 夹到末条 `n-1` + 一条告警（讲完了就停在最后一条，不会渲出"全灭"的卡） |

### 1.2 `data.partial`（数字滚动 / count-up）

支持模板：`stat` / `metric`。

```python
render_card("metric", {"value": "1,284.6", "unit": "万次", "label": "...", "partial": 0.5},
            width=880, style_key="knowledge", out_path="mid.png")   # 屏幕上是 642.3
```

- 类型 `float`，`[0,1]`；`1`（默认）＝ 最终值，**输出与加这个参数之前逐字节一致**（自检有 md5 比对）。
- 取整规则：整数按 `round(target × partial)`；原值有小数就保留同样的小数位；
  千分位风格跟着走（`1,284.6` → `642.3` → `321.1`）；符号位（`-`）保留；
  单位/百分号是独立元素，**位置不变**。
- 兜底：`2` → 夹到 1；`-0.5` → 夹到 0；脏值/`NaN` → 按 1。

### 1.3 `render_frames()`（多帧渲染，lead 直接调）

```python
def render_frames(template: str, data: dict, *, width: int = DEFAULT_WIDTH,
                  style_key: str = "knowledge", out_dir: str,
                  variants: list[dict], prefix: str = "") -> list[str]
```

- `variants` 里每个 dict **浅合并**到 `data` 后渲一张，返回按顺序排好的 PNG 路径列表，
  文件名 `<out_dir>/<prefix><idx:03d>.png`（`idx` 从 `000` 起）。
- **所有帧尺寸完全一致**：先按每帧渲"原始画布"，取所有帧 alpha 内容框的**并集**当统一裁切框，
  再共用同一个缩放比例缩到 `width`。返回前断言；不一致直接 `RuntimeError` 并把每帧尺寸打出来。
- **复用同一个常驻 Chrome**（`_render_one_backend` 的线程内 warm CDP 后端），不逐帧重启浏览器。
- 每帧元信息（尺寸/耗时/裁切框/几何探针）可从 `koubo.cards.last_frames_meta()` 取，`geom_of(meta)`
  解析成 dict（自检用它量"点亮的是哪一行""数字槽漂没漂"）。

实测（`/tmp/ffmpeg_test.py`，1080×1920 底片 + 4 帧 steps）：

```
frames: step-000.png … step-003.png    sizes: (880, 556) ×4
ffmpeg -framerate 2 -i frames/step-%03d.png + overlay → 1080x1920 / 60 帧 / 2.0s ✓
```

给合成层的建议用法（卡出现 2 秒、每 0.5 秒点亮一条）：

```bash
# 1) 出帧
python - <<'PY'
from koubo.cards import render_frames
render_frames("steps", data, width=880, style_key="knowledge",
              out_dir="frames/steps/", variants=[{"active": i} for i in range(4)], prefix="s")
PY
# 2) 按 speech 时间戳把 active 换成帧号，再用 png 序列（-framerate 2）叠到成片上
ffmpeg -i base.mp4 -framerate 2 -i frames/steps/s-%03d.png \
       -filter_complex "[1:v]scale=940:-2[c];[0:v][c]overlay=(W-w)/2:(H-h)/2:enable='between(t,12,14)'" out.mp4
```

（`active` 与 `partial` 都是"一帧一个参数"，所以调用方只需要把 [词级时间戳] 映射成
`floor(t / 每条停留时长)` 或 `(t - t_start) / 时长`。）

---

## 2. active 的视觉规则（三态）

| 状态 | 规则（四种材质通用） |
|---|---|
| **当前条**（`is-on`） | 序号/圆点/时刻＝强调色实心 + 光晕；整行不透明度 1.0；行后加**高亮背景条**（`color-mix(in srgb, var(--accent) 22%, transparent)` 水洗 + 1px 强调描边）；整行轻微位移（steps/bullets/timeline/proscons 左移 6–8px，flow 竖排左移 8px、横排上移 6px） |
| **已过**（`is-past`） | 整行 `opacity: .78`；序号＝**强调色描边**（steps 空心圆、bullets 空心菱形、flow 空心方块、timeline 实心点去光晕、proscons 强调短横线） |
| **未到**（`is-todo`） | 整行 `opacity: .42`；序号/圆点/时刻变灰（`--text-3` / `--line`）；flow 箭头 opacity .22、steps 连接线 .45、proscons 短横线 .35 |

**布局零位移**（多帧叠加不抖的硬保证）：

- 只改 `color / opacity / transform / background / box-shadow / 伪元素`；
  **不改 font-weight、不改 padding/margin、不改字号**（这三样会改行宽行高 → 多帧尺寸不一致）。
- 高亮条是绝对定位伪元素，`z-index:-1`，不参与布局；位移走 `transform`，不参与布局。
- 自检用 `cards.js` 的几何探针（`offsetLeft/offsetTop`，**不含 transform**）逐帧比对：
  6 组用例的 `x/y/w/h` 最大差 **0.00px**。

四种材质都验过（`/tmp/koubo-theme/sheet.png`，glass/paper/neon/bold × steps/bullets/timeline/proscons/flow/metric/stat）：
bold 大字报里"当前条"用 ink 实心 + 水洗条，paper 用深墨 + 浅色水洗，neon 用强调色光晕，glass 用强调色实心圆 —— 都能一眼看出"讲到哪了"。

---

## 3. partial 的视觉规则（数字槽不跳）

结构（只在 `partial < 1` 时才出现，`partial = 1` 时连 DOM 都不多一个节点）：

```html
<span class="num"><span class="cu-slot">
  <span class="cu-ghost" aria-hidden="true">1,284.6</span>   <!-- 最终值：只占位，visibility:hidden -->
  <span class="cu-live">642.3</span>                        <!-- 中间值：绝对定位 + text-align:center -->
</span></span>
```

- **`.cu-ghost` 用最终值撑住槽宽**，且仍参与布局与字号自适应 → 单位、label、note、
  以及"数字占卡片 62% 宽"的自适应字号，全部按**最终值**算，任何 `partial` 下都不动。
- **`.cu-live` 在槽内居中** → 数字自己的文本框中心恒在槽心（播放时不会左右跳）。
- 数字本身：`.stat-value / .m-value` 本来就带 `font-variant-numeric: tabular-nums`，
  加上固定槽宽，槽位对"位数变少"完全免疫。
- glass / neon 的数字原本是 `background-clip: text`（父级 `color: transparent`），
  绝对定位的子元素吃不到那份裁切会把字画成**透明**——已在 `.cu-live` 上显式
  `color: var(--stat-color)` 兜住（自检第一次跑就踩到这个坑，截图里数字是空的）。

---

## 4. 自检（真跑，`./.venv/bin/python -m koubo.cards --selftest`）

```
✅ 自检全部通过：尺寸/透明/留边(≥40px)/对比度/无溢出/耗时 均达标
timing: 80 张 · 平均 1.18s / p50 1.01s / 最慢 5.50s · 总 234.89s · 冷启动 6.00s · 机器负载 57.5
动效帧: 41 帧 · 最快 0.43s / p50 0.50s / 最慢 0.71s（同一个自检跑到这一节时 Chrome 已经热了）
failures: []
```

（这台机器是多会话共用的，负载在 22–57 之间跳：同一份自检前后跑过 4 次，单张 p50 在 0.72–1.01s 之间波动，
动效帧 p50 0.50–0.90s；「耗时」类断言在负载 >12 时会自动放宽并记一条提示，不会误判。）

原有 20×4 + 压力 + 边界 + 宽度扫描 + 联系表全部照旧通过；新增 3 组检查：

### 4.1 active 帧（6 组，31 帧）

| 用例 | 条数 | 帧 | 尺寸 | 非透明 bbox 中心漂移 | 行布局位移 | 当前行 vs 相邻行 亮度差 |
|---|---|---|---|---|---|---|
| steps | 4 | 5 | 880×556 | 0.00px | 0.00px | +59.7 / +47.7 / +54.2 / +40.1 |
| flow（竖排） | 4 | 5 | 880×707 | 0.00px | 0.00px | +49.3 / +42.3 / +35.5 / +36.1 |
| bullets | 4 | 5 | 880×508 | 0.00px | 0.00px | +50.2 / +50.0 / +45.5 / +47.6 |
| timeline | 4 | 5 | 880×513 | 0.00px | 0.00px | +57.7 / +51.1 / +58.4 / +37.0 |
| proscons | 6 | 7 | 880×469 | 0.00px | 0.00px | +49.1 / +48.8 / +62.8 / +40.6 / +59.2 / +35.6 |
| flow（横排，加测） | 3 | 4 | 880×415 | 0.00px | 0.00px | +51.8 / +46.4 / +35.3 |

断言阈值：尺寸完全一致、bbox x 中心差 < 2px、布局位移 ≤ 0.5px、亮度差 ≥ 12（**最小实测 35.3**，全部为正 = 点亮方向没错）。

### 4.2 partial 帧（stat / metric，各 5 帧：0 / .25 / .5 / .75 / 1）

| 用例 | 尺寸 | 数字槽位移 | 数字文本框中心漂移 | 墨迹 bbox 中心漂移 | 墨迹溢出槽位 | partial=1 与不带参数 |
|---|---|---|---|---|---|---|
| stat | 880×422 | 0.00px | [0.0, 0.0, 0.0]px | [4.5, 1.0, 1.0]px | 0.01px | **逐字节一致 ✓** |
| metric | 880×491 | 0.00px | [0.0]px | [15.0]px | 0.14px | **逐字节一致 ✓** |

滚动数列（保留小数位/千分位风格）：

```
stat   0.0 0% 0  →  0.8 22% 2  →  1.6 44% 4  →  2.4 65% 7  →  3.2 87% 9
metric 0.0       →  321.1      →  642.3      →  963.4      →  1,284.6
```

> **关于"墨迹 bbox 中心漂移"**：字形侧边距天生不同（"1" 的墨比 "0" 窄一半），换数字必然有
> 几 px 差异，**这不是布局漂移**——数字槽/文本框中心是 0.00px。所以自检里：
> 「文本框中心 < 2px」是硬断言（播放时肉眼会看到"左右跳"的就是它），
> 「墨迹 bbox 中心 < 20px」当**回归闸门**（真把槽位改成左对齐或挪位，这个数会直接飙到 100px+）。

### 4.3 兜底（7/7 通过）

`active-99 ✓  active-x ✓  active-none ✓  active-neg ✓  partial-2 ✓  partial-x ✓  partial-neg ✓`
（每一项都是"渲出来 + md5 必须等于期望帧"：`active=99` 等于末条帧，脏值等于最终态帧。）

### 4.4 动画条带（人眼检查"像不像动画"）

- `projects/_selftest/cards/_anim-steps.png` — 2040×1614，6 行（steps / flow 竖 / bullets / timeline / proscons / flow 横），
  每行 `active=-1, 0, 1, …` 从左到右，能直接看出高亮条一行一行往下走。
- `projects/_selftest/cards/_anim-count.png` — 1472×609，stat / metric 两行 × `partial=0/.25/.5/.75/1`，
  能直接看出数字从 0.0 滚到 3.2 / 1,284.6，而单位、label、note 一动不动。
- 单帧 PNG 全在 `projects/_selftest/cards/anim/`（含 `stat-nopartial.png` / `metric-nopartial.png` 两个比对基准）。

### 4.5 最终态没变的证据

改动前把整套产物快照到 `/tmp/koubo-baseline`，改动后逐字节比对：

```
同名产物 214：逐字节一致 213，不一致 1（_contact2.png）
_contact2.png 差异：x ∈ [133,170] 一条窄列（= 缩略图左上角的"耗时注解"数字），
             约 0.04% 的像素（每次跑都不一样，因为写进去的是当次的耗时秒数）
```

即：**20 模板 × 4 材质的卡片本体、压力/边界/扫描图、叠加演示全部逐字节不变**；
联系表里唯一变化的只有那列机器负载相关的耗时数字（这张表每次跑都会变，与改动无关）。
`partial=1` / `active=-1` 的新帧也与 `render_card` 输出逐字节相同（见 4.2 与 4.1）。

---

## 5. 已知不足 / 没做的

1. **中文数字不能滚**：`metric` 的 `value="二十分钟"` 之类拆不出阿拉伯数字，`partial` 原样返回（没有中间态）。
   要滚就把数字写成 `20`。
2. **只有 7 个模板有中间态**（5 个 active + 2 个 partial）。其余 13 个模板仍然只能靠外部
   fade / rise / wipe（`animation_flags()` 已给建议）。词级"跟着字幕逐字亮"没做（那是字幕层的活）。
3. **per-frame 耗时**：实测 41 帧 p50 0.50s / 最慢 0.71s（负载 57.5 的那次）；另一次高负载刚跑完并行段时
   最慢到 1.22s。帧成本 ≈ 单张卡片成本，**热 Chrome 下稳定 < 1s，冷启动第一帧 1.5–3s**（含 26MB 字体解析）。
   `render_frames` 目前是顺序渲染（复用同一个 Chrome 会话），没做多线程/多浏览器并发。
4. **墨迹 bbox 中心不是 0**：见 4.2 的说明，字形侧边距导致；文本框/槽位是 0.00px。
5. **glass / neon 的中间态数字是实色**（`--stat-color`），最终帧是 `background-clip:text` 的
   白→强调渐变。所以滚动过程中的最后一帧才会"变成渐变"，中间几帧颜色略有差异（可读性优先）。
6. **高亮条宽度**：为了压过"已过态 .78"的亮度基准，水洗用了 22% 强调色；bold 满幅实底上看起来偏"厚"，
   如果觉得吵可以把 22% 调低（最后一条的「当前 vs 已过」亮度差余量会同步变薄，阈值是 12）。
7. **裁切框是并集**：`render_frames` 用所有帧 alpha 框的并集；如果某一帧真的比别的帧更宽/更高，
   整组会按最大框缩放（`active/partial` 按设计不会触发，但外部传别的 variants 时要留意）。
8. **动画条带只是 PNG**，不是 GIF/MP4（仓库里没引入 GIF 编码路径，且 PIL 存 GIF 会抖色）；
   真要"看视频"请按 1.3 的命令用 ffmpeg 叠。
9. **`docs/CONTRACTS.md` 没改**（lead 的文件）。建议补进 cards 一节的契约增量：

```python
def render_frames(template: str, data: dict, *, width: int, style_key: str,
                  out_dir: str, variants: list[dict], prefix: str = "") -> list[str]
# data.active: int   # steps/flow/bullets/timeline/proscons，-1=不点亮（默认），越界夹到末条
# data.partial: float # stat/metric，1=最终值（默认），<1=滚到中间值；数字槽/单位/label/note 位置不变
```

---

## 6. 复现命令

```bash
cd <项目根目录>

# 全套自检（含 v3 动效中间态 + 条带）
./.venv/bin/python -m koubo.cards --selftest

# 单张中间态
./.venv/bin/python -m koubo.cards --render steps --width 880 \
  --data '{"items":["写稿","配音","字幕","出片"],"active":1}' --out /tmp/steps-live.png

# 多帧
./.venv/bin/python - <<'PY'
from koubo.cards import render_frames, last_frames_meta
ps = render_frames("steps", {"items": ["写稿", "配音", "字幕", "出片"]}, width=880,
                   style_key="knowledge", out_dir="/tmp/frames", prefix="s",
                   variants=[{"active": i} for i in range(4)])
print(ps, [m["size"] for m in last_frames_meta()])
PY
```
