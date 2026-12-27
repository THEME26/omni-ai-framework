#!/usr/bin/env python3
"""镜头清单合成单个 MP4 成片并生成外挂 SRT 字幕。

用法：
  python tools/media_compose.py --manifest '{"shots":[{"video":"a_xxx","audio":"a_yyy","subtitle":"台词"}]}' --out out/final.mp4 --ffmpeg D:/tools/ffmpeg/bin/ffmpeg.exe

manifest 支持 JSON 字符串或 JSON 文件路径。每个 shot：
  video: 素材 ID / 本地路径 / http(s) URL（与 image 至少填一个）
  image: 素材 ID / 本地路径 / http(s) URL（静态画面镜头）
  audio: 配音素材 ID / 本地路径 / http(s) URL（可空，空则补静音轨）
  subtitle: 字幕文本（写入同名 .srt 并作为文本素材入库）
  duration: 可选，镜头时长秒数覆盖；默认取 max(视频时长, 配音时长)

也接受画布有序端口形态（按槽位对齐，缺的轨道留空）：
  {"videos": [素材ID, ...], "audios": [素材ID, ...], "subtitles": ["字幕", ...]}
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from omni import invoke, store  # noqa: E402


def _default_ffmpeg() -> str:
    cand = r"D:\tools\ffmpeg\bin\ffmpeg.exe"
    if os.path.isfile(cand):
        return cand
    return shutil.which("ffmpeg") or "ffmpeg"


def _run(cmd: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, timeout=timeout)


def _duration_sec(ffmpeg: str, path: str) -> float:
    cp = _run([ffmpeg, "-hide_banner", "-i", path], timeout=60)
    err = (cp.stderr or b"").decode("utf-8", "replace")
    m = re.search(r"Duration:\s*(\d+):(\d+):([\d.]+)", err)
    if not m:
        return 0.0
    h, mnt, s = int(m.group(1)), int(m.group(2)), float(m.group(3))
    return h * 3600 + mnt * 60 + s


def _resolve_media(ref: str) -> str:
    s = str(ref or "").strip()
    if not s:
        return ""
    if os.path.isfile(s):
        return str(Path(s).resolve())
    return invoke.resolve_asset_value(s, "path")


def _fmt_srt_time(sec: float) -> str:
    ms = max(0, int(round(sec * 1000)))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, rem = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"


def _shots_from_tracks(manifest: dict) -> list[dict]:
    """把画布有序端口形态的 manifest（videos / audios / subtitles 列表）按槽位对齐成 shots。"""
    videos = manifest.get("videos") or []
    audios = manifest.get("audios") or []
    subs = manifest.get("subtitles") or []
    if isinstance(videos, str):
        videos = [videos]
    if not isinstance(videos, list) or not videos:
        raise ValueError("manifest.shots 须为非空列表（或提供 videos 列表）")
    if not isinstance(audios, list):
        audios = [audios]
    if not isinstance(subs, list):
        subs = [subs]
    shots: list[dict] = []
    for i, v in enumerate(videos):
        shot = dict(v) if isinstance(v, dict) else {"video": v}
        if not shot.get("video") and not shot.get("image"):
            raise ValueError(f"manifest.videos[{i}] 为空")
        if i < len(audios) and audios[i] and not shot.get("audio"):
            shot["audio"] = audios[i]
        if i < len(subs) and subs[i] and not shot.get("subtitle"):
            shot["subtitle"] = subs[i]
        shots.append(shot)
    return shots


def compose(manifest: dict, out_path: str, ffmpeg: str | None = None, task_id: str | None = None) -> dict:
    store.init_db()
    task_id = task_id or os.environ.get("OMNI_TASK_ID") or None
    shots = manifest.get("shots")
    if (not isinstance(shots, list) or not shots) and (manifest.get("videos") or manifest.get("images")):
        shots = _shots_from_tracks(manifest)
    if not isinstance(shots, list) or not shots:
        raise ValueError("manifest.shots 须为非空列表")
    ff = ffmpeg or _default_ffmpeg()
    width = int(manifest.get("width") or 720)
    height = int(manifest.get("height") or 1280)
    fps = int(manifest.get("fps") or 24)
    crf = str(manifest.get("crf") or 23)

    out = Path(out_path)
    if not out.is_absolute():
        out = (Path.cwd() / out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    tmp_dir = Path(tempfile.mkdtemp(prefix="omni_compose_"))
    try:
        seg_files: list[str] = []
        timings: list[tuple[float, float, str]] = []
        cursor = 0.0
        for i, shot in enumerate(shots):
            if not isinstance(shot, dict):
                raise ValueError(f"shots[{i}] 须为对象")
            vref = str(shot.get("video") or "").strip()
            iref = str(shot.get("image") or "").strip()
            aref = str(shot.get("audio") or "").strip()
            if not vref and not iref:
                raise ValueError(f"shots[{i}] 缺少 video 或 image")

            vp = _resolve_media(vref) if vref else ""
            ap = _resolve_media(aref) if aref else ""
            ip = _resolve_media(iref) if iref else ""

            v_dur = _duration_sec(ff, vp) if vp else 0.0
            a_dur = _duration_sec(ff, ap) if ap else 0.0
            if shot.get("duration"):
                dur = float(shot["duration"])
            elif ip and not vp:
                dur = max(float(shot.get("min_image_sec") or 3.0), a_dur)
            else:
                dur = max(v_dur, a_dur, 0.5)
            dur = max(0.4, round(dur, 3))

            seg = tmp_dir / f"seg_{i:03d}.mp4"
            cmd = [ff, "-y", "-hide_banner", "-loglevel", "error"]
            if vp:
                cmd += ["-i", vp]
            else:
                cmd += ["-loop", "1", "-i", ip]
            if ap:
                cmd += ["-i", ap]
            cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]

            vf_parts = [
                f"scale={width}:{height}:force_original_aspect_ratio=decrease",
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black",
            ]
            if vp and dur > v_dur + 0.05:
                vf_parts.append(f"tpad=stop_mode=clone:stop_duration={dur - v_dur + 0.5:.3f}")
            vf_parts += [f"fps={fps}", "setsar=1", "format=yuv420p"]

            cmd += [
                "-map", "0:v:0", "-map", "1:a:0",
                "-vf", ",".join(vf_parts),
                "-af", "apad=whole_dur=" + f"{dur:.3f}",
                "-t", f"{dur:.3f}",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", crf, "-r", str(fps), "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "128k",
                str(seg),
            ]
            cp = _run(cmd, timeout=300)
            if cp.returncode != 0:
                err = (cp.stderr or b"").decode("utf-8", "replace")[-600:]
                raise RuntimeError(f"第 {i + 1} 个镜头转码失败: {err}")
            seg_files.append(seg)
            sub = str(shot.get("subtitle") or "").strip()
            timings.append((cursor, cursor + dur, sub))
            cursor += dur

        list_file = tmp_dir / "concat.txt"
        lines = ["file '" + str(p).replace("\\", "/").replace("'", "'\\''") + "'" for p in seg_files]
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        cp = _run([
            ff, "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(list_file),
            "-c", "copy", "-movflags", "+faststart", str(out),
        ], timeout=300)
        if cp.returncode != 0:
            cp2 = _run([
                ff, "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(list_file),
                "-c:v", "libx264", "-crf", crf, "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(out),
            ], timeout=600)
            if cp2.returncode != 0:
                raise RuntimeError("ffmpeg 合成失败: " + (cp2.stderr or b"").decode("utf-8", "replace")[-600:])

        srt_blocks = []
        n = 0
        for start, end, sub in timings:
            if sub:
                n += 1
                srt_blocks.append(f"{n}\n{_fmt_srt_time(start)} --> {_fmt_srt_time(end)}\n{sub}\n")
        srt_text = "\n".join(srt_blocks)
        srt_path = out.with_suffix(".srt")
        if srt_text:
            srt_path.write_text(srt_text, encoding="utf-8")
            store.init_db()
            srt_aid = store.put_asset(
                srt_text, type="text", source="ai", state="已生成",
                task_id=task_id, meta={"kind": "subtitle", "title": srt_path.name, "filename": srt_path.name},
                user_id=int(os.environ.get("OMNI_USER_ID") or 0),
            )
        else:
            srt_aid = ""

        return {
            "out": str(out),
            "srt": str(srt_path) if srt_text else "",
            "srt_asset_id": srt_aid,
            "duration_sec": round(cursor, 3),
            "shots": len(shots),
            "bytes": out.stat().st_size,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True, help="JSON 字符串或 JSON 文件路径")
    ap.add_argument("--out", required=True, help="输出 mp4 路径")
    ap.add_argument("--ffmpeg", default="", help="ffmpeg.exe 路径")
    ap.add_argument("--task-id", default="", help="关联的 OMNI 任务 ID（字幕素材归属）")
    args = ap.parse_args()
    raw = args.manifest.strip()
    if not raw.startswith("{") and os.path.isfile(raw):
        manifest = json.loads(Path(raw).read_text(encoding="utf-8"))
    else:
        manifest = json.loads(raw)
    info = compose(manifest, args.out, args.ffmpeg or None, args.task_id or None)
    print(json.dumps(info, ensure_ascii=False))


if __name__ == "__main__":
    main()
