"""Build reusable before/after visual references and render a source edit with them."""
import hashlib
import math
import os
import subprocess

from . import render_media as media
from .storyboard import image_file, ref_sheet
from .render_services import Rejected, ServiceFailure


def assets(run):
    return [v for v in run["board"]["images"].values() if v["kind"] != "shot" and v["status"] == "approved"]


def reference_boards(root, run, scope=None):
    items = assets(run)
    if scope is not None:
        items=[i for i in items if i["id"] in scope]
        if not items:
            return []
    if not items:
        raise ServiceFailure("请先核准整剧资产")
    version = hashlib.sha256("|".join(i["version"] for i in items).encode()).hexdigest()
    folder = root / "cast" / version
    folder.mkdir(parents=True, exist_ok=True)
    # Each tile pairs one original subject with its approved market design. Keep both sides
    # in the same tile so the video editor receives an explicit identity mapping.
    pairs = []
    for item in items:
        source = root / item["episode"] / f"source-{item['index']}.jpg"
        cropped = root / ("subject-" + item["id"] + ".jpg")
        if cropped.is_file():
            source = cropped
        card = folder / (item["id"] + ".jpg")
        if not card.exists():
            out = card.with_suffix(".tmp.jpg")
            subprocess.run(["ffmpeg","-nostdin","-v","error","-y","-i",str(source),"-i",str(image_file(root,item)),
                "-filter_complex","[0:v]scale=384:384:force_original_aspect_ratio=decrease,pad=384:384:(ow-iw)/2:(oh-ih)/2[a];"
                "[1:v]scale=384:384:force_original_aspect_ratio=decrease,pad=384:384:(ow-iw)/2:(oh-ih)/2[b];[a][b]hstack",
                "-frames:v","1","-q:v","2",str(out)],check=True,capture_output=True,timeout=60)
            os.replace(out,card)
        pairs.append(card)
    group = math.ceil(len(items)/4)
    references = []
    for start in range(0,len(items),group):
        files = pairs[start:start+group]
        target = folder / f"sheet-{start}.jpg"
        if len(files)==1:
            target = files[0]
        elif not target.exists():
            tmp = target.with_suffix(".tmp.jpg")
            ref_sheet(files,tmp)
            os.replace(tmp,target)
        references.append(target)
    return references


def pieces(clip):
    timeline=clip.get("look_spans") or [{"start":clip["start"],"asset_ids":clip.get("asset_ids")}]
    parts=[]
    for idx,span in enumerate(timeline):
        end=timeline[idx+1]["start"] if idx+1<len(timeline) else clip["start"]+clip["frames"]
        frames=end-span["start"]
        count=math.ceil(frames/(10*media.FPS))
        for i in range(count):
            parts.append({"start":span["start"]+i*frames//count,"frames":(i+1)*frames//count-i*frames//count,
                          "asset_ids":span["asset_ids"]})
    return parts


def render(manager,run,ep,folder,index,clip,services):
    from .render_services import SubmissionFailure
    if "parts" not in clip:
        clip["parts"] = pieces(clip)
    for n,part in enumerate(clip["parts"]):
        if part.get("done"):
            continue
        if part.pop("submitting",None) and not part.get("task"):
            raise SubmissionFailure("上次视频生成请求未完成。可以重新生成。")
        if not part.get("task"):
            refs = reference_boards(folder.parent,run,part.get("asset_ids",clip.get("asset_ids")))
            path = media.input_clip(folder,f"cast-{index}-{n}",part,cast=True)
            manager.submit_once(run,part,"task",lambda: services.submit_shared_clip(
                path,run["country"],run["locale"],run["art_direction"],refs,clip.get("correction","")))
        try:
            output = services.await_result("Runway",part["task"])
        except Rejected:
            part.pop("task")
            raise
        raw = folder / "shared-result.mp4"
        services.download(output,raw)
        try:
            media.conform(raw,folder / f"cast-{index}-{n}.mp4",ep,part["frames"])
        except (ValueError,subprocess.CalledProcessError):
            part.pop("task")
            raise ServiceFailure("此段输出不完整，继续将只重新提交本段。")
        part["done"] = True
        manager.save(run)
    listing = folder / "cast-parts.txt"
    listing.write_text("".join(f"file 'cast-{index}-{n}.mp4'\n" for n in range(len(clip["parts"]))))
    media.ffmpeg(["-f","concat","-safe","1","-i",str(listing),"-c","copy"], folder / f"out-{index}.mp4")
    clip["done"] = True
    manager.save(run)
