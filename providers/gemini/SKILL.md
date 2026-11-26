---
name: imagegen-api
description: "通过用户配置的 Gemini 原生 generateContent 接口使用 Nano Banana 2.1（gemini-nano-banana-2.1）生成或编辑高质量图片，支持独立的 Base URL、API Key、思考程度（默认 high）、分辨率档位（1K/2K/4K，默认 4K）、宽高比与最多 14 张参考图。用于用户要求使用自定义 Gemini 图像接口、Nano Banana 2.1 出图或修图，以及沿用该接口的图像任务。已有 SVG、矢量图标或确定性代码图形的修改不使用此技能。"
---

# ImageGen API（Gemini Nano Banana 2.1）

使用本技能自己的 `scripts/image_gen.py` 和 `config.local.toml`。不依赖系统 imagegen 技能，也不修改它。

## 安装、更新与版本检查

安装或手动更新时，如果用户尚未指明模型路线，先询问用户要安装、保留或切换为 **OpenAI**（Image 2.6 Flare / Sunburst）还是 **Gemini**（Nano Banana 2.1，默认思考程度 `high`、默认分辨率 `4K`），再使用仓库的 `scripts/update_skill.py install --provider <openai|gemini>`（已有安装也可运行 `scripts/update_skill.py update --provider <openai|gemini>`）。不要用遇到已有目录就退出的下载流程代替。已有安装须更新原目录，不创建另一个同名技能；默认路径会查找当前 Codex home 的 `skills/imagegen-api` 和 `~/.agents/skills/imagegen-api`，已知宿主加载路径时用 `--dest` 指定该目录。

`version.json` 是技能版本、当前路线与模型的唯一来源。更新脚本检查固定 GitHub 仓库 `everlst/imagegen-api` 的 main 提交，按所选路线更新托管文件。同路线更新保留已有 API 地址、密钥、默认参数及其他用户文件，仅同步 `[models]`；切换路线（如 OpenAI 与 Gemini 互切）时先备份原文件和原 `config.local.toml`，再替换为目标路线的托管文件与空白配置模板，避免跨服务复用错误地址或密钥。写入失败时自动回滚。

`image_gen.py` 在每次真实生成、编辑或批量任务前自动检查并应用当前路线的更新，成功后重载当前脚本及配置；此自动检查保持当前已安装路线，不会交互询问。更新检查失败时停止，不使用旧版本继续出图。`check-config` 和 `--dry-run` 保持离线；它们展示本地版本与路线，不宣称已检查远端。技能更新或切换路线后重新读取当前 `SKILL.md`，避免继续使用会话中缓存的旧版说明。详细命令见 [references/configuration.md](references/configuration.md)。

## 安装后配置

处理安装后配置或首次配置任务时，读取 [references/configuration.md](references/configuration.md)，执行其中的“可选配置：全局图片默认方式”：先展示实际目标路径和待合并的规则，再由 Codex 询问是否添加到全局 `AGENTS.md`，得到明确同意后才写入。已存在等效规则时无需重复添加；跳过或尚未答复时不写入。本步骤由 Codex 对话执行，不由图片脚本自动修改全局文件；普通出图和修图任务不重复询问此选项。

## 默认行为

- 首次出图、重新创作、参考图合成与局部修图：均使用随技能更新同步的 `models.generate` / `models.edit`，当前均为 `gemini-nano-banana-2.1`。
- 默认思考程度为 `thinking_level=high`（可选 `minimal / medium / high`），优先保证构图、物理一致性与文字排版质量。
- 默认分辨率档位为 `image_size=4K`（可选 `1K / 2K / 4K`）。除非用户明确说明，或基于当前项目背景、使用场景与尺寸规范需要其他分辨率（如 `1K`、`2K`），否则默认使用 `4K`，不自行降档。默认宽高比为 `aspect_ratio=auto`（不传 `aspectRatio`，由模型按提示词或参考图自动决定）。用户明确指定的参数和项目背景要求优先。
- 用户选择本技能处理图片请求时，使用已配置的 Gemini 原生 API，并遵循当前用户与宿主的授权要求。图像请求只发送到用户填写的服务地址；配置未完成时说明缺少的字段，不回退到其他服务或内置工具。

## 配置与运行

需要 Python 3.11+。遵循用户或项目指定的 Python 环境；没有约定时使用独立虚拟环境。依赖见 `requirements.txt`（`httpx` 与 `Pillow`）。下方 `python` 代表该环境的解释器，执行前从本技能所在路径定位脚本，不假定工作目录或安装目录。

默认配置位于本技能根目录的 `config.local.toml`，与当前工作目录无关。可通过 `--config /absolute/path/config.toml` 指定其他文件。连接信息显式传给 Gemini 原生 HTTP 请求的 URL 与 `x-goog-api-key` 请求头，不读取全局 `GEMINI_API_KEY`、`GOOGLE_API_KEY` 或 `OPENAI_API_KEY`。

安装脚本会在缺少配置或切换路线时从 `config.example.toml` 创建 `config.local.toml`，同路线更新则保留连接信息并迁移模型字段；随后请用户在本机填写连接信息，不要求在聊天中粘贴密钥。首次配置、路线切换或连接问题时阅读 [references/configuration.md](references/configuration.md)。检查配置时只运行 `check-config`，不展示配置文件全文。以下命令从技能根目录执行：

```bash
python scripts/image_gen.py check-config
```

该命令仅检查本地字段，显示版本、路线、地址、模型、默认参数和密钥是否存在，不联网、不验证服务可用性。普通出图请求直接调用脚本即可；真实请求会自动检查 GitHub 更新，无需另行执行 `check-config`。

## 执行流程

1. 判断是新创作还是修图，明确输出用途、分辨率档位（默认 `4K`；仅在用户明确说明或当前项目背景要求时选用 `1K` 或 `2K`）、宽高比、思考程度、准确文字、保留内容和输入图角色。
2. 使用宿主可用的图像查看工具（例如 `view_image`）检查本地参考图或待修改图片。标明每张图片是参考、编辑对象还是合成素材，并按提示词描述顺序传入（最多 14 张，官方建议最多 10 张物体参考图与 4 张角色一致性参考图）。
3. 纯文本出图用 `generate`；带参考图的新创作、风格迁移、多图合成与局部修图统一用 `edit`（通过 `--image` 传入一张或多张参考图）。
4. 按 Gemini 图像模型特性组织提示词：使用连贯的场景叙事描述主体、环境、构图、镜头光照、原样文字与约束，而不是堆砌零散关键词；局部修改使用自然语言明确说明要改动和须保留的区域。已有详细提示词只整理，不新增人物、物件、品牌或故事情节。
5. 多个不同文本出图任务可用 `generate-batch`，每个素材一个 JSONL 任务；带图的多任务分别调用 `edit`。`--n` 用于同一提示词生成多个独立变体（底层按 `n` 次独立请求执行）。
6. 查看实际输出，检查主体、文字、构图、细节和修改不变量。发现局部缺陷时，将上一步输出图作为 `--image` 输入调用 `edit` 定向修正，保留已接受的部分。
7. 将最终文件保存在用户指定位置或当前工作区。使用明确的 `--out` 或 `--out-dir`，沿用当前会话的输出目录规则；未经要求不覆盖原图。
8. 展示结果，报告实际请求的模型、思考程度、分辨率档位、宽高比、提示词和保存路径。第三方服务的底层模型由该服务决定；以实际返回图片检查质量。

## 常用调用

首次出图，默认 Nano Banana 2.1 + `thinking_level=high` + `image_size=4K`：

```bash
python scripts/image_gen.py generate \
  --prompt "一只哑光陶瓷杯的产品摄影，放在浅灰石材台面上，柔和侧光，画面无文字" \
  --aspect-ratio 1:1 --out /absolute/path/cup.png
```

修图或参考图创作，默认 Nano Banana 2.1 + `thinking_level=high` + `image_size=4K`（仅在用户明确说明或项目背景需要时用 `--image-size` 改选 `1K` 或 `2K`）：

```bash
python scripts/image_gen.py edit \
  --image /absolute/path/cup.png \
  --prompt "仅将背景替换为浅灰蓝色柔光摄影棚背景，杯子的造型、釉面纹理、光影方向和画面位置保持不变" \
  --out /absolute/path/cup-v2.png
```

命令加 `--dry-run` 可离线检查最终请求 URL 与 JSON 请求体，不联网，也不生成图片。具体参数见 `generate --help`、`edit --help` 或 `generate-batch --help`。

## 当前模型与参数

- 只使用 `version.json` 中的当前模型（当前为 `gemini-nano-banana-2.1`），更新时替换旧版模型配置，不保留旧模型选择或回退。
- 思考程度 `--thinking-level` 支持 `minimal / medium / high`，默认 `high`；请求中发送 `generationConfig.thinkingConfig.thinkingLevel`（大写枚举），并在解析响应时自动跳过 `thought: true` 的中间思考内容，仅保存最终成图。
- 分辨率档位 `--image-size` 支持 `1K / 2K / 4K`，默认 `4K`；除非用户明确说明或基于当前项目背景等要求，默认使用 `4K`（Nano Banana 2.1 不支持 `512` / `0.5K`）。
- 宽高比 `--aspect-ratio` 支持 `auto` 或以下 14 种官方比例：`1:1`、`1:4`、`1:8`、`2:3`、`3:2`、`3:4`、`4:1`、`4:3`、`4:5`、`5:4`、`8:1`、`9:16`、`16:9`、`21:9`。设为 `auto` 时不发送 `aspectRatio`。
- 输出格式 `--output-format` 支持 `png / jpeg / webp`（默认 `png`）；当服务端返回的 MIME 类型与所选格式不同时，脚本使用 Pillow 在本地转换为目标格式。
- Nano Banana 2.1 原生不支持透明背景输出，也不使用 alpha 蒙版文件；需要贴纸或抠图素材时可在提示词中要求纯白或纯色背景，局部修改直接用自然语言描述目标区域。
- 自定义服务须提供 Gemini 原生 `POST <base_url>/models/<model>:generateContent` 接口，接受 `x-goog-api-key` 鉴权并支持 `gemini-nano-banana-2.1`。服务不支持当前模型或参数时报告具体错误，不自动更换地址、模型或降低思考程度。

模型与参数依据（2026-11-27 核对）：[Gemini Nano Banana 2.1 模型说明](https://aistudio.google.com/docs/models/gemini-nano-banana-2.1)、[Nano Banana 图像生成指南](https://aistudio.google.com/docs/image-generation?generate-content=true)、[generateContent API 参考](https://aistudio.google.com/api-reference/generate-content/generate-content)。
