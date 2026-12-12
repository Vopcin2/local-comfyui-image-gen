#!/usr/bin/env python3
"""Local ComfyUI workflow launcher and queue CLI for token-efficient agent image generation.

Uses Python standard library only. Targets local ComfyUI (127.0.0.1:8188) exclusively by default
to offload image generation from cloud API tokens to local GPU compute.
"""

from __future__ import annotations

import argparse
import configparser
import copy
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

SKILL_DIR = Path(__file__).resolve().parent.parent
RESOURCES_DIR = SKILL_DIR / "resources"
DEFAULT_URL = os.environ.get("COMFY_LOCAL_URL", "http://127.0.0.1:8188").rstrip("/")
LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}
AUTO_FREE_VRAM_THRESHOLD_GB = 1.5

WORKFLOW_PROFILES: dict[str, dict[str, Any]] = {
    "qwen": {
        "file": RESOURCES_DIR / "qwen_image_2_1_turbo.json",
        "required_unet": "qwen_image_2.1_turbo_int8_convrot.safetensors",
        "default_prefix": "agent_qwen",
        "supports_transparent": True,
    },
    "zimage": {
        "file": RESOURCES_DIR / "z_image_turbo.json",
        "required_unet": "z_image_turbo_bf16.safetensors",
        "default_prefix": "agent_zimage",
        "supports_transparent": False,
    },
}

# Reject paid/cloud partner nodes so this local skill can never spend cloud credits.
BLOCKED_NODE_PATTERNS = (
    "openai",
    "gemini",
    "ideogram",
    "recraft",
    "bfl",
    "kling",
    "veo",
    "bytedance",
    "seedream",
    "minimax",
    "luma",
    "runway",
    "pika",
    "comfyapi",
    "partner",
    "cloud",
)


class ComfyError(RuntimeError):
    """Structured error surfaced cleanly as JSON."""


def emit(payload: dict[str, Any], pretty: bool = False, exit_code: int = 0) -> None:
    if pretty:
        print(json.dumps(payload, indent=2))
    else:
        print(json.dumps(payload, separators=(",", ":")))
    if exit_code != 0:
        sys.exit(exit_code)


def validate_url(url: str, allow_remote: bool) -> tuple[str, str, int]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ComfyError(f"Unsupported URL scheme: {parsed.scheme!r}")
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if not allow_remote and host not in LOOPBACK_HOSTS:
        raise ComfyError(
            f"Refused non-local ComfyUI host {host!r}. Pass --allow-remote to override."
        )
    return url.rstrip("/"), host, port


def http_json(
    url: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: float = 10.0,
) -> Any:
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return {}
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", errors="replace").strip()
        except Exception:
            pass
        raise ComfyError(f"HTTP {exc.code} from {url}: {detail or exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise ComfyError(f"Connection failed to {url}: {exc.reason}") from exc


def http_bytes(url: str, timeout: float = 30.0) -> bytes:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.URLError as exc:
        raise ComfyError(f"Failed downloading {url}: {exc}") from exc


def get_system_stats(base_url: str, timeout: float = 2.5) -> dict[str, Any] | None:
    try:
        return http_json(f"{base_url}/system_stats", timeout=timeout)
    except ComfyError:
        return None


def extract_gpu_summary(stats: dict[str, Any]) -> dict[str, Any]:
    devices = stats.get("devices") or []
    gpu = devices[0] if devices else {}
    vram_total = gpu.get("vram_total") or 0
    vram_free = gpu.get("vram_free") or 0
    return {
        "name": gpu.get("name"),
        "vram_total_gb": round(vram_total / (1024**3), 2) if vram_total else None,
        "vram_free_gb": round(vram_free / (1024**3), 2) if vram_free else None,
    }


def extract_output_dir(stats: dict[str, Any] | None) -> Path | None:
    if not stats:
        return None
    argv = (stats.get("system") or {}).get("argv") or []
    for idx, token in enumerate(argv):
        if token == "--output-directory" and idx + 1 < len(argv):
            return Path(argv[idx + 1])
    return None


def find_comfy_bin() -> str | None:
    env_bin = os.environ.get("COMFY_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin
    on_path = shutil.which("comfy")
    if on_path:
        return on_path
    mcp_cfg = Path.home() / ".gemini" / "config" / "mcp_config.json"
    if mcp_cfg.is_file():
        try:
            data = json.loads(mcp_cfg.read_text(encoding="utf-8"))
            cfg_bin = (
                data.get("mcpServers", {})
                .get("comfy-mcp", {})
                .get("env", {})
                .get("COMFY_BIN")
            )
            if cfg_bin and Path(cfg_bin).is_file():
                return cfg_bin
        except Exception:
            pass
    return None


def find_comfy_workspace() -> Path | None:
    env_ws = os.environ.get("COMFY_WORKSPACE")
    if env_ws and Path(env_ws).is_dir():
        return Path(env_ws)
    ini_path = Path(os.environ.get("LOCALAPPDATA", "")) / "comfy-cli" / "config.ini"
    if ini_path.is_file():
        parser = configparser.ConfigParser()
        try:
            parser.read(ini_path, encoding="utf-8")
            ws = parser.get("DEFAULT", "default_workspace", fallback="").strip()
            if ws and Path(ws).is_dir():
                return Path(ws)
        except Exception:
            pass
    return None


def discover_desktop_extra_args() -> list[str]:
    """Detect Comfy Desktop shared model/input/output flags so headless launch finds local models."""
    extra: list[str] = []
    appdata = os.environ.get("APPDATA", "")
    if appdata:
        yaml_dir = Path(appdata) / "Comfy Desktop" / "instance-model-paths"
        if yaml_dir.is_dir():
            yamls = sorted(yaml_dir.glob("*.yaml"), key=lambda p: p.stat().st_mtime, reverse=True)
            if yamls:
                yaml_path = yamls[0]
                extra.extend(["--extra-model-paths-config", str(yaml_path)])
                # Infer shared input/output directories next to base_path if present.
                try:
                    content = yaml_path.read_text(encoding="utf-8", errors="replace")
                    m = re.search(r"base_path:\s*['\"]?([^'\"\r\n]+)['\"]?", content)
                    if m:
                        models_dir = Path(m.group(1).strip())
                        shared_root = models_dir.parent
                        in_dir = shared_root / "input"
                        out_dir = shared_root / "output"
                        if in_dir.is_dir():
                            extra.extend(["--input-directory", str(in_dir)])
                        if out_dir.is_dir():
                            extra.extend(["--output-directory", str(out_dir)])
                except Exception:
                    pass
    env_extra = os.environ.get("COMFY_EXTRA_ARGS", "").strip()
    if env_extra:
        extra.extend(env_extra.split())
    return extra


def launch_local_comfy(host: str, port: int) -> dict[str, Any]:
    """Spin up local ComfyUI detached in the background."""
    desktop_args = discover_desktop_extra_args()
    listen_args = ["--listen", host, "--port", str(port), *desktop_args]
    log_path = Path(tempfile.gettempdir()) / "comfy_queue_server.log"

    comfy_bin = find_comfy_bin()
    if comfy_bin:
        cmd = [comfy_bin, "launch", "--background", "--", *listen_args]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if proc.returncode == 0:
            return {"method": "comfy-cli", "command": comfy_bin}

    workspace = find_comfy_workspace()
    if not workspace:
        raise ComfyError(
            "ComfyUI is not running and neither comfy-cli nor a local ComfyUI workspace was found."
        )

    main_py = workspace / "main.py"
    if not main_py.is_file():
        raise ComfyError(f"ComfyUI entrypoint not found: {main_py}")

    candidates = [
        workspace / ".venv" / "Scripts" / "python.exe",
        workspace.parent / "standalone-env" / "python.exe",
        workspace / ".venv" / "bin" / "python",
    ]
    py_exe = next((str(p) for p in candidates if p.is_file()), sys.executable)

    creationflags = 0
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    with log_path.open("ab") as log_file:
        proc = subprocess.Popen(
            [py_exe, str(main_py), *listen_args],
            cwd=str(workspace),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=creationflags,
            start_new_session=(os.name != "nt"),
        )
    return {"method": "direct-python", "pid": proc.pid, "log": str(log_path)}


def ensure_server_up(
    base_url: str,
    host: str,
    port: int,
    allow_remote: bool,
    start_timeout: float = 90.0,
) -> tuple[dict[str, Any], bool, dict[str, Any] | None]:
    stats = get_system_stats(base_url)
    if stats is not None:
        return stats, False, None

    if host not in LOOPBACK_HOSTS:
        raise ComfyError(f"Remote ComfyUI at {base_url} is unreachable.")

    launch_info = launch_local_comfy(host, port)
    deadline = time.monotonic() + start_timeout
    while time.monotonic() < deadline:
        time.sleep(1.0)
        stats = get_system_stats(base_url, timeout=2.5)
        if stats is not None:
            return stats, True, launch_info

    raise ComfyError(
        f"Timed out after {start_timeout:.0f}s waiting for local ComfyUI at {base_url}."
    )


def get_queue(base_url: str) -> dict[str, Any]:
    raw = http_json(f"{base_url}/queue", timeout=5.0)
    running = [row[1] for row in raw.get("queue_running", []) if len(row) > 1]
    pending = [row[1] for row in raw.get("queue_pending", []) if len(row) > 1]
    return {
        "running": len(running),
        "pending": len(pending),
        "running_ids": running,
        "pending_ids": pending,
    }


def free_vram(base_url: str) -> dict[str, Any]:
    http_json(
        f"{base_url}/free",
        method="POST",
        body={"unload_models": True, "free_memory": True},
        timeout=15.0,
    )
    time.sleep(0.5)
    stats = get_system_stats(base_url) or {}
    return extract_gpu_summary(stats)


def maybe_auto_free_vram(base_url: str, stats: dict[str, Any], force: bool) -> bool:
    q = get_queue(base_url)
    if q["running"] > 0 or q["pending"] > 0:
        return False
    if force:
        free_vram(base_url)
        return True
    gpu = extract_gpu_summary(stats)
    vram_free = gpu.get("vram_free_gb")
    if vram_free is not None and vram_free < AUTO_FREE_VRAM_THRESHOLD_GB:
        free_vram(base_url)
        return True
    return False


def check_no_paid_nodes(workflow: dict[str, Any]) -> None:
    blocked: list[str] = []
    for node_id, node in workflow.items():
        if not isinstance(node, dict):
            continue
        cls = str(node.get("class_type", ""))
        lower = cls.lower()
        if any(pat in lower for pat in BLOCKED_NODE_PATTERNS):
            blocked.append(f"{node_id}:{cls}")
    if blocked:
        raise ComfyError(
            "Blocked paid/cloud node class(es) in local-only workflow: " + ", ".join(blocked)
        )


def normalize_dim(value: int, force_size: bool, warnings: list[str], label: str) -> int:
    v = int(value)
    if v < 256:
        raise ComfyError(f"{label} must be >= 256 (got {v}).")
    if not force_size and v > 2048:
        raise ComfyError(
            f"{label}={v} exceeds 2048px local VRAM safety cap. Pass --force-size to override."
        )
    rounded = max(256, int(round(v / 32.0)) * 32)
    if rounded != v:
        warnings.append(f"Adjusted {label} from {v} to {rounded} (multiple of 32).")
    return rounded


def parse_override_value(raw: str) -> Any:
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def apply_set_overrides(workflow: dict[str, Any], overrides: list[str]) -> None:
    for item in overrides:
        if "=" not in item or "." not in item.split("=", 1)[0]:
            raise ComfyError(f"Invalid --set override {item!r}. Expected node_id.field=value")
        lhs, raw_val = item.split("=", 1)
        node_id, field = lhs.split(".", 1)
        if node_id not in workflow:
            raise ComfyError(f"Node {node_id!r} not found in workflow.")
        workflow[node_id].setdefault("inputs", {})[field] = parse_override_value(raw_val)


def build_workflow(
    *,
    prompt: str | None,
    model: str = "qwen",
    workflow_path: str | None = None,
    width: int | None = None,
    height: int | None = None,
    seed: int | None = None,
    batch_size: int | None = None,
    steps: int | None = None,
    cfg: float | None = None,
    negative: str | None = None,
    transparent: bool = False,
    prefix: str | None = None,
    overrides: list[str] | None = None,
    force_size: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    warnings: list[str] = []
    chosen_seed = seed if seed is not None else random.randint(1, 2**53 - 1)

    if workflow_path:
        wf_file = Path(workflow_path)
        if not wf_file.is_file():
            raise ComfyError(f"Workflow file not found: {wf_file}")
        workflow = json.loads(wf_file.read_text(encoding="utf-8-sig"))
        if "nodes" in workflow and isinstance(workflow["nodes"], list):
            raise ComfyError(
                "Custom workflow appears to be UI-export format. Export API format JSON for queue submission."
            )
        if prompt:
            # Best-effort prompt injection on custom API workflow
            for node in workflow.values():
                if not isinstance(node, dict):
                    continue
                cls = node.get("class_type", "")
                inputs = node.get("inputs", {})
                if cls == "TextEncodeQwenImage21" and "prompt" in inputs:
                    inputs["prompt"] = prompt
                    break
                if cls == "CLIPTextEncode" and isinstance(inputs.get("text"), str):
                    inputs["text"] = prompt
                    break
        if prefix:
            for node in workflow.values():
                if isinstance(node, dict) and node.get("class_type") in ("SaveImage", "SaveImageAdvanced"):
                    node.setdefault("inputs", {})["filename_prefix"] = prefix
        if overrides:
            apply_set_overrides(workflow, overrides)
        check_no_paid_nodes(workflow)
        meta = {"model": "custom", "seed": chosen_seed, "workflow": str(wf_file)}
        return workflow, meta, warnings

    if not prompt or not prompt.strip():
        raise ComfyError("A non-empty --prompt is required.")

    if model not in WORKFLOW_PROFILES:
        raise ComfyError(f"Unknown model profile {model!r}. Choose from: {', '.join(WORKFLOW_PROFILES)}")

    profile = WORKFLOW_PROFILES[model]
    workflow = copy.deepcopy(json.loads(profile["file"].read_text(encoding="utf-8")))

    final_prompt = prompt.strip()
    if transparent:
        if profile["supports_transparent"]:
            final_prompt = (
                "This is an RGBA format image with transparency. "
                f"{final_prompt}. "
                "The image has an alpha channel and a transparent background."
            )
        else:
            warnings.append("--transparent is native to --model qwen; prompt left unchanged for zimage.")

    w = normalize_dim(width if width is not None else 1024, force_size, warnings, "width")
    h = normalize_dim(height if height is not None else 1024, force_size, warnings, "height")
    bs = int(batch_size if batch_size is not None else 1)
    if bs < 1 or (not force_size and bs > 4):
        raise ComfyError("batch_size must be between 1 and 4 (pass --force-size to exceed 4).")

    out_prefix = prefix or profile["default_prefix"]

    if model == "qwen":
        workflow["5"]["inputs"]["prompt"] = final_prompt
        if negative is not None:
            workflow["5"]["inputs"]["negative_prompt"] = negative
        workflow["6"]["inputs"]["width"] = w
        workflow["6"]["inputs"]["height"] = h
        workflow["6"]["inputs"]["batch_size"] = bs
        workflow["8"]["inputs"]["noise_seed"] = chosen_seed
        if cfg is not None:
            workflow["7"]["inputs"]["cfg"] = float(cfg)
        if steps is not None and steps != 8:
            warnings.append("Qwen 2.1 Turbo uses fixed 8-step ManualSigmas; --steps ignored.")
        workflow["13"]["inputs"]["filename_prefix"] = out_prefix
    elif model == "zimage":
        workflow["5"]["inputs"]["text"] = final_prompt
        workflow["7"]["inputs"]["width"] = w
        workflow["7"]["inputs"]["height"] = h
        workflow["7"]["inputs"]["batch_size"] = bs
        workflow["8"]["inputs"]["seed"] = chosen_seed
        if steps is not None:
            workflow["8"]["inputs"]["steps"] = int(steps)
        if cfg is not None:
            workflow["8"]["inputs"]["cfg"] = float(cfg)
        if negative:
            warnings.append("Z-Image-Turbo uses ConditioningZeroOut; --negative is ignored.")
        workflow["10"]["inputs"]["filename_prefix"] = out_prefix

    if overrides:
        apply_set_overrides(workflow, overrides)

    check_no_paid_nodes(workflow)
    meta = {
        "model": model,
        "width": w,
        "height": h,
        "batch_size": bs,
        "seed": chosen_seed,
        "transparent": bool(transparent and profile["supports_transparent"]),
    }
    return workflow, meta, warnings


def submit_prompt(base_url: str, workflow: dict[str, Any], front: bool = False) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "prompt": workflow,
        "client_id": f"agy-local-{uuid.uuid4().hex[:12]}",
    }
    if front:
        payload["front"] = True
    resp = http_json(f"{base_url}/prompt", method="POST", body=payload, timeout=15.0)
    if resp.get("node_errors"):
        raise ComfyError(f"ComfyUI node validation error: {json.dumps(resp['node_errors'])}")
    if "prompt_id" not in resp:
        raise ComfyError(f"Unexpected /prompt response: {json.dumps(resp)}")
    return resp


def inspect_history_entry(entry: dict[str, Any]) -> tuple[str, list[dict[str, Any]], str | None]:
    status_obj = entry.get("status") or {}
    status_str = str(status_obj.get("status_str") or "")
    completed = bool(status_obj.get("completed"))

    error_msg: str | None = None
    for msg in status_obj.get("messages") or []:
        if isinstance(msg, list) and len(msg) >= 2 and msg[0] == "execution_error":
            detail = msg[1] if isinstance(msg[1], dict) else {}
            etype = detail.get("exception_type", "ExecutionError")
            emsg = detail.get("exception_message", "")
            node_type = detail.get("node_type", "")
            error_msg = f"{etype} in {node_type}: {emsg}".strip()

    images: list[dict[str, Any]] = []
    outputs = entry.get("outputs") or {}
    for node_out in outputs.values():
        if not isinstance(node_out, dict):
            continue
        for img in node_out.get("images") or []:
            if isinstance(img, dict) and img.get("filename"):
                images.append(img)

    if error_msg or status_str == "error":
        return "error", images, error_msg or "ComfyUI execution error"
    if completed or status_str == "success" or images:
        return "completed", images, None
    return "running", images, None


def save_images_for_job(
    base_url: str,
    images: list[dict[str, Any]],
    out_file: str | None,
    out_dir: str | None,
    server_out_dir: Path | None,
) -> list[str]:
    saved: list[str] = []
    if not images:
        return saved

    if out_file:
        target = Path(out_file).resolve()
        target.parent.mkdir(parents=True, exist_ok=True)
        multi = len(images) > 1
        for idx, img in enumerate(images):
            dest = (
                target.with_name(f"{target.stem}_{idx + 1:03d}{target.suffix or '.png'}")
                if multi
                else target
            )
            params = urllib.parse.urlencode(
                {
                    "filename": img["filename"],
                    "subfolder": img.get("subfolder", ""),
                    "type": img.get("type", "output"),
                }
            )
            data = http_bytes(f"{base_url}/view?{params}")
            dest.write_bytes(data)
            saved.append(str(dest))
        return saved

    if out_dir:
        dest_dir = Path(out_dir).resolve()
        dest_dir.mkdir(parents=True, exist_ok=True)
        for img in images:
            dest = dest_dir / img["filename"]
            params = urllib.parse.urlencode(
                {
                    "filename": img["filename"],
                    "subfolder": img.get("subfolder", ""),
                    "type": img.get("type", "output"),
                }
            )
            data = http_bytes(f"{base_url}/view?{params}")
            dest.write_bytes(data)
            saved.append(str(dest))
        return saved

    # No copy requested: report ComfyUI's own local disk output paths directly.
    for img in images:
        sub = img.get("subfolder", "")
        fname = img["filename"]
        if server_out_dir:
            p = (server_out_dir / sub / fname) if sub else (server_out_dir / fname)
            saved.append(str(p))
        else:
            saved.append(f"{sub}/{fname}" if sub else fname)
    return saved


def wait_for_jobs(
    base_url: str,
    jobs: list[dict[str, Any]],
    timeout: float,
    poll_interval: float,
    server_out_dir: Path | None,
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + timeout
    pending_map = {j["prompt_id"]: j for j in jobs}
    results: dict[str, dict[str, Any]] = {}
    missing_polls: dict[str, int] = {}

    while pending_map and time.monotonic() < deadline:
        q = get_queue(base_url)
        in_queue = set(q["running_ids"]) | set(q["pending_ids"])

        for pid in list(pending_map.keys()):
            hist = http_json(f"{base_url}/history/{pid}", timeout=5.0)
            if pid in hist:
                state, images, err = inspect_history_entry(hist[pid])
                if state == "error":
                    job = pending_map.pop(pid)
                    results[pid] = {
                        **job,
                        "status": "error",
                        "error": err,
                        "files": [],
                    }
                    continue
                if state == "completed":
                    job = pending_map.pop(pid)
                    files = save_images_for_job(
                        base_url,
                        images,
                        job.get("out"),
                        job.get("out_dir"),
                        server_out_dir,
                    )
                    results[pid] = {
                        **job,
                        "status": "completed",
                        "files": files,
                    }
                    continue
            elif pid not in in_queue:
                missing_polls[pid] = missing_polls.get(pid, 0) + 1
                if missing_polls[pid] >= 3:
                    job = pending_map.pop(pid)
                    results[pid] = {
                        **job,
                        "status": "cancelled_or_missing",
                        "error": "Job disappeared from ComfyUI queue without history.",
                        "files": [],
                    }

        if pending_map:
            time.sleep(poll_interval)

    for pid, job in pending_map.items():
        results[pid] = {
            **job,
            "status": "timed_out",
            "note": f"Job still active in ComfyUI; run 'wait --prompt-id {pid}' to collect outputs.",
            "files": [],
        }

    return [results[j["prompt_id"]] for j in jobs]


def cmd_up(args: argparse.Namespace) -> None:
    base_url, host, port = validate_url(args.url, args.allow_remote)
    stats, started, launch_info = ensure_server_up(
        base_url, host, port, args.allow_remote, start_timeout=args.start_timeout
    )
    unets = []
    try:
        info = http_json(f"{base_url}/object_info/UNETLoader", timeout=5.0)
        unets = info.get("UNETLoader", {}).get("input", {}).get("required", {}).get("unet_name", [[]])[0]
    except ComfyError:
        pass
    q = get_queue(base_url)
    payload: dict[str, Any] = {
        "ok": True,
        "url": base_url,
        "started": started,
        "comfyui_version": (stats.get("system") or {}).get("comfyui_version"),
        "gpu": extract_gpu_summary(stats),
        "queue": {"running": q["running"], "pending": q["pending"]},
        "available_models": [
            name for name, prof in WORKFLOW_PROFILES.items() if prof["required_unet"] in unets
        ],
    }
    if launch_info:
        payload["launch"] = launch_info
    emit(payload, pretty=args.pretty)


def cmd_generate(args: argparse.Namespace) -> None:
    t0 = time.monotonic()
    base_url, host, port = validate_url(args.url, args.allow_remote)
    stats, started, _ = ensure_server_up(
        base_url, host, port, args.allow_remote, start_timeout=args.start_timeout
    )
    server_out_dir = extract_output_dir(stats)
    freed = maybe_auto_free_vram(base_url, stats, force=args.free_vram)

    prompt_text = args.prompt
    if args.prompt_file:
        prompt_text = Path(args.prompt_file).read_text(encoding="utf-8-sig")

    workflow, meta, warnings = build_workflow(
        prompt=prompt_text,
        model=args.model,
        workflow_path=args.workflow,
        width=args.width,
        height=args.height,
        seed=args.seed,
        batch_size=args.batch_size,
        steps=args.steps,
        cfg=args.cfg,
        negative=args.negative,
        transparent=args.transparent,
        prefix=args.prefix,
        overrides=args.set or [],
        force_size=args.force_size,
    )

    resp = submit_prompt(base_url, workflow, front=args.front)
    prompt_id = resp["prompt_id"]
    queue_number = resp.get("number")

    if args.no_wait:
        q = get_queue(base_url)
        out_payload: dict[str, Any] = {
            "ok": True,
            "status": "queued",
            "prompt_id": prompt_id,
            "queue_number": queue_number,
            "queue_depth": q["running"] + q["pending"],
            "server_started": started,
            "vram_freed": freed,
            **meta,
        }
        if warnings:
            out_payload["warnings"] = warnings
        emit(out_payload, pretty=args.pretty)
        return

    job_spec = {
        "prompt_id": prompt_id,
        "out": args.out,
        "out_dir": args.out_dir,
    }
    done = wait_for_jobs(base_url, [job_spec], args.timeout, args.poll_interval, server_out_dir)[0]
    ok = done["status"] == "completed"
    out_payload = {
        "ok": ok,
        "status": done["status"],
        "prompt_id": prompt_id,
        "files": done.get("files", []),
        "elapsed_s": round(time.monotonic() - t0, 2),
        "server_started": started,
        **meta,
    }
    if done.get("error"):
        out_payload["error"] = done["error"]
    if done.get("note"):
        out_payload["note"] = done["note"]
    if warnings:
        out_payload["warnings"] = warnings
    emit(out_payload, pretty=args.pretty, exit_code=0 if ok else 1)


def cmd_batch(args: argparse.Namespace) -> None:
    t0 = time.monotonic()
    base_url, host, port = validate_url(args.url, args.allow_remote)
    stats, started, _ = ensure_server_up(
        base_url, host, port, args.allow_remote, start_timeout=args.start_timeout
    )
    server_out_dir = extract_output_dir(stats)
    freed = maybe_auto_free_vram(base_url, stats, force=args.free_vram)

    if args.jobs_file:
        raw_text = (
            sys.stdin.read().lstrip("\ufeff")
            if args.jobs_file == "-"
            else Path(args.jobs_file).read_text(encoding="utf-8-sig")
        )
    elif args.jobs_json:
        raw_text = args.jobs_json
    else:
        raise ComfyError("Provide --jobs-file <path|-> or --jobs-json '[...]'.")

    items = json.loads(raw_text)
    if not isinstance(items, list) or not items:
        raise ComfyError("Batch input must be a non-empty JSON array of job objects.")

    indexed = list(enumerate(items))
    if not args.preserve_order:
        # Group by model so ComfyUI avoids unloading/reloading diffusion weights mid-batch.
        indexed.sort(key=lambda pair: (str(pair[1].get("model", args.default_model)), pair[0]))

    queued_jobs: list[dict[str, Any]] = []
    for orig_idx, spec in indexed:
        if not isinstance(spec, dict):
            raise ComfyError(f"Batch item {orig_idx} must be a JSON object.")
        workflow, meta, warnings = build_workflow(
            prompt=spec.get("prompt"),
            model=spec.get("model", args.default_model),
            workflow_path=spec.get("workflow"),
            width=spec.get("width"),
            height=spec.get("height"),
            seed=spec.get("seed"),
            batch_size=spec.get("batch_size"),
            steps=spec.get("steps"),
            cfg=spec.get("cfg"),
            negative=spec.get("negative"),
            transparent=bool(spec.get("transparent", False)),
            prefix=spec.get("prefix"),
            overrides=spec.get("set") or [],
            force_size=args.force_size,
        )
        resp = submit_prompt(base_url, workflow, front=args.front)
        entry: dict[str, Any] = {
            "index": orig_idx,
            "prompt_id": resp["prompt_id"],
            "out": spec.get("out"),
            "out_dir": spec.get("out_dir") or args.out_dir,
            "seed": meta["seed"],
            "model": meta["model"],
        }
        if warnings:
            entry["warnings"] = warnings
        queued_jobs.append(entry)

    if args.no_wait:
        queued_jobs.sort(key=lambda j: j["index"])
        emit(
            {
                "ok": True,
                "status": "queued",
                "count": len(queued_jobs),
                "server_started": started,
                "vram_freed": freed,
                "jobs": [
                    {k: v for k, v in j.items() if k not in ("out", "out_dir")}
                    for j in queued_jobs
                ],
            },
            pretty=args.pretty,
        )
        return

    done_jobs = wait_for_jobs(
        base_url, queued_jobs, args.timeout, args.poll_interval, server_out_dir
    )
    done_jobs.sort(key=lambda j: j["index"])
    ok = all(j["status"] == "completed" for j in done_jobs)
    emit(
        {
            "ok": ok,
            "count": len(done_jobs),
            "completed": sum(1 for j in done_jobs if j["status"] == "completed"),
            "elapsed_s": round(time.monotonic() - t0, 2),
            "server_started": started,
            "jobs": [
                {k: v for k, v in j.items() if k not in ("out", "out_dir")}
                for j in done_jobs
            ],
        },
        pretty=args.pretty,
        exit_code=0 if ok else 1,
    )


def cmd_queue(args: argparse.Namespace) -> None:
    base_url, _, _ = validate_url(args.url, args.allow_remote)
    stats = get_system_stats(base_url)
    if stats is None:
        emit({"ok": False, "running_server": False, "error": f"ComfyUI not running at {base_url}"}, pretty=args.pretty, exit_code=1)
        return
    q = get_queue(base_url)
    emit({"ok": True, "url": base_url, "gpu": extract_gpu_summary(stats), **q}, pretty=args.pretty)


def parse_prompt_ids(raw_list: list[str]) -> list[str]:
    ids: list[str] = []
    for item in raw_list:
        for part in item.split(","):
            p = part.strip()
            if p:
                ids.append(p)
    if not ids:
        raise ComfyError("At least one --prompt-id is required.")
    return ids


def cmd_wait(args: argparse.Namespace) -> None:
    t0 = time.monotonic()
    base_url, _, _ = validate_url(args.url, args.allow_remote)
    stats = get_system_stats(base_url)
    if stats is None:
        raise ComfyError(f"ComfyUI is not running at {base_url}")
    server_out_dir = extract_output_dir(stats)
    ids = parse_prompt_ids(args.prompt_id)
    if args.out and len(ids) > 1:
        raise ComfyError("Use --out-dir (not --out) when waiting for multiple prompt IDs.")
    jobs = [{"prompt_id": pid, "out": args.out, "out_dir": args.out_dir} for pid in ids]
    done = wait_for_jobs(base_url, jobs, args.timeout, args.poll_interval, server_out_dir)
    ok = all(j["status"] == "completed" for j in done)
    cleaned = [{k: v for k, v in j.items() if k not in ("out", "out_dir")} for j in done]
    emit(
        {
            "ok": ok,
            "elapsed_s": round(time.monotonic() - t0, 2),
            "jobs": cleaned,
        },
        pretty=args.pretty,
        exit_code=0 if ok else 1,
    )


def cmd_status(args: argparse.Namespace) -> None:
    base_url, _, _ = validate_url(args.url, args.allow_remote)
    stats = get_system_stats(base_url)
    if stats is None:
        raise ComfyError(f"ComfyUI is not running at {base_url}")
    q = get_queue(base_url)
    ids = parse_prompt_ids(args.prompt_id)
    out: list[dict[str, Any]] = []
    for pid in ids:
        hist = http_json(f"{base_url}/history/{pid}", timeout=5.0)
        if pid in hist:
            state, images, err = inspect_history_entry(hist[pid])
            row: dict[str, Any] = {"prompt_id": pid, "status": state, "image_count": len(images)}
            if err:
                row["error"] = err
            out.append(row)
        elif pid in q["running_ids"]:
            out.append({"prompt_id": pid, "status": "running"})
        elif pid in q["pending_ids"]:
            out.append({"prompt_id": pid, "status": "pending", "position": q["pending_ids"].index(pid) + 1})
        else:
            out.append({"prompt_id": pid, "status": "unknown"})
    emit({"ok": True, "jobs": out}, pretty=args.pretty)


def cmd_cancel(args: argparse.Namespace) -> None:
    base_url, _, _ = validate_url(args.url, args.allow_remote)
    actions: list[str] = []
    if args.prompt_id:
        ids = parse_prompt_ids(args.prompt_id)
        http_json(f"{base_url}/queue", method="POST", body={"delete": ids}, timeout=10.0)
        actions.append(f"deleted:{len(ids)}")
    if args.clear:
        http_json(f"{base_url}/queue", method="POST", body={"clear": True}, timeout=10.0)
        actions.append("cleared_pending")
    if args.interrupt:
        http_json(f"{base_url}/interrupt", method="POST", body={}, timeout=10.0)
        actions.append("interrupted_running")
    if not actions:
        raise ComfyError("Specify --prompt-id, --clear, or --interrupt.")
    emit({"ok": True, "actions": actions}, pretty=args.pretty)


def cmd_free_vram(args: argparse.Namespace) -> None:
    base_url, _, _ = validate_url(args.url, args.allow_remote)
    gpu = free_vram(base_url)
    emit({"ok": True, "gpu": gpu}, pretty=args.pretty)


def cmd_stop(args: argparse.Namespace) -> None:
    comfy_bin = find_comfy_bin()
    if not comfy_bin:
        raise ComfyError("comfy-cli binary not found; stop Comfy Desktop manually.")
    proc = subprocess.run([comfy_bin, "stop"], capture_output=True, text=True, timeout=20)
    emit(
        {
            "ok": proc.returncode == 0,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
        },
        pretty=args.pretty,
        exit_code=0 if proc.returncode == 0 else 1,
    )


def build_parser() -> argparse.ArgumentParser:
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument("--url", default=DEFAULT_URL, help="Local ComfyUI base URL (default: http://127.0.0.1:8188)")
    root_common.add_argument("--allow-remote", action="store_true", help="Allow non-loopback ComfyUI URL")
    root_common.add_argument("--pretty", action="store_true", help="Pretty-print JSON output")

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--url", default=argparse.SUPPRESS, help="Local ComfyUI base URL (default: http://127.0.0.1:8188)")
    common.add_argument("--allow-remote", action="store_true", default=argparse.SUPPRESS, help="Allow non-loopback ComfyUI URL")
    common.add_argument("--pretty", action="store_true", default=argparse.SUPPRESS, help="Pretty-print JSON output")

    parser = argparse.ArgumentParser(
        prog="comfy_queue.py",
        description="Local ComfyUI workflow launcher and queue CLI for token-efficient agent image generation.",
        parents=[root_common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_up = sub.add_parser("up", parents=[common], help="Ensure local ComfyUI is running and report GPU/model readiness")
    p_up.add_argument("--start-timeout", type=float, default=90.0)
    p_up.set_defaults(func=cmd_up)

    for name in ("generate", "enqueue"):
        p_gen = sub.add_parser(name, parents=[common], help="Auto-start ComfyUI and queue a local image generation job")
        p_gen.add_argument("--prompt", help="Text prompt to generate")
        p_gen.add_argument("--prompt-file", help="Read prompt text from a UTF-8 file")
        p_gen.add_argument("--model", choices=sorted(WORKFLOW_PROFILES.keys()), default="qwen", help="Local model profile (default: qwen)")
        p_gen.add_argument("--workflow", help="Optional custom ComfyUI API-format workflow JSON path")
        p_gen.add_argument("--width", type=int, default=None, help="Output width in px (multiple of 32, default 1024)")
        p_gen.add_argument("--height", type=int, default=None, help="Output height in px (multiple of 32, default 1024)")
        p_gen.add_argument("--seed", type=int, default=None, help="Deterministic RNG seed")
        p_gen.add_argument("--batch-size", type=int, default=1, help="Images per prompt (1-4)")
        p_gen.add_argument("--steps", type=int, default=None, help="Sampling steps (zimage only; qwen uses 8-step sigmas)")
        p_gen.add_argument("--cfg", type=float, default=None, help="CFG scale (default 1.0 for turbo models)")
        p_gen.add_argument("--negative", default=None, help="Negative prompt (qwen with cfg > 1.0)")
        p_gen.add_argument("--transparent", action="store_true", help="Enable Qwen 2.1 RGBA transparent background prompt wrapper")
        p_gen.add_argument("--prefix", default=None, help="ComfyUI SaveImage filename prefix")
        p_gen.add_argument("--set", action="append", default=[], help="Override workflow input: node_id.field=value")
        p_gen.add_argument("--out", default=None, help="Save output image directly to this file path")
        p_gen.add_argument("--out-dir", default=None, help="Save output image(s) into this directory")
        p_gen.add_argument("--front", action="store_true", help="Insert job at front of ComfyUI queue")
        p_gen.add_argument("--no-wait", action="store_true", help="Queue job and return immediately with prompt_id")
        p_gen.add_argument("--free-vram", action="store_true", help="Unload cached models before queuing if queue is idle")
        p_gen.add_argument("--force-size", action="store_true", help="Bypass 2048px / batch 4 VRAM safety caps")
        p_gen.add_argument("--timeout", type=float, default=300.0, help="Local wait timeout in seconds")
        p_gen.add_argument("--poll-interval", type=float, default=1.0, help="Local poll interval in seconds")
        p_gen.add_argument("--start-timeout", type=float, default=90.0, help="ComfyUI auto-start timeout in seconds")
        p_gen.set_defaults(func=cmd_generate)

    p_batch = sub.add_parser("batch", parents=[common], help="Queue multiple image requests in one command")
    p_batch.add_argument("--jobs-file", help="Path to JSON array file (or '-' for stdin)")
    p_batch.add_argument("--jobs-json", help="Inline JSON array of job objects")
    p_batch.add_argument("--default-model", choices=sorted(WORKFLOW_PROFILES.keys()), default="qwen")
    p_batch.add_argument("--out-dir", default=None, help="Default output directory for jobs without 'out'")
    p_batch.add_argument("--preserve-order", action="store_true", help="Do not group jobs by model")
    p_batch.add_argument("--front", action="store_true", help="Insert batch at front of queue")
    p_batch.add_argument("--no-wait", action="store_true", help="Enqueue all jobs and return immediately")
    p_batch.add_argument("--free-vram", action="store_true", help="Unload cached models before queuing if idle")
    p_batch.add_argument("--force-size", action="store_true")
    p_batch.add_argument("--timeout", type=float, default=900.0)
    p_batch.add_argument("--poll-interval", type=float, default=1.0)
    p_batch.add_argument("--start-timeout", type=float, default=90.0)
    p_batch.set_defaults(func=cmd_batch)

    p_q = sub.add_parser("queue", parents=[common], help="Show running and pending ComfyUI queue state")
    p_q.set_defaults(func=cmd_queue)

    p_wait = sub.add_parser("wait", parents=[common], help="Wait for queued prompt_id(s) and save outputs")
    p_wait.add_argument("--prompt-id", action="append", required=True, help="prompt_id (repeatable or comma-separated)")
    p_wait.add_argument("--out", default=None, help="Output file path (single prompt_id only)")
    p_wait.add_argument("--out-dir", default=None, help="Output directory")
    p_wait.add_argument("--timeout", type=float, default=600.0)
    p_wait.add_argument("--poll-interval", type=float, default=1.0)
    p_wait.set_defaults(func=cmd_wait)

    p_st = sub.add_parser("status", parents=[common], help="Check non-blocking status of prompt_id(s)")
    p_st.add_argument("--prompt-id", action="append", required=True)
    p_st.set_defaults(func=cmd_status)

    p_can = sub.add_parser("cancel", parents=[common], help="Cancel pending prompt_id(s), clear queue, or interrupt current run")
    p_can.add_argument("--prompt-id", action="append", default=[])
    p_can.add_argument("--clear", action="store_true")
    p_can.add_argument("--interrupt", action="store_true")
    p_can.set_defaults(func=cmd_cancel)

    p_fv = sub.add_parser("free-vram", parents=[common], help="Unload cached ComfyUI models to free GPU VRAM")
    p_fv.set_defaults(func=cmd_free_vram)

    p_stop = sub.add_parser("stop", parents=[common], help="Stop comfy-cli managed local ComfyUI server")
    p_stop.set_defaults(func=cmd_stop)

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except ComfyError as exc:
        emit({"ok": False, "error": str(exc)}, pretty=getattr(args, "pretty", False), exit_code=1)
    except Exception as exc:
        emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, pretty=getattr(args, "pretty", False), exit_code=1)


if __name__ == "__main__":
    main()
