"""Adapter for the deployed DramaShift H3 reference-to-video node."""
import hashlib
import json
import re
import subprocess
from fractions import Fraction
from secrets import randbits
from urllib.parse import urlencode
from uuid import UUID

from .render_media import FPS, probe

NODE = "DramaShiftH3References"
DEPTH_NODE = "DramaShiftH3Depth"
ALIGNED_DEPTH_NODE = "DramaShiftH3AlignedDepth"
MOTION_RULE = ("Use the supplied depth video as the camera and motion reference for the entire segment. "
               "Follow its shot timing, framing, and movements. Use the numbered pictures for visual appearance.")
SIZES = {"16:9": (1344, 768), "9:16": (768, 1344)}


def output_frames(duration):
    return max(90, min(362, 5 + 17 * round((duration * FPS - 5) / 17)))


def workflow(prompt, images, duration, ratio, *, guide=None, aligned=False, audio="generate"):
    if aligned and not guide:
        raise ValueError("Aligned H3 requires a motion guide.")
    width, height = SIZES[ratio]
    # Keep the seed exactly representable in ComfyUI's JavaScript clients.
    request = dict(version="ref2va-tela4-v1", images=images, prompt=prompt, frames=output_frames(duration),
                   seed=randbits(53), width=width, height=height, audio=audio)
    if guide:
        request.update(version="vda-vits-tela4-v2",clip=guide)
    node=ALIGNED_DEPTH_NODE if aligned else DEPTH_NODE if guide else NODE
    return {"prompt": {"14": {"class_type": node,
                              "inputs": {"request": json.dumps(request, ensure_ascii=False)}}}}


def guide_timing(start,time_points,guide_frames):
    """Map decoded source-frame offsets to the same clock as the H3 shot and dialogue cues."""
    expression=f"{time_points[-1][1]:.9f}"
    for (left,at),(right,finish) in reversed(list(zip(time_points,time_points[1:]))):
        first=left*FPS-start
        stop=right*FPS-start
        if stop<=first:
            continue
        seconds_per_frame=(finish-at)/(stop-first)
        expression=f"if(lt(N,{stop:.9f}),{at:.9f}+(N-({first:.9f}))*{seconds_per_frame:.12f},{expression})"
    return f"settb=1/{FPS*1000},setpts='{expression}/TB',fps={FPS},tpad=stop_mode=clone:stop={guide_frames}"


def cut_motion_guide(source, target, start, frames, *, aligned_duration=None, time_points=None):
    timing=f"setpts=N/({FPS}*TB)"
    guide_frames=frames
    if aligned_duration is not None:
        source_stream,=probe(source,"-select_streams","v:0","-show_streams")["streams"]
        if int(source_stream.get("nb_frames") or 0)<start+frames:
            raise ValueError("Incomplete source segment")
        time_points=time_points or [(start/FPS,0),((start+frames)/FPS,aligned_duration)]
        guide_frames=output_frames(aligned_duration)
        actual_duration=guide_frames/FPS
        if actual_duration<aligned_duration:
            # Preserve the last source beat when H3 rounds the requested length down.
            time_points=[(source_time,output_time*actual_duration/aligned_duration)
                         for source_time,output_time in time_points]
        timing=guide_timing(start,time_points,guide_frames)
    subprocess.run(
        ["ffmpeg","-nostdin","-v","error","-i",str(source),"-map","0:v:0",
         "-vf",f"trim=start_frame={start}:end_frame={start+frames},{timing}",
         "-r",str(FPS),"-fps_mode","cfr","-frames:v",str(guide_frames),"-an","-sn","-dn",
         "-c:v","libx264","-preset","fast","-crf","19","-bf","0","-pix_fmt","yuv420p",
         "-video_track_timescale",str(FPS*1000),str(target)],
        capture_output=True,check=True,timeout=120,
    )
    stream,=probe(target,"-select_streams","v:0","-show_streams")["streams"]
    duration=int(stream.get("duration_ts") or 0)*Fraction(stream["time_base"])
    if int(stream.get("nb_frames") or 0)!=guide_frames or duration!=Fraction(guide_frames,FPS):
        raise ValueError("Incomplete motion guide segment")
    return guide_frames


def motion_prompt(text):
    if MOTION_RULE in text.splitlines():
        return text
    for heading in ("detailed_description:\n","integrated_multimodal_description:\n"):
        if heading in text:
            return text.replace(heading,heading+MOTION_RULE+"\n",1)
    return MOTION_RULE+"\n"+text


def png_reference(path):
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-frames:v", "1",
         "-c:v", "png", "-f", "image2pipe", "pipe:1"],
        capture_output=True, check=True, timeout=30,
    )
    data = result.stdout
    return "ds-" + hashlib.sha256(data).hexdigest() + ".png", data


def history_path(base, task):
    return f"{base}/history/{UUID(str(task))}"


def result(body, task, base):
    entry = body.get(str(task))
    if not entry:
        return {"status": "pending"}, None
    if entry.get("status", {}).get("status_str") == "success":
        outputs = entry.get("outputs", {}).get("14", {}).get("images", [])
        for item in outputs:
            filename = item.get("filename", "")
            if (item.get("type") == "output" and not item.get("subfolder")
                    and re.fullmatch(r"dramashift_h3_tela_[0-9a-f]{32}\.mp4", filename)):
                return {"status": "succeeded"}, base + "/view?" + urlencode({"filename": filename, "type": "output"})
        return {"status": "failed", "code": "missing_video_output"}, None
    return {"status": "failed", "code": "h3_execution_error"}, None
