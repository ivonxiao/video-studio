import hashlib
import json
import math
import os
import re
import subprocess
from pathlib import Path


PUBLIC_ERRORS = {"分集缺少可处理的视频帧", "转绘片段时长不足，需重新生成", "交付文件时长与原集不符", "交付文件缺少目标音轨"}
FPS = 24
MAX_FRAMES = 20 * FPS


def ffmpeg(arguments: list[str], destination: Path):
    temporary = destination.with_name(destination.stem + ".partial" + destination.suffix)
    try:
        subprocess.run(
            ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-protocol_whitelist", "file", *arguments,
             "-movflags", "+faststart", str(temporary)], check=True,
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=7200,
        )
        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def probe(path: Path, *options) -> dict:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", *options, "-of", "json", str(path)],
        capture_output=True, check=True, timeout=300,
    )
    return json.loads(result.stdout)


def detect_cuts(source: Path) -> list[int]:
    # Look for isolated, lower-scoring edits as well as large scene changes.
    # An angle change within a scene can retain much of the same palette.
    scan=subprocess.run(["ffmpeg","-nostdin","-v","error","-i",str(source),"-an","-vf",
        "scale=240:-2,select='gt(scene,0.06)',metadata=print:file=-","-f","null","-"],
        check=True,capture_output=True,text=True,timeout=7200)
    scores={round(float(t)*FPS):float(score) for t,score in
            re.findall(r"pts_time:([\d.e+-]+)\s+lavfi\.scene_score=([\d.e+-]+)",scan.stdout)}
    return sorted(frame for frame,score in scores.items() if score>.30 or (
        score>=.18 and score>=2.5*max(scores.get(frame+offset,0) for offset in (-3,-2,-1,1,2,3))))


def prepare(source: Path, directory: Path):
    normalized = directory / "source.mp4"
    if not normalized.exists():
        ffmpeg([
            "-i", str(source), "-map", "0:V:0", "-map", "0:a:0?",
            "-vf", "fps=24,scale='min(1280,iw)':'min(1280,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
            "-g", str(MAX_FRAMES), "-keyint_min", "48", "-sc_threshold", "40",
            "-c:a", "aac", "-ar", "48000", "-b:a", "192k",
        ], normalized)
    streams = probe(normalized, "-show_streams")["streams"]
    video = next(stream for stream in streams if stream["codec_type"] == "video")
    frames = int(video["nb_frames"])
    if frames < 1:
        raise ValueError("分集缺少可处理的视频帧")
    cuts=[0,*(frame for frame in detect_cuts(normalized) if 0<frame<frames),frames]
    clips=[{"start":a,"frames":b-a} for a,b in zip(cuts,cuts[1:])]
    return {
        "frames": frames, "width": video["width"], "height": video["height"],
        "audio": any(stream["codec_type"] == "audio" for stream in streams), "clips": clips,
    }


def input_clip(directory: Path, index: int | str, clip: dict, cast: bool = False) -> Path:
    path = directory / f"in-{index}.mp4"
    if not path.exists():
        minimum = 3 if cast else 2
        scale = "scale='if(lt(iw,ih),720,-2)':'if(lt(iw,ih),-2,720)',setsar=1," if cast else ""
        ffmpeg([
            "-ss", str(clip["start"] / FPS), "-i", str(directory / "source.mp4"),
            "-an", "-vf", scale + "trim=end_frame=" + str(clip["frames"]) + f",tpad=stop_mode=clone:stop_duration={minimum}",
            "-frames:v", str(max(minimum * FPS, clip["frames"])), "-c:v", "libx264",
            "-b:v", "1000k", "-maxrate", "1200k", "-bufsize", "360k", "-pix_fmt", "yuv420p",
        ], path)
    return path


def conform(source: Path, dest: Path, episode: dict, frames: int):
    width, height = episode["width"], episode["height"]
    ffmpeg([
        "-i", str(source), "-an", "-vf",
        f"fps={FPS},scale={width}:{height}:force_original_aspect_ratio=decrease,"
        f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,tpad=stop_mode=clone:stop_duration=0.5",
        "-frames:v", str(frames), "-c:v", "libx264", "-preset", "veryfast",
        "-crf", "18", "-pix_fmt", "yuv420p",
    ], dest)
    if int(probe(dest, "-select_streams", "v:0", "-show_streams")["streams"][0]["nb_frames"]) != frames:
        dest.unlink()
        raise ValueError("转绘片段时长不足，需重新生成")


def assemble(directory: Path, episode: dict):
    concat = directory / "clips.txt"
    concat.write_text("".join(f"file 'out-{i}.mp4'\n" for i in range(len(episode["clips"]))))
    destination = directory / "localized.mp4"
    ffmpeg([
        "-f", "concat", "-safe", "1", "-i", str(concat), "-i", str(directory / "source.mp4"),
        "-map", "0:v:0", "-map", "1:a:0?", "-c", "copy",
        "-t", str(episode["frames"] / FPS),
    ], destination)
    return destination


def verify_output(path: Path, episode: dict):
    streams = probe(path, "-show_streams")["streams"]
    video = next((s for s in streams if s["codec_type"] == "video"), None)
    expected = episode["frames"] / FPS
    if not video or abs(float(video["duration"]) - expected) > min(0.55, expected * 0.12):
        raise ValueError("交付文件时长与拼接计划不符")
    if episode["audio"] and not any(s["codec_type"] == "audio" for s in streams):
        raise ValueError("交付文件缺少目标音轨")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file",
                    "-i", str(path), "-map", "0:v:0", "-map", "0:a:0?", "-f", "null", "-"],
                   check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=7200)

def middle_time(frames: int) -> float:
    return (frames // 2) / FPS


def reference_frame(path: Path, frames: int, args: list[str], timestamp: float | None = None) -> bytes:
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file", "-ss",
         str(middle_time(frames) if timestamp is None else timestamp), "-i", str(path), "-frames:v", "1", *args, "pipe:1"],
        check=True, capture_output=True, timeout=120,
    )
    if not result.stdout:
        raise ValueError("无法读取转绘参考帧")
    return result.stdout


def find_reference(path: Path, frames: int, size: tuple[int, int], directory: Path):
    # Only reuse a prior view if both layout and colours closely match across the whole frame.
    pixels = reference_frame(path, frames, ["-vf", "scale=32:32", "-pix_fmt", "rgb24", "-f", "rawvideo"])
    prefix = f"{size[0]}x{size[1]}-"
    digest = prefix + hashlib.sha256(pixels).hexdigest()
    directory.mkdir(exist_ok=True)
    candidate = directory / (digest + ".jpg")
    if not candidate.exists() and max(pixels) - min(pixels) > 24:
        for fingerprint in directory.glob(prefix + "*.rgb"):
            previous = fingerprint.read_bytes()
            if len(previous) != len(pixels) or not fingerprint.with_suffix(".jpg").is_file():
                continue
            # A tiny encode-induced difference can change an exact hash, particularly across episodes.
            difference = [abs(a - b) for a, b in zip(pixels, previous)]
            if max(difference) <= 10 and sum(difference) <= len(pixels):
                return fingerprint.stem, fingerprint.with_suffix(".jpg")
    (directory / (digest + ".rgb")).write_bytes(pixels)
    return digest, candidate


def save_reference(source: Path, destination: Path, frames: int, timestamp: float | None = None):
    jpeg = reference_frame(source, frames, ["-vf", "scale='min(iw,960)':-2", "-c:v", "mjpeg",
                                            "-q:v", "3", "-f", "image2pipe"], timestamp)
    destination.parent.mkdir(exist_ok=True)
    temporary = destination.with_suffix(".partial")
    temporary.write_bytes(jpeg)
    os.replace(temporary, destination)
