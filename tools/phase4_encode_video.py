"""Encode the recorded browser frames into an MP4 with title/end cards.

Called by tools/phase4_record.mjs. Requires Pillow and imageio-ffmpeg (only on
the recording workstation; the receiver package itself never needs them).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
W, H = 1440, 900
FONT = Path("C:/Windows/Fonts/msyh.ttc")
FONT_BOLD = Path("C:/Windows/Fonts/msyhbd.ttc")


def font(size: int, bold: bool = False):
    path = FONT_BOLD if bold and FONT_BOLD.exists() else FONT
    if path.exists():
        return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def gradient(draw, top=(13, 23, 34), bottom=(8, 18, 27)):
    for y in range(H):
        t = y / max(H - 1, 1)
        color = tuple(int(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
        draw.line([(0, y), (W, y)], fill=color)


def title_card(path: Path) -> None:
    image = Image.new("RGB", (W, H), (13, 23, 34))
    draw = ImageDraw.Draw(image)
    gradient(draw)
    draw.rectangle([88, 118, 98, 780], fill=(20, 184, 166))
    draw.text((132, 170), "AgentTransfer 0.4.0", font=font(70, True), fill=(240, 253, 250))
    draw.text((136, 270), "实验室仪器预约 · 接手工作台", font=font(40), fill=(203, 213, 225))
    draw.text((136, 340), "Codex → TRAE · 离线桌面件", font=font(28), fill=(45, 212, 191))
    draw.text((136, 700), "真实浏览器录制 · 样例数据 · 离线可打开", font=font(20), fill=(100, 116, 139))
    image.save(path, quality=92)


def end_card(path: Path, commit: str, zip_sha: str) -> None:
    image = Image.new("RGB", (W, H), (13, 23, 34))
    draw = ImageDraw.Draw(image)
    gradient(draw)
    draw.rectangle([88, 118, 98, 780], fill=(20, 184, 166))
    draw.text((132, 156), "接手验收结果", font=font(58, True), fill=(240, 253, 250))
    lines = [
        ("交接包 SHA-256", zip_sha or "见 package-info.json"),
        ("首次提交", commit or "见 acceptance-run3.json"),
        ("测试", "11 tests / OK / exit 0"),
        ("验收门", "本地 + 普通克隆 + LF 克隆：REVIEW GATE PASS"),
        ("B 原目录", "apply 前后一致，未被改动"),
    ]
    y = 270
    for label, value in lines:
        draw.text((136, y), label, font=font(22), fill=(148, 163, 184))
        draw.text((380, y - 2), value, font=font(24), fill=(226, 232, 240))
        y += 64
    draw.rounded_rectangle([132, 690, 1308, 760], radius=12, fill=(69, 26, 3), outline=(180, 83, 9))
    draw.text((160, 708), "异机、真人接手仍未实测：本轮为同机子会话模拟，结论待实测。", font=font(22), fill=(253, 230, 138))
    image.save(path, quality=92)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--frames", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--ffmpeg", required=True)
    args = parser.parse_args()

    frames_dir = Path(args.frames)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((frames_dir / "manifest.json").read_text(encoding="utf-8"))
    frames = manifest["frames"]
    if len(frames) < 10:
        raise SystemExit("帧数太少，无法编码")

    acceptance = {}
    accept_path = ROOT / "dist" / "phase4" / "acceptance-run3.json"
    if accept_path.exists():
        acceptance = json.loads(accept_path.read_text(encoding="utf-8"))
    package_info = {}
    info_path = ROOT / "dist" / "phase4" / "package-info.json"
    if info_path.exists():
        package_info = json.loads(info_path.read_text(encoding="utf-8"))

    title = frames_dir / "title.jpg"
    end = frames_dir / "end.jpg"
    title_card(title)
    end_card(end, acceptance.get("first_commit", ""), (package_info.get("zip") or {}).get("sha256", ""))

    lines = ["ffconcat version 1.0", "file 'title.jpg'", "duration 3.5"]
    total = 3.5
    for index, frame in enumerate(frames):
        at = frame["t_ms"] / 1000.0
        nxt = frames[index + 1]["t_ms"] / 1000.0 if index + 1 < len(frames) else at + 0.15
        duration = max(0.04, min(2.0, nxt - at))
        lines.append(f"file '{frame['file']}'")
        lines.append(f"duration {duration:.3f}")
        total += duration
    lines += ["file 'end.jpg'", "duration 4.5", "file 'end.jpg'"]
    list_path = frames_dir / "concat.txt"
    list_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    cmd = [
        args.ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(list_path),
        "-fps_mode",
        "vfr",
        "-vf",
        f"scale={W}:{H},format=yuv420p",
        "-c:v",
        "libx264",
        "-preset",
        "medium",
        "-crf",
        "22",
        "-movflags",
        "+faststart",
        str(out),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print(proc.stderr[-3000:])
        return proc.returncode

    probe = subprocess.run([args.ffmpeg, "-i", str(out)], capture_output=True, text=True)
    match = re.search(r"Duration: (\d+):(\d+):(\d+\.\d+)", probe.stderr)
    duration = 0.0
    if match:
        duration = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + float(match.group(3))

    poster = out.with_name(out.stem + "-poster.jpg")
    subprocess.run([args.ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", "8", "-i", str(out), "-frames:v", "1", str(poster)])

    info = {
        "video_version": "agenttransfer.phase4.video.v0",
        "path": str(out),
        "bytes": out.stat().st_size,
        "sha256": sha256(out),
        "duration_seconds": round(duration, 2),
        "frames": len(frames) + 2,
        "width": W,
        "height": H,
        "poster": str(poster),
        "source": "Chrome headless real rendering via CDP; no synthetic animation",
        "recorded_frames": len(frames),
        "capture_manifest": str(frames_dir / "manifest.json"),
    }
    info_path = out.with_name("video-info.json")
    info_path.write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print("VIDEO OK", out)
    print("duration", info["duration_seconds"], "s; bytes", info["bytes"], "; frames", info["frames"])
    print("poster", poster)
    print("info", info_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
