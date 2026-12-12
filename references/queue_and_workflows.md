# Local ComfyUI Queue and Workflow Reference

Use this reference when you need batch JSON schemas, custom workflow overrides, or queue control flags for [comfy_queue.py](../scripts/comfy_queue.py).

## Script Subcommands

| Subcommand | Purpose |
| :--- | :--- |
| `up` | Check `http://127.0.0.1:8188`, start local ComfyUI if down, and print GPU, queue, and model status. |
| `generate` | Auto-start ComfyUI, add one job to the queue, wait locally, and save output PNG files. |
| `enqueue` | Alias of `generate`. Combine with `--no-wait` to add a job and return `prompt_id` at once. |
| `batch` | Auto-start ComfyUI, add a JSON array of jobs to the queue, and wait for all jobs (or return with `--no-wait`). |
| `queue` | Print counts and IDs of running and pending jobs in the ComfyUI queue. |
| `status` | Check non-blocking state of one or more `--prompt-id` values. |
| `wait` | Wait locally for one or more `--prompt-id` values and copy finished PNG files to `--out` or `--out-dir`. |
| `cancel` | Delete pending IDs (`--prompt-id`), clear pending queue (`--clear`), or stop the active run (`--interrupt`). |
| `free-vram` | Call ComfyUI `/free` to unload cached models and release GPU VRAM. |
| `stop` | Stop a `comfy-cli` background server. |

## Batch JSON Format

Pass a JSON array file with `--jobs-file path.json` (or `--jobs-file -` for stdin, or `--jobs-json '[...]'`).

```json
[
  {
    "prompt": "Flat vector pine tree badge, emerald green on off-white",
    "model": "qwen",
    "width": 1024,
    "height": 1024,
    "transparent": true,
    "seed": 101,
    "out": "C:/path/to/assets/badge_pine.png"
  },
  {
    "prompt": "Editorial studio photo of a ceramic pour-over coffee dripper, warm daylight",
    "model": "zimage",
    "width": 1280,
    "height": 768,
    "out": "C:/path/to/assets/coffee_hero.png"
  }
]
```

Supported per-job keys: `prompt` (required unless `workflow` is set), `model` (`qwen` or `zimage`), `width`, `height`, `seed`, `batch_size`, `steps`, `cfg`, `negative`, `transparent`, `prefix`, `out`, `out_dir`, `workflow`, and `set` (array of `"node_id.field=value"` strings).

By default, `batch` groups jobs by `model` before submission so ComfyUI keeps one model loaded across consecutive jobs. Pass `--preserve-order` to keep input order.

## Bundled Local Workflows

- [qwen_image_2_1_turbo.json](../resources/qwen_image_2_1_turbo.json): `Qwen Image 2.1 Turbo Int8` with `QwenImage21Cache`, `qwen3vl_8b_int8_convrot.safetensors`, `qwen_image_2.1_vae_bf16.safetensors`, `cfg=1.0`, `euler`, and fixed `8`-step `ManualSigmas`.
- [z_image_turbo.json](../resources/z_image_turbo.json): `Z-Image-Turbo` (`fp8_e4m3fn` load) with `qwen_3_4b.safetensors` (`lumina2`), `ae.safetensors`, `ModelSamplingAuraFlow` (`shift=3.0`), `cfg=1.0`, `8` steps, `res_multistep`, and `simple` scheduler.

## Custom Workflows and Node Overrides

Pass `--workflow path\to\api_workflow.json` to run any local API-format ComfyUI graph. Override specific node inputs with repeatable `--set`:

```powershell
python "C:\Users\conno\.gemini\config\skills\local-comfyui-image-gen\scripts\comfy_queue.py" generate `
  --workflow "C:\path\to\custom_api.json" `
  --set "6.width=1280" `
  --set "6.height=768" `
  --out "C:\path\to\out.png"
```

## Multi-Agent Queue Coordination

ComfyUI processes `/prompt` submissions in a native FIFO queue on the local GPU.

1. Parallel subagents can call `enqueue --no-wait` concurrently without file locks or GPU races.
2. Each call gets a unique `client_id` and `prompt_id`.
3. Pass `--front` only for urgent jobs that must jump ahead of pending items.
4. Keep resolutions at multiples of `32`, ideally `1024x1024` or `1280x768`, to stay fast on `10 GB` VRAM.
5. Do not exceed `2048px` or `batch_size=4` unless you pass `--force-size` and confirm free VRAM.

## Environment Variables

- `COMFY_LOCAL_URL`: Override default `http://127.0.0.1:8188`.
- `COMFY_BIN`: Explicit path to `comfy.exe` (auto-discovered from `mcp_config.json` if unset).
- `COMFY_WORKSPACE`: Explicit ComfyUI checkout directory for direct Python fallback launch.
- `COMFY_EXTRA_ARGS`: Extra flags forwarded to ComfyUI on auto-launch.
