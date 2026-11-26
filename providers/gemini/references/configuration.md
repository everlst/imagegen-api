# 配置 Gemini 原生图像服务（Nano Banana 2.1）

配置文件位于本技能根目录的 `config.local.toml`。脚本根据自身路径定位配置，与当前工作目录无关。

## 首次配置

1. 选择 Python 3.11+ 环境，遵循用户或项目已有的环境约定。依赖通过该解释器安装：`python -m pip install -r requirements.txt`（安装 `httpx` 与 `Pillow`）。
2. 先运行安装/更新入口并指定 `--provider gemini`。没有配置或从 OpenAI 切换过来时会创建 Gemini 版 `config.local.toml`；同路线更新时保留接口、密钥和默认参数，并自动迁移模型字段。
3. 请用户在本机编辑器填写服务地址和密钥，不要求在聊天中粘贴密钥。在 macOS / Linux 上执行 `chmod 600 config.local.toml`，限制为当前用户可读写。

配置结构如下；空字符串需要用户填写：

```toml
[api]
base_url = ""
api_key = ""

[models]
generate = "gemini-nano-banana-2.1"
edit = "gemini-nano-banana-2.1"

[defaults]
thinking_level = "high"
image_size = "4K"
aspect_ratio = "auto"
output_format = "png"
```

`base_url` 填 Gemini 原生 API 根地址。Google 官方地址为 `https://generativelanguage.googleapis.com/v1beta`；兼容中转服务按其文档填写对应的 `/v1beta`（或 `/v1`）根地址。脚本会自动追加 `/models/<model>:generateContent`，不要填完整的 `:generateContent` 端点、`/images/generations`、`/chat/completions` 或网站聊天页面。

`api_key` 填该服务颁发的密钥，通过 `x-goog-api-key` 请求头发送。不要把实际密钥放入聊天、命令行参数、技能正文或分享包。`config.local.toml` 已被 `.gitignore` 忽略。

`generate` 和 `edit` 由 `version.json` 定义，并在安装和同路线更新时同步到本地配置（当前均为 `gemini-nano-banana-2.1`）。默认思考程度 `thinking_level = "high"`（可选 `minimal`、`medium`、`high`），默认分辨率档位 `image_size = "4K"`（除非明确说明或基于当前项目背景等要求，默认使用 `4K`；可选 `1K`、`2K`、`4K`），宽高比 `aspect_ratio = "auto"`（或 14 种官方比例之一），输出格式 `output_format = "png"`（可选 `png`、`jpeg`、`webp`）。单次请求可通过 CLI 参数覆盖这些默认值。

## 安装、自动更新与路线切换

安装或手动更新时，如果用户尚未指定模型路线，Codex 会先询问用户要安装/保留/切换为 OpenAI（Image 2.6 Flare / Sunburst）还是 Gemini（Nano Banana 2.1，默认思考程度 `high`、默认分辨率 `4K`）。确认后下载仓库最新的 `skills/imagegen-api/scripts/update_skill.py`，使用已选择的 Python 3.11+ 解释器执行：

```bash
# 安装或切换为 Gemini（Nano Banana 2.1）
python /path/to/downloaded/update_skill.py install --provider gemini

# 或安装/切换为 OpenAI（Image 2.6）
python /path/to/downloaded/update_skill.py install --provider openai
```

默认复用检测到的已有安装；自定义或项目级安装须传 `--dest /absolute/path/to/imagegen-api`，该路径是技能本身的目录。如果发现多个同名安装，选择宿主实际加载的目录，避免更新了另一个副本。首次安装使用当前 Codex home 下的 `skills/imagegen-api`。

已安装新版时可主动检查更新或切换路线：

```bash
# 保持当前路线更新
python scripts/update_skill.py update

# 显式切换为另一路线
python scripts/update_skill.py update --provider openai
```

更新检查和自动更新默认启用：每次真实生成、编辑或批量任务前检查 `everlst/imagegen-api` 的 main 提交，保持当前已安装路线更新并重载，再发起图片请求。同一批量任务只在开始时检查；`check-config`、帮助和 `--dry-run` 不联网。更新接口不会收到图片服务的 API 密钥。

同路线升级会覆盖托管文件并把 `[models]` 迁移到 `version.json` 中的型号，`[api]`、`[defaults]`、文件权限、虚拟环境和用户文件保留（从 `1.2.0` 升级到 `1.2.1+` 时，若 Gemini 本地配置仍为旧默认值 `image_size = "1K"`，会一次性迁移为 `"4K"`，已手动修改的其他分辨率或后续改回的值保持不变）。跨路线切换（OpenAI 与 Gemini 互切）时会先把原有托管文件和旧 `config.local.toml` 备份到安装目录旁的 `.imagegen-api-backups/` 私有 ZIP 文件中，再替换为目标路线的技能文件与空白 `config.local.toml` 模板，保留虚拟环境和用户自建文件。切换路线后按需重新安装新路线的 `requirements.txt` 并在本机填写目标服务的 `[api]`。失败时停止并回滚，不静默使用旧版本或旧型号。

安装、更新或切换路线完成后必须执行 `check-config`，核对实际安装路径、`skill_version`、`provider`、`automatic_updates`、模型和默认参数；不能只凭“目录已存在”或 `SKILL.md` 中的文字宣称完成。接口尚未填写时说明缺少字段，继续执行可选全局偏好询问。已有配置时，用一次 `generate --dry-run` 确认最终请求 URL、模型和 `thinkingLevel`；此步骤不生成图片。

## 检查配置

以下命令从技能根目录执行，`python` 代表已选择环境的解释器：

```bash
python scripts/image_gen.py check-config
```

成功时显示 `skill_version`、`provider: "gemini"`、`automatic_updates: true`、`api_key_set: true`、地址、模型和默认参数（含 `thinking_level: "high"`、`image_size: "4K"`），退出码为 0。该命令不联网，也不显示密钥；缺少地址或密钥时以非零状态退出。

离线检查一次图片请求：

```bash
python scripts/image_gen.py generate \
  --prompt "一只陶瓷杯的产品摄影，浅灰背景，柔和侧光，无文字" \
  --aspect-ratio 1:1 --out ./outputs/cup.png --dry-run
```

实际出图时去掉 `--dry-run`。从其他目录运行时使用脚本的真实路径；可用 `--config /absolute/path/another.toml` 指定另一份配置。

## 服务接口要求

- 文本出图与参考图编辑：`POST <base_url>/models/<model>:generateContent`，JSON 请求。
- 鉴权：`x-goog-api-key: <api_key>`，`Content-Type: application/json`。
- 请求体使用 `contents[].parts`（文本 `text` 与 0～14 张参考图 `inlineData`）、`generationConfig.responseModalities: ["IMAGE"]`、`generationConfig.thinkingConfig.thinkingLevel`（`MINIMAL` / `MEDIUM` / `HIGH`，默认 `HIGH`）以及 `generationConfig.imageConfig`（`imageSize` 默认 `4K`，非 `auto` 时含 `aspectRatio`）。
- 返回标准 Gemini `candidates[].content.parts[].inlineData`（`mimeType` 与 Base64 `data`）。脚本自动跳过 `thought: true` 的中间思考部分，提取最终图片；如返回的格式与 `--output-format` 不一致，则在本地使用 Pillow 转换。
- 仅提供 OpenAI `/v1/images/*` 或 `/v1/chat/completions`、未开放 Gemini 原生 `generateContent` 的服务不足以支持本路线；如需使用 OpenAI 兼容 Images API，请切换为 `--provider openai`。
- 遇到认证、模型或参数错误时报告具体原因，不自动更换服务、模型或降低思考程度。

脚本显式传入配置的地址和密钥，不读取全局 `GEMINI_API_KEY`、`GOOGLE_API_KEY` 或 `OPENAI_API_KEY`。缺少配置时不会自动转到官方 API。

## 可选配置：全局图片默认方式

安装后配置和首次配置任务中，由 Codex 询问是否启用此选项。此选项写入全局 `AGENTS.md`，不增加 `config.local.toml` 的字段。用户只安装技能或要求生成图片，不代表同意修改全局偏好；普通图片任务不触发本步骤。

1. 定位当前 Codex home 下的 `AGENTS.md`：设置了 `CODEX_HOME` 时使用该目录，否则使用 `~/.codex/AGENTS.md`。不要从技能安装目录推断全局配置位置，也不要改写环境变量。
2. 只读检查目标文件，准备保留原有内容的最小合并方案。三条规则已有等效内容时跳过写入并告知；只有部分存在时仅准备补齐缺失内容。若与已有图片工具偏好冲突，将拟替换的具体规则一并展示，不自行删除冲突内容。
3. 展示实际目标路径和下方待添加规则，并询问：“是否将这三条图片生成偏好添加到全局 AGENTS.md，让各项目的 AI 出图和修图默认使用 imagegen-api？”提供“添加”和“跳过”选项。只有用户明确同意展示的变更后才写入；拒绝、未答复或超时均不写入，也不妨碍完成技能安装和接口配置。已有针对本次具体变更的明确同意时不重复确认。
4. 获得同意后，修改已有文件前先在本机保存备份，并遵循用户已有的备份或版本管理约定。将缺失规则合并到现有“基本偏好”部分；没有合适位置时追加该部分；文件不存在时按下方结构创建。保留无关内容、已有标题、格式和文件权限，不把个人全局配置或备份提交到本技能仓库。
5. 写入后检查差异：只包含已同意的规则，无重复条目、无无关改动。报告实际路径及备份位置；提示在新会话中读取更新后的全局规则。选择跳过后，不在后续普通出图任务中再次询问。

若 Codex home 下存在非空 `AGENTS.override.md`，它会优先于 `AGENTS.md` 被读取。展示合并方案时说明这一现状；仅写入 `AGENTS.md` 可能暂不生效，不自动修改、删除或重命名 override 文件。全局规则的读取顺序见[官方 AGENTS.md 说明](https://learn.chatgpt.com/docs/agent-configuration/agents-md)。

待添加的规则如下；标题仅在缺失时创建，三条规则保持原意和文本：

```markdown
# 全局工作约定

## 基本偏好

- 涉及 AI 图片生成或编辑时，默认使用 `imagegen-api` 技能，包括网站配图及其他技能流程中的出图、修图步骤。除非我明确指定其他方式，否则不使用内置 `image_gen` 工具或其他图片服务。
- 执行前读取并遵循 `imagegen-api` 的 `SKILL.md`，接口、模型和默认参数沿用该技能的本地配置。技能不可用、配置缺失或调用失败时，说明具体原因，不自动切换工具、服务或模型。
- 已有 SVG、矢量图标和确定性代码图形的修改，以及使用绘图库生成数据图表，不适用上述图片生成规则。
```

## 依据

Gemini Nano Banana 2.1（`gemini-nano-banana-2.1`）的 `generateContent` 请求结构、思考等级（`minimal` / `medium` / `high`）、分辨率档位（`1K` / `2K` / `4K`）、14 种宽高比及最多 14 张参考图限制依据 Google 官方文档（2026-11-27 核对）：[Gemini Nano Banana 2.1 模型说明](https://aistudio.google.com/docs/models/gemini-nano-banana-2.1)、[Nano Banana 图像生成指南](https://aistudio.google.com/docs/image-generation?generate-content=true)、[generateContent API 参考](https://aistudio.google.com/api-reference/generate-content/generate-content)。兼容服务以其实际支持为准。
