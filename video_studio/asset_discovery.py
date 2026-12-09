import hashlib
import json
import os
from tempfile import NamedTemporaryFile
import logging
import platform
import shutil

from .face_groups import group_frames
import cv2
import subprocess
from pathlib import Path


def discover(run,folder):
    frames = [{"episode":ep["id"],"index":i,"path":str(folder/ep["id"]/f"source-{i}.jpg")}
              for ep in run["episodes"] for i,_ in enumerate(ep["clips"])]
    faces=None
    try:
        faces=group_frames(frames)
    except (cv2.error, OSError):
        logging.warning("Cast-specific grouping unavailable for %s",run["id"])
    if platform.system()=="Darwin" and shutil.which("clang"):
        try:
            source=Path(__file__).with_name("discover_assets.m")
            cache=folder.parent / ".helpers"
            cache.mkdir(exist_ok=True)
            binary=cache / ("vision-"+hashlib.sha256(source.read_bytes()).hexdigest()[:20])
            if not binary.is_file():
                with NamedTemporaryFile(dir=cache,delete=False) as tmp:
                    output=Path(tmp.name)
                try:
                    subprocess.run(["clang","-fobjc-arc","-O2","-framework","Vision","-framework","Foundation",
                                    "-framework","ImageIO","-framework","CoreGraphics",str(source),"-o",str(output)],
                                   capture_output=True,check=True,timeout=150)
                    os.replace(output,binary)
                finally:
                    output.unlink(missing_ok=True)
            result = subprocess.run([str(binary)],
                input=json.dumps(frames),capture_output=True,text=True,timeout=1200,check=True)
            candidates=json.loads(result.stdout)
            if faces is not None:
                candidates=faces+[c for c in candidates if c["kind"]!="characters"]
            if candidates:
                return {"items":candidates,"local_vision":True,"version":2}
        except (OSError,ValueError,subprocess.SubprocessError):
            logging.warning("Local visual candidate analysis unavailable for %s",run["id"])
    return {"items":faces or [],"local_vision":faces is not None,"version":2}


def crop(source,destination,box):
    x,y,w,h=box
    vf=f"crop=max(1\\,iw*{w}):max(1\\,ih*{h}):iw*{x}:ih*{y}"
    tmp=destination.with_suffix(".tmp.jpg")
    subprocess.run(["ffmpeg","-nostdin","-v","error","-y","-i",str(source),"-vf",vf,
                    "-frames:v","1","-q:v","2",str(tmp)],check=True,capture_output=True,timeout=60)
    tmp.replace(destination)
