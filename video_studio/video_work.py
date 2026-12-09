"""Bounded video work with durable checkpoints for independent segments."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import contextmanager
from contextvars import copy_context
from copy import deepcopy
import fcntl
from hashlib import sha256
import json
import logging
from threading import RLock
from time import sleep

from . import native_av, segment_versions
from .llm_usage import check_run_active
from .render_services import MAX_VIDEO_CONCURRENCY, ServiceFailure


@contextmanager
def model_slot(root,profile,configured_limit):
    folder=root/"video-slots"/sha256(profile.concurrency_key().encode()).hexdigest()
    folder.mkdir(parents=True,exist_ok=True)
    while True:
        check_run_active()
        limit=configured_limit()
        with (folder/"allocator.lock").open("a") as allocator:
            fcntl.flock(allocator,fcntl.LOCK_EX)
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


def bulk_includes(run,episode,job):
    scope=run.get("video_episode_id")
    return (run["state"] in {"queued","running"} and bulk(run)
            and (not scope or scope==episode["id"]) and not job.get("done"))


def resume_manual(run):
    for request in requests(run):
        _,_,job=segment_versions.locate(run,request["episode"],request["start"])
        if request.get("status")!="uncertain" or not job.get("submitting"):
            request["status"]="waiting"


class Checkpoints:
    def __init__(self,manager,run):
        self.manager=manager
        self.run=run
        self.lock=RLock()

    def commit(self,change,*,persist=True):
        """Read new requests and the stop flag in the same transaction as the checkpoint."""
        with self.lock,self.manager.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row=conn.execute("SELECT json_extract(document,'$.segment_queue') FROM productions WHERE id=?",
                             (self.run["id"],)).fetchone()
            self.run["segment_queue"]=json.loads(row[0]) if row and row[0] else []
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
            for key in ("task","submitting","segment_error","rework"):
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
        def configured_limit():
            with self.batch.manager.store.connect() as conn:
                profile=self.batch.manager.profile(conn)
            key=services.profile.concurrency_key()
            return profile.video_concurrency_limits.get(key,services.profile.concurrency_limit())
        with model_slot(self.root,services.profile,configured_limit):
            try:
                self.job["generation_phase"]="running"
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
    from .productions import ProductionStopped, UnknownSubmission

    batch=Checkpoints(manager,run)
    work=[(ep,index) for ep in scope if ep["stage"] not in {"completed","review"}
          for index,job in enumerate(ep["jobs"]) if not job.get("done")]
    if not work:
        return
    if any(ep["jobs"][i].get("submitting") for ep,i in work):
        raise UnknownSubmission("请核对视频生成任务的受理状态")
    work.sort(key=lambda item:not bool(item[0]["jobs"][item[1]].get("task")))
    if services.profile.uses_seedance_asset_library():
        prepare_seedance_scope(manager,run,directory,work,services)
    def render(episode,index):
        VideoTake(batch,episode,index).render(directory,services)
    errors=[]
    limit=services.profile.concurrency_limit()
    with ThreadPoolExecutor(max_workers=limit) as pool:
        queue=iter(work)
        running=set()
        for ep,index in queue:
            running.add(_enqueue(pool,render,ep,index))
            if len(running)==limit:
                break
        while running:
            done,running=wait(running,return_when=FIRST_COMPLETED)
            for future in done:
                try:
                    future.result()
                except Exception as error:
                    errors.append(error)
            if not errors:
                for _ in done:
                    item=next(queue,None)
                    if item is not None:
                        running.add(_enqueue(pool,render,*item))
    for kind in (UnknownSubmission,ProductionStopped):
        if error:=next((e for e in errors if isinstance(e,kind)),None):
            raise error
    if errors:
        raise errors[0]


def render_requests(manager,run,directory):
    from .productions import ProductionStopped, UnknownSubmission

    batch=Checkpoints(manager,run)
    active=requests(run)
    if "segment_return_state" not in run and active:
        run["segment_return_state"]=active[0].get("return_state","storyboard_review")
    run["segment_workers"]=active
    run.pop("segment_request",None)
    run["segment_mode"]=True
    run["state"]="running"
    with manager.store.connect() as conn:
        profile=manager.profile(conn).for_production(run)
    limit=profile.concurrency_limit()
    for req in active:
        if req.get("status")=="running":
            req["status"]="waiting"

    def render(req):
        check_run_active()
        ep,i,_=segment_versions.locate(run,req["episode"],req["start"])
        with manager.store.connect() as conn:
            profile=manager.profile(conn).for_production(run).for_video_task(req.get("profile"))
            keys=manager.keys(conn)
        if not keys.get(profile.video_service()) or not profile.video_url() or not profile.video_model():
            raise native_av.MissingServices("video")
        VideoTake(batch,ep,i,req).render(directory,manager.video_services(profile,keys))

    def claim(stopping):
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
            if isinstance(error,UnknownSubmission) or job.get("submitting"):
                req["status"]="uncertain"
            elif isinstance(error,ProductionStopped):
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
            run["segment_queue"].clear()
            active[:]=[req for req in active if req.get("started") or req.get("status")=="uncertain"]
        elif run["segment_queue"] or any(req.get("status","waiting")=="waiting" for req in active):
            return False
        statuses={r.get("status") for r in active}
        if "uncertain" in statuses:
            run.update(state="uncertain",note="有分段需要核对供应商是否受理。")
        elif stopping or "cancelled" in statuses:
            run.update(state="cancelled",note="已中止分段队列，已保存的进度可以继续。")
        elif "needs_services" in statuses:
            run.update(state="needs_services",missing=["video"],note="请补全视频生成接口。")
        elif "failed" in statuses:
            run["state"]="failed"
        else:
            run.pop("segment_workers",None)
            run.pop("segment_mode",None)
            return_state=run.pop("segment_return_state","storyboard_review")
            if run.pop("segment_changed",False):
                segment_versions.finish_assembly_changes(run)
            else:
                run["state"]=return_state
        return True

    running={}
    initial=True
    with ThreadPoolExecutor(max_workers=limit) as pool:
        while True:
            if len(running)<limit:
                for req in batch.commit(claim,persist=initial):
                    running[req["id"]]=(req,_enqueue(pool,render,req))
                initial=False
            if not running:
                if batch.commit(settle):
                    return
                continue
            done,_=wait([future for _,future in running.values()],timeout=.25,return_when=FIRST_COMPLETED)
            for request_id,(req,future) in list(running.items()):
                if future in done:
                    del running[request_id]
                    finish(req,future.exception())
