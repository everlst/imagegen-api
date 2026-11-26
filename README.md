# ImageGen API

通过独立配置的图像 API 生成和编辑图片的 Codex 技能，安装或手动更新时可在 **OpenAI** 与 **Gemini** 两条模型路线间自动适配或切换。

- **OpenAI 路线**（保持原有 OpenAI 兼容 Images API 方案）：当前首次出图使用 `gpt-image-2.6-flare`，修图使用 `gpt-image-2.6-sunburst`，默认 `quality=max`、`size=auto`，支持参考图、蒙版编辑、透明背景与 JSONL 批量生成。
- **Gemini 路线**（新增 Gemini 原生 `generateContent` 方案）：当前使用 Nano Banana 2.1（`gemini-nano-banana-2.1`），默认思考程度 `thinking_level=high`（可选 `minimal / medium / high`），默认分辨率 `image_size=4K`（除非明确说明或基于当前项目背景等要求，默认使用 `4K`；可选 `1K / 2K / 4K`），支持 14 种官方宽高比、最多 14 张参考图与 JSONL 批量生成。
- 安装或手动更新时由 Codex 询问所需模型路线，并自动将技能文件、配置模板与脚本适配或替换为对应路线；同路线更新保留 API 地址、密钥和默认参数并同步最新模型，切换路线时先备份原文件和配置再替换为新路线模板。
- 每次实际出图前按当前已安装路线自动检查 GitHub 更新并迁移模型配置，不交互中断。
- Base URL 和 API Key 保存在本机 `config.local.toml` 中，不读取全局 `OPENAI_API_KEY`、`GEMINI_API_KEY` 或 `GOOGLE_API_KEY`；调用失败时不切换服务、路线或回退到旧模型。

需要 Python 3.11+，以及可访问所选路线接口的账号或兼容服务。实际生成与编辑使用配置服务的额度。

## 安装或更新到 Codex

在 Codex 中发送：

```text
请从 https://github.com/everlst/imagegen-api 安装或更新 imagegen-api。先读取仓库最新 README；如果我尚未指定模型路线，先询问我要安装或切换为 OpenAI（Image 2.6 Flare / Sunburst）还是 Gemini（Nano Banana 2.1，默认思考程度 high、默认分辨率 4K）。确认后下载并运行最新 skills/imagegen-api/scripts/update_skill.py，按我的选择传 --provider openai 或 --provider gemini 执行 install 命令。同路线更新保留 API 地址、密钥和输出参数并同步最新模型；切换路线时先备份原文件和配置，再替换为目标路线的技能文件与配置模板，并默认启用出图前自动更新。完成后读取更新后的 SKILL.md 和 references/configuration.md，按需安装对应路线的 requirements.txt，运行 check-config 核对技能版本、模型路线和实际模型，再询问我是否将图片生成偏好添加到全局 AGENTS.md；明确同意后再写入。
```

这条指令同时适用于首次安装、同路线升级和跨路线切换（OpenAI 与 Gemini 互切）。安装器会复用当前 Codex home 的 `skills/imagegen-api` 或 `~/.agents/skills/imagegen-api` 中的已有安装。自定义目录、项目级安装或多个副本时，使用 `--dest` 指向 Codex 实际加载的技能目录。

也可下载本仓库，在仓库根目录执行（Python 3.11+）：

```bash
# 安装或切换为 OpenAI 路线（Image 2.6 Flare / Sunburst）
python skills/imagegen-api/scripts/update_skill.py install --provider openai

# 安装或切换为 Gemini 路线（Nano Banana 2.1，默认思考程度 high、默认分辨率 4K）
python skills/imagegen-api/scripts/update_skill.py install --provider gemini
```

更新脚本只依赖 Python 标准库，会从 GitHub 下载最新提交；不会因安装目录已存在而跳过。旧版本没有更新脚本时，先下载最新仓库或由 Codex 执行上方安装指令，不能继续运行旧版安装语句。

Codex 会自动发现技能；未显示时重启 Codex。参考[官方技能安装说明](https://learn.chatgpt.com/docs/build-skills)。

### 可选：设为全局图片默认方式

使用上面的安装提示词时，Codex 会在安装后展示待添加的三条规则和全局 `AGENTS.md` 的实际路径，再询问是否添加。选择添加后，AI 出图与修图会默认使用 `imagegen-api`，包括网站配图和其他技能中的图片任务；已有 SVG、矢量图标、确定性代码图形的修改，以及绘图库数据图表不受此规则影响。

Codex 仅在明确同意后备份并合并规则，保留原有内容，避免重复添加。选择跳过或没有答复时不修改全局配置，仍可通过 `$imagegen-api` 使用技能。具体规则见[全局偏好配置](skills/imagegen-api/references/configuration.md#可选配置全局图片默认方式)。

## 配置

进入已安装的 `imagegen-api` 文件夹，使用现有项目环境，或创建独立的虚拟环境。以下为 macOS / Linux 示例：

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
chmod 600 config.local.toml
```

Windows 可使用 `python -m venv .venv` 创建环境，通过 `.venv\Scripts\Activate.ps1` 激活。安装脚本已在缺少配置时创建空白 `config.local.toml`。

用本机编辑器打开 `config.local.toml`，填写 `[api]` 的 `base_url` 和 `api_key`：

- OpenAI 路线：官方地址为 `https://api.openai.com/v1`；兼容服务填写其 Images API 根地址及密钥。依赖见安装目录的 `requirements.txt`（`openai`、`Pillow`）。
- Gemini 路线：官方地址为 `https://generativelanguage.googleapis.com/v1beta`；兼容服务填写其 Gemini 原生 API 根地址及密钥（通过 `x-goog-api-key` 鉴权）。依赖见安装目录的 `requirements.txt`（`httpx`、`Pillow`）。

```bash
python scripts/image_gen.py check-config
```

此命令只检查本地字段，并显示模型路线、模型和密钥是否已配置，不联网。详细设置见各路线配置说明：[OpenAI 配置说明](skills/imagegen-api/references/configuration.md)、[Gemini 配置说明](providers/gemini/references/configuration.md)。

## 自动更新

当前技能版本与两条模型路线由 [version.json](skills/imagegen-api/version.json) 管理。每次真实生成、编辑或批量任务开始前，脚本检查本仓库 main 的最新提交；有更新时先备份，按当前已安装路线更新技能和本地模型配置，再执行图片请求。`check-config` 和 `--dry-run` 保持离线。主动更新或切换路线可从已安装技能目录执行：

```bash
# 保持当前路线更新
python scripts/update_skill.py update
python scripts/image_gen.py check-config

# 显式切换为另一路线（openai 或 gemini）
python scripts/update_skill.py update --provider gemini
python -m pip install -r requirements.txt
python scripts/image_gen.py check-config
```

同路线更新保留 API 地址、密钥、默认参数、虚拟环境和用户文件，仅将 `[models]` 同步为仓库当前版本。跨路线切换时先将原有托管文件和旧 `config.local.toml` 备份到安装目录旁的 `.imagegen-api-backups/`（只保留在本机），再替换为目标路线的技能文件与空白 `config.local.toml` 模板，避免跨服务误用密钥或参数。更新检查失败会停止，不继续调用旧型号。

## 使用

在 Codex 中直接提出图片任务：

```text
$imagegen-api 生成一张 2048×2048 的陶瓷杯产品照片，浅灰背景，柔和侧光，无文字。
```

```text
$imagegen-api 修改这张图片：仅将背景改成浅蓝色，保留杯子的造型、纹理和位置。
```

也可以从技能根目录使用命令行：

```bash
# OpenAI 路线
python scripts/image_gen.py generate \
  --prompt "一只陶瓷杯的产品摄影，柔和侧光，无文字" \
  --size 2048x2048 --out ./outputs/cup.png

python scripts/image_gen.py edit \
  --image ./outputs/cup.png \
  --prompt "仅将背景改为浅灰色，杯子造型、纹理和位置保持不变" \
  --out ./outputs/cup-v2.png

# Gemini 路线（Nano Banana 2.1，默认 thinking_level=high、image_size=4K）
python scripts/image_gen.py generate \
  --prompt "一只陶瓷杯的产品摄影，柔和侧光，无文字" \
  --aspect-ratio 1:1 --out ./outputs/cup.png

python scripts/image_gen.py edit \
  --image ./outputs/cup.png \
  --prompt "仅将背景改为浅灰色，杯子造型、纹理和位置保持不变" \
  --out ./outputs/cup-v2.png
```

添加 `--dry-run` 可离线检查请求参数。配置文件默认相对于脚本定位，也可用 `--config /path/to/config.toml` 指定；无需在技能目录运行脚本。运行 `generate --help`、`edit --help` 或 `generate-batch --help` 查看参数。

## 模型与输出

- OpenAI 路线只使用当前发布版本的 Flare（`gpt-image-2.6-flare`）与 Sunburst（`gpt-image-2.6-sunburst`），`--model` 可在这两个当前型号之间选择；`complexity` 沿用官方默认 `high`，当前脚本没有接入 SVG、GIF 或 `markup` 参数。
- Gemini 路线只使用当前发布版本的 Nano Banana 2.1（`gemini-nano-banana-2.1`），默认 `thinking_level=high`（可选 `minimal / medium / high`）、`image_size=4K`（除非明确说明或基于当前项目背景等要求，默认使用 `4K`；可选 `1K / 2K / 4K`）、`aspect_ratio=auto`（支持 14 种官方比例）与最多 14 张参考图；原生不支持透明背景与 alpha 蒙版文件。

仓库只提供空白配置模板。每位使用者应自行配置密钥；`config.local.toml`、虚拟环境和生成输出均不纳入版本管理。

模型参数参考[OpenAI 图像提示与迁移指南](https://developers.openai.com/api/docs/guides/image-prompting)、[Gemini Nano Banana 2.1 模型说明](https://aistudio.google.com/docs/models/gemini-nano-banana-2.1)与[Nano Banana 图像生成指南](https://aistudio.google.com/docs/image-generation?generate-content=true)。
