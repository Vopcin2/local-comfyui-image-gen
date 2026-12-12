---
name: local-comfyui-image-gen
description: >-
  Starts local ComfyUI, loads a local workflow, and queues image generation on
  the local GPU with zero cloud image tokens. Use this skill when an agent or
  user asks to generate images, icons, sprites, backgrounds, mockups, or batch
  visual assets locally instead of cloud generators or paid partner APIs.
---

# Local ComfyUI Image Generation

Use this skill to move image generation from cloud APIs to local GPU compute.
One script command starts ComfyUI if needed, submits workflow JSON to the local queue, waits locally, and saves output files.

## Cost and Token Rules

1. Run [comfy_queue.py](./scripts/comfy_queue.py) instead of cloud image tools (`image-generator`, `gemini-api` image calls, or `comfy-mcp` `partner_generate`).
2. Never edit or paste full workflow JSON into context. Pass short CLI flags or a compact JSON job array to the script.
3. Let the script poll ComfyUI locally. Do not poll `comfy-mcp` `job(action="status")` in a loop.
4. Keep `inline_images` off. Read an output PNG with `read_file` only when visual inspection is necessary.
5. Never pass paid partner API nodes. The script blocks cloud node classes by default.

## Local Models Ready on Disk

| Flag | Local Model | Best Use | VRAM Fit (`10 GB`) |
| :--- | :--- | :--- | :--- |
| `--model qwen` (default) | `qwen_image_2.1_turbo_int8_convrot.safetensors` | Text labels, UI assets, posters, RGBA transparency (`--transparent`) | Fits in VRAM (`8` steps) |
| `--model zimage` | `z_image_turbo_bf16.safetensors` (`fp8_e4m3fn`) | Fast photographic scenes and concept art | Fits in VRAM (`8` steps) |

## Quick Start Commands

Set `$SCRIPT` to `C:\Users\conno\.gemini\config\skills\local-comfyui-image-gen\scripts\comfy_queue.py`.

### 1. Start ComfyUI and Check Readiness (Optional)

`generate` and `batch` auto-start local ComfyUI if `http://127.0.0.1:8188` is down. Run `up` only if you want a pre-flight check:

```powershell
python "C:\Users\conno\.gemini\config\skills\local-comfyui-image-gen\scripts\comfy_queue.py" up
```

### 2. Generate One Image and Wait Locally

```powershell
python "C:\Users\conno\.gemini\config\skills\local-comfyui-image-gen\scripts\comfy_queue.py" generate `
  --prompt "Isometric brass compass icon on a clean studio backdrop, sharp focus" `
  --model qwen `
  --width 1024 --height 1024 `
  --out "C:\path\to\compass.png"
```

Add `--transparent` with `--model qwen` to output an RGBA PNG with a transparent background.

### 3. Add Images to the Queue Without Blocking (Multi-Agent Safe)

Any agent can push jobs into ComfyUI's FIFO queue and continue other work:

```powershell
python "C:\Users\conno\.gemini\config\skills\local-comfyui-image-gen\scripts\comfy_queue.py" enqueue `
  --prompt "Minimalist dark dashboard hero illustration, geometric teal lines" `
  --no-wait
```

Collect outputs later with the returned `prompt_id`:

```powershell
python "C:\Users\conno\.gemini\config\skills\local-comfyui-image-gen\scripts\comfy_queue.py" wait `
  --prompt-id "<prompt_id>" `
  --out "C:\path\to\hero.png"
```

### 4. Queue a Batch of Images in One Call

Group jobs into one JSON array so the script queues all items at once and sorts by model to prevent VRAM reload overhead:

```powershell
python "C:\Users\conno\.gemini\config\skills\local-comfyui-image-gen\scripts\comfy_queue.py" batch `
  --jobs-file "C:\path\to\jobs.json" `
  --out-dir "C:\path\to\assets"
```

## Validation and Troubleshooting

- Check JSON output: `"ok": true` and non-empty `"files"` confirm that generation finished cleanly.
- Inspect active and pending jobs with `queue`.
- Cancel stuck or unwanted items with `cancel --prompt-id <id>`, `cancel --clear`, or `cancel --interrupt`.
- Free GPU memory between heavy tasks with `free-vram`.
- Read [queue_and_workflows.md](./references/queue_and_workflows.md) for batch JSON fields, custom workflow overrides, and VRAM limits.
