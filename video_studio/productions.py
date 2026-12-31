import fcntl
import hashlib
import json
import logging
import re
import os
import shutil
import sqlite3
import subprocess
from contextlib import asynccontextmanager, nullcontext
from datetime import datetime, timezone
from functools import cached_property
from tempfile import NamedTemporaryFile
from threading import Lock, Semaphore, Thread
from uuid import UUID, uuid4

import httpx
from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Body, HTTPException, Response
from fastapi.responses import FileResponse
from pydantic import Field, SecretStr

from . import render_media as media, storyboard, native_av, director, source_shots, segment_versions, video_work, h3_segment
from .continuity import ShotReview
from .local_models import LocalModels
from .model_errors import ModelFailure
from .model_text import ModelTextError
from .object_storage import analysis_video_urls, delete_analysis_videos
from .store import Store, NotFound
from . import production_restart, story_context, video_prompt, character_names, character_review, character_recheck, asset_merge
from .art_direction import ArtDirection
from .image_work import IMAGE_CONCURRENCY, ImageWork
from . import media_presets
from .candidate_links import link_pending_candidates
from .llm_usage import check_run_active, project_scope, run_guard, run_scope
from .domain import StrictModel
from .projects import ProjectStore
from .video_models import MODELS, MODEL_OPTIONS, VideoFamily
from .render_services import (MEDIA_SERVICES, DEFAULT_VIDEO_CONCURRENCY, MAX_VIDEO_CONCURRENCY, ImageRejected,
                              MediaEdit, MediaProfile, MediaServices, ServiceFailure, SubmissionFailure,
                              VideoGenerationSettings, image_type)


class Resume(StrictModel):
    pass


class VideoSelection(StrictModel):
    family: VideoFamily
    revision: int
    preset_id: UUID | None = None


class ResolutionEdit(StrictModel):
    revision: int
    resolution: str


class LineEdit(StrictModel):
    revision: int
    text: str = Field(min_length=1,max_length=1000)


class PromptMention(StrictModel):
    shot: int = Field(ge=1)
    asset_id: UUID


class PromptEdit(StrictModel):
    revision: int
    prompt: str
    mentions: list[PromptMention] = Field(default_factory=list,max_length=200)
    editable_body: bool = False
    sync_shot_references: bool = False
    reference_layout: str | None = Field(default=None,pattern=r"^[0-9a-f]{64}$")


class PromptMentionPreview(StrictModel):
    revision: int
    mentions: list[PromptMention] = Field(default_factory=list,max_length=200)
    addition: PromptMention
    before: str
    after: str
    reference_layout: str | None = Field(default=None,pattern=r"^[0-9a-f]{64}$")


class PromptPreview(StrictModel):
    revision: int
    prompt: str


class ShotReferenceEdit(StrictModel):
    revision: int
    shot: int = Field(ge=1)
    asset_ids: list[UUID] | None = Field(max_length=30)


def can_edit_segment(run,ep,job):
    generating=run["state"] in {"queued","running"} and (video_work.manual(run) or video_work.bulk(run))
    return (run.get("pipeline")=="native_av" and run["board"]["released"]
            and bool(job.get("prompt")) and (production_restart.idle(run) or generating)
            and not video_work.segment_in_use(run,ep,job)
            and not job.get("submitting") and (not job.get("task") or job.get("done")))


def can_recover_video_model(run):
    return (run.get("pipeline")=="native_av" and run["state"]=="needs_services"
            and "video" in run.get("missing",[]) and run["board"].get("released")
            and not video_work.manual(run) and not run.get("segment_queue"))


def can_localize_character_names(run):
    cast=character_names.roles(run)
    names=run.get("character_names",{})
    episodes=run["episodes"]
    pending_dialogue=any(character_names.needs_dialogue_names(ep) or character_names.needs_dialogue_application(ep)
                         for ep in episodes)
    return bool(run.get("pipeline")=="native_av" and run.get("board",{}).get("released")
                and production_restart.idle(run) and not video_work.manual(run)
                and not run.get("character_names_pending")
                and (pending_dialogue or cast and (not run.get("character_names_applied") or
                     any(a["candidate"] not in names for a in cast)))
                and any(ep.get("lines") or any(job.get("prompt") for job in ep.get("jobs",[])) for ep in episodes)
                and all(not job.get("submitting") and (not job.get("task") or job.get("done"))
                        for ep in episodes for job in ep.get("jobs",[])))


def set_shot_references(run,ep,job,shot,keys):
    storyboard.require(shot in job["shots"],"请选择此分段内的原片镜头")
    images=run["board"]["images"]
    if keys is not None:
        storyboard.require(all(images.get(key,{}).get("kind") in {"characters","settings","props"}
                               and images[key]["status"]=="approved" for key in keys),"请选择已核准的资产定稿")
        storyboard.require(not any(images[key].get("parent") in keys for key in keys),
                           "请为同一角色选择基础形象或具体造型")
    slot=native_av.prompt_slot(run["video_family"],job)
    overrides=ep.setdefault("shot_reference_edits",{})
    edits=overrides.setdefault(slot,{})
    if keys is None:
        edits.pop(str(shot),None)
        if not edits:
            overrides.pop(slot)
    else:
        edits[str(shot)]=keys


def apply_prompt_mentions(run,ep,job,mentions):
    additions={}
    for mention in mentions:
        shot=mention.shot-1
        storyboard.require(shot in job["shots"],"请选择此分段内的原片镜头")
        if shot not in additions:
            additions[shot]=list(native_av.job_shot_assets(run,ep,job,shot))
        asset=str(mention.asset_id)
        if asset not in additions[shot]:
            additions[shot].append(asset)
    for shot,keys in additions.items():
        if keys!=native_av.job_shot_assets(run,ep,job,shot):
            set_shot_references(run,ep,job,shot,keys)


def sync_prompt_references(run,ep,job,prompt):
    mentions=video_prompt.editor_mentions(run["board"]["images"])
    references=video_prompt.editor_references(prompt,mentions)
    for shot,desired in references.items():
        storyboard.require(shot in job["shots"],"提示词中的镜号不属于当前分段")
        current=native_av.job_shot_assets(run,ep,job,shot)
        keys=[key for key in current if key in desired]+[key for key in desired if key not in current]
        if keys!=current:
            set_shot_references(run,ep,job,shot,keys)


class ProductionStopped(Exception):
    pass


class Production:
    def __init__(self, store: ProjectStore):
        self.store = store
        self.root = store.path / "productions"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.active = set()
        self.lock = Lock()
        self.capacity = Semaphore(2)
        self.image_capacity = Semaphore(IMAGE_CONCURRENCY)
        with store.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS productions (
                    id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects(id),
                    signature TEXT NOT NULL, state TEXT NOT NULL, document TEXT NOT NULL,
                    UNIQUE (project_id, signature)
                );
                CREATE TABLE IF NOT EXISTS media_keys (service TEXT PRIMARY KEY, cipher BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS video_generation_settings (
                    id INTEGER PRIMARY KEY CHECK(id=1), concurrency INTEGER NOT NULL CHECK(concurrency>0)
                );
                CREATE TABLE IF NOT EXISTS production_stop_requests (
                    run_id TEXT PRIMARY KEY REFERENCES productions(id) ON DELETE CASCADE
                );
            """)

            conn.execute("CREATE TABLE IF NOT EXISTS media_profile(id INTEGER PRIMARY KEY,document TEXT NOT NULL)")
            conn.execute("""CREATE TABLE IF NOT EXISTS media_presets(
                id TEXT PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, document TEXT NOT NULL, cipher BLOB)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS media_preset_activations(
                slot TEXT PRIMARY KEY, preset_id TEXT NOT NULL REFERENCES media_presets(id) ON DELETE CASCADE)""")
            conn.execute("CREATE TABLE IF NOT EXISTS prior_production_plans(id TEXT PRIMARY KEY,document TEXT NOT NULL)")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR IGNORE INTO media_keys SELECT 'storage',cipher FROM media_keys WHERE service='cos'")
            conn.execute("DELETE FROM media_keys WHERE service='cos'")
            if not conn.execute("SELECT 1 FROM video_generation_settings WHERE id=1").fetchone():
                self.write_video_concurrency(conn,self.profile(conn).legacy_concurrency_limit())
            legacy_video_defaults={row["slot"]:row["preset_id"] for row in conn.execute("""SELECT a.slot,a.preset_id
                FROM media_preset_activations a JOIN media_presets p ON p.id=a.preset_id
                WHERE p.kind='video' AND p.cipher IS NOT NULL AND a.slot=json_extract(p.document,'$.video_family')""")}
            if default_preset:=legacy_video_defaults.get(self.profile(conn).video_family):
                conn.execute("INSERT OR IGNORE INTO media_preset_activations VALUES ('video',?)",(default_preset,))
            for row in conn.execute("SELECT document FROM productions").fetchall():
                run=json.loads(row[0])
                if run.get("pipeline"):
                    agent=run.get("agent") or {}
                    board=run.get("board") or {}
                    if run["pipeline"]=="native_av":
                        migrated=False
                        if not run.get("video_configuration") and (preset_id:=legacy_video_defaults.get(run["video_family"])):
                            run["video_configuration"]=dict(id=preset_id)
                            migrated=True
                        prompts_updated=False
                        can_rewrite=board.get("released") and production_restart.idle(run) and "assets" in agent
                        refresh_drafts=(can_rewrite and run["state"]=="storyboard_review" and not run.get("video_confirmed")
                            and not video_work.manual(run) and not run.get("segment_queue")
                            and run.get("storyboard_format")==native_av.STORYBOARD_FORMAT)
                        gateway=can_rewrite and self.video_profile_for(conn,run).uses_seedance_asset_library()
                        for ep in run["episodes"]:
                            folder=self.root/run["id"]/ep["id"]
                            if refresh_drafts and ep["stage"]!="completed" and ep.get("jobs"):
                                draft={**ep,"jobs":[job.copy() for job in ep["jobs"]]}
                                try:
                                    if native_av.prepare_episode_prompts(run,draft,folder.parent,gateway=gateway,refresh_durations=True):
                                        ep["jobs"]=draft["jobs"]
                                        prompts_updated=True
                                except (ServiceFailure,KeyError,ValueError):
                                    # Keep the original duration and prompt together if inputs are missing.
                                    pass
                            dialogue=native_av.dialogue_by_job(ep) if can_rewrite and ep.get("jobs") else []
                            for i,job in enumerate(ep.get("jobs",[])):
                                if job.get("done") and not segment_versions.history(run,ep,job)["items"] and (folder/f"native-{i}.mp4").is_file():
                                    segment_versions.archive(run,ep,job,folder,i,str(uuid4()))
                                    migrated=True
                                if job.get("prompt") and not job.get("submitting") and (not job.get("task") or job.get("done")):
                                    target=run if can_rewrite else None
                                    if run["video_family"]=="minimax-h3" and (segment:=job.get("h3_segment_draft")):
                                        tagged=video_prompt.h3_dialogue_only(h3_segment.normalize_subject_labels(segment["prompt"]))
                                        if tagged!=segment["prompt"]:
                                            job["h3_segment_draft"]=dict(segment,prompt=tagged)
                                            migrated=True
                                    prompt=native_av.final_video_prompt(job["prompt"],target=target)
                                    if run["video_family"]=="minimax-h3" and h3_segment.is_prompt(prompt):
                                        entries=(job.get("h3_segment_draft") or {}).get("inputs",{}).get("references",[])
                                        prompt=native_av.direct_h3_submission(run,prompt,entries)
                                    stale=bool(dialogue and job.get("prompt_format")!=native_av.VIDEO_PROMPT_FORMAT)
                                    slot=native_av.prompt_slot(run["video_family"],job)
                                    stale_h3=bool(dialogue and refresh_drafts and run["video_family"]=="minimax-h3"
                                                  and slot not in ep.get("prompt_edits",{})
                                                  and job.get("h3_preview_format")!=native_av.H3_PREVIEW_FORMAT)
                                    if stale or stale_h3:
                                        try:
                                            saved_edit=job.get("done") and slot in ep.get("prompt_edits",{})
                                            images=board.get("images",{})
                                            has_props=saved_edit and any(images.get(key,{}).get("kind")=="props"
                                                                        for key in native_av.job_assets(run,ep,job))
                                            if not saved_edit or has_props:
                                                prompt,_=native_av.job_request(run,ep,folder,job,i,dialogue[i],preview=True,gateway=gateway)
                                                job["prompt_format"]=native_av.VIDEO_PROMPT_FORMAT
                                                if stale_h3:
                                                    job["h3_preview_format"]=native_av.H3_PREVIEW_FORMAT
                                                migrated=True
                                        except (ServiceFailure,KeyError,ValueError):
                                            # Old records can be missing render inputs. Keep their saved history available.
                                            pass
                                    if prompt!=job["prompt"]:
                                        job["prompt"]=prompt
                                        prompts_updated=True
                        if prompts_updated:board["revision"]=board.get("revision",0)+1
                        if self.finish_saved_deliveries(run):migrated=True
                        if migrated or prompts_updated:self.write(conn,run)
                    if run["pipeline"]=="native_av" and board.get("released") and "video_confirmed" not in run:
                        submitted=any(j.get("task") or j.get("submitting") or j.get("done")
                                      for ep in run["episodes"] for j in ep.get("jobs",[]))
                        run["video_confirmed"]=submitted
                        if not submitted and run["state"]=="needs_services" and run.get("missing")==["video"]:
                            run.update(state="queued",missing=[],note="正在准备分镜预览")
                        self.write(conn,run)
                    if director.can_adjust_reference(run) and agent.get("inventory_stage")!="episodes":
                        linked=link_pending_candidates(agent)
                        if linked:
                            director.record(agent,f"已将 {linked} 条待定位记录自动关联到已有资产的原片证据。")
                            board["revision"]+=1
                            self.write(conn,run)
                    if (run["pipeline"]=="native_av" and run["state"]=="needs_services" and run.get("missing")==["speech"]
                            and agent.get("phase")=="planning" and agent.get("inventory_complete")
                            and board.get("shared") and not board.get("released")):
                        native_av.refresh_jobs(run)
                        agent["phase"]="plan"
                        board["revision"]+=1
                        run.update(state="design",note="",missing=[])
                        self.write(conn,run)
                    continue
                conn.execute("INSERT OR IGNORE INTO prior_production_plans VALUES (?,?)",(run["id"],row[0]))
                board=run.get("board") or {}
                unsubmitted=all(i.get("status") in {"pending","waiting_base"} and not i.get("submitting") and
                                not i.get("image_task") for i in board.get("images",{}).values())
                untouched=(unsubmitted and not board.get("released") and
                           run["state"] in {"design","needs_model","needs_services"} and not
                           any(c.get("done") or c.get("task") or c.get("submitting") for ep in run["episodes"] for c in ep.get("clips",[])))
                if untouched:
                    old=run.get("agent") or {}
                    run.update(pipeline="native_av",video_family=self.profile(conn).video_family,
                        state="needs_model",note="委托已保存，连接视觉模型后可开始整剧解析。",missing=[],
                        board={"revision":board.get("revision",0)+1,"released":False,"images":{},"shared":True},
                        agent=director.new_commission(True,old.get("brief","")))
                    for ep in run["episodes"]:
                        ep.pop("clips",None)
                        ep["stage"]="queued"
                    sig=self.signature(run["country"],run["locale"],run.setdefault("art_direction",ArtDirection().model_dump()),run["episodes"])
                    conn.execute("UPDATE productions SET signature=? WHERE id=?",(sig,run["id"]))
                else:
                    run["pipeline"]="archived"
                    if run["state"]!="completed":
                        run.update(state="archived",note="此版本已归档，可为相同素材启动音画直出版本。")
                self.write(conn,run)
            conn.execute("""DELETE FROM media_preset_activations WHERE slot<>'video'
                AND preset_id IN (SELECT id FROM media_presets WHERE kind='video')""")

    @staticmethod
    def signature(country,locale,direction,episodes):
        value = ["native_av_v1",country,locale,direction,[ep["id"] for ep in episodes]]
        return hashlib.sha256(json.dumps(value).encode()).hexdigest()

    def cipher(self):
        path = self.store.path / "media.key"
        if not path.exists():
            with NamedTemporaryFile(dir=self.store.path) as temporary:
                temporary.write(Fernet.generate_key())
                temporary.flush()
                os.fsync(temporary.fileno())
                try:
                    os.link(temporary.name, path)
                except FileExistsError:
                    pass
        return Fernet(path.read_bytes())

    @cached_property
    def settings_store(self):
        settings=Store() if os.getenv("STUDIO_DATABASE_URL") else LocalModels(self.store,self.cipher)
        with self.store.connect() as conn:
            runs=conn.execute("""SELECT runs.id,runs.project_id,projects.title FROM productions AS runs
                JOIN projects ON projects.id=runs.project_id""").fetchall()
            video_models={preset["cost_model"]["key"] for preset in self.media_presets(conn) if preset["kind"]=="video"}
        settings.ledger.migrate_video_second_prices(video_models)
        settings.ledger.backfill_projects(runs)
        return settings

    def settings(self):
        return self.settings_store

    def model_config(self, stage="default"):
        try:
            config=self.settings().current_llm(stage)
        except (NotFound,KeyError,ValueError) as exc:
            raise ServiceFailure("请在模型连接页保存支持图片的视觉模型，再继续 Agent 分析。") from exc
        config._video_urls=self.analysis_video_urls
        return config

    def analysis_video_urls(self,paths):
        with self.store.connect() as conn:
            profile=self.profile(conn)
            secret=self.keys(conn).get("storage")
        if not profile.storage_ready(secret):
            raise native_av.MissingServices("storage")
        project_id=project_scope.get()[0]
        cache=self.store.path / "analysis-uploads" / project_id if project_id else None
        return analysis_video_urls(profile,secret,paths,project_cache=cache)

    @staticmethod
    def storyboard_needs_preparation(run):
        return (run.get("storyboard_format")!=native_av.STORYBOARD_FORMAT or
                any(not ep.get("jobs") or native_av.dialogue_issues(ep) or
                    any(source_shots.needs_reading(clip,run.get("video_family")) for clip in ep.get("clips",[]))
                    for ep in run["episodes"]))

    def command(self,pid,rid,cmd):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run=self.read(conn,rid,pid)
            board=run.get("board")
            states={"confirm_storyboard":{"storyboard_review","review","cancelled"},
                    "regenerate_episode":{"storyboard_review","review","final_review","completed","cancelled"},
                    "accept_episode":{"storyboard_review","review"},
                    "deliver":{"final_review"},"investigate":{"design"},
                    "policy":{"failed","needs_model","needs_services","design","review","cancelled"},
                    "omit_candidate":{"design","failed","needs_services","cancelled"},
                    "reparse_candidates":{"design","failed","needs_services","cancelled"},
                    "reparse_episodes":{"design","failed","needs_services","cancelled"},
                    "annotate":{"design","failed","needs_services","cancelled"} if cmd.annotation and
                    (cmd.annotation.replace_reference or cmd.annotation.pending_candidate) else {"design"}}
            restarting=cmd.action in {"restart_inventory","restart_storyboard"}
            allowed=production_restart.idle(run) if restarting or cmd.action in {"localize_character_names","read_source_shots"} else run["state"] in states.get(cmd.action,{"design"})
            storyboard.require(board and board.get("shared") and allowed
                               and cmd.revision==board["revision"],"任务已更新，请刷新")
            storyboard.require(run.get("pipeline")=="native_av","旧版制作记录已归档")
            agent=run.get("agent")
            if cmd.action=="localize_character_names":
                storyboard.require(can_localize_character_names(run) and not conn.execute(
                    "SELECT 1 FROM production_stop_requests WHERE run_id=?",(rid,)).fetchone(),"请先完成当前分镜任务")
                run["character_names_pending"]=dict(state=run["state"],note=run.get("note",""),missing=run.get("missing",[]))
                run.pop("model_failure",None)
                run.update(state="queued",note="正在统一本地化人名和台词。",missing=[])
            elif restarting:
                storyboard.require(not conn.execute("SELECT 1 FROM production_stop_requests WHERE run_id=?",
                    (rid,)).fetchone(),"请等待当前任务中止")
                if cmd.action=="restart_inventory":
                    selectable={ep["id"] for ep in run["episodes"] if ep.get("clips")}
                    selected={str(eid) for eid in cmd.episode_ids}
                    storyboard.require(agent and selected and selected<=selectable,"请选择当前版本已准备的原片")
                    storyboard.require(cmd.reset_downstream or not (board["images"] or production_restart.has_storyboards(run)),
                                       "请确认清空全剧已生成的资产图、分镜和视频")
                    reuse=production_restart.reusable_scans(run)-selected
                    production_restart.clear_inventory(run,{ep["id"] for ep in run["episodes"]}-reuse)
                    prior_agent=agent
                    agent=director.new_commission(prior_agent["vision"],prior_agent["brief"],prior_agent.get("max_attempts",director.DEFAULT_ATTEMPTS),
                        auto_character_review=prior_agent.get("auto_character_review",director.AutoCharacterReview().model_dump()),
                        asset_merge_request_limit=asset_merge.review_request_limit(prior_agent))
                    if "asset_merge_requests" in prior_agent:
                        agent["asset_merge_requests"]=prior_agent["asset_merge_requests"]
                    if reuse:
                        agent.update(scan_mode="video",inventory_strategy="independent",inventory_stage="episodes")
                    run["agent"]=agent
                    run.update(state="queued",missing=[],note="正在重新解析原片并汇总全剧资产。")
                else:
                    storyboard.require(board["released"] and agent,"请先核准资产定稿")
                    storyboard.require(cmd.reset_downstream,"请确认清空全剧分镜、提示词和视频版本")
                    production_restart.clear_storyboards(run)
                    native_av.refresh_jobs(run)
                    agent["phase"]="production"
                    run.update(state="queued",missing=[],note="正在重新读取原片镜头并编排分镜。")
            elif cmd.action=="policy":
                storyboard.require(agent,"请先创建制作委托")
                if "max_attempts" in cmd.model_fields_set:
                    agent["max_attempts"]=cmd.max_attempts
                    director.record(agent,f"自主核查上限已调整为每项 {cmd.max_attempts} 次。")
                if cmd.asset_merge_request_limit is not None:
                    agent["asset_merge_request_limit"]=cmd.asset_merge_request_limit
                    director.record(agent,f"跨集资产核查请求上限已调整为 {cmd.asset_merge_request_limit} 次。")
            elif cmd.action=="read_source_shots":
                storyboard.require(not video_work.manual(run) and not conn.execute(
                    "SELECT 1 FROM production_stop_requests WHERE run_id=?",(rid,)).fetchone(),
                    "请先完成当前制作任务")
                storyboard.require(board["released"] and any(ep.get("clips") for ep in run["episodes"]),"请先核准资产定稿")
                storyboard.require(self.storyboard_needs_preparation(run),"分镜和对白已就绪")
                run["video_confirmed"]=False
                run.update(state="queued",note="正在按原片读取动作和拍摄方式")
            elif cmd.action in {"confirm_storyboard","regenerate_episode"}:
                regenerate=cmd.action=="regenerate_episode"
                storyboard.require(len(cmd.episode_ids)==1 if regenerate else len(cmd.episode_ids)<=1,
                                   "请选择要重新生成的一集" if regenerate else "请选择一集，或明确生成全剧")
                episode_id=str(cmd.episode_ids[0]) if cmd.episode_ids else None
                scope=[ep for ep in run["episodes"] if not episode_id or ep["id"]==episode_id]
                storyboard.require(scope,"找不到要生成的分集")
                pending=scope if regenerate else [ep for ep in scope if ep["stage"]!="completed"]
                storyboard.require(pending,"所选范围内的分集均已完成")
                can_begin=(run["state"]=="storyboard_review" and not run.get("video_confirmed") or run["state"]=="review" or
                           run["state"]=="cancelled" and run.get("video_confirmed"))
                if regenerate:
                    can_begin=segment_versions.can_manage_versions(run)
                    storyboard.require(all(job.get("done") and not job.get("submitting")
                                           and segment_versions.selected_take(run,scope[0],job)
                                           for job in scope[0].get("jobs",[])),
                                       "请先完成本集未生成的分段")
                storyboard.require(board["released"] and can_begin and not video_work.manual(run)
                    and all(ep.get("jobs") and all(j.get("prompt") for j in ep["jobs"]) and all(c.get("source_reading") for c in ep["clips"]) for ep in pending),
                    "请先完成分镜准备并审阅提示词")
                storyboard.require(run.get("storyboard_format")==native_av.STORYBOARD_FORMAT,"请先完成分镜准备")
                storyboard.require(not any(native_av.dialogue_issues(ep) for ep in pending),
                                   "请在分集交付核对未分配时间或未写入提示词的台词")
                Production.require_generation_references(run,pending,regenerate=regenerate)
                profile=self.video_profile_for(conn,run)
                if any(job.get("task") and not job.get("done") for ep in pending for job in ep["jobs"]):
                    try:
                        profile=profile.for_video_task(run.get("video_profile"))
                    except ServiceFailure as exc:
                        raise HTTPException(409,str(exc)) from exc
                storyboard.require(self.video_keys_for(conn,run,profile).get(profile.video_service()) and profile.video_url() and profile.video_model(),"请先在制作模型中配置视频接口，再确认生成")
                label=f"第 {scope[0]['position']} 集" if episode_id else "全剧"
                if regenerate:
                    ep=scope[0]
                    for job in ep["jobs"]:
                        for field in ("done","task","rework","segment_error"):
                            job.pop(field,None)
                    for clip in ep["clips"]:
                        for field in ("done","approval","audit","attempts"):
                            clip.pop(field,None)
                    ep["stage"]="prepared"
                    ep.pop("generation",None)
                    agent["phase"]="production"
                verb="重新生成" if regenerate else "生成"
                run.update(video_confirmed=True,video_episode_id=episode_id,video_profile=profile.video_snapshot(),
                           state="queued",note=f"正在准备{verb}{label}。",missing=[])
                run.pop("video_rework_budget",None)
                director.record(agent,f"{label}分镜已确认，开始按已审阅的分段{verb}视频。")
            elif cmd.action=="accept_episode":
                storyboard.require(len(cmd.episode_ids)==1,"请选择一集已生成的成片")
                ep=next((e for e in run["episodes"] if e["id"]==str(cmd.episode_ids[0])),None)
                storyboard.require(agent and not video_work.manual(run) and ep and ep["stage"]=="review"
                    and (self.root/rid/ep["id"]/"final.mp4").is_file(),"该集成片尚未就绪")
                ep["stage"]="completed"
                run["video_confirmed"]=False
                self.finish_episode_generation(run,ep)
                if run["state"]=="completed":
                    agent["phase"]="completed"
                director.record(agent,f"已确认第 {ep['position']} 集成片。")
            elif cmd.action=="deliver":
                storyboard.require(agent and agent["phase"]=="delivery","整剧尚未进入最终确认")
                run["state"]="completed"
                agent["phase"]="completed"
                director.record(agent,"整剧交付已获确认。")
            elif cmd.action=="plan":
                storyboard.require(not agent and not board["images"],"已有制作委托，请沿用本版本的计划和核查记录")
                options=cmd.auto_character_review or director.AutoCharacterReview()
                run["agent"]=director.new_commission(cmd.vision,cmd.brief,cmd.max_attempts,
                                                     auto_character_review=options.model_dump(),
                                                     asset_merge_request_limit=cmd.asset_merge_request_limit)
                run["state"]="queued"
            elif cmd.action=="annotate":
                storyboard.require(agent,"请先创建制作计划")
                director.annotate(run,self.root/rid,cmd)
                link_pending_candidates(agent)
            elif cmd.action=="review_characters":
                storyboard.require(character_review.can_edit(run),"请在确认资产计划前复核角色")
                catalog=asset_merge.asset_catalog(agent)
                source=character_review.character(catalog,str(cmd.source),base_only=True)
                target=character_review.character(catalog,cmd.target,base_only=True)
                storyboard.require(source!=target,"请选择两个不同的角色")
                run.pop("character_recheck_result",None)
                run["character_recheck"]=dict(source=source["candidate"],target=target["candidate"],
                    previous=dict(state=run["state"],note=run.get("note",""),missing=run.get("missing",[])))
                run.update(state="queued",note=f"待复核「{source['name']}」和「{target['name']}」。",missing=[])
            elif cmd.action=="auto_review_characters":
                storyboard.require(character_review.can_edit(run),"请在确认资产计划前自动复核角色")
                options=cmd.auto_character_review or director.AutoCharacterReview.model_validate(agent.get("auto_character_review",{}))
                report=agent.get("character_auto_result",{})
                histories=report.get("cases",{})
                candidates=character_review.review_pairs(run)
                storyboard.require(options.total_attempts>report.get("used",0) and any(
                    len(histories.get(character_recheck.pair_key(pair["source"],pair["target"]),[]))<options.attempts_per_pair
                    for pair in candidates),"没有剩余自动复核次数，请调整上限或单独复核角色")
                agent["auto_character_review"]=options.model_dump()
                if report:
                    report["status"]="interrupted"
                run.pop("character_recheck_result",None)
                run["character_auto_pending"]=True
                run.update(state="queued",note="自动角色复核已排队。",missing=[])
            elif cmd.action=="accept_character_review":
                result=run.get("character_recheck_result") or {}
                storyboard.require(character_review.can_edit(run) and result.get("revision")==board["revision"],
                                   "资产计划已更新，请重新复核角色")
                if result.get("decision")=="separate":
                    character_recheck.keep_separate(agent,result)
                else:
                    character_recheck.apply(run,self.root/rid,result)
                    link_pending_candidates(agent)
                    native_av.refresh_jobs(run)
                run.pop("character_recheck_result")
            elif cmd.action in {"merge_characters","reassign_appearances"}:
                storyboard.require(character_review.can_edit(run),"请在确认资产计划前调整角色")
                source=str(cmd.source)
                if cmd.action=="merge_characters":
                    character_review.merge(run,source,cmd.target)
                else:
                    character_review.reassign(run,self.root/rid,source,cmd.target,cmd.appearance_rows)
                link_pending_candidates(agent)
                native_av.refresh_jobs(run)
            elif cmd.action=="omit_candidate":
                item=director.pending_video_asset(agent or {},cmd.candidate)
                storyboard.require(director.can_adjust_reference(run) and item,"待定位资产已更新，请刷新")
                item.update(resolved=True,disposition="omitted")
                director.record(agent,f"已确认「{item['name']}」无需参与转绘。")
            elif cmd.action=="analyze_background":
                storyboard.require(agent and agent.get("inventory_complete") and any(not e.get("story_segments")
                                   for e in run["episodes"]),"请先完成分集解析，或查看已有的剧情背景")
                run["evidence_reparse"]=dict(mode="background",previous=dict(state=run["state"],note=run.get("note",""),missing=run.get("missing",[])))
                run.pop("background_error",None)
                run["state"]="queued"
            elif cmd.action=="reparse_candidates":
                storyboard.require(director.can_adjust_reference(run) and agent.get("inventory_stage")!="episodes"
                                   and not run.get("evidence_reparse"),"当前任务无法重新解析待定位资产")
                items=[a for a in agent.get("video_candidates",[]) if not a.get("resolved")]
                storyboard.require(items,"当前没有待重新解析的资产")
                run["evidence_reparse"]=dict(candidates=[a["candidate"] for a in items],
                    positions={a["episode"]:0 for a in items},
                    previous=dict(state=run["state"],note=run.get("note",""),missing=run.get("missing",[])))
                run.pop("evidence_reparse_result",None)
                run["state"]="queued"
            elif cmd.action=="reparse_episodes":
                storyboard.require(director.can_adjust_reference(run) and agent.get("inventory_complete")
                                   and agent.get("inventory_stage")!="episodes" and not run.get("evidence_reparse"),
                                   "请在音画制作开始前选择已解析的分集")
                selectable={ep["id"] for ep in run["episodes"] if ep.get("clips")}
                selected={str(eid) for eid in cmd.episode_ids}
                storyboard.require(selected and selected<=selectable,"请选择当前版本可重新解析的分集")
                run["evidence_reparse"]=dict(mode="episodes",id=str(uuid4()),
                    positions={eid:0 for eid in selected},added=0,appearances=0,
                    previous=dict(state=run["state"],note=run.get("note",""),missing=run.get("missing",[])))
                run.pop("episode_reparse_result",None)
                run["state"]="queued"
            elif cmd.action=="execute" and agent and agent["phase"] in {"identities","art"}:
                storyboard.require(not board["released"] and any(i["status"]=="pending" for i in board["images"].values()),
                                   "当前没有待生成的定稿")
                run["state"]="queued"
            elif cmd.action=="resolve":
                storyboard.require(agent and agent["phase"]=="plan" and cmd.issue is not None
                    and cmd.issue<len(agent.get("issues",[])), "待核对项已变更")
                issue=agent["issues"][cmd.issue]
                storyboard.require(not issue.get("resolved"),"该项已核对")
                catalog={a["candidate"]:a for a in agent["assets"]}
                if issue.get("type")=="asset_merge":
                    from .asset_merge import resolve_case
                    storyboard.require(resolve_case(agent,issue,cmd.target,"人工确认"),"请选择待归并候选或分别保留")
                    director.record(agent,"已处理跨集资产归并疑点。")
                    if agent.get("look_recheck"):
                        agent["phase"]="planning"
                        run["state"]="queued"
                else:
                    storyboard.require(issue.get("type")!="missing_box" or cmd.target=="ignore",
                                       "请先在原片上框选此资产")
                    if cmd.new_look.strip():
                        base=catalog.get(cmd.target)
                        storyboard.require(base and base["kind"]=="characters" and not base.get("parent"),"请选择角色身份")
                        key=str(uuid4())
                        val=dict(base,candidate=key,parent=cmd.target,name=base["name"]+"／"+cmd.new_look.strip(),
                            episode=issue["episode"],index=issue["index"],sample=issue["sample"],rect=issue.get("box",[0,0,1,1]),
                            direction=cmd.new_look.strip(),reason="人工确认造型")
                        agent["assets"].append(val)
                        catalog[key]=val
                    else:
                        key=cmd.target
                        storyboard.require(key=="ignore" or key in catalog,"请选择已登记资产或确认无需处理")
                        if key!="ignore":
                            storyboard.require(catalog[key]["kind"]!="characters" or catalog[key].get("parent"),"请选择该角色的具体造型")
                    director.resolve_asset(agent,issue,catalog,key,"人工确认")
            elif cmd.action=="investigate":
                storyboard.require(agent and agent["phase"]=="plan" and any(
                        not i.get("resolved") and len(i.get("attempts",[]))<cmd.max_attempts
                        and (agent.get("scan_mode")!="video" or i.get("type")=="asset_merge")
                        for i in agent.get("issues",[])),"没有剩余自主尝试次数的资产疑点")
                agent.update(max_attempts=cmd.max_attempts,phase="planning")
                run["state"]="queued"
            elif cmd.action=="looks":
                storyboard.require(agent and agent["phase"]=="identities" and not board["released"],"当前没有待生成的关联定稿")
                images=board["images"]
                selected={key for key in run.get("redraw_waiting_ids",[])
                          if images.get(key,{}).get("status")=="waiting_base"}
                waiting=[i for i in images.values() if i["status"]=="waiting_base" and (not selected or i["id"] in selected)]
                eligible=[i for i in waiting if all(images.get(key,{}).get("status") in {"ready","approved"} for key in i["refs"])]
                storyboard.require(eligible,"请先生成关联角色的基础形象")
                for image in eligible:
                    for key in image["refs"]:
                        images[key]["status"]="approved"
                    image["status"]="pending"
                run["redraw_batch_ids"]=[i["id"] for i in eligible]
                if run.get("redraw_waiting_ids"):
                    remaining=[i["id"] for i in waiting if i["status"]=="waiting_base"]
                    if remaining:
                        run["redraw_waiting_ids"]=remaining
                    else:
                        run.pop("redraw_waiting_ids",None)
                agent["phase"]="identities" if any(i["status"]=="waiting_base" for i in images.values()) else "art"
                run["state"]="queued"
                director.record(agent,f"已核准所需基础形象，已提交 {len(eligible)} 张关联定稿。")
            elif cmd.action=="execute":
                storyboard.require(agent and agent["phase"]=="plan" and agent["assets"] and not board["images"],
                                   "请先确认有效的整剧计划")
                storyboard.require(not any(director.evidence_requires_review(agent,i) for i in agent.get("issues",[])),
                                   "请先处理归属不明的资产")
                appearances=[o for o in agent["appearances"] if not o.get("ignored")]
                used={}
                for o in appearances:
                    for field in ("identity","look"):
                        if o[field]:
                            used.setdefault(o[field],[]).append(o)
                storyboard.require(used,"请至少确认一项出镜资产")
                for a in agent["assets"]:
                    if a["candidate"] not in used:
                        continue
                    key=a["candidate"]
                    matches=used[key]
                    source=next((o for o in matches if not o["uncertain"] and
                                 (o["episode"],o["sample"])==(a["episode"],a["sample"])),None)
                    if a.get("manual_reference") or agent.get("scan_mode")=="video":
                        source=dict(episode=a["episode"],index=a["index"],sample=a["sample"],box=a["rect"])
                    elif not source:
                        source=next((o for o in matches if not o["uncertain"]),matches[0])
                    board["images"][key]=storyboard.asset_task(a,source,"waiting_base" if a.get("parent") else "pending")
                run["state"]="queued"
                agent["phase"]="identities" if any(i.get("parent") for i in board["images"].values()) else "art"
                director.record(agent,f"已建立 {len(board['images'])} 项资产定稿任务。")
            else:
                storyboard.require(agent and agent["phase"] in {"art","production"} and board["images"]
                    and all(i["status"] in {"approved","ready"} for i in board["images"].values()),
                    "定稿图尚未全部就绪")
                storyboard.require(not any(item["kind"]=="characters" and not item.get("resolved")
                    for item in agent.get("video_candidates",[])),
                    "还有角色缺少已确认的原片证据，请先处理「待定位截图的资产」")
                for item in board["images"].values():
                    item["status"]="approved"
                run["video_confirmed"]=False
                storyboard.edit(run,storyboard.DesignEdit(action="release",revision=board["revision"]))
                if any(ep["audio"] and "lines" not in ep for ep in run["episodes"]):
                    run["dialogue_plan_pending"]=True
                elif any(not ep.get("jobs") for ep in run["episodes"]):
                    native_av.refresh_jobs(run)
                agent["phase"]="production"
                director.record(agent,"资产定稿已确认，准备台词和分镜提示词，完成后等待审阅。")
            if cmd.action in {"resolve","execute"} or (cmd.action=="annotate" and not cmd.annotation.replace_reference):
                native_av.refresh_jobs(run)
            board["revision"]+=1
            self.write(conn,run)
        if run["state"]=="queued":
            self.launch(rid,pid)
        return self.public(run)

    def keys(self,conn,services=MEDIA_SERVICES):
        return {row["service"]:self.cipher().decrypt(row["cipher"]).decode() for row in
                conn.execute("SELECT * FROM media_keys") if row["service"] in services}

    @staticmethod
    def profile(conn):
        row=conn.execute("SELECT document FROM media_profile WHERE id=1").fetchone()
        return MediaProfile.model_validate_json(row[0]) if row else MediaProfile()

    def video_concurrency(self,connection=None):
        with (self.store.connect() if connection is None else nullcontext(connection)) as conn:
            return conn.execute("SELECT concurrency FROM video_generation_settings WHERE id=1").fetchone()[0]

    @staticmethod
    def write_video_concurrency(conn,limit):
        conn.execute("""INSERT INTO video_generation_settings(id,concurrency) VALUES(1,?)
            ON CONFLICT(id) DO UPDATE SET concurrency=excluded.concurrency""",(limit,))

    def service_info(self):
        with self.store.connect() as conn:
            conn.execute("BEGIN")
            profile=self.profile(conn)
            keys=self.keys(conn)
            limit=self.video_concurrency(conn)
            applied=self.applied_media_preset_ids(conn,profile)
            cost_models=self.media_cost_models(conn)
        return dict(profile=profile.model_dump(exclude={"video_concurrency_limits"}),video_models=MODEL_OPTIONS,
                    cost_models=cost_models,
                    configured={k:bool(keys.get(k)) for k in MEDIA_SERVICES},
                    applied_preset_ids=applied,
                    video_concurrency=dict(default=DEFAULT_VIDEO_CONCURRENCY,max=MAX_VIDEO_CONCURRENCY,limit=limit,
                        limits=dict.fromkeys(MODELS,limit)))

    @staticmethod
    def media_presets(conn):
        rows=conn.execute("SELECT id,kind,name,document,cipher IS NOT NULL AS configured FROM media_presets ORDER BY rowid")
        presets=[]
        for row in rows:
            fields=json.loads(row["document"])
            fields.pop("h3_motion_mode",None)
            presets.append(dict(id=row["id"],kind=row["kind"],name=row["name"],configured=bool(row["configured"]),
                                settings=fields,cost_model=media_presets.asset_cost_model(row["kind"],fields)))
        return presets

    def media_cost_models(self,conn):
        models={model["key"]:model for model in self.profile(conn).cost_models() if model["kind"]!="video"}
        for preset in self.media_presets(conn):
            model=preset["cost_model"]
            models.setdefault(model["key"],model)
        return list(models.values())

    def same_media_key(self,current,saved):
        if not current or not saved:
            return False
        if current==saved:
            return True
        try:
            protector=self.cipher()
            return protector.decrypt(current)==protector.decrypt(saved)
        except InvalidToken:
            return False

    def applied_media_preset_ids(self,conn,profile):
        keys={row["service"]:row["cipher"] for row in conn.execute("SELECT service,cipher FROM media_keys")}
        activations={row["slot"]:row["preset_id"] for row in conn.execute("SELECT slot,preset_id FROM media_preset_activations")}
        matches={}
        default_video=self.default_video_preset(conn)
        applied=[default_video["id"]] if default_video else []
        for row in conn.execute("SELECT id,kind,document,cipher FROM media_presets WHERE kind<>'video' AND cipher IS NOT NULL"):
            fields=json.loads(row["document"])
            current,service=media_presets.snapshot(profile,row["kind"])
            if fields==current and self.same_media_key(keys.get(service),row["cipher"]):
                matches.setdefault(row["kind"],[]).append(row["id"])
        for slot,candidates in matches.items():
            preset_id=activations.get(slot)
            if preset_id is None and len(candidates)==1:
                preset_id=candidates[0]
            if preset_id in candidates:
                applied.append(preset_id)
        return applied

    def configured_video_models(self,conn):
        saved=[]
        rows=conn.execute("SELECT id,name,document FROM media_presets WHERE kind='video' AND cipher IS NOT NULL ORDER BY rowid")
        for row in rows:
            settings=json.loads(row["document"])
            family=settings["video_family"]
            preset_profile=MediaProfile.model_validate(settings)
            model=preset_profile.cost_model("video")
            saved.append(dict(value=row["id"],preset_id=row["id"],family=family,
                              label=f"{row['name']} · {model['model']}",limits=MODELS[family].limits,
                              model_key=model["key"],protocol=preset_profile.video_protocol()))
        return saved

    @staticmethod
    def default_video_preset(conn):
        return conn.execute("""SELECT p.id,json_extract(p.document,'$.video_family') AS family
            FROM media_preset_activations a JOIN media_presets p ON p.id=a.preset_id
            WHERE a.slot='video' AND p.kind='video' AND p.cipher IS NOT NULL""").fetchone()

    @staticmethod
    def video_preset_for(conn,run):
        if selected:=run.get("video_configuration"):
            return conn.execute("""SELECT id,document,cipher FROM media_presets WHERE id=? AND kind='video'
                AND cipher IS NOT NULL AND json_extract(document,'$.video_family')=?""",
                (selected["id"],run["video_family"])).fetchone()

    def video_profile_for(self,conn,run,profile=None):
        profile=self.profile(conn) if profile is None else profile
        if row:=self.video_preset_for(conn,run):
            selected=dict(settings=json.loads(row["document"]))
        else:
            route=MODELS[run["video_family"]]
            profile=profile.model_copy(update={route.field:"",route.connection+"_base":""})
            selected=None
        return profile.for_production({**run,"video_configuration":selected})

    def video_keys_for(self,conn,run,profile,keys=None):
        source=self.keys(conn,("storage",)) if keys is None else keys
        resolved={"storage":source["storage"]} if "storage" in source else {}
        if row:=self.video_preset_for(conn,run):
            current=MediaProfile.model_validate_json(row["document"])
            if (current.video_url(),current.video_protocol())==(profile.video_url(),profile.video_protocol()):
                resolved[profile.video_service()]=self.cipher().decrypt(row["cipher"]).decode()
        return resolved

    def save_media_preset(self,edit):
        ledger=self.settings().ledger if edit.price is not None or edit.clear_price else None
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            profile=edit.connection_profile()
            fields,_=media_presets.snapshot(profile,edit.kind,edit.family)
            model=media_presets.asset_cost_model(edit.kind,fields)
            storyboard.require(model["model"] and model["endpoint"],"请先填写接口地址和模型 ID")
            storyboard.require(not edit.expected_model_key or edit.expected_model_key==model["key"],
                               "当前模型已变更，请刷新后重试")
            row=None
            if edit.id:
                preset_id=str(edit.id)
                row=conn.execute("SELECT kind,document,cipher FROM media_presets WHERE id=?",(preset_id,)).fetchone()
                storyboard.require(row and row["kind"]==edit.kind,"所选配置已变更，请刷新后重试")
                previous_fields=json.loads(row["document"])
                if edit.kind=="video" and previous_fields["video_family"]!=edit.family:
                    storyboard.require(not self.video_preset_referenced(conn,preset_id),
                        "这套配置仍被制作版本使用，更换模型系列时请新增一套配置")
            secret=edit.connection.api_key.get_secret_value().strip() if edit.connection.api_key else ""
            if secret:
                protected=self.cipher().encrypt(secret.encode())
            else:
                previous=media_presets.asset_cost_model(edit.kind,json.loads(row["document"])) if row else None
                storyboard.require(previous and row["cipher"] and previous["provider"]==model["provider"]
                                   and previous["endpoint"]==model["endpoint"],"请输入此接口的 API 密钥")
                protected=row["cipher"]
            if edit.id:
                conn.execute("UPDATE media_presets SET name=?,document=?,cipher=? WHERE id=?",
                             (edit.name,json.dumps(fields),protected,preset_id))
            else:
                preset_id=str(uuid4())
                conn.execute("INSERT INTO media_presets VALUES (?,?,?,?,?)",
                             (preset_id,edit.kind,edit.name,json.dumps(fields),protected))
            if ledger:
                ledger.save_price(model["key"],edit.price,connection=None if ledger.postgres else conn)
            return dict(id=preset_id,profiles=self.media_presets(conn),
                        applied_preset_ids=self.applied_media_preset_ids(conn,self.profile(conn)))

    @staticmethod
    def video_preset_referenced(conn,preset_id):
        if conn.execute("""SELECT 1 FROM productions WHERE state!='archived'
            AND json_extract(document,'$.video_configuration.id')=? LIMIT 1""",(preset_id,)).fetchone():
            return True
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='script_dramas'").fetchone():
            return False
        return conn.execute("""SELECT 1 FROM script_dramas WHERE state!='complete'
            AND json_extract(document,'$.video_configuration.id')=? LIMIT 1""",(preset_id,)).fetchone() is not None

    def delete_media_preset(self,preset_id):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row=conn.execute("SELECT kind FROM media_presets WHERE id=?",(preset_id,)).fetchone()
            if not row:
                raise HTTPException(404,"找不到这套模型配置")
            profile=self.profile(conn)
            if row["kind"]=="video":
                storyboard.require(not self.video_preset_referenced(conn,preset_id),"这套配置仍被制作版本使用，暂时无法删除")
            else:
                storyboard.require(preset_id not in self.applied_media_preset_ids(conn,profile),
                                   "这套配置正在全局使用，请先应用另一套配置")
            conn.execute("DELETE FROM media_presets WHERE id=?",(preset_id,))
            return dict(profiles=self.media_presets(conn),applied_preset_ids=self.applied_media_preset_ids(conn,profile))

    def activate_media_preset(self,preset_id):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row=conn.execute("SELECT kind,document,cipher FROM media_presets WHERE id=?",(preset_id,)).fetchone()
            if not row:
                raise HTTPException(404,"找不到这套模型配置")
            storyboard.require(row["cipher"],"请先在配置中填写 API 密钥")
            if row["kind"]!="video":
                fields=json.loads(row["document"])
                current=self.profile(conn)
                _,service=media_presets.snapshot(MediaProfile.model_validate(fields),row["kind"])
                profile=MediaProfile.model_validate({**current.model_dump(),**fields})
                conn.execute("INSERT OR REPLACE INTO media_keys VALUES (?,?)",(service,row["cipher"]))
                conn.execute("INSERT OR REPLACE INTO media_profile VALUES (1,?)",(profile.model_dump_json(),))
            conn.execute("""INSERT INTO media_preset_activations(slot,preset_id) VALUES (?,?)
                         ON CONFLICT(slot) DO UPDATE SET preset_id=excluded.preset_id""",(row["kind"],preset_id))
        return self.service_info()

    def save_keys(self,edit,*,partial=False):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old=self.profile(conn)
            excluded={name+"_key" for name in MEDIA_SERVICES}|{"video_concurrency_edit","video_concurrency_limits"}
            fields=edit.model_dump(exclude=excluded,exclude_unset=partial)
            profile=MediaProfile(**{**old.model_dump(),**fields}) if partial else MediaProfile(**fields)
            if profile.storage_base!=old.storage_base:
                if "storage_addressing_style" not in fields:profile.storage_addressing_style="auto"
                if "storage_region" not in fields:profile.storage_region=""
            profile.video_concurrency_limits=old.video_concurrency_limits
            if requested:=edit.video_concurrency_edit:
                self.write_video_concurrency(conn,requested.limit)
            for name in MEDIA_SERVICES:
                secret=getattr(edit,name+"_key")
                value=secret.get_secret_value().strip() if secret else ""
                if value:
                    if name=="storage" and not profile.storage_ready(value):
                        raise HTTPException(422,"请先填写对象存储的 Endpoint、存储桶名称和 Access Key ID")
                    if not getattr(profile,name+"_base"):raise HTTPException(422,"请先填写该接口的 Base URL，再保存密钥")
                    if not value.isascii() or any(ord(c)<33 or ord(c)>126 for c in value):
                        raise HTTPException(422,"密钥格式不正确")
                    conn.execute("INSERT OR REPLACE INTO media_keys VALUES (?,?)",(name,self.cipher().encrypt(value.encode())))
                elif getattr(old,name+"_base")!=getattr(profile,name+"_base") or (
                    name=="storage" and (old.storage_bucket,old.storage_access_key_id)!=
                    (profile.storage_bucket,profile.storage_access_key_id)):
                    conn.execute("DELETE FROM media_keys WHERE service=?",(name,))
            conn.execute("INSERT OR REPLACE INTO media_profile VALUES (1,?)",(profile.model_dump_json(),))

    @staticmethod
    def read(conn, run_id, project_id):
        row = conn.execute("SELECT document FROM productions WHERE id=? AND project_id=?",
                           (run_id, project_id)).fetchone()
        if not row:
            raise HTTPException(404, "找不到本项目的制作记录")
        return json.loads(row[0])

    def delete_project(self, project_id):
        with self.store.project_activity(project_id, exclusive=True):
            try:
                self.finish_project_cleanup(project_id)
                with self.store.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    runs = conn.execute("SELECT id, state FROM productions WHERE project_id=?", (project_id,)).fetchall()
                    if any(run["state"] in {"queued", "running"} for run in runs):
                        raise HTTPException(409, "该剧有制作任务在排队或运行，请先完成或中止任务再删除")
                    trash = self.store.trash / project_id
                    paths = [self.store.path / "videos" / project_id, self.store.path / "analysis-uploads" / project_id,
                             *(self.root / run["id"] for run in runs)]
                    # Move first so a failed database transaction can restore all original paths.
                    for source in paths:
                        if source.exists():
                            staged = trash / source.relative_to(self.store.path)
                            staged.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                            source.rename(staged)
                    conn.execute("DELETE FROM prior_production_plans WHERE id IN (SELECT id FROM productions WHERE project_id=?)", (project_id,))
                    conn.execute("DELETE FROM productions WHERE project_id=?", (project_id,))
                    conn.execute("DELETE FROM videos WHERE project_id=?", (project_id,))
                    conn.execute("DELETE FROM market_directions WHERE project_id=?", (project_id,))
                    conn.execute("DELETE FROM projects WHERE id=?", (project_id,))
                self.finish_project_cleanup(project_id)
            except (OSError, sqlite3.Error) as exc:
                logging.exception("Deleting project %s failed", project_id)
                try:
                    self.finish_project_cleanup(project_id)
                except (OSError, sqlite3.Error):
                    logging.exception("Cleaning up project %s failed", project_id)
                raise HTTPException(500, "短剧文件或记录清理失败，请重试") from exc

    def finish_project_cleanup(self, project_id):
        trash = self.store.trash / project_id
        if not trash.is_dir():
            return
        with self.store.connect() as conn:
            project_exists = conn.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone()
        if project_exists:
            for staged in trash.glob("*/*"):
                source = self.store.path / staged.relative_to(trash)
                staged.rename(source)
        else:
            uploads = trash / "analysis-uploads" / project_id
            if uploads.is_dir():
                with self.store.connect() as conn:
                    profile = self.profile(conn)
                    secret = self.keys(conn).get("storage")
                if not delete_analysis_videos(profile, secret, uploads):
                    for staged in trash.iterdir():
                        if staged != uploads.parent:
                            shutil.rmtree(staged)
                    return
        shutil.rmtree(trash)

    def media_services(self, profile, keys):
        services=MediaServices(profile,keys)
        services.ledger=self.settings().ledger
        return services

    def video_services(self, profile, keys):
        return self.media_services(profile,keys)

    @staticmethod
    def require_generation_references(run,episodes,*,regenerate=False):
        images=run["board"]["images"]
        for ep in episodes:
            for job in ep.get("jobs",[]):
                if not regenerate and (job.get("done") or job.get("task")):
                    continue
                error=native_av.reference_approval_error(images,native_av.job_assets(run,ep,job))
                storyboard.require(not error,error)

    @staticmethod
    def write(conn, run):
        segment_versions.prune_removed_versions(run)
        conn.execute("UPDATE productions SET state=?, document=? WHERE id=?",
                     (run["state"], json.dumps(run), run["id"]))

    def save(self, run):
        finished=run.pop("_finished_redraw",False)
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            video_work.refresh_shared_state(conn,run)
            queue=run["segment_queue"]
            stopping=bool(conn.execute("SELECT 1 FROM production_stop_requests WHERE run_id=?",(run["id"],)).fetchone())
            if stopping and run["state"]=="cancelled":
                queue.clear()
            if queue and run["state"] in {"storyboard_review","review","final_review","completed"}:
                run.update(segment_mode=True,segment_return_state=run["state"],state="queued",note="正在处理已排队的分段")
            if finished or run.get("image_redraw") or run.get("asset_image_batch"):
                # UI requests can append while the worker is waiting for the image provider.
                row=conn.execute("SELECT json_extract(document,'$.redraw_queue') FROM productions WHERE id=?",
                                 (run["id"],)).fetchone()
                queue=json.loads(row[0]) if row and row[0] else []
                if finished and queue:
                    if stopping:
                        for candidate in queue:
                            run["board"]["images"][candidate["id"]]["redraw_status"]={"state":"cancelled"}
                        queue.clear()
                    else:
                        storyboard.start_redraw(run,queue.pop(0))
                run["redraw_queue"]=queue
            self.write(conn, run)
            if run["state"] not in {"queued","running"}:
                conn.execute("DELETE FROM production_stop_requests WHERE run_id=?",(run["id"],))

    def check_stop(self, run_id):
        with self.store.connect() as conn:
            if conn.execute("SELECT 1 FROM production_stop_requests WHERE run_id=?",(run_id,)).fetchone():
                raise ProductionStopped

    def stop(self, project_id, run_id):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run=self.read(conn,run_id,project_id)
            if run["state"]!="cancelled":
                storyboard.require(run.get("pipeline")=="native_av" and run["state"] in {"queued","running"},
                                   "当前任务已结束，无需中止")
                conn.execute("INSERT OR IGNORE INTO production_stop_requests VALUES (?)",(run_id,))
                return self.public(run,stop_requested=True,connection=conn)
            if not video_work.manual(run):
                return self.public(run,connection=conn)
        stop_failed=video_work.cancel_manual_provider_tasks(self,run)
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current=self.read(conn,run_id,project_id)
            if current["state"]=="cancelled" and video_work.manual(current):
                video_work.abandon_manual(current,stop_failed)
                self.write(conn,current)
            return self.public(current,connection=conn)

    def start(self, project_id, commission=None):
        commission=commission or director.Commission()
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project = self.store.require_project(conn, project_id)
            episodes = [dict(row) for row in conn.execute(
                "SELECT id, position, filename, extension FROM videos WHERE project_id=? ORDER BY position",
                (project_id,))]
            if not episodes or not project["country"] or not project["locale"]:
                raise HTTPException(409, "请先上传分集并保存目标版本")
            direction = ArtDirection.model_validate(project["market_directions"].get(
                f"{project['country']}/{project['locale']}", {})).model_dump()
            signature = self.signature(project["country"],project["locale"],direction,episodes)
            old = conn.execute("SELECT document FROM productions WHERE project_id=? AND signature=?",
                               (project_id, signature)).fetchone()
            if old:
                run=json.loads(old[0])
                if not (commission and run["state"]=="design" and not run.get("agent")
                        and run.get("board",{}).get("shared") and not run["board"]["images"]):
                    return self.public(run)
                run.update(state="queued",agent=director.new_commission(commission.vision,commission.brief,commission.max_attempts,
                    auto_character_review=commission.auto_character_review.model_dump(),
                    asset_merge_request_limit=commission.asset_merge_request_limit))
                run["board"]["revision"]+=1
                self.write(conn,run)
            else:
                default_video=self.default_video_preset(conn)
                family=default_video["family"] if default_video else self.profile(conn).video_family
                run = dict(pipeline="native_av",video_family=family,id=str(uuid4()), project_id=project_id, title=project["title"],
                           country=project["country"], locale=project["locale"], state="queued",
                           art_direction=direction, board={"revision":0,"released":False,"images":{},"shared":True},
                           episodes=[{**ep, "stage": "queued"} for ep in episodes])
                if default_video:
                    run["video_configuration"]=dict(id=default_video["id"])
                if commission:
                    run["agent"]=director.new_commission(commission.vision,commission.brief,commission.max_attempts,
                        auto_character_review=commission.auto_character_review.model_dump(),
                        asset_merge_request_limit=commission.asset_merge_request_limit)
                conn.execute("INSERT INTO productions VALUES (?, ?, ?, ?, ?)",
                             (run["id"], project_id, signature, "queued", json.dumps(run)))
        self.launch(run["id"], project_id)
        return self.public(run)

    def resume(self, project_id, run_id, options):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = self.read(conn, run_id, project_id)
            if run.get("pipeline")!="native_av":raise HTTPException(409,"此版本已归档")
            if run["state"] in {"queued", "running", "completed"}:
                return self.public(run)
            if run["state"]=="storyboard_review":
                raise HTTPException(409,"请先审阅分镜并确认生成视频")
            if run["state"] in {"review","design","final_review"}:
                raise HTTPException(409, "请先完成分镜一致性复核")
            if run["state"] == "unsupported":
                raise HTTPException(409, "请保存支持配音的目标语言，然后开始新版本")
            if run["state"]=="cancelled" and video_work.manual(run):
                raise HTTPException(409,"本批分段生成已中止，请重新发起生成。")
            if video_work.manual(run):
                video_work.resume_manual(run)
            elif video_work.bulk(run):
                scope=run.get("video_episode_id")
                pending=[ep for ep in run["episodes"] if ep["stage"] not in {"completed","review"}
                         and (not scope or ep["id"]==scope)]
                self.require_generation_references(run,pending)
            run.update(state="queued", note="", missing=[])
            self.write(conn, run)
        self.launch(run_id, project_id)
        return self.public(run)

    @staticmethod
    def recover_uncertain(run):
        """Close submissions left in the old reconciliation state without resending them."""
        video_error="上次视频生成请求未完成。可以重新生成。"
        image_error="上次图片生成请求未完成。可以重新生成。"
        run.update(state="failed",note="上次生成请求未完成。可以重新生成。",missing=[])
        interrupted_jobs=set()
        for ep in run["episodes"]:
            for job in ep.get("jobs",[]):
                if job.pop("submitting",None) and not job.get("task"):
                    job.update(generation_phase=None,segment_error=video_error)
                    interrupted_jobs.add((ep["id"],job["start"]))
            for clip in ep.get("clips",[]):
                clip.pop("submitting",None)
                for part in clip.get("parts",[]):
                    part.pop("submitting",None)
        for item in (run.get("board") or {}).get("images",{}).values():
            if item.pop("submitting",None):
                item["redraw_error"]=image_error

        if redraw:=run.get("image_redraw"):
            pending=[]
            for item in storyboard.redraw_items(run):
                interrupted=item.pop("submitting",None)
                if item.pop("_image_uncertain",False) or interrupted:
                    storyboard.finish_redraw_item(run,item,image_error)
                else:
                    pending.append(item)
            if pending:
                redraw["item"],*redraw["workers"]=pending
                run["state"]="queued"
            else:
                run.pop("image_redraw")
                run.update(state=redraw["state"],note=redraw["note"],missing=redraw["missing"])
                if run.get("redraw_queue"):
                    storyboard.start_redraw(run,run["redraw_queue"].pop(0))
            return

        if video_work.manual(run):
            active=video_work.requests(run)
            for req in active[:]:
                if req.get("status")!="uncertain" and (req["episode"],req["start"]) not in interrupted_jobs:
                    continue
                _,_,job=segment_versions.locate(run,req["episode"],req["start"])
                job["segment_error"]=video_error
                if job.get("task"):
                    req["status"]="failed"
                else:
                    active.remove(req)
            run["segment_workers"]=active
            run.pop("segment_request",None)
            if run.get("segment_queue") or any(req.get("status","waiting")=="waiting" for req in active):
                run["state"]="queued"
            elif not active:
                video_work.finish_manual(run)

    def recover(self):
        for trash in self.store.trash.glob("*"):
            try:
                with self.store.project_activity(trash.name, exclusive=True):
                    self.finish_project_cleanup(trash.name)
            except HTTPException:
                continue
            except (OSError, sqlite3.Error):
                logging.exception("Recovering project deletion %s failed", trash.name)
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for row in conn.execute("SELECT document FROM productions WHERE state='uncertain'").fetchall():
                run=json.loads(row[0])
                self.recover_uncertain(run)
                self.write(conn,run)
                conn.execute("DELETE FROM production_stop_requests WHERE run_id=?",(run["id"],))
            rows = conn.execute("SELECT id, project_id FROM productions WHERE state IN ('running','queued')").fetchall()
        for row in rows:
            self.launch(*row)

    def launch(self, run_id, project_id):
        with self.lock:
            if run_id in self.active:
                return
            self.active.add(run_id)
        Thread(target=self.work, args=(run_id, project_id), daemon=True).start()

    def work(self, run_id, project_id):
        directory = self.root / run_id
        owned = False
        try:
            with self.store.project_activity(project_id, wait=True):
                with self.store.connect() as conn:
                    if not conn.execute("SELECT 1 FROM productions WHERE id=?", (run_id,)).fetchone():
                        return
                directory.mkdir(exist_ok=True)
                with (directory / "worker.lock").open("a") as handle:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return
                    owned = True
                    while True:
                        with self.store.connect() as conn:
                            run = self.read(conn, run_id, project_id)
                        if run["state"] not in {"queued", "running"}:
                            break
                        token=run_scope.set(run_id)
                        project_token=project_scope.set((project_id,run.get("title")))
                        guard=run_guard.set(lambda:self.check_stop(run_id))
                        try:
                            video_batch=video_work.manual(run) or video_work.bulk(run)
                            with nullcontext() if video_batch else self.capacity:
                                self.execute(run,directory)
                        finally:
                            run_guard.reset(guard)
                            project_scope.reset(project_token)
                            run_scope.reset(token)
        finally:
            with self.lock:
                self.active.discard(run_id)
            # A resume can arrive just before the previous thread releases its slot.
            with self.store.connect() as conn:
                row = conn.execute("SELECT state FROM productions WHERE id=?", (run_id,)).fetchone()
            if owned and row and row[0] == "queued":
                self.launch(run_id, project_id)

    @staticmethod
    def finish_evidence_reparse(run,error=None):
        task=run.pop("evidence_reparse")
        agent=run["agent"]
        finished_at=datetime.now(timezone.utc).isoformat()
        if task.get("mode")=="background":
            run["background_error"]=error
            director.record(agent,"剧情背景补析中断" if error else "已从分集解析记录汇总剧情背景。")
        elif task.get("mode")=="episodes":
            positions=task["positions"]
            titles=[ep["position"] for ep in run["episodes"] if ep["id"] in positions]
            completed=sum(positions[ep["id"]]>=len(ep["clips"]) for ep in run["episodes"] if ep["id"] in positions)
            run["episode_reparse_result"]=dict(episodes=titles,completed=completed,added=task["added"],
                appearances=task["appearances"],error=error,finished_at=finished_at,
                interrupted_episode=task.get("current_episode") if error else None,
                failure_location=(run.get("model_failure") or {}).get("location") if error else None)
            director.record(agent,f"分集重新解析{'中断' if error else '完成'}，已新增 {task['added']} 项资产。")
        else:
            located=sum(bool(a.get("resolved")) for a in agent["video_candidates"] if a["candidate"] in task["candidates"])
            total=len(task["candidates"])
            run["evidence_reparse_result"]=dict(located=located,total=total,error=error,finished_at=finished_at)
            director.record(agent,f"待定位资产重新解析{'中断' if error else '完成'}，已定位 {located} / {total} 项。")
        run.update(task["previous"])
        run["board"]["revision"]+=1

    @staticmethod
    def finish_character_recheck(run,proposal=None,error=None):
        task=run.pop("character_recheck")
        run.update(task["previous"])
        run["board"]["revision"]+=1
        result={key:value for key,value in (proposal or {}).items() if key!="evidence_hash"}
        run["character_recheck_result"]=dict(result,source=task["source"],target=task["target"],
            revision=run["board"]["revision"],error=error)

    def finish_character_automation(self,run):
        native_av.refresh_jobs(run)
        run.pop("character_auto_pending",None)
        run["board"]["revision"]+=1
        run.update(state="design",note="角色复核已返回资产计划。",missing=[])
        self.save(run)

    def execute(self, run, directory):
        run.update(state="running", note="", missing=[])
        run.pop("model_failure",None)
        run.pop("video_preparing_references",None)
        try:
            if video_work.manual(run):
                video_work.render_requests(self,run,directory)
                return
            check_run_active()
            self.save(run)
            if run.get("pipeline")!="native_av":raise ServiceFailure("此任务已归档")
            if task:=run.get("character_recheck"):
                proposal=character_recheck.propose(run,directory,self.model_config("assets"),director.ask,
                                                  task["source"],task["target"])
                check_run_active()
                self.finish_character_recheck(run,proposal)
                self.save(run)
                return
            if run.get("character_auto_pending"):
                character_recheck.run_automatic(run,directory,lambda:self.model_config("assets"),director.ask,self.save)
                self.finish_character_automation(run)
                return
            if run.get("evidence_reparse"):
                from . import episode_rescan, pending_scan
                if run["evidence_reparse"].get("mode")=="background":
                    story_context.backfill(self,run,self.model_config("assets"),director.ask)
                    check_run_active()
                    self.finish_evidence_reparse(run)
                    self.save(run)
                    return
                worker=episode_rescan if run["evidence_reparse"].get("mode")=="episodes" else pending_scan
                worker.reparse(self,run,directory,self.model_config("assets"),director.ask)
                check_run_active()
                self.finish_evidence_reparse(run)
                self.save(run)
                return
            with self.store.connect() as conn:
                conn.execute("BEGIN")
                current=self.profile(conn)
                keys=self.keys(conn,("ark","openai","speech","storage"))
                profile=self.video_profile_for(conn,run,current)
                video_keys=self.video_keys_for(conn,run,profile,keys) if run.get("video_confirmed") else keys
            if naming:=run.get("character_names_pending"):
                changed=native_av.localize_prepared_dialogue(self,run,directory,self.model_config(),director.ask,
                    gateway=profile.uses_seedance_asset_library())
                run.update(naming)
                run["character_names_applied"]=True
                run.pop("character_names_pending",None)
                director.record(run["agent"],f"已统一本地化人名，更新 {changed} 句台词并复核时长。")
                self.save(run)
                return
            if run.get("image_redraw"):
                key="ark" if profile.image_provider=="seedream" else "openai"
                if not keys.get(key) or not profile.image_model():
                    raise native_av.MissingServices("image")
                with ImageWork(self,run,directory,self.media_services(profile,keys)) as images:
                    images.render_redraws()
                return
            board=run["board"]
            if run["agent"]["phase"]=="planning" and self.settings().public_llm() is None:
                run.update(state="needs_model",note="已保存制作委托，连接视觉模型后可继续解析。")
                self.save(run)
                return
            for episode in run["episodes"]:
                check_run_active()
                if "clips" in episode:continue
                episode["stage"]="preparing"
                self.save(run)
                folder=directory/episode["id"]
                folder.mkdir(exist_ok=True)
                source=self.store.path/"videos"/run["project_id"]/(episode["id"]+episode["extension"])
                episode.update(media.prepare(source,folder),stage="prepared")
                for i,c in enumerate(episode["clips"]):
                    media.save_reference(folder/"source.mp4",folder/f"source-{i}.jpg",c["frames"],
                                         (c["start"]+c["frames"]//2)/media.FPS)
                self.save(run)
            if not board["released"]:
                if run["agent"]["phase"]=="planning":
                    director.plan(self,run,directory)
                    character_recheck.run_automatic(run,directory,lambda:self.model_config("assets"),director.ask,self.save)
                    if run["agent"].get("inventory_strategy")=="independent":
                        if run["agent"].get("look_recheck"):
                            asset_merge.investigate_pending(self,run,directory,self.model_config("assets"),director.ask)
                        asset_merge.retain_unconfirmed(self,run)
                    native_av.refresh_jobs(run)
                    run["agent"]["phase"]="plan"
                pending=[item for item in board["images"].values() if item["status"]=="pending"]
                if "redraw_batch_ids" in run:
                    selected=set(run["redraw_batch_ids"])
                    pending=[item for item in pending if item["id"] in selected]
                if pending:
                    run.pop("image_failure",None)
                    image_profile,service=media_presets.snapshot(current,"image")
                    if not keys.get(service) or not current.image_model():raise native_av.MissingServices("image")
                    run["image_profile"]=image_profile
                    run["asset_image_batch"]=True
                    self.save(run)
                    with ImageWork(self,run,directory,self.media_services(current,keys)) as images:
                        images.render_pending(pending)
                    check_run_active()
                run.pop("redraw_batch_ids",None)
                run["state"]="design"
                if run.pop("asset_image_batch",False):
                    run["_finished_redraw"]=True
                self.save(run)
                return
            if run.get("dialogue_plan_pending"):
                native_av.prepare_dialogue(self,run,directory,self.media_services(profile,keys),self.model_config(),director.ask)
                native_av.refresh_jobs(run)
                run.pop("dialogue_plan_pending")
                self.save(run)
            if not run.get("video_confirmed"):
                character_names.prepare(self,run,self.model_config(),director.ask)
                if all(not ep["audio"] for ep in run["episodes"]):
                    run["character_names_applied"]=True
                config=self.model_config("storyboard")
                sample_fps=self.store.get(run["project_id"])["storyboard_sample_fps"]
                source_shots.prepare(self,run,directory,config,director.ask,sample_fps=sample_fps)
                if production_restart.has_video_results(run):
                    native_av.refresh_jobs(run,{ep["id"] for ep in run["episodes"] if not ep.get("jobs")})
                elif any(
                    "confirmed_asset_ids" in clip for ep in run["episodes"] for clip in ep["clips"]
                ):
                    native_av.refresh_jobs(run)
                def analyze_segment(ep,job,i,cues):
                    native_av.analyze_h3_segment(run,ep,directory/ep["id"],job,i,cues,config,director.ask,
                                                 sample_fps=sample_fps,self_hosted=profile.video_protocol()=="h3-comfyui")
                native_av.prepare_storyboard(run,directory,gateway=profile.uses_seedance_asset_library(),
                                             analyze_segment=analyze_segment if run["video_family"]=="minimax-h3" else None)
                self.save(run)
                return
            profile=profile.for_video_task(run.get("video_profile"))
            if not video_keys.get(profile.video_service()) or not profile.video_url() or not profile.video_model():
                raise native_av.MissingServices("video")
            run["video_profile"]=profile.video_snapshot()
            self.save(run)
            episode_id=run.get("video_episode_id")
            scope=[ep for ep in run["episodes"] if not episode_id or ep["id"]==episode_id]
            services=self.video_services(profile,video_keys)
            video_work.render_scope(self,run,directory,scope,services)
            for ep in scope:
                check_run_active()
                if ep["stage"]=="review" and self.assembled_episode(run,ep):
                    ep["stage"]="completed"
                elif ep["stage"]!="completed":
                    native_av.render(self,run,ep,directory/ep["id"],services)
            self.finish_episode_generation(run,scope[0] if episode_id else None)
        except ProductionStopped:
            if run.get("character_recheck"):
                self.finish_character_recheck(run,error="角色归属复核已中止，可以重试。")
                self.save(run)
                return
            auto_review=(run.get("agent") or {}).get("character_auto_result")
            if auto_review and auto_review["status"]=="running":
                auto_review.update(status="interrupted",error="自动角色复核已中止，已完成的归集和尝试次数已保存。")
                auto_review.pop("current",None)
            if run.get("character_auto_pending"):
                self.finish_character_automation(run)
                return
            if run.get("evidence_reparse"):
                self.finish_evidence_reparse(run,error="已中止重新解析。")
            if run.get("image_redraw"):
                storyboard.finish_redraw(run,error="本次重新转绘已中止。",cancelled=True)
            run.update(state="cancelled",note="制作已中止，已保存的进度可以继续。",missing=[])
        except native_av.MissingServices as exc:
            run.update(state="needs_services",missing=exc.names,note=str(exc))
        except SubmissionFailure as exc:
            run.update(state="failed",note=str(exc))
            if run.pop("asset_image_batch",False):
                run["_finished_redraw"]=True
        except ModelFailure as exc:
            run.update(state="failed",note=str(exc),model_failure=exc.diagnostic)
        except ImageRejected as exc:
            if run.get("image_redraw"):
                storyboard.finish_redraw(run,error=str(exc),failure=exc.diagnostic)
            else:
                run.update(state="failed",note=str(exc),image_failure=exc.diagnostic)
        except (ServiceFailure, ValueError) as exc:
            run.update(state="failed", note=str(exc) if isinstance(exc, ServiceFailure) or
                       type(exc) is ValueError and str(exc) in media.PUBLIC_ERRORS else "供应商返回的数据无法读取，请重试。")
        except (OSError, subprocess.SubprocessError, httpx.HTTPError) as exc:
            message = ("网络连接中断，继续制作会从已保存的任务恢复。" if isinstance(exc, httpx.HTTPError)
                       else "本机视频读写或编码失败，请检查素材和可用磁盘空间后重试。")
            run.update(state="failed", note=message)
        except Exception:
            logging.exception("Production %s interrupted", run["id"])
            run.update(state="failed", note="制作中断，已保存进度，可从此处重试。")
        if run.get("image_redraw"):
            storyboard.finish_redraw(run, error=run["note"])
        if run.get("evidence_reparse"):
            self.finish_evidence_reparse(run,error=run["note"])
        if run.get("character_recheck"):
            self.finish_character_recheck(run,error=run["note"])
        self.save(run)

    def submit_once(self, run, clip, field, submit, *, save=None):
        save=save or self.save
        check_run_active()
        clip["submitting"] = field
        save(run)
        try:
            clip[field] = submit()
        except (ServiceFailure, ProductionStopped):
            raise
        except httpx.TimeoutException as exc:
            stage="图片" if field=="image_task" else "视频"
            raise SubmissionFailure(f"{stage}生成请求超时。可以重新生成。") from exc
        except httpx.HTTPError as exc:
            raise SubmissionFailure("生成请求的网络连接中断。可以重新生成。") from exc
        except (ValueError, KeyError, TypeError) as exc:
            raise SubmissionFailure("生成服务返回的提交结果无法读取。可以重新生成。") from exc
        finally:
            clip.pop("submitting")
            save(run)

    def assembled_episode(self,run,episode):
        return (episode.get("generation") and episode.get("jobs") and
                all(job.get("done") for job in episode["jobs"]) and
                (self.root/run["id"]/episode["id"]/"final.mp4").is_file())

    def finish_saved_deliveries(self,run):
        if run["state"] not in {"review","final_review","storyboard_review","cancelled"} or video_work.manual(run):
            return False
        finished=[]
        for episode in run["episodes"]:
            if episode["stage"]=="review" and self.assembled_episode(run,episode):
                episode["stage"]="completed"
                finished.append(episode)
        scope=run.get("video_episode_id")
        completed_scope=(any(ep["id"]==scope for ep in finished) if scope
                         else all(ep["stage"]=="completed" for ep in run["episodes"]))
        if run["state"]=="final_review" or finished and (run["state"]!="cancelled" or completed_scope):
            self.finish_episode_generation(run,next((ep for ep in finished if ep["id"]==scope),None))
        return bool(finished) or run["state"]=="completed"

    @staticmethod
    def finish_episode_generation(run,episode=None):
        run.pop("video_episode_id",None)
        run.pop("video_rework_budget",None)
        complete=all(ep["stage"]=="completed" for ep in run["episodes"])
        note="整剧已完成。" if complete else f"第 {episode['position']} 集已完成。" if episode else "成片已保存，可继续生成剩余分集。"
        run.update(state="completed" if complete else "storyboard_review",video_confirmed=False,note=note)
        if complete and run.get("agent"):
            run["agent"]["phase"]="completed"

    def review(self, pid, rid, eid, index, decision):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = self.read(conn, rid, pid)
            ep = next((e for e in run["episodes"] if e["id"] == eid), None)
            if not ep or not 0 <= index < len(ep.get("clips", [])):
                raise HTTPException(404, "找不到该片段")
            final_fix=(segment_versions.can_manage_versions(run) and ep["stage"]=="completed" and decision.decision=="rework")
            if ((not final_fix and (run["state"] != "review" or ep["stage"] != "review"))
                    or ep["generation"] != str(decision.generation)):
                raise HTTPException(409, "审核版本已变更，请刷新")
            clip = ep["clips"][index]
            if clip.get("approval") and not final_fix:
                raise HTTPException(409, "此片段已核准")
            folder = self.root / rid / eid
            if decision.decision == "rework":
                ref = decision.reference
                clip.pop("reference_request", None)
                clip.pop("guide_task", None)
                if ref:
                    origin = next((e for e in run["episodes"] if e["id"] == str(ref.episode_id)), None)
                    if not origin or ref.shot >= len(origin.get("clips", [])):
                        raise HTTPException(422, "找不到定稿片段")
                    source = origin["clips"][ref.shot]
                    if (ref.name not in (source.get("approval") or {}).get(ref.kind, [])
                            or not source["start"] <= ref.time * media.FPS < source["start"] + source["frames"]):
                        raise HTTPException(409, "请选择已核准资产所在片段内的参考帧")
                    token = str(uuid4())
                    media.save_reference(folder.parent / origin["id"] / "final.mp4",
                                         folder / (token + ".jpg"), 1, segment_versions.source_time_in_output(run,origin,ref.time))
                    clip["reference_request"] = {"id":token,"label":ref.kind + " " + ref.name}
                run["agent"]["phase"]="production"
                if ref:clip["repair_reference"]=clip.pop("reference_request")
                director.rework_shot(ep,index,decision.correction)
                run.update(state="queued",video_confirmed=True,video_episode_id=eid)
            else:
                clip["approval"] = decision.assets.model_dump()
                if all(c.get("approval") for c in ep["clips"]):
                    # Only approved episodes contribute visual anchors for later episodes.
                    for n, accepted in enumerate(ep["clips"]):
                        if digest := accepted.get("frame_digest"):
                            dest = folder.parent / "references" / (digest + ".jpg")
                            if not dest.exists():
                                media.save_reference(folder / f"out-{n}.mp4", dest, accepted["frames"])
                    ep["stage"] = "completed"
                    if run.get("video_episode_id"):
                        self.finish_episode_generation(run,ep)
                    else:
                        run["state"] = ("completed" if all(e["stage"] == "completed" for e in run["episodes"])
                                        else "queued")
            self.write(conn, run)
        if run["state"] == "queued":
            self.launch(rid, pid)
        return self.public(run)

    @staticmethod
    def inventory_preview(run):
        agent=run.get("agent") or {}
        provisional=agent.get("inventory_stage")=="episodes"
        inventories=([ep.get("scan_inventory",{}) for ep in run["episodes"]] if provisional else [agent])
        previews=[]
        unlocated={}
        video_candidates={}
        known=set()
        for inv in inventories:
            sightings=director.visual_inventory.appearance_index(inv)
            for asset in inv.get("assets",[]):
                asset_sightings=sightings.get(asset["candidate"],[])
                known.update((a["episode"],asset["kind"],asset["name"]) for a in asset_sightings)
                if provisional:
                    previews.append(dict(asset,sightings=asset_sightings))
            for case in inv.get("issues",[]):
                if case.get("type")=="missing_box" and not case.get("resolved"):
                    key=(case["episode"],case["asset_kind"],case["asset_name"])
                    unlocated[key]=dict(candidate="/".join(key),episode=case["episode"],index=case["index"],
                                        sample=case["sample"],kind=case["asset_kind"],name=case["asset_name"])
            for item in inv.get("video_candidates",[]):
                if item.get("resolved"):
                    continue
                video_candidates[item["candidate"]]=item
        return previews,[item for key,item in unlocated.items() if key not in known]+list(video_candidates.values())


    @staticmethod
    def image_failure(run):
        if run["state"]!="failed":
            return None
        if run.get("image_failure"):
            return run["image_failure"]
        rejected=re.match(r"^(gpt-image|seedream) 拒绝请求（HTTP (\d{3})）",run.get("note") or "")
        if rejected:
            provider,status=rejected.groups()
            profile=run.get("image_profile") or {}
            item=next((i for i in (run.get("board") or {}).get("images",{}).values() if i["status"]=="pending"),{})
            return dict(provider=provider,http_status=int(status),legacy=True,asset_id=item.get("id"),
                asset_name=item.get("name"),model=profile.get("gpt_image_model" if provider=="gpt-image" else "seedream_model"))
        return None

    def public(self,run,*,stop_requested=False,connection=None,video_models=None):
        result = {k: run.get(k) for k in ("id", "country", "locale", "state", "note", "missing", "art_direction","video_family","pipeline",
                                         "video_episode_id","video_confirmed")}
        result["redraw_batch_ids"]=run.get("redraw_batch_ids",[])
        result["can_manage_video_versions"]=not stop_requested and segment_versions.can_manage_versions(run)
        saved_names=run.get("character_names",{})
        result["character_names"]={role["candidate"]:saved_names[role["candidate"]]["name"]
                                   for role in character_names.roles(run) if role["candidate"] in saved_names}
        result["character_names_pending"]=bool(run.get("character_names_pending"))
        result["can_localize_character_names"]=not stop_requested and can_localize_character_names(run)
        if run.get("pipeline")=="native_av":
            board=run["board"]
            idle=production_restart.idle(run) and not stop_requested
            result["restart_options"]=dict(
                inventory=bool(idle and run.get("agent") and any(ep.get("clips") for ep in run["episodes"])),
                storyboard=bool(idle and board.get("released")),
                prepare_storyboard=bool(idle and board.get("released") and not video_work.manual(run)
                                        and self.storyboard_needs_preparation(run)),
                redraw=bool(idle and board.get("images") and not video_work.manual(run)),
                reset_inventory=bool(board.get("images") or production_restart.has_storyboards(run)),
                reset_redraw=production_restart.has_storyboards(run),
                reusable_scans=sorted(production_restart.reusable_scans(run)),
            )
        result["redraw_waiting_ids"]=run.get("redraw_waiting_ids",[])
        result["dialogue_plan_pending"]=bool(run.get("dialogue_plan_pending"))
        segment_fields=("episode","start","id")
        result["video_generation_active"]=video_work.generation_active(run)
        result["can_delete_unselected_video_versions"]=(run.get("pipeline")=="native_av" and not stop_requested
                                                        and result["video_generation_active"])
        result["video_preparing_references"]=run.get("video_preparing_references") if result["video_generation_active"] else None
        result["segment_mode"]=video_work.manual(run)
        result["segment_requests"]=[{**{k:req[k] for k in segment_fields},"status":req.get("status","waiting")}
                                    for req in video_work.requests(run)]
        result["segment_request"]=next(iter(result["segment_requests"]),None)
        result["segment_queue"]=[{k:req[k] for k in segment_fields} for req in run.get("segment_queue",[])]
        if run.get("pipeline")=="native_av":
            with (self.store.connect() if connection is None else nullcontext(connection)) as conn:
                video=self.video_profile_for(conn,run)
                if video_models is None:video_models=self.configured_video_models(conn)
            result["resolution_options"]=video.resolution_options()
            result["generation_resolution"]=video.generation_resolution
            selected=(run.get("video_configuration") or {}).get("id")
            chosen=next((option for option in video_models if option["value"]==selected
                and option["family"]==run["video_family"]),None)
            result["video_model_selection"]=chosen["value"] if chosen else None
            result["video_model_label"]=chosen["label"] if chosen else video.video_model()
        result["video_models"]=video_models or []
        result["can_recover_video_model"]=can_recover_video_model(run)
        result["storyboard_current"]=run.get("storyboard_format")==native_av.STORYBOARD_FORMAT
        result["source_shots_read"]=sum(bool(c.get("source_reading")) for ep in run["episodes"] for c in ep.get("clips",[]))
        result["dialogue_ready"]=all(ep.get("audio") is False or "lines" in ep for ep in run["episodes"])
        result["stop_requested"]=stop_requested
        result["image_failure"]=Production.image_failure(run)
        if run["state"]=="failed":
            if run.get("model_failure"):
                result["model_failure"]=run["model_failure"]
            elif run.get("note")=="视觉模型未完成分析，请检查模型连接与图像输入支持后继续。":
                failure=dict(title="历史视觉请求失败",detail="旧版本未保存接口错误明细。",
                             hint="可以先测试视觉连接，或继续制作以从已保存的位置重试。")
                agent=run.get("agent") or {}
                if agent.get("phase")=="planning" and not agent.get("inventory_complete") and agent.get("sample_count"):
                    processed=agent["processed"]
                    verify=processed>=agent["first_count"]
                    start=processed-agent["first_count"] if verify else processed
                    inventory=director.visual_inventory
                    batch=inventory.schedule(run,verify=verify)[start:start+inventory.BATCH_SIZE]
                    if batch:
                        failure.update(stage="全剧资产解析",location=inventory.batch_location(run,batch,processed,verify))
                result["model_failure"]=failure
        result["board"] = storyboard.public(run.get("board"))
        redraw_items=storyboard.redraw_items(run)
        images=(run.get("board") or {}).get("images",{})
        image_items=[*redraw_items,*images.values()]
        result["asset_image_batch"]=bool(run.get("asset_image_batch") and run["state"] in {"queued","running"})
        result["active_redraw_ids"]=[item["id"] for item in redraw_items]
        if run["state"]=="running":
            generating=[item["id"] for item in image_items if item.get("submitting")=="image_task"]
            result["generating_asset_ids"]=list(dict.fromkeys(generating))
            result["generating_asset_id"]=next(iter(generating),None)
        if redraw := run.get("image_redraw"):
            result["redrawing_image"]=redraw["item"]["id"]
        result["queued_redraw_ids"]=[item["id"] for item in run.get("redraw_queue",[])]
        result["image_redraw_status"]=storyboard.redraw_status(run,stop_requested=stop_requested)
        reparse=run.get("evidence_reparse") or {}
        result["reparsing_episodes"]=reparse.get("mode")=="episodes"
        result["story_summary"]=story_context.summary(run["episodes"])
        result["background_episodes"]=sum(bool(e.get("story_segments")) for e in run["episodes"])
        result["analyzing_background"]=reparse.get("mode")=="background"
        result["background_error"]=run.get("background_error")
        result["reparsing_evidence"]=bool(reparse) and not result["reparsing_episodes"] and not result["analyzing_background"]
        result["evidence_reparse_result"]=run.get("evidence_reparse_result")
        result["episode_reparse_result"]=run.get("episode_reparse_result")
        result["character_rechecking"]=bool(run.get("character_recheck"))
        auto_report=(run.get("agent") or {}).get("character_auto_result") or {}
        result["character_auto_reviewing"]=run["state"] in {"queued","running"} and bool(
            run.get("character_auto_pending") or auto_report.get("status")=="running")
        review=run.get("character_recheck_result")
        if review and review.get("revision")== (run.get("board") or {}).get("revision"):
            result["character_recheck_result"]=dict(review,moves=[
                {**{k:v for k,v in move.items() if k!="rows"},"count":len(move["rows"])}
                for move in review.get("moves",[])])
        agent=run.get("agent")
        result["agent"]=None
        if agent:
            result["agent"]={k:v for k,v in agent.items() if k not in {"decisions","appearances","assets","staging","verification_frames","asset_merge_order","asset_aliases","look_recheck","video_candidates","character_auto_result"}}
            result["agent"]["asset_merge_request_limit"]=asset_merge.review_request_limit(agent)
            if auto_report:
                result["agent"]["auto_character_summary"]={k:v for k,v in auto_report.items() if k!="cases"}
            result["agent"]["can_edit_characters"]=bool(character_review.can_edit(run))
            if result["agent"]["can_edit_characters"]:
                pairs=character_review.review_pairs(run)
                for pair in pairs:
                    history=auto_report.get("cases",{}).get(character_recheck.pair_key(pair["source"],pair["target"]),[])
                    if history:
                        pair.update(attempts=len(history),last_reason=history[-1].get("reason"))
                result["agent"]["character_review_pairs"]=pairs
            if agent.get("inventory_strategy")=="independent":
                from .asset_merge import case_targets
                result["agent"]["merged_assets"]=len(agent.get("asset_aliases",{}))
                result["agent"]["merge_total"]=len(agent.get("asset_merge_order",[]))
            issues=[]
            for case in agent.get("issues",[]):
                requires_review=director.evidence_requires_review(agent,case)
                case=dict(case,requires_review=requires_review)
                if agent.get("inventory_strategy")=="independent" and case.get("type")=="asset_merge" and requires_review:
                    source,targets=case_targets(agent,case)
                    case.update(asset=source,candidates=targets)
                issues.append(case)
            result["agent"]["issues"]=issues
            sightings=director.visual_inventory.appearance_index(agent)
            result["agent"]["assets"]=[dict(a,sightings=sightings.get(a["candidate"],[])) for a in agent["assets"]]
        result["agent_preview"],result["pending_asset_evidence"]=Production.inventory_preview(run)
        result["episodes"] = []
        gateway=bool(run.get("pipeline")=="native_av" and video.uses_seedance_asset_library())
        for ep in run["episodes"]:
            item = {k: ep.get(k) for k in ("id", "position", "filename", "stage", "audio", "generation",
                                          "scanned_shots", "scan_complete", "width", "height")}
            dialogue=native_av.dialogue_by_job(ep,include_source=True,locale=run.get("locale"),
                                               family=run.get("video_family")) if ep.get("jobs") else []
            details=(native_av.dialogue_issue_details(ep,dialogue)
                     if ep.get("jobs") and run["state"] in {"storyboard_review","review","cancelled","final_review","completed"} else [])
            item["dialogue_issue_details"]=details
            item["dialogue_issues"]=[issue["message"] for issue in details]
            item["source_shots_read"]=sum(bool(c.get("source_reading")) for c in ep.get("clips",[]))
            images=(run.get("board") or {}).get("images",{})
            requested={(req["episode"],req["start"]):req.get("status","waiting") for req in video_work.requests(run)}
            queued={(req["episode"],req["start"]) for req in run.get("segment_queue",[])}
            def video_status(job):
                key=(ep["id"],job["start"])
                if key in requested:
                    return requested[key]
                if key in queued:
                    return "waiting"
                if video_work.bulk_includes(run,ep,job):
                    return job.get("generation_phase") or "waiting"
                return None
            def shot_details(job,lines):
                slot=native_av.prompt_slot(run["video_family"],job)
                full_timing=job.get("prompt_format")==native_av.VIDEO_PROMPT_FORMAT and slot not in ep.get("prompt_edits",{})
                plan=native_av.output_timing(job,lines,run.get("locale"),full_timing=full_timing)
                shots=source_shots.timeline(ep,plan)
                for shot in shots:
                    index=shot["shot"]-1
                    section_assets=shot.get("section_assets")
                    keys=native_av.job_shot_assets(run,ep,job,index,section_assets)
                    shot["asset_ids"]=[key for key in keys if key in images and images[key].get("name")]
                    shot["assets"]=[native_av.video_asset_name(images[key]) for key in shot["asset_ids"]]
                    source_assets=native_av.shot_asset_ids(ep["clips"][index],job) if section_assets is None else section_assets
                    shot["source_asset_ids"]=[key for key in source_assets
                                              if key in images and images[key].get("name")]
                    slot=native_av.prompt_slot(run["video_family"],job)
                    if str(shot["shot"]-1) in ep.get("shot_reference_edits",{}).get(slot,{}):
                        shot["binding"]="manual"
                return shots
            def references(job,index):
                if not job.get("prompt") or not all(images.get(key,{}).get("status")=="approved"
                                                   for key in native_av.job_assets(run,ep,job)):
                    return []
                try:
                    return native_av.reference_entries(run,ep,self.root/run["id"]/ep["id"],job,index,gateway=gateway)
                except ServiceFailure:
                    return []
            def prompt_view(job,index,lines,entries):
                text=job.get("prompt")
                if not text or run["video_family"]!="minimax-h3":
                    return text
                folder=self.root/run["id"]/ep["id"]
                try:
                    text,_=native_av.job_request(run,ep,folder,job,index,lines,preview=True,gateway=gateway)
                except (ServiceFailure,KeyError,ValueError):
                    return text
                prompt_references=entries
                if not prompt_references:
                    try:
                        prompt_references=native_av.reference_entries(run,ep,folder,job,index,gateway=gateway)
                    except (ServiceFailure,KeyError,ValueError):
                        pass
                return native_av.submission_prompt(run,ep,job,text,prompt_references)

            item["jobs"]=[dict(**{k:j[k] for k in ("start","frames","duration","shots")},prompt=prompt_view(j,i,lines,entries),
                               needs_video_generation=not j.get("done"),video_task_submitted=bool(j.get("task") and not j.get("done")),
                               asset_ids=native_av.job_assets(run,ep,j),reference_images=entries,
                               can_edit_references=bool(not stop_requested and can_edit_segment(run,ep,j)),
                               video_status=video_status(j),
                               video_assets=native_av.video_assets(run,ep,j),
                               prompt_edited=native_av.prompt_slot(run["video_family"],j) in ep.get("prompt_edits",{}),
                               versions=segment_versions.history(run,ep,j),segment_error=j.get("segment_error"),source_shots=shot_details(j,lines),dialogue=lines)
                          for i,(j,lines) in enumerate(zip(ep.get("jobs",[]),dialogue))
                          for entries in [references(j,i)]]
            item["clips"] = [{"start": c["start"] / media.FPS, "end": (c["start"] + c["frames"]) / media.FPS,
                              "video_jobs": sum(j["shots"][0]==n for j in ep.get("jobs",[])),
                              "attempts": c.get("attempts",[]), "audit": c.get("audit"), "keyframe": c.get("keyframe"), "approval": c.get("approval"), "correction": c.get("correction"), "done": bool(c.get("done"))}
                             for n,c in enumerate(ep.get("clips", []))]
            result["episodes"].append(item)
        return result


def production_router(store,manager=None):
    manager = manager or Production(store)

    @asynccontextmanager
    async def lifespan(_app):
        manager.recover()
        yield

    router = APIRouter(prefix="/api", lifespan=lifespan)

    @router.get("/production/services")
    def services():
        return manager.service_info()

    @router.put("/production/services")
    def save_services(edit: MediaEdit):
        manager.save_keys(edit)
        return services()

    @router.patch("/production/services")
    def update_services(edit: MediaEdit):
        manager.save_keys(edit,partial=True)
        return services()

    @router.get("/production/video-generation-settings")
    def video_generation_settings():
        return dict(limit=manager.video_concurrency(),max=MAX_VIDEO_CONCURRENCY)

    @router.put("/production/video-generation-settings")
    def save_video_generation_settings(edit:VideoGenerationSettings):
        with store.connect() as conn:
            manager.write_video_concurrency(conn,edit.limit)
        return video_generation_settings()

    @router.get("/production/media-presets")
    def list_media_presets():
        with store.connect() as conn:
            return manager.media_presets(conn)

    @router.put("/production/media-presets")
    def save_media_preset(edit:media_presets.PresetSave):
        return manager.save_media_preset(edit)

    @router.delete("/production/media-presets/{preset_id}")
    def delete_media_preset(preset_id:UUID):
        return manager.delete_media_preset(str(preset_id))

    @router.post("/production/media-presets/{preset_id}/activate")
    def activate_media_preset(preset_id:UUID):
        return manager.activate_media_preset(str(preset_id))

    path = "/projects/{project_id}/productions"

    @router.delete("/projects/{project_id}", status_code=204)
    def delete_project(project_id: UUID):
        manager.delete_project(str(project_id))
        return Response(status_code=204)

    @router.get(path)
    def list_runs(project_id: UUID):
        with store.connect() as conn:
            conn.execute("BEGIN")
            store.require_project(conn, str(project_id))
            rows=conn.execute("""SELECT p.document,EXISTS(
                SELECT 1 FROM production_stop_requests s WHERE s.run_id=p.id)
                FROM productions p WHERE p.project_id=? ORDER BY p.rowid DESC""",(str(project_id),))
            options=manager.configured_video_models(conn)
            return [manager.public(json.loads(document),stop_requested=bool(stopping),connection=conn,video_models=options)
                    for document,stopping in rows]

    @router.post(path, status_code=202)
    def start(project_id: UUID, commission: director.Commission | None=None):
        return manager.start(str(project_id),commission)

    @router.post(path + "/{run_id}/resume", status_code=202)
    def resume(project_id: UUID, run_id: UUID, options: Resume):
        return manager.resume(str(project_id), str(run_id), options)

    @router.post(path + "/{run_id}/cancel", status_code=202)
    def stop(project_id: UUID, run_id: UUID):
        return manager.stop(str(project_id),str(run_id))

    @router.post(path + "/{run_id}/agent")
    def agent_command(project_id:UUID,run_id:UUID,command:director.AgentCommand):
        return manager.command(str(project_id),str(run_id),command)

    @router.get(path + "/{run_id}/characters/{asset_id}/appearances")
    def character_appearances(project_id:UUID,run_id:UUID,asset_id:UUID,against:UUID|None=None):
        with store.connect() as conn:
            run=manager.read(conn,str(run_id),str(project_id))
        return character_review.preview(run,str(asset_id),str(against) if against else None)

    @router.post(path + "/{run_id}/video-resolution")
    def video_resolution(project_id:UUID,run_id:UUID,body:ResolutionEdit):
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run=manager.read(conn,str(run_id),str(project_id))
            storyboard.require(run.get("pipeline")=="native_av" and run["board"]["revision"]==body.revision
                and run["state"] in {"design","needs_model","needs_services","storyboard_review","review","final_review","completed"}
                and not video_work.manual(run),"任务进行中或分镜已更新，请刷新后重试")
            profile=manager.video_profile_for(conn,run)
            if body.resolution not in profile.resolution_options():raise HTTPException(422,"当前视频模型不支持该分辨率")
            run.setdefault("video_resolutions",{})[run["video_family"]]=body.resolution
            run["board"]["revision"]+=1
            manager.write(conn,run)
        return manager.public(run)

    @router.post(path + "/{run_id}/video-model")
    def video_model(project_id:UUID,run_id:UUID,body:VideoSelection):
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run=manager.read(conn,str(run_id),str(project_id))
            review=(run["state"]=="storyboard_review" and not run.get("video_confirmed")
                    and not video_work.manual(run) and not run.get("segment_queue"))
            before_release=run["state"] in {"needs_model","design","needs_services","failed"} and not run["board"]["released"]
            recovery=can_recover_video_model(run)
            storyboard.require(run.get("pipeline")=="native_av" and (before_release or review or recovery)
                and run["board"]["revision"]==body.revision,"本次制作已更新或已进入生成")
            selected=None
            if body.preset_id:
                row=conn.execute("SELECT document FROM media_presets WHERE id=? AND kind='video' AND cipher IS NOT NULL",
                                 (str(body.preset_id),)).fetchone()
                fields=json.loads(row["document"]) if row else {}
                storyboard.require(fields.get("video_family")==body.family,"视频模型配置已更新，请刷新后重试")
                selected=dict(id=str(body.preset_id))
            family_changed=run["video_family"]!=body.family
            if recovery:
                storyboard.require(selected and not family_changed,"请为待继续的任务选择同系列的视频配置")
                unfinished=any(not job.get("done") and (job.get("task") or job.get("submitting"))
                               for ep in run["episodes"] for job in ep.get("jobs",[]))
                if unfinished and run.get("video_configuration"):
                    storyboard.require(run["video_configuration"]["id"]==selected["id"],"请恢复已提交任务原来使用的视频配置")
            if not recovery and not family_changed and run.get("video_configuration")==selected:
                return manager.public(run)
            restored_plans=()
            if family_changed and review:
                restored_plans=native_av.switch_storyboard_family(run,body.family)
            else:
                run["video_family"]=body.family
                if family_changed and run["agent"]["phase"]!="planning":native_av.refresh_jobs(run)
            if selected:
                run["video_configuration"]=selected
            else:
                run.pop("video_configuration",None)
            if review:
                profile=manager.video_profile_for(conn,run)
                native_av.prepare_storyboard(run,manager.root/str(run_id),gateway=profile.uses_seedance_asset_library(),
                                             restored_plans=restored_plans)
                for ep in run["episodes"]:
                    for job in ep["jobs"]:
                        library=segment_versions.history(run,ep,job)
                        if library["selected"]:job["done"]=True
            else:
                if recovery:
                    profile=manager.video_profile_for(conn,run)
                    if unfinished:
                        try:
                            profile=profile.for_video_task(run.get("video_profile"))
                        except ServiceFailure as exc:
                            raise HTTPException(409,str(exc)) from exc
                        storyboard.require(manager.video_keys_for(conn,run,profile).get(profile.video_service()),
                                           "请选择已提交任务原来使用的视频接口协议")
                    run["video_profile"]=profile.video_snapshot()
                run["board"]["revision"]+=1
            manager.write(conn,run)
        return manager.public(run)

    @router.post(path + "/{run_id}/episodes/{episode_id}/lines/{index}")
    def edit_line(project_id:UUID,run_id:UUID,episode_id:UUID,index:int,body:LineEdit):
        value=body.text.strip()
        if not value:raise HTTPException(422,"译文不能为空")
        with store.connect() as conn:
            run=manager.read(conn,str(run_id),str(project_id))
            profile=manager.video_profile_for(conn,run)
        ep=next((e for e in run["episodes"] if e["id"]==str(episode_id)),None)
        if not ep or not 0<=index<len(ep.get("lines",[])):raise HTTPException(404,"找不到台词")
        cue=ep["lines"][index]
        groups=native_av.dialogue_by_job(ep) if ep.get("jobs") else []
        owner=next(((job,group,position) for job,group in zip(ep.get("jobs",[]),groups)
                    for position,line in enumerate(group) if line is cue),None)
        storyboard.require(owner,"这句台词还未分配到分段")
        job,group,position=owner
        def check_revision(current):
            current_ep,_,current_job=segment_versions.locate(current,episode_id,job["start"])
            storyboard.require(production_restart.idle(current) and can_edit_segment(current,current_ep,current_job)
                               and not video_work.manual(current)
                               and current["board"]["revision"]==body.revision,
                               "分镜已更新，请刷新后重试")
        check_revision(run)
        slot=native_av.prompt_slot(run["video_family"],job)
        prompts=ep.get("prompt_edits",{})
        if slot in prompts:
            h3=run["video_family"]=="minimax-h3"
            quotes=video_prompt.spoken_quotes(prompts[slot],h3=h3,texts=tuple(line["text"] for line in group))
            storyboard.require(len(quotes)==len(group),"请核对提示词中的 <d> 台词标记" if h3 else
                               "请在编辑提示词中把本段对白逐句写在引号内")
            revised=video_prompt.replace_spoken_quote(prompts[slot],quotes[position],value)
            storyboard.require(revised is not None,"台词包含分隔引号，请在编辑提示词中调整")
            prompts[slot]=revised
            native_av.sync_prompt_dialogue(revised,group,h3=h3)
        cue.setdefault("before_speech_fit",cue["text"])
        cue["text"]=value
        native_av.prepare_episode_prompts(run,ep,manager.root/str(run_id),gateway=profile.uses_seedance_asset_library())
        run["board"]["revision"]+=1
        run["video_confirmed"]=False
        run.pop("video_episode_id",None)
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            check_revision(manager.read(conn,str(run_id),str(project_id)))
            manager.write(conn,run)
        return manager.public(run)

    @router.post(path + "/{run_id}/episodes/{episode_id}/dialogue/remeasure")
    def remeasure_dialogue(project_id:UUID,run_id:UUID,episode_id:UUID,revision:int=Body(embed=True,ge=0)):
        # Older pages can still refresh the estimate without changing any draft or revision.
        with store.connect() as conn:
            run=manager.read(conn,str(run_id),str(project_id))
        if not any(ep["id"]==str(episode_id) for ep in run["episodes"]):
            raise HTTPException(404,"找不到分集")
        return manager.public(run)

    def prompt_context(conn,project_id,run_id,episode_id,start,revision=None):
        run=manager.read(conn,str(run_id),str(project_id))
        ep,index,job=segment_versions.locate(run,episode_id,start)
        storyboard.require(can_edit_segment(run,ep,job) and (revision is None or run["board"]["revision"]==revision)
                           and not conn.execute("SELECT 1 FROM production_stop_requests WHERE run_id=?",
                                                (str(run_id),)).fetchone(),
                           "分镜或生成任务已更新，请刷新后查看")
        return run,ep,index,job

    @router.post(path + "/{run_id}/episodes/{episode_id}/jobs/{start}/reparse-storyboard")
    def reparse_segment_storyboard(project_id:UUID,run_id:UUID,episode_id:UUID,start:int,
                                   revision:int=Body(embed=True,ge=0)):
        with store.connect() as conn:
            run,ep,index,job=prompt_context(conn,project_id,run_id,episode_id,start,revision)
            self_hosted=(run["video_family"]=="minimax-h3" and
                         manager.video_profile_for(conn,run).video_protocol()=="h3-comfyui")
        indices=set(job["shots"])
        selected_slot=native_av.prompt_slot(run["video_family"],job)
        observed_revision=job.get("draft_revision",0)
        observed_clips={n:ep["clips"][n].get("draft_revision",0) for n in indices}
        directory=manager.root/str(run_id)
        run_token=run_scope.set(str(run_id))
        project_token=project_scope.set((str(project_id),run.get("title")))
        direct_h3=run["video_family"]=="minimax-h3"
        try:
            config=manager.model_config("storyboard")
            sample_fps=store.get(str(project_id))["storyboard_sample_fps"]
            if direct_h3:
                native_av.analyze_h3_segment(run,ep,directory/ep["id"],job,index,
                                             native_av.dialogue_by_job(ep)[index],config,director.ask,sample_fps=sample_fps,
                                             self_hosted=self_hosted)
            else:
                source_shots.prepare(manager,run,directory,config,director.ask,
                                     selection={ep["id"]:indices},checkpoint=False,sample_fps=sample_fps)
        except (ServiceFailure,NotFound) as exc:
            raise HTTPException(422,str(exc)) from exc
        finally:
            project_scope.reset(project_token)
            run_scope.reset(run_token)
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            current,current_ep,current_index,current_job=prompt_context(conn,project_id,run_id,episode_id,start)
            storyboard.require(native_av.prompt_slot(current["video_family"],current_job)==selected_slot
                               and set(current_job["shots"])==indices
                               and current_job.get("draft_revision",0)==observed_revision
                               and all(current_ep["clips"][n].get("draft_revision",0)==observed_clips[n] for n in indices),
                               "本段分镜已更新，请刷新后重试")
            current_ep.get("prompt_edits",{}).pop(selected_slot,None)
            current_ep.get("prompt_timebases",{}).pop(selected_slot,None)
            current_job["real_time"]=True
            if direct_h3:
                cues=native_av.dialogue_by_job(current_ep)[current_index]
                entries=native_av.reference_entries(current,current_ep,directory/current_ep["id"],current_job,current_index)
                self_hosted=manager.video_profile_for(conn,current).video_protocol()=="h3-comfyui"
                inputs,_=native_av.h3_segment_inputs(current,current_ep,current_job,cues,entries,self_hosted=self_hosted)
                storyboard.require(inputs==job["h3_segment_draft"]["inputs"],"参考图、时间或对白已更新，请重新解析本段")
                current_job.update({field:job[field] for field in ("prompt","prompt_format","h3_preview_format","h3_segment_draft")})
                video_work.record_draft_edit(current,current_ep,[current_job])
                current["board"]["revision"]+=1
                manager.write(conn,current)
                return manager.public(current,connection=conn)
            for n in indices:
                for field in video_work.DRAFT_CLIP_FIELDS:
                    if field in ep["clips"][n]:
                        current_ep["clips"][n][field]=ep["clips"][n][field]
            gateway=manager.video_profile_for(conn,current).uses_seedance_asset_library()
            updated_jobs=[]
            try:
                for i,(target,cues) in enumerate(zip(current_ep["jobs"],native_av.dialogue_by_job(current_ep))):
                    slot=native_av.prompt_slot(current["video_family"],target)
                    if (indices.intersection(target["shots"]) and can_edit_segment(current,current_ep,target)
                            and slot not in current_ep.get("prompt_edits",{})):
                        target["prompt"],_=native_av.job_request(current,current_ep,directory/current_ep["id"],
                                                                 target,i,cues,preview=True,gateway=gateway)
                        target["prompt_format"]=native_av.VIDEO_PROMPT_FORMAT
                        updated_jobs.append(target)
            except ServiceFailure as exc:
                raise HTTPException(422,str(exc)) from exc
            video_work.record_draft_edit(current,current_ep,updated_jobs,(current_ep["clips"][n] for n in indices))
            current["board"]["revision"]+=1
            manager.write(conn,current)
        return manager.public(current)

    def reference_layout(entries):
        return hashlib.sha256(json.dumps(entries,sort_keys=True).encode()).hexdigest()

    def prompt_reference_view(run,ep,job,entries):
        return dict(reference_images=entries,video_assets=native_av.video_assets(run,ep,job),
                    shot_assets={n+1:native_av.job_shot_assets(run,ep,job,n) for n in job["shots"]},
                    layout=reference_layout(entries))

    @router.get(path + "/{run_id}/episodes/{episode_id}/jobs/{start}/prompt")
    def prompt_draft(project_id:UUID,run_id:UUID,episode_id:UUID,start:int):
        with store.connect() as conn:
            run,ep,index,job=prompt_context(conn,project_id,run_id,episode_id,start)
            gateway=manager.video_profile_for(conn,run).uses_seedance_asset_library()
        folder=manager.root/str(run_id)/str(episode_id)
        try:
            entries=native_av.reference_entries(run,ep,folder,job,index,gateway=gateway)
        except ServiceFailure as exc:
            raise HTTPException(409,str(exc)) from exc
        direct=run["video_family"]=="minimax-h3" and h3_segment.is_prompt(job["prompt"])
        mentions={} if direct else video_prompt.editor_mentions(run["board"]["images"])
        return dict(prompt=native_av.prompt_with_editable_references(run,ep,job,entries,mentions),
                    revision=run["board"]["revision"],references=prompt_reference_view(run,ep,job,entries),
                    asset_mentions=mentions)

    @router.post(path + "/{run_id}/episodes/{episode_id}/jobs/{start}/prompt/preview")
    def preview_prompt(project_id:UUID,run_id:UUID,episode_id:UUID,start:int,body:PromptPreview):
        with store.connect() as conn:
            run,ep,index,job=prompt_context(conn,project_id,run_id,episode_id,start,body.revision)
            gateway=manager.video_profile_for(conn,run).uses_seedance_asset_library()
        direct=run["video_family"]=="minimax-h3" and h3_segment.is_prompt(body.prompt)
        if not direct:
            sync_prompt_references(run,ep,job,body.prompt)
        try:
            entries=native_av.reference_entries(run,ep,manager.root/str(run_id)/str(episode_id),job,index,gateway=gateway)
            if direct:
                h3_segment.H3SegmentPrompt.parse_model_text(body.prompt,dict(references=entries))
        except ModelTextError as exc:
            raise HTTPException(422,str(exc)) from exc
        except ServiceFailure as exc:
            raise HTTPException(409,str(exc)) from exc
        return prompt_reference_view(run,ep,job,entries)

    @router.post(path + "/{run_id}/episodes/{episode_id}/jobs/{start}/prompt/mention")
    def preview_prompt_mention(project_id:UUID,run_id:UUID,episode_id:UUID,start:int,body:PromptMentionPreview):
        with store.connect() as conn:
            run,ep,index,job=prompt_context(conn,project_id,run_id,episode_id,start,body.revision)
            gateway=manager.video_profile_for(conn,run).uses_seedance_asset_library()
        folder=manager.root/str(run_id)/str(episode_id)
        images=run["board"]["images"]
        try:
            apply_prompt_mentions(run,ep,job,body.mentions)
            old=native_av.reference_entries(run,ep,folder,job,index,gateway=gateway)
            storyboard.require(body.reference_layout is None or body.reference_layout==reference_layout(old),
                               "参考图顺序已更新，请重新打开提示词编辑")
            apply_prompt_mentions(run,ep,job,[body.addition])
            new=native_av.reference_entries(run,ep,folder,job,index,gateway=gateway)
        except ServiceFailure as exc:
            raise HTTPException(409,str(exc)) from exc
        key=str(body.addition.asset_id)
        return dict(before=native_av.remap_prompt_references(body.before,old,new,images=images),
                    token=video_prompt.editor_mentions(images)[key],
                    after=native_av.remap_prompt_references(body.after,old,new,images=images),
                    references=prompt_reference_view(run,ep,job,new))

    @router.post(path + "/{run_id}/episodes/{episode_id}/jobs/{start}/prompt")
    def edit_prompt(project_id:UUID,run_id:UUID,episode_id:UUID,start:int,body:PromptEdit):
        if not body.prompt.strip():
            raise HTTPException(422,"提示词不能为空")
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run,ep,index,job=prompt_context(conn,project_id,run_id,episode_id,start,body.revision)
            direct=run["video_family"]=="minimax-h3" and h3_segment.is_prompt(body.prompt)
            if body.sync_shot_references and not direct:
                sync_prompt_references(run,ep,job,body.prompt)
            else:
                apply_prompt_mentions(run,ep,job,body.mentions)
            slot=native_av.prompt_slot(run["video_family"],job)
            prompt=native_av.final_video_prompt(body.prompt)
            ep.setdefault("prompt_edits",{})[slot]=prompt
            if job.get("real_time"):ep.setdefault("prompt_timebases",{})[slot]="realtime"
            profile=manager.video_profile_for(conn,run)
            folder=manager.root/str(run_id)/str(episode_id)
            gateway=profile.uses_seedance_asset_library()
            try:
                if body.reference_layout is not None or direct:
                    entries=native_av.reference_entries(run,ep,folder,job,index,gateway=gateway)
                    if body.reference_layout is not None:
                        storyboard.require(body.reference_layout==reference_layout(entries),
                                           "参考图顺序已更新，请重新打开提示词编辑")
                    if direct:
                        h3_segment.H3SegmentPrompt.parse_model_text(prompt,dict(references=entries))
                cues=native_av.dialogue_by_job(ep)[index]
                native_av.sync_prompt_dialogue(prompt,cues,h3=run["video_family"]=="minimax-h3")
                job["prompt"],_=native_av.job_request(run,ep,folder,job,index,
                    cues,preview=True,gateway=gateway,
                    refresh_reference_guide=body.editable_body)
            except (ServiceFailure,ModelTextError) as exc:
                raise HTTPException(409,str(exc)) from exc
            if body.editable_body:
                ep["prompt_edits"][slot]=job["prompt"]
            job["prompt_format"]=native_av.VIDEO_PROMPT_FORMAT
            video_work.record_draft_edit(run,ep,[job])
            run["board"]["revision"]+=1
            manager.write(conn,run)
        return manager.public(run)

    @router.post(path + "/{run_id}/episodes/{episode_id}/jobs/{start}/references")
    def edit_references(project_id:UUID,run_id:UUID,episode_id:UUID,start:int,body:ShotReferenceEdit):
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run,ep,index,job=prompt_context(conn,project_id,run_id,episode_id,start,body.revision)
            board=run["board"]
            shot=body.shot-1
            keys=list(dict.fromkeys(str(key) for key in body.asset_ids)) if body.asset_ids is not None else None
            profile=manager.video_profile_for(conn,run)
            gateway=profile.uses_seedance_asset_library()
            folder=manager.root/str(run_id)/str(episode_id)
            try:
                old=native_av.reference_entries(run,ep,folder,job,index,gateway=gateway)
            except ServiceFailure:
                old=[]
            slot=native_av.prompt_slot(run["video_family"],job)
            set_shot_references(run,ep,job,shot,keys)
            try:
                new=native_av.reference_entries(run,ep,folder,job,index,gateway=gateway)
                prompts=ep.get("prompt_edits",{})
                if slot in prompts:
                    prompts[slot]=native_av.remap_prompt_references(prompts[slot],old,new,images=board["images"])
                job["prompt"],_=native_av.job_request(run,ep,folder,job,index,native_av.dialogue_by_job(ep)[index],
                    preview=True,gateway=gateway,refresh_reference_guide=True)
                if slot in prompts:
                    prompts[slot]=job["prompt"]
                job["prompt_format"]=native_av.VIDEO_PROMPT_FORMAT
            except ServiceFailure as exc:
                raise HTTPException(409,str(exc)) from exc
            video_work.record_draft_edit(run,ep,[job])
            board["revision"]+=1
            manager.write(conn,run)
        return manager.public(run)

    @router.post(path + "/{run_id}/design")
    def design(project_id: UUID, run_id: UUID, body: storyboard.DesignEdit):
        with store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = manager.read(conn,str(run_id),str(project_id))
            storyboard.require(run.get("pipeline")=="native_av","此版本已归档")
            if run.get("agent"):
                phase=run["agent"]["phase"]
                phases={"art","identities","production","delivery","completed"}
                storyboard.require(phase in phases and body.action in {"approve","activate_version","delete_version","redraw","redraw_all","redraw_selected"},
                                   "Agent 已接手此版本，请从 Agent 计划确认归属、定稿或交付")
            if body.action in {"activate_version","delete_version","redraw","redraw_all","redraw_selected"}:
                storyboard.require(not conn.execute("SELECT 1 FROM production_stop_requests WHERE run_id=?",
                                                    (run["id"],)).fetchone(),"当前正在中止制作")
                storyboard.require(not video_work.manual(run),"请先完成当前分段视频任务")
            storyboard.edit(run,body,folder=manager.root/str(run_id))
            manager.write(conn,run)
        if run["state"] == "queued":
            manager.launch(str(run_id),str(project_id))
        return manager.public(run)

    @router.get(path + "/{run_id}/episodes/{episode_id}/evidence/{frame}")
    def evidence_frame(project_id:UUID,run_id:UUID,episode_id:UUID,frame:int):
        with store.connect() as conn:
            run=manager.read(conn,str(run_id),str(project_id))
        file=manager.root/str(run_id)/"inventory"/f"{episode_id}-{frame}.jpg"
        ep=next((e for e in run["episodes"] if e["id"]==str(episode_id)),None)
        if not ep or not 0<=frame<ep.get("frames",0):
            raise HTTPException(404,"证据帧不可用")
        if not file.is_file():
            if not director.can_adjust_reference(run):
                raise HTTPException(404,"证据帧不可用")
            director.visual_inventory.prepare_frames(run,manager.root/str(run_id),[(ep["id"],0,frame)])
        return FileResponse(file,media_type="image/jpeg")

    @router.get(path + "/{run_id}/images/{version}")
    def design_image(project_id: UUID, run_id: UUID, version: UUID):
        with store.connect() as conn:
            run = manager.read(conn,str(run_id),str(project_id))
        requested=str(version)
        item = next((i for i in (run.get("board") or {}).get("images", {}).values()
                     if (i["version"]==requested and i["status"] in {"ready","approved"}) or
                     any(entry["version"]==requested for entry in storyboard.asset_version_entries(i))), None)
        if not item:
            raise HTTPException(404, "找不到此设计图")
        file=storyboard.image_file(manager.root / str(run_id), {"version":requested})
        if not file.is_file():
            raise HTTPException(404,"设计图文件缺失")
        with file.open("rb") as stream:
            mime=image_type(stream.read(16))
        return FileResponse(file,media_type=mime)

    @router.get(path + "/{run_id}/episodes/{episode_id}/source-frame/{index}")
    def source_frame(project_id: UUID, run_id: UUID, episode_id: UUID, index: int):
        with store.connect() as conn:
            run = manager.read(conn,str(run_id),str(project_id))
        storyboard.locate(run,episode_id,index)
        frame = manager.root / str(run_id) / str(episode_id) / f"source-{index}.jpg"
        if not frame.is_file():
            raise HTTPException(404, "原片参考帧尚未就绪")
        return FileResponse(frame,media_type="image/jpeg")

    @router.post(path + "/{run_id}/episodes/{episode_id}/shots/{index}/review")
    def review(project_id: UUID, run_id: UUID, episode_id: UUID, index: int, decision: ShotReview):
        return manager.review(str(project_id), str(run_id), str(episode_id), index, decision)

    @router.get(path + "/{run_id}/episodes/{episode_id}/review-video")
    def review_video(project_id: UUID, run_id: UUID, episode_id: UUID, generation: UUID):
        with store.connect() as conn:
            run = manager.read(conn, str(run_id), str(project_id))
        ep = next((ep for ep in run["episodes"] if ep["id"] == str(episode_id)), None)
        if not ep or ep.get("generation") != str(generation) or ep["stage"] not in {"review","completed"}:
            raise HTTPException(404, "审核版本已变更")
        return FileResponse(manager.root / str(run_id) / str(episode_id) / "final.mp4", media_type="video/mp4")

    @router.get(path + "/{run_id}/episodes/{episode_id}/file")
    def output(project_id: UUID, run_id: UUID, episode_id: UUID, download: bool = False):
        with store.connect() as conn:
            run = manager.read(conn, str(run_id), str(project_id))
        ep = next((ep for ep in run["episodes"] if ep["id"] == str(episode_id)), None)
        file = manager.root / str(run_id) / str(episode_id) / "final.mp4"
        ready=ep and (ep["stage"] in {"review","completed"} if run.get("pipeline")=="native_av" else
                      ep["stage"]=="completed" and ("art_direction" not in run or run["state"]=="completed"))
        if not ready or not file.is_file():
            raise HTTPException(404, "该集成片尚未就绪")
        filename = f"{run['title']}-第{ep['position']}集-{run['country']}-{run['locale']}.mp4"
        return FileResponse(file, media_type="video/mp4", filename=filename if download else None)
    segment_versions.mount(router,path,manager,store)
    return router
