"""Bounded video work with durable checkpoints for independent segments."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager
from contextvars import copy_context
from copy import deepcopy
import fcntl
import json
import logging
from threading import RLock
from time import sleep

import httpx

from . import native_av, segment_versions
from .llm_usage import check_run_active
from .render_services import MAX_VIDEO_CONCURRENCY, ServiceFailure
from .store import NotFound


@contextmanager
def video_slot(root,configured_limit):
    folder=root/"video-slots"/"global"
    folder.mkdir(parents=True,exist_ok=True)
    while True:
        check_run_active()
        with (folder/"allocator.lock").open("a") as allocator:
            fcntl.flock(allocator,fcntl.LOCK_EX)
            limit=configured_limit()
            slot=None
            occupied=0
            for path in folder.iterdir():
                if not path.name.isdigit():
                    continue
                handle=path.open("a")
                try:
                    fcntl.flock(handle,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    handle.close()
                    occupied+=1
                    continue
                if slot is None:
                    slot=handle
                else:
                    handle.close()
            if occupied>=limit:
                if slot:
                    slot.close()
                slot=None
            elif slot is None:
                number=next(n for n in range(MAX_VIDEO_CONCURRENCY) if not (folder/str(n)).exists())
                slot=(folder/str(number)).open("a")
                fcntl.flock(slot,fcntl.LOCK_EX)
        if slot:
            with slot:
                check_run_active()
                yield
                return
        sleep(.25)


def requests(run):
    if "segment_workers" in run:
        return run["segment_workers"]
    return [run["segment_request"]] if run.get("segment_request") else []


def manual(run):
    return bool(run.get("segment_mode") or requests(run))


def bulk(run):
    return (run.get("video_confirmed") and not manual(run)
            and not any(run.get(key) for key in ("image_redraw","evidence_reparse","dialogue_plan_pending","character_names_pending")))


def generation_active(run):
    return run["state"] in {"queued","running"} and (manual(run) or bulk(run))


def bulk_includes(run,episode,job):
    scope=run.get("video_episode_id")
    return (run["state"] in {"queued","running"} and bulk(run)
            and (not scope or scope==episode["id"]) and not job.get("done"))


def segment_in_use(run, episode, job):
    return (job.get("generation_phase") == "running" or bulk_includes(run, episode, job)
            or any(req["episode"] == episode["id"] and req["start"] == job["start"]
                   for req in [*requests(run), *run.get("segment_queue", [])]))


DRAFT_JOB_FIELDS = ("prompt", "prompt_format", "real_time", "h3_preview_format", "h3_segment_draft")
DRAFT_CLIP_FIELDS = ("source_reading", "confirmed_asset_ids", "performance_reading")


def record_draft_edit(run, episode, jobs, clips=()):
    revision = run.get("segment_draft_revision", 0) + 1
    run["segment_draft_revision"] = episode["draft_revision"] = revision
    for item in [*jobs, *clips]:
        item["draft_revision"] = revision


def merge_draft_edits(conn, run, edit_revision):
    """Pull editor changes into the worker before it writes its next checkpoint."""
    if not edit_revision or edit_revision <= run.get("segment_draft_revision", 0):
        return
    saved = json.loads(conn.execute("SELECT document FROM productions WHERE id=?", (run["id"],)).fetchone()[0])
    saved_episodes = {ep["id"]: ep for ep in saved["episodes"]}
    for episode in run["episodes"]:
        latest = saved_episodes.get(episode["id"], {})
        previous = episode.get("draft_revision", 0)
        if latest.get("draft_revision", 0) <= previous:
            continue
        for field in ("lines", "prompt_edits", "prompt_timebases", "shot_reference_edits"):
            if field in latest:
                episode[field] = latest[field]
            else:
                episode.pop(field, None)
        jobs = {native_av.prompt_slot(run["video_family"], job): job for job in latest.get("jobs", [])}
        for job in episode.get("jobs", []):
            draft = jobs.get(native_av.prompt_slot(run["video_family"], job), {})
            if draft.get("draft_revision", 0) > previous:
                job.update({field: draft[field] for field in (*DRAFT_JOB_FIELDS, "draft_revision") if field in draft})
        for clip, draft in zip(episode.get("clips", []), latest.get("clips", [])):
            if draft.get("draft_revision", 0) > previous:
                clip.update({field: draft[field] for field in (*DRAFT_CLIP_FIELDS, "draft_revision") if field in draft})
        episode["draft_revision"] = latest["draft_revision"]
    run["segment_draft_revision"] = edit_revision
    run["board"]["revision"] = max(run["board"]["revision"], saved["board"]["revision"])


def refresh_shared_state(conn,run):
    """Keep requests, edits and video deletions made while the worker was rendering."""
    row=conn.execute("""SELECT json_extract(document,'$.segment_queue'),
                        json_extract(document,'$.segment_draft_revision'),
                        json_extract(document,'$.removed_video_versions'),
                        json_extract(document,'$.board.revision') FROM productions WHERE id=?""",
                     (run["id"],)).fetchone()
    run["segment_queue"]=json.loads(row[0]) if row and row[0] else []
    if row:
        merge_draft_edits(conn,run,row[1])
        if row[2] and (removed:=json.loads(row[2]))!=run.get("removed_video_versions"):
            run["removed_video_versions"]=removed
            run["board"]["revision"]=max(run["board"]["revision"],row[3])


def resume_manual(run):
    for request in requests(run):
        request["status"]="waiting"


def finish_manual(run):
    run.pop("segment_workers",None)
    run.pop("segment_mode",None)
    return_state=run.pop("segment_return_state","storyboard_review")
    if run.pop("segment_changed",False):
        segment_versions.finish_assembly_changes(run)
    else:
        run["state"]=return_state


def cancel_manual_provider_tasks(manager,run):
    failed=False
    for request in requests(run):
        if not request.get("started"):
            continue
        _,_,job=segment_versions.locate(run,request["episode"],request["start"])
        if not (task:=job.get("task")):
            continue
        try:
            with manager.store.connect() as conn:
                profile=manager.video_profile_for(conn,run).for_video_task(request.get("profile"))
                if profile.video_protocol()!="h3-comfyui":
                    continue
                keys=manager.video_keys_for(conn,run,profile)
            if not keys.get(profile.video_service()):
                raise ServiceFailure("自部署 H3 视频接口的密钥未配置。")
            manager.video_services(profile,keys).cancel_h3_video(task)
        except (ServiceFailure,NotFound):
            failed=True
            logging.warning("Stopping queued H3 task %s was not confirmed",task,exc_info=True)
    return failed


def abandon_manual(run,remote_stop_failed):
    for request in requests(run):
        if request.get("started"):
            _,_,job=segment_versions.locate(run,request["episode"],request["start"])
            for key in ("task","submitting","generation_phase","segment_error"):
                job.pop(key,None)
    run["segment_queue"]=[]
    run.pop("segment_request",None)
    finish_manual(run)
    run["note"]=("已放弃本批生成。有任务未确认在服务器停止，请检查服务器队列。" if remote_stop_failed
                 else "已中止本批生成。可选择模型后发起新任务。")
    run["board"]["revision"]+=1


class Checkpoints:
    def __init__(self,manager,run):
        self.manager=manager
        self.run=run
        self.lock=RLock()

    def commit(self,change,*,persist=True):
        """Read new requests and the stop flag in the same transaction as the checkpoint."""
        with self.lock,self.manager.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            refresh_shared_state(conn,self.run)
            stopping=bool(conn.execute("SELECT 1 FROM production_stop_requests WHERE run_id=?",
                                       (self.run["id"],)).fetchone())
            result=change(stopping)
            if persist or result:
                self.manager.write(conn,self.run)
            if self.run["state"] not in {"queued","running"}:
                conn.execute("DELETE FROM production_stop_requests WHERE run_id=?",(self.run["id"],))
            return result


class VideoTake:
    """Render a private copy of one job and merge only its fields and version library."""
    def __init__(self,batch,episode,index,request=None):
        self.batch=batch
        self.root=batch.manager.root
        self.original=episode
        self.index=index
        self.request=request
        with batch.lock:
            self.episode=deepcopy(episode)
            self.job=self.episode["jobs"][index]
            self.run=dict(batch.run,segment_request=dict(request) if request else None,note="")

    def save(self,_run):
        def merge(_stopping):
            self.original["jobs"][self.index].update(self.job)
            if self.request is None and self.job.get("generation_phase")=="running":
                self.original["stage"]="visual"
            for key in ("task","submitting","segment_error","rework","h3_prompt_model"):
                if key not in self.job:
                    self.original["jobs"][self.index].pop(key,None)
            library=segment_versions.history(self.run,self.episode,self.job)
            segment_versions.history(self.batch.run,self.original,self.job).update(deepcopy(library))
            for shot in self.job["shots"]:
                self.original["clips"][shot]["done"]=all(
                    job.get("done") for job in self.original["jobs"] if shot in job["shots"])
            if self.request is not None:
                self.request.update(self.run["segment_request"])
        self.batch.commit(merge)

    def submit_once(self,run,job,field,submit):
        self.batch.manager.submit_once(run,job,field,submit,save=self.save)

    def render(self,directory,services):
        with video_slot(self.root,self.batch.manager.video_concurrency):
            try:
                self.job["generation_phase"]="running"
                self.job.pop("segment_error",None)
                if self.request is not None:
                    active=self.run["segment_request"]
                    active["status"]="running"
                    library=segment_versions.history(self.run,self.episode,self.job)
                    if any(v["id"]==active["id"] for v in library["items"]):
                        return
                    if not active.get("started"):
                        self.job.pop("task",None)
                        self.job.pop("segment_error",None)
                        active["started"]=True
                self.save(self.run)
                cues=native_av.dialogue_by_job(self.episode)[self.index]
                native_av.render_job(self,self.run,self.episode,directory/self.episode["id"],self.job,self.index,cues,services)
            except ServiceFailure as error:
                self.job["segment_error"]=str(error)
                raise
            except httpx.HTTPError as error:
                message=("查询视频结果超时，可以继续获取本段结果。" if isinstance(error,httpx.TimeoutException)
                         else "获取本段视频时网络连接中断，可以继续获取本段结果。")
                self.job["segment_error"]=message
                raise ServiceFailure(message) from error
            finally:
                self.job["generation_phase"]=None
                self.save(self.run)


def _enqueue(pool,fn,*args):
    return pool.submit(copy_context().run,fn,*args)


def prepare_seedance_scope(manager,run,directory,work,services):
    from .seedance_gateway import SeedanceAssetLibrary

    references={}
    for ep,index in work:
        job=ep["jobs"][index]
        if job.get("task"):
            continue
        check_run_active()
        refs,_,_,_=native_av.video_reference_plan(run,ep,directory/ep["id"],job,index,gateway=True)
        references.update(dict.fromkeys(refs))
    if not references:
        return
    run["video_preparing_references"]=len(references)
    run["note"]=f"正在准备本批次的 {len(references)} 张视频参考图。"
    manager.save(run)
    library=SeedanceAssetLibrary(services,manager.root.parent/"seedance-assets")
    try:
        with ThreadPoolExecutor(max_workers=min(5,len(references))) as pool:
            futures=[_enqueue(pool,library.prepare,[ref]) for ref in references]
            try:
                for future in as_completed(futures):
                    future.result()
            except Exception:
                for future in futures:
                    future.cancel()
                raise
    finally:
        run.pop("video_preparing_references",None)
    run["note"]="视频参考素材已备齐。"
    manager.save(run)


def render_scope(manager,run,directory,scope,services):
    from .productions import ProductionStopped

    batch=Checkpoints(manager,run)
    work=[(ep,index) for ep in scope if ep["stage"] not in {"completed","review"}
          for index,job in enumerate(ep["jobs"]) if not job.get("done")]
    if not work:
        return
    work.sort(key=lambda item:not bool(item[0]["jobs"][item[1]].get("task")))
    if services.profile.uses_seedance_asset_library():
        prepare_seedance_scope(manager,run,directory,work,services)
    def render(episode,index):
        VideoTake(batch,episode,index).render(directory,services)
    errors=[]
    stop_scheduling=False
    with ThreadPoolExecutor(max_workers=MAX_VIDEO_CONCURRENCY) as pool:
        queue=iter(work)
        running=set()
        while True:
            if not stop_scheduling:
                limit=manager.video_concurrency()
                while len(running)<limit:
                    item=next(queue,None)
                    if item is None:
                        break
                    running.add(_enqueue(pool,render,*item))
            if not running:
                break
            done,running=wait(running,timeout=.25,return_when=FIRST_COMPLETED)
            for future in done:
                try:
                    future.result()
                except Exception as error:
                    errors.append(error)
                    if not isinstance(error,ServiceFailure):
                        stop_scheduling=True
    if error:=next((e for e in errors if isinstance(e,ProductionStopped)),None):
        raise error
    if errors:
        raise next((e for e in errors if not isinstance(e,ServiceFailure)),errors[0])


def render_requests(manager,run,directory):
    from .productions import ProductionStopped

    batch=Checkpoints(manager,run)
    active=requests(run)
    if "segment_return_state" not in run and active:
        run["segment_return_state"]=active[0].get("return_state","storyboard_review")
    run["segment_workers"]=active
    run.pop("segment_request",None)
    run["segment_mode"]=True
    run["state"]="running"
    for req in active:
        if req.get("status")=="running":
            req["status"]="waiting"

    def render(req):
        check_run_active()
        ep,i,_=segment_versions.locate(run,req["episode"],req["start"])
        with manager.store.connect() as conn:
            conn.execute("BEGIN")
            profile=manager.video_profile_for(conn,run).for_video_task(req.get("profile"))
            keys=manager.video_keys_for(conn,run,profile)
        if not keys.get(profile.video_service()) or not profile.video_url() or not profile.video_model():
            raise native_av.MissingServices("video")
        VideoTake(batch,ep,i,req).render(directory,manager.video_services(profile,keys))

    def claim(stopping,limit):
        queue=run["segment_queue"]
        if stopping:
            queue.clear()
            return []
        candidate=[req for req in active if req.get("status","waiting")=="waiting" and req["id"] not in running]
        while queue and len(candidate)+len(running)<limit:
            req=queue.pop(0)
            req["status"]="waiting"
            active.append(req)
            candidate.append(req)
        return candidate[:limit-len(running)]

    def finish(req,error):
        def complete(_stopping):
            ep,i,job=segment_versions.locate(run,req["episode"],req["start"])
            if error is None:
                segment_versions.mark_for_assembly(run,ep,job,transition=False)
                run["segment_changed"]=True
                run["board"]["revision"]+=1
                run["note"]=f"第 {ep['position']} 集第 {i+1} 段已生成，已选用新版本。"
                active.remove(req)
                return
            if isinstance(error,ProductionStopped):
                if req.get("started") and job.get("task"):
                    req["status"]="cancelled"
                else:
                    active.remove(req)
            elif isinstance(error,native_av.MissingServices):
                req["status"]="needs_services"
            elif req.get("started") and job.get("task"):
                req["status"]="failed"
            else:
                active.remove(req)
            if isinstance(error,ServiceFailure):
                job["segment_error"]=str(error)
            elif isinstance(error,ProductionStopped):
                job["segment_error"]="已中止本段。"
            else:
                job["segment_error"]="本段生成中断，可从已保存的任务继续。"
                logging.error("Video segment %s interrupted",req["id"],exc_info=error)
            run["note"]=job["segment_error"]
        batch.commit(complete)

    def settle(stopping):
        if stopping:
            return False
        if run["segment_queue"] or any(req.get("status","waiting")=="waiting" for req in active):
            return False
        statuses={r.get("status") for r in active}
        if "cancelled" in statuses:
            run.update(state="cancelled",note="已中止分段队列，已保存的进度可以继续。")
        elif "needs_services" in statuses:
            run.update(state="needs_services",missing=["video"],note="请补全视频生成接口。")
        elif "failed" in statuses:
            run["state"]="failed"
        else:
            finish_manual(run)
        return True

    running={}
    initial=True
    with ThreadPoolExecutor(max_workers=MAX_VIDEO_CONCURRENCY) as pool:
        while True:
            limit=manager.video_concurrency()
            if len(running)<limit:
                for req in batch.commit(lambda stopping:claim(stopping,limit),persist=initial):
                    running[req["id"]]=(req,_enqueue(pool,render,req))
                initial=False
            if not running:
                if batch.commit(lambda stopping:stopping,persist=False):
                    stop_failed=cancel_manual_provider_tasks(manager,run)
                    batch.commit(lambda _:abandon_manual(run,stop_failed))
                    return
                if batch.commit(settle):
                    return
                continue
            done,_=wait([future for _,future in running.values()],timeout=.25,return_when=FIRST_COMPLETED)
            for request_id,(req,future) in list(running.items()):
                if future in done:
                    del running[request_id]
                    finish(req,future.exception())
