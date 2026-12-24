"""Immutable video takes, selected independently for each model and segment."""
from datetime import datetime, timezone
import fcntl
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4
import os
import shutil

from fastapi import HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import native_av, storyboard


class VersionEdit(BaseModel):
    revision: int


def history(run,ep,job):
    slot=native_av.prompt_slot(run["video_family"],job)
    return ep.setdefault("segment_versions",{}).setdefault(slot,{"items":[],"selected":None,"last_number":0})


def selected_take(run,ep,job):
    versions=ep.get("segment_versions")
    if not versions:
        return None
    slot=native_av.prompt_slot(run["video_family"],job)
    library=versions.get(slot,{})
    selected=library.get("selected")
    return next((item for item in library.get("items",[]) if item["id"]==selected),None)


def file_for(folder,version):
    return folder/("segment-"+str(UUID(version))+".mp4")


def take_frames(job,take):
    return (take or {}).get("frames") or job["frames"]


def source_time_in_output(run,ep,time):
    if not ep.get("segment_versions"):
        return time
    frame=time*native_av.media.FPS
    offset=0
    for job in ep.get("jobs",[]):
        frames=take_frames(job,selected_take(run,ep,job))
        if job["start"]<=frame<job["start"]+job["frames"]:
            return (offset+(frame-job["start"])*frames/job["frames"])/native_av.media.FPS
        offset+=frames
    return time


def archive(run,ep,job,folder,i,version,provider_model=None,*,resolution=None,origin=None,rework_shot=None,frames=None):
    library=history(run,ep,job)
    if any(v["id"]==version for v in library["items"]):return
    # The working render is replaced on each take; keep the archived inode independent.
    source=folder/f"native-{i}.mp4"
    dest=file_for(folder,version)
    temp=dest.with_suffix(".tmp")
    shutil.copyfile(source,temp)
    os.replace(temp,dest)
    library["last_number"]+=1
    library["items"].append(dict(id=version,number=library["last_number"],prompt=job.get("submitted_prompt",job.get("prompt","")),frames=frames or job["frames"],
        model=run["video_family"],provider_model=provider_model,resolution=resolution,
        references=job.get("submitted_references"),shot_assets=job.get("submitted_shot_assets"),
        asset_versions=job.get("submitted_asset_versions"),origin=origin,rework_shot=rework_shot,
        created=datetime.now(timezone.utc).isoformat()))
    if rewriter:=job.get("h3_prompt_model"):
        library["items"][-1]["h3_prompt_model"]=rewriter
    if guide:=job.get("submitted_motion_guide"):
        library["items"][-1]["motion_guide"]=guide
    if audio:=job.get("submitted_audio"):
        library["items"][-1]["audio_mode"]=audio
    library["selected"]=version


def locate(run,eid,start):
    for ep in run["episodes"]:
        if ep["id"]==str(eid):
            for i,job in enumerate(ep.get("jobs",[])):
                if job["start"]==start:return ep,i,job
    raise HTTPException(404,"找不到当前分镜分段")


def can_manage_versions(run):
    from . import video_work

    state=run["state"]
    idle=state in {"storyboard_review","review","final_review","completed"} or (
        state in {"failed","cancelled"} and run.get("video_confirmed"))
    return bool(run.get("pipeline")=="native_av" and idle and not video_work.manual(run))


def prune_removed_versions(run):
    removed=set(run.get("removed_video_versions",[]))
    if not removed:
        return
    # A finishing take can still hold a copy of the library from before the deletion.
    for ep in run["episodes"]:
        for library in ep.get("segment_versions",{}).values():
            library["items"]=[take for take in library["items"] if take["id"] not in removed]


def selected_export(run,episode_id):
    ep=next((item for item in run["episodes"] if item["id"]==str(episode_id)),None)
    if ep is None or run.get("pipeline")!="native_av":
        raise HTTPException(404,"找不到分集工作台")
    takes=[(take["id"] if take else None,job["start"],take_frames(job,take))
           for job in ep.get("jobs",[]) for take in [selected_take(run,ep,job)]]
    storyboard.require(takes and all(version for version,_,_ in takes),"本集仍有分段没有选用的视频")
    signature=sha256(json.dumps(takes).encode()).hexdigest()
    return ep,takes,signature


def mark_for_assembly(run,ep,job,*,transition=True):
    if ep.pop("generation",None) or ep.get("stage") in {"visual","review","completed"}:
        ep["stage"]="prepared"
    for n in job["shots"]:
        clip=ep["clips"][n]
        for field in ("approval","audit"):
            clip.pop(field,None)
        clip["done"]=all(j.get("done") for j in ep["jobs"] if n in j["shots"])
    if transition:
        finish_assembly_changes(run)


def finish_assembly_changes(run):
    if any(ep["stage"]=="review" for ep in run["episodes"]):
        run["state"]="review"
    else:
        run.update(state="storyboard_review",video_confirmed=False)
        run.pop("video_episode_id",None)
    if run.get("agent"):run["agent"]["phase"]="production"


def mount(router,path,manager,store):
    episode_base=path+"/{run_id}/episodes/{episode_id}"
    base=path+"/{run_id}/episodes/{episode_id}/jobs/{start}/versions"

    @router.get(episode_base+"/source-video")
    def source_video(project_id:UUID,run_id:UUID,episode_id:UUID):
        with store.connect() as conn:
            run=manager.read(conn,str(run_id),str(project_id))
        source=manager.root/str(run_id)/str(episode_id)/"source.mp4"
        if not any(ep["id"]==str(episode_id) for ep in run["episodes"]) or not source.is_file():
            raise HTTPException(404,"原片预览尚未就绪")
        return FileResponse(source,media_type="video/mp4")

    @router.post(episode_base+"/export")
    def export(project_id:UUID,run_id:UUID,episode_id:UUID):
        with store.connect() as conn:
            run=manager.read(conn,str(run_id),str(project_id))
        ep,takes,signature=selected_export(run,episode_id)
        folder=manager.root/str(run_id)/str(episode_id)
        output=folder/f"export-{signature}.mp4"
        try:
            with (folder/"export.lock").open("a") as lock:
                try:
                    fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError as exc:
                    raise HTTPException(409,"本集正在合并，请稍后下载") from exc
                if not output.is_file():
                    with TemporaryDirectory(dir=folder) as temp:
                        # Keep the selected versions readable if an edit removes one during export.
                        inputs=[]
                        for index,(version,_,frames) in enumerate(takes):
                            take=Path(temp)/f"take-{index}.mp4"
                            take.hardlink_to(file_for(folder,version))
                            inputs.append((take,frames))
                        native_av.assemble_takes(inputs,ep,output)
        except FileNotFoundError as exc:
            raise HTTPException(409,"分段视频缺失或已变更，请刷新后重试") from exc
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            raise HTTPException(500,"合并整集视频失败，请检查选用的视频片段后重试") from exc
        return {"signature":signature}

    @router.get(episode_base+"/export/{signature}")
    def download_export(project_id:UUID,run_id:UUID,episode_id:UUID,signature:str):
        with store.connect() as conn:
            run=manager.read(conn,str(run_id),str(project_id))
        ep,_,current=selected_export(run,episode_id)
        file=manager.root/str(run_id)/str(episode_id)/f"export-{current}.mp4"
        if signature!=current or not file.is_file():
            raise HTTPException(404,"选用的分段已变更或尚未合并")
        filename=f"{run['title']}-第{ep['position']}集-{run['country']}-{run['locale']}.mp4"
        return FileResponse(file,media_type="video/mp4",filename=filename)

    @router.post(base,status_code=202)
    def generate(project_id:UUID,run_id:UUID,episode_id:UUID,start:int,body:VersionEdit):
        from . import video_work

        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run=manager.read(conn,str(run_id),str(project_id))
            ep,i,job=locate(run,episode_id,start)
            in_progress=run["state"] in {"queued","running"}
            active=video_work.requests(run)
            bulk=in_progress and video_work.bulk(run)
            idle=can_manage_versions(run)
            stopping=conn.execute("SELECT 1 FROM production_stop_requests WHERE run_id=?",(str(run_id),)).fetchone()
            storyboard.require(not stopping and (idle or in_progress and (bulk or video_work.manual(run))),"请等待当前制作环节完成")
            storyboard.require(body.revision==run["board"]["revision"],"分镜已更新，请刷新后再生成")
            storyboard.require(run.get("storyboard_format")==native_av.STORYBOARD_FORMAT and bool(job.get("prompt")) and
                all(ep["clips"][n].get("source_reading") for n in job["shots"]),"请先准备并审阅分镜")
            cues=native_av.dialogue_by_job(ep)[i]
            storyboard.require(all(c["text"] in job["prompt"] for c in cues),"本段提示词缺少台词")
            if not job.get("task") or job.get("done"):
                error=native_av.reference_approval_error(run["board"]["images"],native_av.job_assets(run,ep,job))
                storyboard.require(not error,error)
            profile=manager.video_profile_for(conn,run)
            storyboard.require(manager.video_keys_for(conn,run,profile).get(profile.video_service()) and profile.video_url() and profile.video_model(),"请先在制作模型中配置视频接口")
            req=dict(episode=str(episode_id),start=start,id=str(uuid4()))
            req["profile"]=profile.video_snapshot()
            queue=run.setdefault("segment_queue",[])
            storyboard.require(not video_work.bulk_includes(run,ep,job) and job.get("generation_phase")!="running"
                and not any(r["episode"]==req["episode"] and r["start"]==start for r in [*active,*queue]),"本段正在生成或排队")
            queue.append(req)
            if idle:
                run.update(segment_mode=True,segment_return_state=run["state"],state="queued",note="分段已加入生成队列。")
            manager.write(conn,run)
        manager.launch(str(run_id),str(project_id))
        return manager.public(run)

    @router.get(base+"/{version}/file")
    def video(project_id:UUID,run_id:UUID,episode_id:UUID,start:int,version:UUID):
        with store.connect() as conn:
            run=manager.read(conn,str(run_id),str(project_id))
        ep,_,job=locate(run,episode_id,start)
        file=file_for(manager.root/str(run_id)/str(episode_id),str(version))
        if not any(v["id"]==str(version) for v in history(run,ep,job)["items"]) or not file.is_file():
            raise HTTPException(404,"找不到该分段视频版本")
        return FileResponse(file,media_type="video/mp4")

    @router.post(base+"/{version}/{action}")
    def change(project_id:UUID,run_id:UUID,episode_id:UUID,start:int,version:UUID,action:str,body:VersionEdit):
        from . import video_work

        if action not in {"use","delete"}:raise HTTPException(404,"未知操作")
        version_id=str(version)
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run=manager.read(conn,str(run_id),str(project_id))
            ep,_,job=locate(run,episode_id,start)
            library=history(run,ep,job)
            selected=library["selected"]
            deleting_during_generation=(action=="delete" and version_id!=selected
                                        and run.get("pipeline")=="native_av" and video_work.generation_active(run))
            stopping=conn.execute("SELECT 1 FROM production_stop_requests WHERE run_id=?",(str(run_id),)).fetchone()
            storyboard.require(not stopping and (can_manage_versions(run) or deleting_during_generation),
                               "请等当前制作任务结束后再管理视频版本")
            storyboard.require(run["board"]["revision"]==body.revision,"分镜已更新，请刷新后重试")
            target=next((v for v in library["items"] if v["id"]==version_id),None)
            if target is None:raise HTTPException(404,"找不到该版本")
            folder=manager.root/str(run_id)/ep["id"]
            if action=="delete":
                library["items"].remove(target)
                if deleting_during_generation:
                    run.setdefault("removed_video_versions",[]).append(version_id)
                if selected==version_id:
                    selected=library["items"][-1]["id"] if library["items"] else None
            else:
                if not file_for(folder,version_id).is_file():raise HTTPException(404,"版本文件缺失")
                selected=version_id
            if selected!=library["selected"]:
                storyboard.require(not job.get("task") or job.get("done"),
                                   "本段还有待恢复的生成结果，可以先管理未选用的旧版本")
                library["selected"]=selected
                job["done"]=bool(selected)
                job.pop("task",None)
                mark_for_assembly(run,ep,job,transition=run["state"]!="cancelled")
            run["board"]["revision"]+=1
            manager.write(conn,run)
        if action=="delete":file_for(folder,version_id).unlink(missing_ok=True)
        return manager.public(run)
