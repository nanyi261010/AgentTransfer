"""Build the Phase 28 demo video from real UI screenshots.

Uses Pillow for title/end cards and caption bars and imageio_ffmpeg's bundled
ffmpeg for H.264 MP4 encoding (offline). It is a silent captioned screen tour;
every product scene is a real screenshot, no synthetic fake UI is drawn.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
OUT_DIR = ROOT / "dist" / "phase28"
ASSETS = ROOT / "docs" / "assets" / "phase28"
W, H = 1280, 800
FONT_CANDIDATES = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
]


def font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont:
    for candidate in ([r"C:\Windows\Fonts\msyhbd.ttc"] if bold else []) + FONT_CANDIDATES:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size)
            except OSError:
                continue
    return ImageFont.load_default()


def fit_image(image: Image.Image, width: int, height: int) -> Image.Image:
    image = image.convert("RGB")
    ratio = min(width / image.width, height / image.height)
    resized = image.resize((max(1, int(image.width * ratio)), max(1, int(image.height * ratio))), Image.LANCZOS)
    canvas = Image.new("RGB", (width, height), (238, 242, 247))
    canvas.paste(resized, ((width - resized.width) // 2, (height - resized.height) // 2))
    return canvas


def title_card(title: str, subtitle: str, footer: str, path: Path) -> None:
    img = Image.new("RGB", (W, H), (15, 23, 42))
    draw = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        draw.line([(0, y), (W, y)], fill=(int(15 + 10 * t), int(23 + 18 * t), int(42 + 32 * t)))
    # Accent bar
    draw.rounded_rectangle((90, 245, 100, 535), radius=5, fill=(37, 99, 235))
    draw.text((130, 260), title, font=font(64, bold=True), fill=(255, 255, 255))
    draw.text((132, 365), subtitle, font=font(28), fill=(203, 213, 225))
    draw.text((132, 470), footer, font=font(20), fill=(148, 163, 184))
    img.save(path)


def annotated(frame_path: Path, caption: str, tag: str, path: Path) -> None:
    base = Image.new("RGB", (W, H), (15, 23, 42))
    if frame_path.is_file():
        shot = Image.open(frame_path)
        fit = fit_image(shot, W, H)
        base.paste(fit, (0, 0))
    draw = ImageDraw.Draw(base, "RGBA")
    draw.rectangle((0, H - 104, W, H), fill=(15, 23, 42, 215))
    draw.rectangle((32, H - 82, 38, H - 26), fill=(37, 99, 235, 255))
    draw.text((56, H - 86), caption, font=font(26, bold=True), fill=(255, 255, 255, 255))
    draw.text((56, H - 48), tag, font=font(16), fill=(148, 163, 184, 255))
    base.save(path)


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    scenes = [
        ("title", "AgentTransfer 1.0.0", "本地优先的 AI 会话管理、开发记忆与项目交接", 3.2),
        (str(ASSETS / "02-home-overview.png"), "本地工作台：项目、会话与首次连接引导", "真实界面 · 首页工作台与数据概览", 4.8),
        (str(ASSETS / "01-first-connect-guide.png"), "首次连接：先检测，再预览，确认后才写入", "保留原有 Hooks 条目 · 写入前备份 · 可断开/卸载解除", 5.4),
        (str(ASSETS / "03-switch-handoff.png"), "通用 Passport：跨工具接手卡与约束清单", "需求 / 业务规则 / 冻结测试 / 验证命令 / 证据", 4.8),
        (str(ROOT / "dist" / "phase22" / "ui-check" / "screenshots" / "03-session-search-detail-1366x768.png"), "会话检索、详情与证据定位", "真实会话 · 项目与会话双向定位", 4.4),
        (str(ROOT / "dist" / "phase23" / "ui-check" / "screenshots" / "01-memory-extracted.png"), "开发记忆：需求、决策、规则与冲突", "自动提取 + 人工编辑 + 冲突状态保留", 4.6),
        (str(ASSETS / "04-portable-handoff.png"), "便携交接包：脱敏、重复保护与中断恢复", "context / incremental / full_project · 原子发布", 4.8),
        (str(ASSETS / "05-reliability-backup.png"), "可靠性维护：数据库备份恢复与配置回滚", "健康检查 · 自动备份 · 界面一键恢复 · 脱敏预览", 4.8),
        (str(ROOT / "dist" / "phase27" / "ui" / "vue-restored-render.png"), "真实 Vue 3 项目恢复后渲染验证", "受控实验项目 · 圆角 12px / 主色令牌 · 失败签名保留", 4.0),
        ("end", "1.0.0 发布候选构建", "安装包 / 便携版 / 卸载验证 / 操作教程 / TRAE 开发证明 · 真实异机与对照试验仍待完成", 3.6),
    ]
    with tempfile.TemporaryDirectory(prefix="at-p28-video-") as tmp:
        tmp_dir = Path(tmp)
        concat_lines = []
        scene_info = []
        poster = OUT_DIR / "demo-poster.jpg"
        for idx, (src, caption, tag, duration) in enumerate(scenes, start=1):
            frame = tmp_dir / f"frame-{idx:02d}.png"
            if src == "title":
                title_card(caption, tag, "第二十八阶段 · 比赛演示视频（真实界面截图，无旁白）", frame)
                Image.open(frame).save(poster, quality=92)
            elif src == "end":
                title_card(caption, tag, "详见 docs/第二十八阶段正式发布与参赛交付报告.md", frame)
            else:
                annotated(Path(src), caption, tag, frame)
            concat_lines.append(f"file '{frame.as_posix()}'")
            concat_lines.append(f"duration {duration}")
            scene_info.append({"index": idx, "caption": caption, "tag": tag, "duration": duration, "source": src, "frame_sha256": hashlib.sha256(frame.read_bytes()).hexdigest()})
        list_path = tmp_dir / "concat.txt"
        list_path.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")
        output = OUT_DIR / "AgentTransfer-1.0.0-demo.mp4"
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        cmd = [
            ffmpeg,
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_path),
            "-vf",
            "fps=30,format=yuv420p",
            "-c:v",
            "libx264",
            "-preset",
            "medium",
            "-crf",
            "20",
            "-movflags",
            "+faststart",
            "-an",
            str(output),
        ]
        cp = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if cp.returncode != 0:
            raise SystemExit(f"ffmpeg encode failed:\n{cp.stderr[-2000:]}")
        # Probe dimensions/duration via ffmpeg -i stderr.
        probe = subprocess.run([ffmpeg, "-i", str(output)], capture_output=True, text=True, encoding="utf-8", errors="replace")
        info = {
            "schema_version": "agenttransfer.phase28-video.v1",
            "generated_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "video": str(output),
            "bytes": output.stat().st_size,
            "sha256": hashlib.sha256(output.read_bytes()).hexdigest(),
            "poster": str(poster),
            "poster_sha256": hashlib.sha256(poster.read_bytes()).hexdigest(),
            "resolution": [W, H],
            "audio": "none (silent captioned screen tour)",
            "encoder": "imageio_ffmpeg bundled ffmpeg + libx264",
            "scenes": scene_info,
            "probe_marker": next((line.strip() for line in probe.stderr.splitlines() if "Duration:" in line), ""),
        }
        (OUT_DIR / "video-info.json").write_text(json.dumps(info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps({"video": str(output), "bytes": info["bytes"], "probe": info["probe_marker"]}, ensure_ascii=False, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
