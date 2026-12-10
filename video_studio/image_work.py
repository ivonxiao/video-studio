"""Schedule versioned asset images through one bounded pool."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import copy_context
import json
import logging
from threading import Lock

from . import storyboard
from .llm_usage import check_run_active
from .localized_art import prepare_asset_designs
from .photo_props import is_photo
from .render_services import ImageRejected, ServiceFailure


IMAGE_CONCURRENCY = 3


class ImageWork:
    def __init__(self, manager, run, folder, services):
        self.manager = manager
        self.run = run
        self.folder = folder
        self.services = services
        self.lock = Lock()
        self.pool = ThreadPoolExecutor(max_workers=IMAGE_CONCURRENCY)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.pool.shutdown(wait=True, cancel_futures=True)

    def model_config(self, *args):
        return self.manager.model_config(*args)

    def settings(self):
        return self.manager.settings()

    def save(self, run):
        self.manager.save(run)

    @contextmanager
    def unlocked(self):
        self.lock.release()
        try:
            yield
        finally:
            self.lock.acquire()

    def submit_once(self, run, item, field, send):
        with self.unlocked():
            while not self.manager.image_capacity.acquire(timeout=.25):
                check_run_active()
        try:
            def request():
                with self.unlocked():
                    return send()

            return self.manager.submit_once(run, item, field, request)
        finally:
            self.manager.image_capacity.release()

    def submit(self, item, *, prepare=False):
        return self.pool.submit(copy_context().run, self.generate, item, prepare)

    def generate(self, item, prepare):
        with self.lock:
            check_run_active()
            if item["status"] != "pending":
                return
            if prepare:
                prepare_asset_designs(self, self.run, self.folder, [item], waiting=self.unlocked)
            rebuilding={candidate["id"] for candidate in storyboard.redraw_items(self.run)}
            if rebuilding.intersection(item["refs"]):
                item["status"]="waiting_base"
                self.save(self.run)
                return
            storyboard.generate(self, self.run, self.folder, self.services, item)
            if item["status"] == "waiting_base" and "redraw_batch_ids" in self.run:
                waiting = self.run.setdefault("redraw_waiting_ids", [])
                if item["id"] not in waiting:
                    waiting.append(item["id"])
            self.save(self.run)

    def render_pending(self, items):
        from .productions import ProductionStopped, UnknownSubmission

        active = set()

        def collect(*, block=False):
            if not active:
                return
            done = {job for job in active if job.done()}
            if not done and block:
                with self.unlocked():
                    done, _ = wait(active, return_when=FIRST_COMPLETED)
            for job in done:
                active.remove(job)
                job.result()

        def submit(item):
            collect(block=len(active) >= IMAGE_CONCURRENCY)
            active.add(self.submit(item, prepare=is_photo(item)))

        with self.lock:
            try:
                prepare_asset_designs(self, self.run, self.folder, [i for i in items if not is_photo(i)],
                                      on_ready=submit, waiting=self.unlocked)
                while active:
                    collect(block=True)
                for item in items:
                    if is_photo(item):
                        submit(item)
                while active:
                    collect(block=True)
            except Exception as error:
                for job in active:
                    job.cancel()
                with self.unlocked():
                    wait(active)
                problems = [error, *(job.exception() for job in active if not job.cancelled())]
                for kind in (UnknownSubmission, ProductionStopped):
                    if problem := next((e for e in problems if isinstance(e, kind)), None):
                        raise problem
                raise

    def redraw_checkpoint(self, active, finished):
        from .productions import ProductionStopped, UnknownSubmission

        run=self.run
        redraw=run["image_redraw"]
        items=storyboard.redraw_items(run)
        with self.manager.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row=conn.execute("SELECT json_extract(document,'$.redraw_queue') FROM productions WHERE id=?",(run["id"],)).fetchone()
            queue=json.loads(row[0]) if row and row[0] else []
            stopping=bool(conn.execute("SELECT 1 FROM production_stop_requests WHERE run_id=?",(run["id"],)).fetchone())
            changed=bool(finished)
            for item,error in finished:
                if isinstance(error,UnknownSubmission) or item.get("submitting"):
                    item["_image_uncertain"]=True
                    continue
                items.remove(item)
                if error is None:
                    redraw["published"]=True
                    delayed=storyboard.finish_redraw_item(run,item)
                    if delayed:
                        redraw["waiting_base"]=True
                    continue
                cancelled=isinstance(error,ProductionStopped)
                if cancelled:
                    message="已中止图片重绘。"
                elif isinstance(error,ServiceFailure):
                    message=str(error)
                else:
                    logging.error("Redrawing image %s failed",item["id"],exc_info=error)
                    message="图片重绘中断，请重试。"
                failure=error.diagnostic if isinstance(error,ImageRejected) else None
                storyboard.finish_redraw_item(run,item,message,failure,cancelled=cancelled)

            uncertain=any(item.get("_image_uncertain") for item in items)
            if stopping:
                cancelled=[item for item in items if item["id"] not in active and not item.get("submitting")]
                for item in (*cancelled,*queue):
                    storyboard.finish_redraw_item(run,item,"已中止图片重绘。",cancelled=True)
                items=[item for item in items if item not in cancelled]
                changed=changed or bool(cancelled or queue)
                queue.clear()
            elif not uncertain:
                free=max(0,IMAGE_CONCURRENCY-len(items))
                if free and queue:
                    items.extend(queue[:free])
                    del queue[:free]
                    changed=True

            run["redraw_queue"]=queue
            if not items:
                run.pop("image_redraw")
                run.update(state=redraw["state"],note=redraw["note"],missing=redraw["missing"])
                board=run["board"]
                if redraw.get("published") and not board["released"]:
                    if not any(i["status"]=="waiting_base" for i in board["images"].values()):
                        run["agent"]["phase"]="art"
                    if redraw.get("waiting_base") or not any(i["status"]=="pending" for i in board["images"].values()):
                        run.update(state="design",note="",missing=[])
                self.manager.write(conn,run)
                conn.execute("DELETE FROM production_stop_requests WHERE run_id=?",(run["id"],))
                return []

            redraw["item"],*redraw["workers"]=items
            if not active and (uncertain or stopping):
                run.update(state="uncertain",note="有图片请求未返回结果，请核对供应商记录后继续。")
                self.manager.write(conn,run)
                conn.execute("DELETE FROM production_stop_requests WHERE run_id=?",(run["id"],))
                return []
            if changed:
                self.manager.write(conn,run)
            return [item for item in items if not (stopping or uncertain) and item["id"] not in active]

    def render_redraws(self):
        active={}
        finished=[]
        with self.lock:
            while True:
                for item in self.redraw_checkpoint(active,finished):
                    active[item["id"]]=(item,self.submit(item,prepare=True))
                if not active:
                    return
                with self.unlocked():
                    done,_=wait([future for _,future in active.values()],timeout=.25,return_when=FIRST_COMPLETED)
                finished=[]
                for key,(item,future) in list(active.items()):
                    if future in done:
                        del active[key]
                        finished.append((item,future.exception()))
