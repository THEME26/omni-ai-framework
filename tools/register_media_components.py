#!/usr/bin/env python3
"""注册 DashScope 媒体生成原子组件与本地镜头合成组件。

默认写入项目真实数据库（data/omni.db），幂等可重复执行（同名版本号 +1）。
模型与分辨率均可在调用时通过 args 覆盖；组件自带 max_calls_per_task 费用闸门。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from omni import capabilities  # noqa: E402

DASHSCOPE_BASE = "https://dashscope.aliyuncs.com"
_WIN_FFMPEG = r"D:\tools\ffmpeg\bin\ffmpeg.exe"
DEFAULT_FFMPEG = _WIN_FFMPEG if Path(_WIN_FFMPEG).is_file() else "ffmpeg"


def build_specs(base_url: str = DASHSCOPE_BASE, ffmpeg: str = DEFAULT_FFMPEG) -> dict[str, tuple[str, dict]]:
    auth_headers = {
        "Authorization": "Bearer {{env.DASHSCOPE_API_KEY}}",
        "Content-Type": "application/json",
    }
    specs: dict[str, tuple[str, dict]] = {}

    specs["dashscope_t2i"] = (
        "文生图(qwen-image-2.0,约¥0.2/张)。输入prompt，产出PNG素材，返回素材ID供i2v或合成用。",
        {
            "type": "http",
            "method": "POST",
            "url": f"{base_url}/api/v1/services/aigc/multimodal-generation/generation",
            "headers": auth_headers,
            "body": {
                "model": "{{model}}",
                "input": {
                    "messages": [{"role": "user", "content": [{"text": "{{prompt}}"}]}],
                },
                "parameters": {
                    "size": "{{size}}",
                    "watermark": False,
                    "prompt_extend": True,
                    "seed": "{{seed}}",
                },
            },
            "inputs": {
                "prompt": {"required": True, "description": "画面提示词（中文或英文，可含风格、构图、角色固定描述）"},
                "model": {"default": "qwen-image-2.0", "description": "模型名"},
                "size": {"default": "1536*2688", "description": "宽*高像素，默认9:16竖屏1536*2688"},
                "seed": {"default": 42, "description": "随机种子，固定seed有助于角色一致"},
                "filename": {"default": "shot.png", "description": "素材文件名"},
            },
            "timeout": 240,
            "response": {
                "media_type": "image",
                "media_path": "output.choices.0.message.content.0.image",
                "filename": "{{filename}}",
            },
            "ports": {
                "inputs": [{"name": "prompt", "type": "text", "required": True, "bind": "prompt"}],
                "outputs": [{"name": "image", "type": "image"}],
            },
            "max_calls_per_task": 12,
        },
    )

    specs["dashscope_i2v"] = (
        "图生视频(wan2.2-i2v-flash默认480P无声5秒约¥0.5)。img填参考图素材ID，产出MP4视频素材。",
        {
            "type": "http",
            "method": "POST",
            "url": f"{base_url}/api/v1/services/aigc/video-generation/video-synthesis",
            "headers": {
                "Authorization": "Bearer {{env.DASHSCOPE_API_KEY}}",
                "X-DashScope-Async": "enable",
                "Content-Type": "application/json",
            },
            "body": {
                "model": "{{model}}",
                "input": {"prompt": "{{prompt}}", "img_url": "{{img}}"},
                "parameters": {
                    "resolution": "{{resolution}}",
                    "prompt_extend": "{{prompt_extend}}",
                    "watermark": False,
                    "seed": "{{seed}}",
                },
            },
            "inputs": {
                "img": {"type": "asset", "as": "data_uri", "required": True, "description": "参考首帧图的素材ID（t2i产出的素材ID）"},
                "prompt": {"required": True, "description": "运动与镜头提示词，描述画面中主体的动作与运镜"},
                "model": {"default": "wan2.2-i2v-flash", "description": "默认wan2.2-i2v-flash便宜；可选wan2.2-i2v-plus"},
                "resolution": {"default": "480P", "description": "分辨率", "enum": ["480P", "720P", "1080P"]},
                "prompt_extend": {"default": False, "description": "是否让平台改写提示词，默认False保持分镜可控"},
                "seed": {"default": 42, "description": "随机种子"},
            },
            "timeout": 60,
            "poll": {
                "url": f"{base_url}/api/v1/tasks/{{{{response.output.task_id}}}}",
                "method": "GET",
                "status_path": "output.task_status",
                "done": ["succeeded"],
                "failed": ["failed", "error", "canceled", "cancelled", "unknown"],
                "interval": 5,
                "max_wait": 900,
                "result_path": "output.video_url",
            },
            "ports": {
                "inputs": [
                    {"name": "img", "type": "image", "required": True, "bind": "img"},
                    {"name": "prompt", "type": "text", "bind": "prompt"},
                ],
                "outputs": [{"name": "video", "type": "video"}],
            },
            "response": {"media_type": "video"},
            "max_calls_per_task": 12,
        },
    )

    specs["dashscope_tts"] = (
        "语音合成(qwen3-tts-flash约¥0.8/万字符)。输入text与voice，产出音频素材，返回素材ID供合成配音。",
        {
            "type": "http",
            "method": "POST",
            "url": f"{base_url}/api/v1/services/aigc/multimodal-generation/generation",
            "headers": auth_headers,
            "body": {
                "model": "qwen3-tts-flash",
                "input": {
                    "text": "{{text}}",
                    "voice": "{{voice}}",
                    "language_type": "{{language_type}}",
                },
            },
            "inputs": {
                "text": {"required": True, "description": "需要朗读的对白或旁白文本"},
                "voice": {"default": "Cherry", "description": "音色名，如 Cherry、Ethan、Serena"},
                "language_type": {"default": "Chinese", "description": "语言类型"},
                "filename": {"default": "voice.wav", "description": "音频素材文件名"},
            },
            "timeout": 120,
            "response": {
                "media_type": "audio",
                "media_path": "output.audio.url",
                "filename": "{{filename}}",
            },
            "ports": {
                "inputs": [{"name": "text", "type": "text", "required": True, "bind": "text"}],
                "outputs": [{"name": "audio", "type": "audio"}],
            },
            "max_calls_per_task": 30,
        },
    )

    specs["compose_shots"] = (
        "本地合成成片。manifest传JSON字符串：shots列表含video/audio/subtitle，自动对齐时长拼接输出MP4。",
        {
            "type": "command",
            "command": sys.executable,
            "cwd": str(ROOT),
            "args": [
                str(ROOT / "tools" / "media_compose.py"),
                "--manifest", "{{manifest}}",
                "--out", "{{out}}",
                "--ffmpeg", "{{ffmpeg}}",
            ],
            "inputs": {
                "manifest": {
                    "required": True,
                    "description": 'JSON字符串，格式{"shots":[{"video":"素材ID","audio":"素材ID","subtitle":"字幕"}]}',
                },
                "out": {"default": "data/workspace/output/final_shot.mp4", "description": "输出MP4路径"},
                "ffmpeg": {"default": ffmpeg, "description": "ffmpeg.exe路径"},
            },
            "ports": {
                "inputs": [
                    {"name": "videos", "type": "video", "required": True, "ordered": True, "bind": "manifest.videos"},
                    {"name": "audios", "type": "audio", "ordered": True, "bind": "manifest.audios"},
                    {"name": "subtitles", "type": "text", "ordered": True, "bind": "manifest.subtitles"},
                ],
                "outputs": [{"name": "video", "type": "video"}],
            },
            "timeout": 600,
            "output_file": "{{out}}",
            "output_media_type": "video",
        },
    )
    return specs


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只校验规格并打印 JSON，不写入数据库")
    ap.add_argument("--ffmpeg", default=DEFAULT_FFMPEG, help="ffmpeg 可执行文件路径")
    args = ap.parse_args()
    specs = build_specs(ffmpeg=args.ffmpeg)
    out = {}
    for name, (summary, spec) in specs.items():
        if args.dry_run:
            capabilities.normalize_component(spec)
            out[name] = summary
        else:
            rec = capabilities.save_capability("component", name, spec=spec, summary=summary, source="user", status="active")
            out[name] = {"id": rec["id"], "version": rec.get("version"), "status": rec.get("status")}
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
