# Local ComfyUI Image Generation Skill

Agent skill (`SKILL.md`) and zero-dependency Python 3 CLI (`scripts/comfy_queue.py`) that launches local ComfyUI, submits local workflows to its FIFO queue, waits locally, and writes PNG outputs with zero cloud image tokens.

## Features and Safety Guardrails

- **Pure Python 3 Standard Library**: `scripts/comfy_queue.py` runs with zero third-party pip packages.
- **Loopback-Only by Default**: Targets `http://127.0.0.1:8188` and refuses non-loopback hosts unless `--allow-remote` is passed.
- **Blocks Cloud Partner Nodes**: Rejects workflows containing paid/cloud node class patterns (`openai`, `gemini`, `ideogram`, `recraft`, `bfl`, `kling`, `veo`, `bytedance`, `seedream`, `minimax`, `luma`, `runway`, `pika`, `comfyapi`, `partner`, `cloud`).
- **VRAM Safety Caps**: Enforces a `2048px` width/height limit and `batch_size` `1`–`4` unless `--force-size` is passed, auto-frees cached models when free VRAM drops below `1.5 GB`, and provides an explicit `free-vram` command.
- **Multi-Agent Safe Queueing**: Supports non-blocking `enqueue --no-wait`, `status`, `wait`, `cancel`, `--front`, and `batch` mode (groups jobs by model by default to avoid VRAM reloads; pass `--preserve-order` to keep input order).
- **Custom Workflows**: Pass any ComfyUI API-format graph with `--workflow <path.json>` and override inputs with repeatable `--set node_id.field=value` flags.

## Bundled Workflow Profiles

| Flag | Workflow File | Models & Settings | Notes |
| :--- | :--- | :--- | :--- |
| `--model qwen` (default) | `resources/qwen_image_2_1_turbo.json` | `qwen_image_2.1_turbo_int8_convrot.safetensors`, `qwen3vl_8b_int8_convrot.safetensors`, `qwen_image_2.1_vae_bf16.safetensors`, `QwenImage21Cache`, `euler`, `cfg=1.0`, 8-step `ManualSigmas` | Supports `--transparent` for RGBA outputs |
| `--model zimage` | `resources/z_image_turbo.json` | `z_image_turbo_bf16.safetensors` (`fp8_e4m3fn`), `qwen_3_4b.safetensors` (`lumina2`), `ae.safetensors`, `ModelSamplingAuraFlow` (`shift=3.0`), `res_multistep`, `simple`, `cfg=1.0`, 8 steps | Fast photographic scenes and concept art |

## Subcommands

| Subcommand | Purpose |
| :--- | :--- |
| `up` | Check `http://127.0.0.1:8188`, start local ComfyUI if down, and print GPU, queue, and model status |
| `generate` | Auto-start ComfyUI, queue one job, wait locally, and save output PNG files |
| `enqueue` | Alias of `generate`; use with `--no-wait` to return `prompt_id` immediately |
| `batch` | Queue a JSON array of jobs (`--jobs-file` or `--jobs-json`) and wait or return with `--no-wait` |
| `queue` | Show running and pending jobs in the ComfyUI queue |
| `status` | Check non-blocking state of one or more `--prompt-id` values |
| `wait` | Wait for queued `--prompt-id` values and copy finished PNG files to `--out` or `--out-dir` |
| `cancel` | Cancel pending `--prompt-id` entries, clear queue (`--clear`), or interrupt current run (`--interrupt`) |
| `free-vram` | Call ComfyUI `/free` to unload cached models and release GPU VRAM |
| `stop` | Stop a `comfy-cli` managed local ComfyUI server |

## Quick Start

```powershell
# 1. Start or check local ComfyUI
python scripts/comfy_queue.py up

# 2. Generate a single image (add --transparent for RGBA with qwen)
python scripts/comfy_queue.py generate `
  --prompt "Isometric brass compass icon on a clean studio backdrop, sharp focus" `
  --model qwen `
  --width 1024 --height 1024 `
  --out ".\compass.png"

# 3. Queue non-blocking and collect later
python scripts/comfy_queue.py enqueue --prompt "Minimalist dark hero graphic" --no-wait
python scripts/comfy_queue.py wait --prompt-id "<prompt_id>" --out ".\hero.png"

# 4. Run a batch job list
python scripts/comfy_queue.py batch --jobs-file ".\jobs.json" --out-dir ".\assets"
```

## Environment Variables

| Variable | Default | Description |
| :--- | :--- | :--- |
| `COMFY_LOCAL_URL` | `http://127.0.0.1:8188` | Base URL for the local ComfyUI server |
| `COMFY_BIN` | Auto-discovered | Explicit path to `comfy.exe` |
| `COMFY_WORKSPACE` | Auto-discovered | Local ComfyUI checkout directory for direct Python fallback launch |
| `COMFY_EXTRA_ARGS` | Empty | Extra CLI arguments forwarded when auto-launching ComfyUI |

## Repository Contents

- `SKILL.md` — Agent skill instructions, token rules, and model summary
- `scripts/comfy_queue.py` — Local ComfyUI launcher, workflow validator, and queue CLI
- `references/queue_and_workflows.md` — Subcommand reference, batch JSON schema, and custom workflow override examples
- `resources/qwen_image_2_1_turbo.json` — Bundled Qwen Image 2.1 Turbo Int8 API workflow
- `resources/z_image_turbo.json` — Bundled Z-Image-Turbo API workflow
