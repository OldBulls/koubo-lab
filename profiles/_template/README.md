# 画像模板（复制这个目录，改名就是你的账号）

`profile.json` 是**唯一**要改的文件。复制：

```bash
cp -r profiles/_template profiles/我的账号
# 然后编辑 profiles/我的账号/profile.json，把 name 改成「我的账号」
```

## 六个维度

| 字段 | 写什么 | 会被谁用 |
|---|---|---|
| `name` | 账号名（≤24 字，列表/日志里显示） | `list_profiles` / `summarize` |
| `positioning` | 一句话定位：给谁、解决什么、凭什么看你 | 注入 LLM prompt |
| `audience` | `who` 受众是谁 / `pain` 卡在哪 / `want` 想拿走什么 | 标题公式、prompt |
| `voice` | `persona` 人设 / `tone` 语气 / `banned_words` **绝不说哪些词** | prompt + 文案过滤器 |
| `platforms` | `primary` 主发平台 / `extra` 附带平台 / `aspect_pref` 画幅偏好 | 选平台、渲染画幅 |
| `style` | `style_key` 视觉风格 / `card_bias` 偏爱卡片 / `bgm_mood` / `shot_pace` | 视觉 + 节奏 |
| `guardrails` | 红线清单（不做绝对化承诺…） | 生成后过滤 |
| `title_formula` | 标题公式，`{痛点}` `{数字}` 这类占位符 | 标题生成 |
| `tags` | 常用标签（垂类词，不要泛词） | 标签生成 |
| `memory` | `worked` / `failed` / `updated_at`，由 `remember()` 回写 | 下一轮 prompt |

## 可用的枚举值（写错会被 `validate` 拦下）

- `platforms.primary` / `extra`：`douyin` `shipinhao` `xiaohongshu` `bilibili` `kuaishou` `youtube`
- `platforms.aspect_pref`：`9:16` `16:9` `3:4` `1:1`
- `style.style_key`：`knowledge` `story` `sales` `news` `minimal`
- `style.bgm_mood`：`calm` `tech` `upbeat` `emotional`
- `style.card_bias`：必须是真实卡片名，跑
  `./.venv/bin/python -c "from koubo.profile import card_templates; print(card_templates())"` 看全集

## 继承（extends）

想基于已有画像改，不用复制全量字段：

```json
{
  "extends": "_template",
  "name": "我的账号",
  "voice": {"banned_words": ["-干货满满", "充值"]}
}
```

- 对象递归合并，子覆盖父；
- 列表**追加去重**；
- 列表项写 `"-值"` 表示**从父画像里删掉这个值**（例：`"-shipinhao"`）；
- `banned_words` 这类列表永远只增不减会导致子画像改不动语气，所以删除语法是必须的。

## 校验

```bash
./.venv/bin/python -m koubo.profile --validate 我的账号
./.venv/bin/python -m koubo.profile --show 我的账号      # 摘要 + 校验
```
