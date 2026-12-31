"""Independent screenplay projects with durable storyboarding and media jobs."""

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import asynccontextmanager
from contextvars import copy_context
from datetime import datetime, timezone
import fcntl
import json
import logging
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
from threading import Event, Lock, Semaphore, Thread
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, Response
from pydantic import Field, StringConstraints, model_validator
from starlette.requests import ClientDisconnect

from . import dialogue_timing, director, native_av, render_media, storyboard, video_prompt
from .domain import StrictModel
from .llm_usage import check_run_active, project_scope, run_guard, run_scope
from .model_errors import ModelFailure
from .render_services import ImageRejected, Rejected, ServiceFailure, SubmissionFailure, image_type
from .script_plan import (
    Description, MAX_SHOT_REFERENCES, PLAN_INSTRUCTIONS, SCRIPT_LIMIT, UPLOAD_LIMIT, ScriptBreakdown, ScriptDialogue,
    H3_SHOOTING_LANGUAGE, SCRIPT_SHOOTING_LANGUAGE, SHOOTING_INSTRUCTIONS, ShootingPlan, ShootingSequence, Staging, TimedDialogue,
    name_key, normalize_script, read_script, relevant_assets, slice_script,
)
from .script_prompt import actor_name, shooting_prompt
from .script_segments import arrange_shots
from . import script_versions as editions
from . import script_asset_versions as artwork
from .seedance_gateway import GatewayReference, SeedanceAssetLibrary
from .store import NotFound
from .video_models import VIDEO_LIMITS
from .video_work import video_slot


ACTIVE = {"queued", "running"}
PROMPT_CONCURRENCY = 3
VIDEO_CHECKPOINT = ("task", "submitting", "frames", "sent_prompt", "sent_references",
                    "sent_family", "sent_model", "sent_resolution")
ASSET_LABELS = {"character": "角色", "outfit": "服装造型", "location": "场景", "prop": "道具"}
LIVE_ACTION_STYLE = r"真人实拍|真人|实拍|写实摄影|\blive[- ]action\b|\bphotorealistic\b|\bphotographic\b"
ILLUSTRATED_STYLE = re.compile(r"二次元|动画|动漫|手绘|插画|漫画|卡通|三渲二|像素风|"
                               r"\b(?:anime|animation|cartoon|hand[- ]drawn|illustration|illustrated)\b", re.I)
ASSET_FRAMING = {
    "character": "Design a fictional character. Use simple neutral clothing for the base identity. "
                 "{turnaround} " + storyboard.WHITE_BACKGROUND,
    "outfit": "Use @Assets for the same face, age, hair and body shape. Change only the specified wardrobe. "
              "{turnaround} " + storyboard.WHITE_BACKGROUND,
    "location": "One wide establishing view that preserves important entrances, sightlines, lighting and landmarks. "
                + storyboard.EMPTY_LOCATION,
    "prop": "One square production reference. Preserve plot-relevant markings, function and scale. "
            + storyboard.STANDALONE_PROP + " " + storyboard.WHITE_BACKGROUND,
}


class ScriptImport(StrictModel):
    id: UUID
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    script: str = Field(min_length=1, max_length=SCRIPT_LIMIT)
    style: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = "真人实拍，电影感"
    ratio: Literal["9:16", "16:9"] = "9:16"
    language: Annotated[str, StringConstraints(pattern=r"^[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8}){0,7}$")] = "zh-CN"
    filename: str | None = Field(default=None, max_length=255)


class ScriptScope(StrictModel):
    episode: int | None = Field(default=None, ge=1)
    shot: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def check_scope(self):
        if self.shot is not None and self.episode is None:
            raise ValueError("生成单镜头时请选择所属分集")
        return self


class GenerationEdit(ScriptScope):
    track: str | None = None
    retake: bool = False
    revision: int | None = None
    preset_id: UUID
    resolution: str = Field(min_length=1, max_length=10)


class PromptRequest(ScriptScope):
    track: str | None = None
    regenerate: bool = False


class MergePreview(StrictModel):
    episode: int | None = Field(default=None, ge=1)
    preset_id: UUID
    resolution: str = Field(min_length=1, max_length=10)


class TrackSwitch(StrictModel):
    track: str
    target: str | None = None
    preset_id: UUID | None = None
    resolution: str | None = None


class TakeSelection(StrictModel):
    track: str
    number: int = Field(ge=1)


class AssetReviewEdit(ScriptScope):
    asset_id: int | None = Field(default=None, ge=1)
    confirm_empty: bool = False
    image_revision: int | None = Field(default=None, ge=0)


class OutfitEdit(StrictModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=60)]
    description: Description
    shots: list[tuple[int, int]] = Field(min_length=1)


class AssetPromptEdit(StrictModel):
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=6000)]
    revision: int = Field(ge=0)
    generate: bool = False


class AssetVersionEdit(StrictModel):
    action: Literal["edit", "activate", "delete"]
    revision: int = Field(ge=0)
    image_revision: int = Field(ge=0)
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=6000)] = ""


class ShotVideoEdit(StrictModel):
    track: str | None = None
    draft_only: bool = False
    references: list[int] | None = Field(default=None, max_length=MAX_SHOT_REFERENCES)
    preset_id: UUID | None = None
    resolution: str | None = None
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=95000)] | None = None
    revision: int = Field(ge=0)


class ShotEdit(StrictModel):
    track: str | None = None
    direction: Description | None = None
    staging: Staging | None = None
    seconds: int = Field(ge=4, le=15)
    dialogue: list[TimedDialogue | ScriptDialogue] = Field(max_length=12)
    references: list[int] | None = Field(default=None, max_length=MAX_SHOT_REFERENCES)

    @model_validator(mode="after")
    def check_staging(self):
        if self.staging:
            if not all(isinstance(line, TimedDialogue) for line in self.dialogue):
                raise ValueError("请填写每句台词的起止时间和语气")
            self.staging.check_times(self.seconds, self.dialogue)
        elif not self.direction:
            raise ValueError("请填写镜头调度")
        return self


class DramaStopped(Exception):
    pass


class ScriptDrama:
    def __init__(self, store, production):
        self.store = store
        self.production = production
        self.root = store.path / "script-dramas"
        self.trash = store.path / "script-drama-trash"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.active = set()
        self.lock = Lock()
        self.prompt_capacity = Semaphore(PROMPT_CONCURRENCY)
        with store.connect() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS script_dramas (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    state TEXT NOT NULL,
                    script TEXT NOT NULL,
                    document TEXT NOT NULL,
                    stop_requested INTEGER NOT NULL DEFAULT 0
                )
            """)

    @staticmethod
    def record(conn, key):
        row = conn.execute("SELECT * FROM script_dramas WHERE id=?", (key,)).fetchone()
        if row is None:
            raise HTTPException(404, "找不到该剧本项目")
        return row

    @staticmethod
    def write(conn, run):
        conn.execute("UPDATE script_dramas SET state=?, document=? WHERE id=?",
                     (run["state"], json.dumps(run, ensure_ascii=False), run["id"]))

    def save(self, run):
        with self.store.connect() as conn:
            if run["phase"] == "prompts":
                conn.execute("BEGIN IMMEDIATE")
                saved = json.loads(self.record(conn, run["id"])["document"])
                self.copy_fields(run, saved, ("prompt_video", "prompt_video_queue"))
                if run.get("prompt_video"):
                    for ep, current in zip(run["episodes"], saved["episodes"], strict=True):
                        for shot, latest in zip(ep["shots"], current["shots"], strict=True):
                            self.copy_fields(shot, latest, VIDEO_CHECKPOINT)
            elif run["phase"] == "render":
                # While a video is running, allow revisions to future shots. Claiming the
                # next shot and reading its last revision must happen under the same lock.
                conn.execute("BEGIN IMMEDIATE")
                saved = json.loads(self.record(conn, run["id"])["document"])
                self.copy_fields(run, saved, ("render_queue",))
                for ep, current in zip(run["episodes"], saved["episodes"]):
                    for shot, latest in zip(ep["shots"], current["shots"]):
                        if latest.get("prompt_revision",0) > shot.get("prompt_revision",0):
                            for field in ("prompt_revision","video_override","custom_prompt","prompt_stale","prompt_prepared","references","no_reference_confirmed"):
                                if field in latest:
                                    shot[field] = latest[field]
                                else:
                                    shot.pop(field,None)
            self.write(conn, run)

    @staticmethod
    def copy_fields(target, source, fields):
        for field in fields:
            if field in source:
                target[field] = source[field]
            else:
                target.pop(field, None)

    def public(self, run, stopping=False):
        result = {key: value for key, value in run.items()
                  if key not in {"episodes", "video_tracks", "video_snapshot", "busy_image", "asset_return", "redraw_asset_id", "asset_edits",
                                 "abandoned_video_tasks", "prompt_jobs", "prompt_completed", "prompt_video",
                                 "prompt_video_closed", "prompt_video_return", "prompt_video_queue",
                                 "render_queue", "render_queue_closed"}}
        if job := run.get("prompt_video"):
            result["prompt_video"] = {key: value for key, value in job.items() if key != "settings"}
        prompt_video_queue = run.get("prompt_video_queue", [])
        result["prompt_video_queue"] = [{"episode": job["episode"], "shot": job["shot"]} for job in prompt_video_queue]
        prompt_video_keys = {(job["episode"], job["shot"]) for job in prompt_video_queue}
        prompt_video_available = self.prompt_video_available(run) and not stopping
        pending_prompts = self.pending_prompt_keys(run)
        queued_video = {(entry["episode"], entry["shot"]): entry for entry in run.get("render_queue", [])}
        render_queue_available = self.render_queue_available(run) and not stopping
        if run["phase"] == "render" and run["state"] in ACTIVE | {"failed", "stopped"}:
            result["render_queue"] = list(queued_video.values())
        by_id = {asset["id"]: asset for asset in run["assets"]}
        result["assets"] = [artwork.public_asset(self.root / run["id"], asset, by_id.get(asset.get("parent")))
                            for asset in run["assets"]]
        result["track_id"] = editions.track_id(run)
        result["tracks"] = [editions.track_info(item) for item in [run, *run.get("video_tracks", {}).values()]]
        result["asset_templates"] = {kind: self.asset_template(run, kind) for kind in ASSET_LABELS}
        result["requires_reference"] = (run.get("video_snapshot") or {}).get("minimax_protocol") == "h3-comfyui"
        result["stopping"] = bool(stopping and run["state"] in ACTIVE)
        result["can_choose_model"] = ScriptDrama.can_choose_model(run)
        result["can_review_assets"] = ScriptDrama.can_review_assets(run)
        result["can_regenerate"] = self.can_regenerate(run)
        result["prompt_concurrency"] = PROMPT_CONCURRENCY
        result["episodes"] = [
            {**{key: value for key, value in episode.items() if key not in {"chunks", "shots"}},
             "sections": len(episode["chunks"]),
             "shots": [{**{key: value for key, value in shot.items() if key not in {"task", "submitting","custom_prompt","sent_prompt","video_override","takes","prompt_draft","previous_prompt","video_versions"}},
                        "versions": editions.version_info(shot),
                        "has_prompt_draft": bool(shot.get("prompt_draft")),
                        "regenerable": self.has_existing_prompt(shot),
                        "video_override": self.public_override(shot),
                        "prompt_edited": bool(shot.get("custom_prompt")),
                        "prompt_ready": self.prompt_ready(shot),
                        "can_generate_during_prompts": prompt_video_available and self.can_use_ready_prompt(
                            run, episode["position"], shot, pending_prompts, prompt_video_keys),
                        "can_queue_video": render_queue_available and self.can_queue_video(
                            run, episode["position"], shot, queued_video),
                        "can_edit_video": self.can_edit_video(run, episode["position"], shot),
                        "submitted": bool(shot.get("task")),
                        "editable": ScriptDrama.can_edit_shot(run, shot),
                        "speech_seconds": round(dialogue_timing.required_seconds(shot["dialogue"], run["language"]), 1)}
                       for shot in episode["shots"]]}
            for episode in run["episodes"]
        ]
        return result

    @staticmethod
    def public_override(shot):
        settings = shot.get("video_override")
        if not settings:
            return None
        return dict(preset_id=settings["video_configuration"]["id"], resolution=settings["video_resolution"],
                    label=settings["video_model"], limit=VIDEO_LIMITS[settings["video_family"]][2],
                    requiresReference=settings["video_snapshot"].get("minimax_protocol")=="h3-comfyui")

    @staticmethod
    def can_regenerate(run):
        return run["state"] in {"review","complete"} or (run["state"]=="cancelled" and run["phase"]!="plan")

    @staticmethod
    def has_existing_prompt(shot):
        return bool(shot.get("frames") or (not shot.get("task") and not shot.get("submitting")
                    and (shot.get("prompt_prepared") or shot.get("custom_prompt") or shot.get("staging") or shot.get("takes"))))

    @staticmethod
    def can_choose_model(run):
        return run["state"] == "review" or (run["state"] == "cancelled" and run["phase"] != "plan") or (
            run["phase"] == "render" and run["state"] in {"failed", "stopped"} and not any(
                shot.get("frames") or shot.get("task")
                for episode in run["episodes"] for shot in episode["shots"]
            )
        )

    @staticmethod
    def can_review_assets(run):
        return run["phase"] == "assets" or run["state"] in {"review", "complete"} or (run["state"] == "cancelled" and run["phase"] != "plan") or (
            run["state"] in {"failed", "stopped"} and run["phase"] == "render")

    def list(self):
        with self.store.connect() as conn:
            return [dict(row) for row in conn.execute("""
                SELECT id, title, state, json_extract(document, '$.created_at') AS created_at,
                       json_array_length(document, '$.episodes') AS episode_count
                FROM script_dramas ORDER BY rowid DESC
            """)]

    def get(self, key):
        with self.store.connect() as conn:
            row = self.record(conn, key)
            return self.public(json.loads(row["document"]), row["stop_requested"])

    def create(self, edit):
        key = str(edit.id)
        try:
            script = normalize_script(edit.script)
            episodes = slice_script(script)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        for index, episode in enumerate(episodes, 1):
            episode.update(position=index, complete=False)
        run = dict(id=key, title=edit.title, style=edit.style, ratio=edit.ratio, language=edit.language,
                   filename=edit.filename, created_at=datetime.now(timezone.utc).isoformat(),
                   episodes=episodes, assets=[], phase="plan", state="queued", message="剧本已导入，等待拆解分镜")
        with self.store.project_activity("script-" + key), self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if (self.trash / key).exists():
                raise HTTPException(409, "该剧本仍有待清理的文件，请稍后重试")
            conn.execute("INSERT INTO script_dramas(id,title,state,script,document) VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
                         (key, run["title"], run["state"], script, json.dumps(run, ensure_ascii=False)))
            row = self.record(conn, key)
            run = json.loads(row["document"])
        if run["state"] in ACTIVE:
            self.launch(key)
        return self.public(run, row["stop_requested"])

    def finish_deletion(self, key):
        staged = self.trash / key
        if not staged.is_dir():
            return
        with self.store.connect() as conn:
            exists = conn.execute("SELECT 1 FROM script_dramas WHERE id=?", (key,)).fetchone()
        if exists:
            staged.rename(self.root / key)
        else:
            shutil.rmtree(staged)

    def delete(self, key):
        with self.store.project_activity("script-" + key, exclusive=True):
            try:
                self.finish_deletion(key)
                with self.store.connect() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute("SELECT state FROM script_dramas WHERE id=?", (key,)).fetchone()
                    if not row:
                        return
                    if row["state"] in ACTIVE:
                        raise HTTPException(409, "剧本正在排队或制作，请先暂停制作再删除")
                    directory = self.root / key
                    if directory.is_dir():
                        self.trash.mkdir(mode=0o700, exist_ok=True)
                        directory.rename(self.trash / key)
                    conn.execute("DELETE FROM script_dramas WHERE id=?", (key,))
                self.finish_deletion(key)
            except (OSError, sqlite3.Error) as exc:
                logging.exception("Deleting script drama %s failed", key)
                try:
                    self.finish_deletion(key)
                except (OSError, sqlite3.Error):
                    logging.exception("Recovering script drama files %s failed", key)
                raise HTTPException(500, "剧本项目清理失败，请重试删除") from exc

    def model_choices(self):
        with self.store.connect() as conn:
            default = self.production.default_video_preset(conn)
            options = self.production.configured_video_models(conn)
            for option in options:
                profile = self.production.video_profile_for(conn, dict(
                    video_family=option["family"], video_configuration=dict(id=option["value"])))
                option["resolutions"] = profile.resolution_options()
                option["requires_reference"] = profile.video_protocol() == "h3-comfyui"
        return dict(options=options, default=default["id"] if default else None)

    def merge_preview(self, key, edit):
        with self.store.connect() as conn:
            run = json.loads(self.record(conn,key)["document"])
            settings = self.video_settings(conn,edit.preset_id,edit.resolution)
        selected = [self.episode(run,edit.episode)] if edit.episode else run["episodes"]
        episodes = editions.regroup(selected,run["assets"],settings["video_family"])
        return [dict(episode=ep["title"],index=i,first=s["number"],last=s.get("last_number",s["number"]),
                     seconds=s["seconds"],references=len(s["references"]),title=s["title"])
                for ep in episodes for i,s in enumerate(ep["shots"],1)]

    def switch_track(self, key, edit):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = json.loads(self.record(conn,key)["document"])
            editions.check_track(run,edit.track)
            if not self.can_regenerate(run):
                raise HTTPException(409, "请先结束或取消当前制作再切换模型")
            if not edit.target and (not edit.preset_id or not edit.resolution):
                raise HTTPException(422, "请选择视频模型和分辨率")
            settings = None if edit.target else self.video_settings(conn,edit.preset_id,edit.resolution)
            editions.switch_track(run,settings,edit.target)
            self.write(conn,run)
        return self.public(run)

    def select_take(self, key, position, number, edit):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = json.loads(self.record(conn,key)["document"])
            editions.check_track(run,edit.track)
            if not self.can_regenerate(run):
                raise HTTPException(409, "请先结束或取消当前制作再选用版本")
            shot = self.shot(run,position,number)
            editions.version(shot,edit.number)
            directory = editions.media_dir(self.root/key,run)
            if not self.shot_path(directory,position,number,edit.number).is_file():
                raise HTTPException(404, "本地版本文件缺失，请选择其他版本")
            if shot.get("selected_version",1) != edit.number:
                editions.restore(shot,edit.number)
                editions.invalidate(run,self.episode(run,position))
                run.update(state="review",phase="render",finished_at=None,message="已更换视频版本，请重新合成")
                self.write(conn,run)
        return self.public(run)

    def command(self, key, action, edit=None):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self.record(conn, key)
            run = json.loads(row["document"])
            previous = run["state"]
            if action in {"generate", "arrange", "prepare prompts"}:
                editions.check_track(run,edit.track)
                current = run.get("video_configuration",{}).get("id")
                if action != "prepare prompts" and current and str(edit.preset_id) != current:
                    raise HTTPException(409, "请先切换到所选模型的分段方案")
            if action == "stop":
                if previous in ACTIVE:
                    conn.execute("UPDATE script_dramas SET stop_requested=1 WHERE id=?", (key,))
                return self.public(run, previous in ACTIVE)
            if action == "cancel" and previous in {"failed", "stopped", "cancelled"}:
                if previous != "cancelled":
                    self.cancel_work(run)
                    conn.execute("UPDATE script_dramas SET stop_requested=0 WHERE id=?", (key,))
                    self.write(conn, run)
                return self.public(run)
            if action == "generate" and edit.shot and not edit.retake and self.prompt_video_available(run):
                if row["stop_requested"] and previous in ACTIVE:
                    raise HTTPException(409, "制作正在暂停，请等本次暂停完成")
                self.queue_prompt_video(conn, run, edit)
                self.write(conn, run)
                if previous not in ACTIVE:
                    conn.execute("UPDATE script_dramas SET stop_requested=0 WHERE id=?", (key,))
                    conn.commit()
                    self.launch(key)
                return self.public(run)
            if action == "generate" and edit.shot and self.render_queue_available(run):
                if row["stop_requested"] and previous in ACTIVE:
                    raise HTTPException(409, "制作正在暂停，请等本次暂停完成")
                self.enqueue_video(conn, run, edit)
                self.write(conn, run)
                return self.public(run)
            if action in {"prepare assets", "confirm assets"} and self.can_review_assets(run):
                scope = edit.model_dump(include={"episode", "shot"}, exclude_none=True)
                plan = self.render_plan(run, scope)
                shots = self.pending_shots(run, plan)
                assets = self.referenced_assets(run, shots if edit.asset_id is None else
                                                [shot for _, group in plan for shot in group])
                if edit.asset_id is not None and edit.asset_id not in {asset["id"] for asset in assets}:
                    raise HTTPException(422, "该参考资产不在当前核对范围内")
                if action == "confirm assets":
                    self.confirm_assets(run, shots, assets, edit)
                    self.write(conn, run)
                    return self.public(run, row["stop_requested"])
                self.enqueue_assets(run, assets, scope, edit.asset_id, row["stop_requested"])
                self.write(conn, run)
                if previous in ACTIVE:
                    return self.public(run)
            elif action == "arrange" and self.can_choose_model(run):
                settings = self.video_settings(conn,edit.preset_id,edit.resolution)
                scope = edit.model_dump(include={"episode","shot"},exclude_none=True)
                for ep, group in self.render_plan(run, scope):
                    try:
                        if edit.shot:
                            target = group[0]
                            if not target.get("parts") or target.get("frames") or target.get("task") or target.get("custom_prompt"):
                                raise HTTPException(409, "只能拆开尚未提交且没有自定义提示词的合并段")
                            index = ep["shots"].index(target)
                            ep["shots"][index:index+1] = [
                                dict(part,prompt_revision=target.get("prompt_revision",0)+1) for part in target["parts"]]
                        else:
                            ep["shots"] = arrange_shots(group,run["assets"],settings["video_family"])
                            ep["arranged_family"] = settings["video_family"]
                    except ValueError as exc:
                        raise HTTPException(422, f"第 {ep['position']} 集{exc}") from exc
                run.update(settings)
                self.write(conn,run)
                return self.public(run)
            elif action == "prepare prompts" and (self.can_regenerate(run) if edit.regenerate else self.can_choose_model(run)):
                run["render_scope"] = edit.model_dump(include={"episode","shot"},exclude_none=True)
                pending, jobs = [], []
                for ep, group in self.render_plan(run):
                    for shot in group:
                        if edit.regenerate:
                            if not self.has_existing_prompt(shot):
                                continue
                        elif shot.get("frames") or shot.get("task") or shot.get("custom_prompt") or self.prompt_ready(shot):
                            continue
                        if not shot.get("frames"):
                            settings = self.shot_video_scope(run,shot)
                            if settings.get("video_family"):
                                self.check_video_scope(settings,shot,ep["position"])
                            if not edit.regenerate and len(ep["shots"]) > 1 and not ep.get("arranged_family"):
                                raise HTTPException(409,"请先选择视频模型并按模型排段")
                        pending.append(shot)
                        jobs.append((ep["position"],shot["number"]))
                if not pending:
                    raise HTTPException(409, "当前范围没有可重新生成的提示词" if edit.regenerate else "当前范围没有待编写提示词的镜头")
                self.require_asset_review(run, pending, writing=True)
                run.update(phase="prompts", message=f"{self.scope_label(run)}等待编写分镜提示词",
                           prompt_jobs=jobs, prompt_completed=[], prompt_total=len(jobs), prompt_done=0,
                           regenerating=edit.regenerate, prompt_video_closed=False,
                           prompt_output_available=previous=="complete")
            elif action == "generate" and (self.can_choose_model(run) or previous=="complete" and edit.retake):
                if edit.retake:
                    if not self.can_regenerate(run) or not edit.shot:
                        raise HTTPException(409, "请在制作结束后选择要重拍的段")
                    shot = self.shot(run,edit.episode,edit.shot)
                    if not shot.get("frames") or edit.revision != shot.get("prompt_revision",0):
                        raise HTTPException(409, "该段没有成片或提示词已变化，请刷新后再试")
                    editions.start_retake(shot)
                    if previous=="complete":
                        run["prompt_output_available"] = True
                run["render_scope"] = edit.model_dump(include={"episode", "shot"}, exclude_none=True)
                self.configure_generation(conn, run, edit)
                run.update(phase="render", message=f"{self.scope_label(run)}等待生成",
                           render_queue=[], render_queue_closed=False)
            elif (action == "resume" and previous in {"failed", "stopped"}
                  or action == "restart" and previous == "cancelled" and run["phase"] == "plan"):
                if run["phase"] == "plan":
                    self.merge_unplanned(run)
                elif run["phase"] == "assets":
                    if "asset_queue" not in run:
                        assets = self.referenced_assets(run, self.pending_shots(run, self.render_plan(run)))
                        self.enqueue_assets(run, assets, run.get("render_scope", {}), run.get("redraw_asset_id"), False)
                elif run["phase"] == "render":
                    pending = [shot for shot in self.pending_shots(run, self.render_plan(run)) if not shot.get("task")]
                    self.require_video_review(run, pending)
                    if ((run.get("video_snapshot") or {}).get("minimax_protocol") == "h3-comfyui"
                            and any(not shot["references"] and not shot.get("video_override") for shot in pending)):
                        raise HTTPException(409, "自部署 H3 需要参考图，请取消本次制作后为镜头绑定资产")
                    run["render_queue_closed"] = False
                elif run["phase"] == "prompts" and (job := run.get("prompt_video")) and job["state"] == "stopped":
                    job["state"] = "queued"
                run["message"] = "等待继续制作"
            elif (action == "generate" and run["phase"] == "render" and previous in ACTIVE | {"complete"}
                  or action == "resume" and previous in ACTIVE):
                return self.public(run, row["stop_requested"])
            else:
                raise HTTPException(409, "当前制作状态无法执行此操作，请刷新后重试")
            run.update(state="queued", finished_at=None)
            run.pop("error", None)
            conn.execute("UPDATE script_dramas SET stop_requested=0 WHERE id=?", (key,))
            self.write(conn, run)
        self.launch(key)
        return self.public(run)

    def cancel_work(self, run):
        restore_output = run.pop("prompt_output_available", False)
        run.pop("prompt_jobs",None)
        run.pop("prompt_completed",None)
        run.pop("regenerating",None)
        run.pop("prompt_video_return",None)
        run.pop("prompt_video_queue",None)
        if "asset_return" in run:
            run.update(phase="render", render_scope=run.pop("asset_return"))
        detached = []
        if (job := run.get("prompt_video")) and job["state"] in {"queued", "running", "stopped", "failed"}:
            shot = self.shot(run, job["episode"], job["shot"])
            if not shot.get("frames") and (task := shot.pop("task", None)):
                detached.append(task)
            shot.pop("submitting", None)
            run.pop("prompt_video")
        if run["phase"] == "render":
            plan = self.render_plan(run)
            for entry in run.pop("render_queue", []):
                plan.extend(self.render_plan(run, {"episode": entry["episode"], "shot": entry["shot"]}))
            for shot in self.pending_shots(run, plan):
                if task := shot.pop("task", None):
                    detached.append(task)
                shot.pop("submitting", None)
                if shot.get("retaking"):
                    editions.restore(shot,shot.get("selected_version",1))
        run.pop("error", None)
        run.pop("active_shot", None)
        run.pop("busy_image", None)
        run.pop("redraw_asset_id", None)
        run.pop("asset_queue", None)
        run.pop("asset_edits", None)
        run.pop("asset_total", None)
        run.pop("active_asset", None)
        run.update(state="cancelled", message="本次制作已取消，已完成的结果可以继续使用",
                   finished_at=datetime.now(timezone.utc).isoformat())
        if restore_output:
            run.update(state="complete",message="制作已取消，整剧成片保持不变")
        if detached:
            run.setdefault("abandoned_video_tasks", []).extend(detached)
            run["message"] += "。已取消的供应商任务可能仍在处理，工作台已停止跟踪"

    @staticmethod
    def can_edit_video(run, position, shot):
        if shot.get("frames") or shot.get("task") or shot.get("submitting"):
            return False
        if run["phase"] == "render":
            return run.get("active_shot") != {"episode":position, "shot":shot["number"]}
        return ScriptDrama.can_edit_shot(run,shot)

    def video_settings(self, conn, preset_id, resolution):
        choice = next((item for item in self.production.configured_video_models(conn)
                       if item["value"] == str(preset_id)), None)
        if choice is None:
            raise HTTPException(422, "请选择模型配置中已保存的视频模型")
        settings = dict(video_family=choice["family"], video_configuration=dict(id=choice["value"]),
                        video_resolutions={choice["family"]:resolution})
        profile = self.production.video_profile_for(conn, settings)
        if resolution not in profile.resolution_options():
            raise HTTPException(422, "当前视频模型不支持所选分辨率")
        settings.update(video_snapshot=profile.video_snapshot(), video_model=profile.video_model(),
                        video_resolution=resolution)
        return settings

    @staticmethod
    def shot_video_scope(run, shot):
        return {**run, **shot["video_override"]} if shot.get("video_override") else run

    @staticmethod
    def check_video_scope(settings, shot, position):
        low, high, limit = VIDEO_LIMITS[settings["video_family"]]
        if not low <= shot["seconds"] <= high:
            raise HTTPException(422, f"第 {position} 集镜头 {shot['number']} 所在段超出模型时长限制，请拆开后重新排段")
        count = len(shot["references"])
        if count > limit:
            raise HTTPException(422, f"第 {position} 集镜头 {shot['number']} 引用 {count} 项资产，"
                                f"所选模型每镜最多支持 {limit} 张参考图。请调整镜头参考或切换模型。")
        if settings["video_snapshot"].get("minimax_protocol") == "h3-comfyui" and not count:
            raise HTTPException(422, "自部署 H3 需要参考图，请给未绑定资产的镜头添加并确认参考图")

    def configure_generation(self, conn, run, edit):
        run.update(self.video_settings(conn, edit.preset_id, edit.resolution))
        plan = self.render_plan(run)
        pending = []
        for episode, shots in plan:
            for shot in shots:
                if self.shot_ready(run, episode, shot):
                    continue
                if shot.get("frames") and not shot.get("retaking"):
                    raise HTTPException(409, f"第 {episode['position']} 集镜头 {shot['number']} 的选用版本文件缺失，请选用其他版本或重拍")
                self.check_video_scope(self.shot_video_scope(run,shot), shot, episode["position"])
                pending.append(shot)
        self.require_video_review(run, pending)
        try:
            for shot in pending:
                if shot.get("video_override"):
                    self.generation_connections(conn,self.shot_video_scope(run,shot),[shot])
            default = [s for s in pending if not s.get("video_override")]
            if default:
                self.generation_connections(conn,run,default)
        except ServiceFailure as exc:
            raise HTTPException(422, str(exc)) from exc

    @staticmethod
    def render_queue_available(run):
        return (run["phase"] == "render" and not run.get("render_queue_closed")
                and run["state"] in ACTIVE | {"failed", "stopped"})

    @staticmethod
    def in_render_scope(run, position, number):
        scope = run.get("render_scope", {})
        return scope.get("episode", position) == position and scope.get("shot", number) == number

    def can_queue_video(self, run, position, shot, queued):
        number = shot["number"]
        if self.in_render_scope(run, position, number) or (position, number) in queued:
            return False
        return not shot.get("submitting") and not shot.get("retaking") and (
            bool(shot.get("frames")) or (not shot.get("task") and self.prompt_ready(shot)))

    def enqueue_video(self, conn, run, edit):
        shot = self.shot(run, edit.episode, edit.shot)
        queue = run.setdefault("render_queue", [])
        entries = {(entry["episode"], entry["shot"]): entry for entry in queue}
        key = (edit.episode, edit.shot)
        if key in entries or self.in_render_scope(run, *key):
            return
        if not self.can_queue_video(run, edit.episode, shot, entries):
            raise HTTPException(409, "当前段暂不可加入视频队列，请核对提示词和生成状态")
        entry = dict(episode=edit.episode, shot=edit.shot)
        if edit.retake:
            if not shot.get("frames") or edit.revision != shot.get("prompt_revision", 0):
                raise HTTPException(409, "视频版本或提示词已更新，请刷新后重拍")
            self.require_asset_review(run, [shot])
            entry["from_version_count"] = len(editions.versions(shot))
        else:
            if shot.get("frames"):
                raise HTTPException(409, "当前段已有视频，请选择生成新版本")
            self.require_video_review(run, [shot])
        settings = self.shot_video_scope(run, shot)
        self.check_video_scope(settings, shot, edit.episode)
        try:
            self.generation_connections(conn, settings, [shot])
        except ServiceFailure as exc:
            raise HTTPException(422, str(exc)) from exc
        queue.append(entry)

    @staticmethod
    def prompt_video_available(run):
        if run["phase"] != "prompts":
            return False
        if run["state"] in ACTIVE:
            return not run.get("prompt_video_closed")
        return run["state"] in {"failed", "stopped"} or (
            run["state"] == "review" and (run.get("prompt_video") or {}).get("state") in {"failed", "stopped"})

    @staticmethod
    def pending_prompt_keys(run):
        jobs = run.get("prompt_jobs", [])
        completed = run.get("prompt_completed", jobs[:run.get("prompt_done", 0)])
        return {tuple(job) for job in jobs}.difference(map(tuple, completed))

    def can_use_ready_prompt(self, run, position, shot, pending, queued):
        job = run.get("prompt_video") or {}
        retry = job.get("episode") == position and job.get("shot") == shot["number"]
        blocked = retry and job.get("state") in ACTIVE
        blocked = blocked or (not retry and job.get("submitted") and job.get("state") in {"failed", "stopped"})
        key = (position, shot["number"])
        return (not blocked and not shot.get("frames") and not shot.get("submitting")
                and (not shot.get("task") or retry) and key not in pending and key not in queued
                and self.prompt_ready(shot))

    def queue_prompt_video(self, conn, run, edit):
        shot = self.shot(run, edit.episode, edit.shot)
        job = run.get("prompt_video") or {}
        queue = run.setdefault("prompt_video_queue", [])
        queued = {(entry["episode"], entry["shot"]) for entry in queue}
        if (edit.episode, edit.shot) in queued:
            return
        if job.get("episode") == edit.episode and job.get("shot") == edit.shot and job.get("state") in ACTIVE:
            return
        if not self.can_use_ready_prompt(run, edit.episode, shot, self.pending_prompt_keys(run), queued):
            raise HTTPException(409, "请选择提示词已保存且可制作的段")
        self.require_video_review(run, [shot])
        settings = job["settings"] if shot.get("task") else (
            shot.get("video_override") or self.video_settings(conn, edit.preset_id, edit.resolution))
        self.check_video_scope(settings, shot, edit.episode)
        try:
            self.generation_connections(conn, settings, [shot])
        except ServiceFailure as exc:
            raise HTTPException(422, str(exc)) from exc
        entry = dict(episode=edit.episode, shot=edit.shot, settings=settings, state="queued")
        if job.get("state") in ACTIVE:
            queue.append(entry)
        else:
            run["prompt_video"] = entry
        if run["state"] not in ACTIVE:
            run["prompt_video_return"] = {key: run.get(key) for key in ("state", "message", "error")}
            run.update(state="queued", finished_at=None, message="等待生成所选段的视频", prompt_video_closed=False)
            run.pop("error", None)

    def video_prompt_details(self, key, position, number, version=None, track=None):
        with self.store.connect() as conn:
            run = json.loads(self.record(conn,key)["document"])
        editions.check_track(run,track)
        shot = self.shot(run,position,number)
        if version is not None or shot.get("retaking"):
            if version is None:
                version = shot.get("selected_version",1)
            shot = dict(shot)
            editions.restore(shot,version)
            shot.pop("prompt_draft",None)
        settings = self.shot_video_scope(run,shot)
        lookup = {asset["id"]:asset for asset in run["assets"]}
        assets = [lookup[ref] for ref in shot["references"]]
        actual = shot.get("sent_prompt")
        draft = shot.get("prompt_draft")
        if draft:
            family = shot.get("sent_family",settings.get("video_family"))
            draft = dict(direction=draft["direction"],dialogue=draft["dialogue"],versions=draft["versions"],
                         prompt=draft.get("custom_prompt") or self.make_prompt(
                             {**run,"video_family":family},{**shot,**draft},assets))
        return dict(revision=shot.get("prompt_revision",0), can_edit=self.can_edit_video(run,position,shot),
                    direction=shot["direction"],dialogue=shot["dialogue"],
                    draft=draft,previous_prompt=shot.get("previous_prompt"),
                    reference_formats={family:native_av.reference_label(family) for family in VIDEO_LIMITS},
                    reference_versions=shot.get("sent_references"),
                    custom=shot.get("custom_prompt"), submitted_prompt=actual,
                    model=shot.get("sent_model",settings.get("video_model")),
                    resolution=shot.get("sent_resolution",settings.get("video_resolution")),
                    family=shot.get("sent_family",settings.get("video_family")),
                    preset_id=settings.get("video_configuration",{}).get("id"),
                    templates={family:self.make_prompt({**run,"video_family":family},shot,assets)
                               for family in VIDEO_LIMITS})

    def edit_video(self, key, position, number, edit):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self.record(conn,key)
            run = json.loads(row["document"])
            shot = self.shot(run,position,number)
            editions.check_track(run,edit.track)
            if edit.draft_only:
                if not self.can_regenerate(run) or not shot.get("frames"):
                    raise HTTPException(409,"当前没有可编辑的新提示词")
                if edit.revision != shot.get("prompt_revision",0):
                    raise HTTPException(409,"提示词已更新，请重新打开核对")
                if not edit.prompt or edit.preset_id or edit.references is not None or edit.resolution:
                    raise HTTPException(422,"已生成视频的草稿仅支持修改提示词文本")
                if not shot.get("prompt_draft"):
                    self.require_asset_review(run,[shot],writing=True)
                    lookup = {asset["id"]:asset for asset in run["assets"]}
                    versions = self.snapshot_references(self.root/key,[lookup[ref] for ref in shot["references"]])
                    shot["prompt_draft"] = dict(direction=shot["direction"],dialogue=shot["dialogue"],versions=versions)
                shot["prompt_draft"]["custom_prompt"] = edit.prompt
                shot["prompt_revision"] = edit.revision+1
                self.write(conn,run)
                return self.public(run)
            if not self.can_edit_video(run,position,shot):
                raise HTTPException(409, "该镜头已进入制作，不能再修改本次提交")
            if edit.revision != shot.get("prompt_revision",0):
                raise HTTPException(409, "分镜或提示词已更新，请重新打开核对")
            if shot.get("parts") and not edit.prompt and shot.get("custom_prompt"):
                # Clearing a hand-edited prompt also restores the original per-cut slots.
                shot["references"] = list(dict.fromkeys(key for part in shot["parts"] for key in part["references"]))
            elif edit.references is not None and edit.references != shot["references"]:
                if not edit.preset_id:
                    raise HTTPException(422, "请为镜头选择视频模型")
                self.validate_references(run, edit.references)
                if shot.get("parts") and not edit.prompt:
                    raise HTTPException(422, "修改合并段的参考图时请同时保存完整提示词")
                shot.update(references=edit.references)
                shot.pop("prompt_prepared",None)
                shot.pop("no_reference_confirmed", None)
            if edit.preset_id:
                settings = self.video_settings(conn,edit.preset_id,edit.resolution)
                self.check_video_scope(settings,shot,position)
                try:
                    self.generation_connections(conn, {**run,**settings}, [shot])
                except ServiceFailure as exc:
                    raise HTTPException(422,str(exc)) from exc
                shot["video_override"] = settings
                if edit.prompt:
                    shot["custom_prompt"] = edit.prompt
                else:
                    shot.pop("custom_prompt",None)
            elif edit.prompt or edit.resolution:
                raise HTTPException(422, "请为自定义提示词选择视频模型")
            else:
                shot.pop("video_override",None)
                shot.pop("custom_prompt",None)
            shot.pop("prompt_stale",None)
            if edit.prompt:
                self.require_asset_review(run, [shot])
            if run["state"] in ACTIVE and not self.prompt_ready(shot):
                raise HTTPException(409, "制作队列中的镜头需要保留完整提示词")
            shot["prompt_revision"] = edit.revision+1
            self.write(conn,run)
        return self.public(run,row["stop_requested"])

    @staticmethod
    def prompt_ready(shot):
        return bool((shot.get("prompt_prepared") or shot.get("custom_prompt")) and not shot.get("prompt_stale"))

    def require_video_review(self, run, shots):
        self.require_asset_review(run, shots)
        if any(not self.prompt_ready(shot) for shot in shots):
            raise HTTPException(409, "请先根据已核准的参考图生成分镜提示词，核对后再提交视频")

    def require_asset_review(self, run, shots, *, writing=False):
        if not writing and any(shot.get("prompt_stale") for shot in shots):
            raise HTTPException(409, "分镜内容已修改，请核对并保存标记为待核对的镜头提示词")
        directory = self.root / run["id"]
        assets = self.referenced_assets(run, shots)
        ids = {asset["id"] for asset in assets}
        if (any(ref not in ids for shot in shots for ref in shot["references"])
                or any(asset.get("parent") and asset["parent"] not in ids for asset in assets)):
            raise HTTPException(409, "分镜引用的资产或基础形象不存在，请重新核对分镜")
        for asset in assets:
            if not asset.get("approved") or not artwork.available(directory, asset):
                raise HTTPException(409, f"请先生成并确认参考图「{asset['name']}」")
        if any(not shot["references"] and not shot.get("no_reference_confirmed") for shot in shots):
            raise HTTPException(409, "所选范围有镜头未绑定资产，请先确认这些镜头无需参考图")

    @staticmethod
    def asset_template(run, kind):
        style = run["style"]
        framing = ASSET_FRAMING[kind]
        if kind in {"character", "outfit"}:
            medium = re.sub(r"(?:非|不要|避免|不使用|不采用|\bno\b|\bnot\b|\bavoid\b|\bnon-)"
                            rf"\s*(?:{LIVE_ACTION_STYLE})", "", style, flags=re.I)
            photographic = re.search(LIVE_ACTION_STYLE, medium, re.I) and not ILLUSTRATED_STYLE.search(style)
            layout = storyboard.TURNAROUND_LAYOUT if photographic else storyboard.STYLE_NEUTRAL_TURNAROUND_LAYOUT
            framing = framing.format(turnaround=layout)
        heading = f"Visual style: {style}\n" if style else ""
        return (f"{heading}{framing}\n{{description}}\n"
                "Exclude layout marks and editorial captions. Keep any lettering required by the story.")

    @staticmethod
    def asset_locked(asset, queue):
        return asset["id"] in queue or asset.get("parent") in queue

    def enqueue_assets(self, run, assets, scope, number, stopping):
        directory = self.root / run["id"]
        live = run["state"] in ACTIVE
        queue = run.get("asset_queue", [])
        if live and stopping or not live and queue:
            raise HTTPException(409, "请先继续或取消原有出图队列")
        approved = {a["id"] for a in assets if a.get("approved") and artwork.available(directory, a)}
        work = []
        waiting = False
        for asset in assets:
            if number is not None and number != asset["id"]:
                continue
            if number is None and artwork.available(directory, asset):
                continue
            if self.asset_locked(asset, queue) or any(a.get("parent")==asset["id"] and a["id"] in queue
                                                      for a in run["assets"]):
                if number is not None:
                    raise HTTPException(409, "该资产或关联造型已在出图队列中")
                continue
            if asset.get("parent") and asset["parent"] not in approved:
                waiting = True
                continue
            work.append(asset["id"])
        if not work:
            raise HTTPException(409, "请先核准角色基础形象，再生成服装造型" if waiting else "没有可提交的参考图")
        if not live:
            if run["state"] == "complete":
                run["prompt_output_available"] = True
            if run["phase"] == "render" and run["state"] in {"failed","stopped"}:
                run["asset_return"] = run.get("render_scope", {})
            run.update(phase="assets", render_scope=scope, asset_total=0, asset_waiting=False,
                       message="等待生成参考图")
        run["asset_queue"] = queue + work
        run["asset_total"] += len(work)
        run["asset_waiting"] |= waiting
        run.pop("redraw_asset_id", None)

    def add_outfit(self, key, number, edit):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = json.loads(self.record(conn, key)["document"])
            by_id = {a["id"]: a for a in run["assets"]}
            actor = by_id.get(number)
            if not actor or actor["kind"] != "character":
                raise HTTPException(422, "请选择基础角色")
            name = f"{actor['name']} / {edit.name}"
            if any(name_key(a["name"]) == name_key(name) for a in by_id.values()):
                raise HTTPException(409, "该角色已有同名造型，请在编辑分镜时选择已有造型")
            new_id = max(by_id)+1
            for position, index in set(edit.shots):
                shot = self.shot(run, position, index)
                if not self.can_edit_shot(run, shot):
                    raise HTTPException(409, "只能为尚未提交的可编辑镜头添加造型")
                for i, ref in enumerate(shot["references"]):
                    if by_id[ref].get("parent", ref) == number:
                        self.mark_prompt_changed(shot)
                        shot.pop("prompt_prepared", None)
                        shot["references"][i] = new_id
                        for part in shot.get("parts", []):
                            part["references"] = [new_id if key==ref else key for key in part["references"]]
                        break
                else:
                    raise HTTPException(409, f"第 {position} 集镜头 {index} 未引用该角色")
            run["assets"].append(dict(id=new_id, name=name, kind="outfit", parent=number,
                                      description=edit.description))
            self.write(conn, run)
        return self.public(run)

    def edit_asset(self, key, number, edit):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self.record(conn, key)
            run = json.loads(row["document"])
            asset = next((a for a in run["assets"] if a["id"] == number), None)
            if asset is None:
                raise HTTPException(404, "找不到该资产")
            if not self.can_review_assets(run) or number in run.get("asset_queue", []):
                raise HTTPException(409, "该资产正在制作，请完成后再修改")
            if edit.revision != asset.get("revision", 0):
                raise HTTPException(409, "资产已更新，请刷新后再修改")
            assets = run["assets"]
            if isinstance(edit, AssetVersionEdit):
                self.change_asset_version(run, asset, edit)
                generate = edit.action == "edit"
            else:
                default = self.asset_template(run, asset["kind"]).replace("{description}", asset["description"])
                old = asset.get("prompt", default)
                if edit.prompt != old:
                    if asset.get("ready"):
                        asset.setdefault("image_prompt", old)
                    asset.update(prompt=edit.prompt, revision=edit.revision + 1)
                generate = edit.generate
            launch = generate and run["state"] not in ACTIVE
            if generate:
                self.enqueue_assets(run, assets, {}, number, row["stop_requested"])
                if launch:
                    run.update(state="queued", finished_at=None)
                    run.pop("error", None)
                    conn.execute("UPDATE script_dramas SET stop_requested=0 WHERE id=?", (key,))
            self.write(conn, run)
        if launch:
            self.launch(key)
        return self.public(run, row["stop_requested"] and not launch)

    def change_asset_version(self, run, asset, edit):
        queue = run.get("asset_queue", [])
        children = [child for child in run["assets"] if child.get("parent") == asset["id"]]
        if self.asset_locked(asset, queue) or any(child["id"] in queue for child in children):
            raise HTTPException(409, "该资产或关联造型正在出图")
        entry = artwork.find(asset, edit.image_revision)
        if entry is None:
            raise HTTPException(409, "图片版本已变化，请刷新后重试")
        if edit.action == "delete":
            artwork.remove(asset, entry)
        else:
            directory = self.root / run["id"]
            if not artwork.version_path(directory, asset, entry).is_file():
                raise HTTPException(409, "图片文件缺失，请重新选择版本")
            parent = next((a for a in run["assets"] if a["id"] == asset.get("parent")), None)
            if error := artwork.dependency_error(entry, parent):
                raise HTTPException(409, error)
            if parent and not artwork.available(directory, parent):
                raise HTTPException(409, "请先生成并核准角色基础形象")
            if edit.action == "edit":
                if not edit.note:
                    raise HTTPException(422, "请填写图片修改要求")
                run.setdefault("asset_edits", {})[str(asset["id"])] = dict(
                    source=entry["version"], source_number=entry["number"], note=edit.note)
                return
            if asset.get("image_revision", 0) != entry["version"] or not asset.get("ready"):
                self.invalidate_asset_references(run, asset, children)
            artwork.select(asset, entry, approved=True)
        asset["revision"] = edit.revision + 1

    def invalidate_asset_references(self, run, asset, children):
        for child in children:
            if child.get("ready"):
                # Bind pre-versioning outfits to the identity used to create them.
                child["image_history"] = artwork.history(child)
                current = artwork.find(child, child.get("image_revision", 0))
                current.setdefault("parent_revision", asset.get("image_revision", 0))
            child.update(ready=False, stale=True, approved=False, revision=child.get("revision", 0)+1)
        affected = {asset["id"], *(child["id"] for child in children)}
        for track in [run, *run.get("video_tracks", {}).values()]:
            for ep in track["episodes"]:
                for shot in ep["shots"]:
                    if not (shot.get("frames") or shot.get("task")) and affected.intersection(shot["references"]):
                        shot.pop("prompt_prepared", None)
                        self.mark_prompt_changed(shot)

    def confirm_assets(self, run, shots, assets, edit):
        directory = self.root / run["id"]
        approved = {asset["id"] for asset in assets if asset.get("approved") and artwork.available(directory, asset)}
        queue = set(run.get("asset_queue", []))
        ready = [asset for asset in assets if (edit.asset_id is None or asset["id"] == edit.asset_id)
                 and not self.asset_locked(asset, queue)
                 and artwork.available(directory, asset) and (not asset.get("parent") or asset["parent"] in approved)]
        if edit.image_revision is not None and not any(
            asset["id"] == edit.asset_id and asset.get("image_revision", 0) == edit.image_revision for asset in ready
        ):
            raise HTTPException(409, "参考图已变化或正在生成，请刷新后重新核准")
        if edit.confirm_empty:
            for shot in shots:
                if not shot["references"]:
                    shot["no_reference_confirmed"] = True
            return
        if not ready:
            raise HTTPException(409, "没有可核准的参考图，请先生成参考图并核准关联角色")
        for asset in ready:
            asset["ready"] = asset["approved"] = True
            if asset.get("image_history"):
                artwork.find(asset, asset["image_revision"])["approved"] = True

    def generation_connections(self, conn, run, shots):
        base = self.production.profile(conn)
        keys = self.production.keys(conn)
        video = self.production.video_profile_for(conn, run, base).for_video_task(run["video_snapshot"])
        video_keys = self.production.video_keys_for(conn, run, video, keys)
        if not (video.video_url() and video.video_model() and video_keys.get(video.video_service())):
            raise ServiceFailure("请在模型配置中恢复本项目使用的视频连接")
        assets = self.referenced_assets(run, shots)
        if video.uses_seedance_asset_library() and assets and not video.storage_ready(keys.get("storage")):
            raise ServiceFailure("该 Seedance 连接需要配置对象存储，以提交参考图")
        return video, video_keys

    @staticmethod
    def validate_references(run, ids):
        references = set(ids)
        if len(references) != len(ids):
            raise HTTPException(422, "同一镜头只能引用每项资产一次")
        assets = {asset["id"]:asset for asset in run["assets"]}
        if not references.issubset(assets):
            raise HTTPException(422, "分镜引用包含不存在的资产，请刷新后重试")
        actors = [assets[key].get("parent", key) for key in references
                  if assets[key]["kind"] in {"character", "outfit"}]
        if len(set(actors)) != len(actors):
            raise HTTPException(422, "同一人物在一个镜头中只能绑定一个服装造型或基础形象")

    def edit(self, key, episode, number, changes):
        with self.store.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = json.loads(self.record(conn, key)["document"])
            editions.check_track(run,changes.track)
            shot = self.shot(run, episode, number)
            if not self.can_edit_shot(run, shot):
                raise HTTPException(409, "请在提交此镜头的视频生成前编辑分镜")
            if shot.get("parts"):
                raise HTTPException(409, "请编辑整段提示词，或先拆开再修改原分镜")
            if changes.references is not None:
                self.validate_references(run, changes.references)
                if changes.references != shot["references"]:
                    shot.pop("prompt_prepared", None)
            update = changes.model_dump(exclude_none=True,exclude={"track"})
            if changes.staging:
                update["direction"] = changes.staging.describe(changes.seconds)
            elif shot.get("staging"):
                # Preserve timing when older clients change just the selected assets.
                if any(update[name] != shot[name] for name in ("direction", "dialogue", "seconds")):
                    raise HTTPException(409, "请刷新页面，在编辑分镜中修改分时动作与对白")
            self.mark_prompt_changed(shot)
            shot.update(update)
            if not shot["references"] and not shot.get("prompt_prepared"):
                shot.pop("no_reference_confirmed", None)
            self.write(conn, run)
        return self.public(run)

    @staticmethod
    def mark_prompt_changed(shot):
        shot["prompt_revision"] = shot.get("prompt_revision",0)+1
        if shot.get("custom_prompt"):
            shot["prompt_stale"] = True

    @staticmethod
    def can_edit_shot(run, shot):
        return (run["state"] == "review" or run["state"] == "cancelled" and run["phase"] != "plan") and (
            not shot.get("task") and not shot.get("frames"))

    @staticmethod
    def episode(run, position):
        if 1 <= position <= len(run["episodes"]):
            return run["episodes"][position - 1]
        raise HTTPException(404, "找不到该分集")

    @staticmethod
    def shot(run, position, number):
        shots = ScriptDrama.episode(run, position)["shots"]
        for shot in shots:
            if shot["number"] == number:
                return shot
        raise HTTPException(404, "找不到该镜头")

    def render_plan(self, run, scope=None):
        if scope is None:
            scope = run.get("render_scope", {})
        if position := scope.get("episode"):
            episode = self.episode(run, position)
            shots = [self.shot(run, position, scope["shot"])] if "shot" in scope else episode["shots"]
            return [(episode, shots)]
        return [(episode, episode["shots"]) for episode in run["episodes"]]

    def pending_shots(self, run, plan):
        return [shot for episode, shots in plan for shot in shots if not self.shot_ready(run, episode, shot)]

    @staticmethod
    def scope_label(run):
        scope = run.get("render_scope", {})
        if position := scope.get("episode"):
            name = f"第 {position} 集"
            if "shot" in scope:
                segment = ScriptDrama.shot(run,position,scope["shot"])
                end = f"–{segment['last_number']}" if segment.get("parts") else ""
                return f"{name}镜头 {scope['shot']}{end} "
            return name
        return "整剧"

    @staticmethod
    def referenced_assets(run, shots):
        needed = {ref for shot in shots for ref in shot["references"]}
        needed.update(asset["parent"] for asset in run["assets"] if asset["id"] in needed and asset.get("parent"))
        return [asset for asset in run["assets"] if asset["id"] in needed]

    @staticmethod
    def merge_unplanned(run):
        for episode in run["episodes"]:
            chunks = episode["chunks"]
            planned = episode["planned"]
            if len(chunks) - planned > 1:
                chunks[planned:] = [[line for chunk in chunks[planned:] for line in chunk]]

    def recover(self):
        for staged in self.trash.glob("*"):
            try:
                key = str(UUID(staged.name))
                with self.store.project_activity("script-" + key, exclusive=True):
                    self.finish_deletion(key)
            except (ValueError, HTTPException):
                continue
            except (OSError, sqlite3.Error):
                logging.exception("Recovering script drama deletion %s failed", staged.name)
        with self.store.connect() as conn:
            keys = [row[0] for row in conn.execute("SELECT id FROM script_dramas WHERE state IN ('queued','running')")]
        for key in keys:
            self.launch(key)

    def launch(self, key):
        with self.lock:
            if key in self.active:
                return
            self.active.add(key)
        Thread(target=self.work, args=(key,), daemon=True).start()

    def check_stop(self, key):
        with self.store.connect() as conn:
            if conn.execute("SELECT stop_requested FROM script_dramas WHERE id=?", (key,)).fetchone()[0]:
                raise DramaStopped

    def work(self, key):
        directory = self.root / key
        owned = False
        try:
            with self.store.project_activity("script-" + key, wait=True):
                with self.store.connect() as conn:
                    row = conn.execute("SELECT state FROM script_dramas WHERE id=?", (key,)).fetchone()
                if not row or row["state"] not in ACTIVE:
                    return
                directory.mkdir(mode=0o700, exist_ok=True)
                with (directory / "worker.lock").open("a") as worker:
                    try:
                        fcntl.flock(worker, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return
                    owned = True
                    with self.store.connect() as conn:
                        run = json.loads(self.record(conn, key)["document"])
                    if run["state"] not in ACTIVE:
                        return
                    tokens = (run_scope.set(key), project_scope.set((key, run["title"])),
                              run_guard.set(lambda: self.check_stop(key)))
                    try:
                        self.execute(run, directory)
                    finally:
                        run_guard.reset(tokens[2])
                        project_scope.reset(tokens[1])
                        run_scope.reset(tokens[0])
        except OSError:
            logging.exception("Script drama %s could not start its worker", key)
            with self.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT state, document FROM script_dramas WHERE id=?", (key,)).fetchone()
                if row and row["state"] in ACTIVE:
                    run = json.loads(row["document"])
                    run.update(state="failed", error="无法打开项目的工作目录，请检查数据目录权限和可用空间")
                    self.write(conn, run)
        finally:
            with self.lock:
                self.active.discard(key)
            if owned:
                with self.store.connect() as conn:
                    row = conn.execute("SELECT state FROM script_dramas WHERE id=?", (key,)).fetchone()
                if row and row["state"] == "queued":
                    self.launch(key)

    def execute(self, run, directory):
        try:
            if run["phase"] == "assets":
                self.run_asset_queue(run["id"], directory)
                return
            if run.get("busy_image") or run["phase"] != "prompts" and any(
                shot.get("submitting") for episode in run["episodes"] for shot in episode["shots"]
            ):
                run.pop("busy_image", None)
                for episode in run["episodes"]:
                    for shot in episode["shots"]:
                        shot.pop("submitting", None)
                raise SubmissionFailure("上次生成提交时工作台已退出，请在供应商处核对任务和费用后继续")
            check_run_active()
            if run["phase"] == "prompts" and not run.get("prompt_video_return"):
                run["prompt_video_closed"] = False
            run["state"] = "running"
            self.save(run)
            if run["phase"] == "plan":
                with self.production.capacity:
                    self.plan(run)
                run.update(state="review", message="分镜已拆解，可核对原文、镜头和参考资产")
            elif run["phase"] == "prompts":
                self.execute_prompt_phase(run, directory)
            else:
                self.render(run, directory)
                check_run_active()
                if run.get("render_scope"):
                    message = "队列中的分段已生成" if run.get("render_queue") else f"{self.scope_label(run)}已生成"
                    run.update(state="review", message=message)
                else:
                    run.update(state="complete", message="成片已生成")
        except DramaStopped:
            message = ("提示词生成已暂停，继续时会跳过已保存的段" if run["phase"] == "prompts"
                       else "制作已暂停，继续时会复用已保存的结果和视频任务")
            run.update(state="stopped", message=message)
        except (ModelFailure, ServiceFailure) as exc:
            if isinstance(exc, ModelFailure):
                message = exc.for_test()
            elif isinstance(exc, ImageRejected):
                message = " · ".join(filter(None, (str(exc), exc.diagnostic.get("detail"))))
            else:
                message = str(exc)
            run.update(state="failed", error=message)
        except httpx.HTTPError:
            run.update(state="failed", error="模型连接或产物下载中断，请检查网络后继续制作")
        except (OSError, subprocess.SubprocessError):
            logging.exception("Script drama %s could not process local media", run["id"])
            run.update(state="failed", error="本地素材读写或编码失败，请检查 FFmpeg 和可用磁盘空间后继续")
        except Exception:
            logging.exception("Script drama %s failed", run["id"])
            run.update(state="failed", error="剧本制作中断，请根据当前环节检查模型配置和工作台日志")
        if run["phase"] == "assets":
            with self.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = json.loads(self.record(conn, run["id"])["document"])
                current.pop("busy_image", None)
                current.pop("active_asset", None)
                current.update(state=run["state"], finished_at=datetime.now(timezone.utc).isoformat())
                if run["state"] == "failed":
                    current["error"] = run["error"]
                else:
                    current["message"] = "出图已暂停，继续后将处理剩余资产"
                self.write(conn, current)
            return
        run.pop("active_shot", None)
        run.pop("video_poll", None)
        run["finished_at"] = datetime.now(timezone.utc).isoformat()
        self.save(run)

    def execute_prompt_phase(self, run, directory):
        finished = Event()
        if run.get("prompt_video_return"):
            finished.set()
            self.prompt_video_worker(run["id"], directory, finished)
            run.update(run.pop("prompt_video_return"))
            return
        with ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(copy_context().run, self.prompt_video_worker, run["id"], directory, finished)
            try:
                self.prepare_prompts(run, directory)
                run["message"] = f"{self.scope_label(run)}提示词已保存"
            finally:
                run["prompt_video_closed"] = True
                try:
                    self.save(run)
                finally:
                    finished.set()
                worker.result()
        check_run_active()
        restore_output = run.pop("prompt_output_available", False)
        rewritten = run.pop("regenerating", False)
        run.pop("prompt_jobs", None)
        run.pop("prompt_completed", None)
        run.update(state="complete" if restore_output else "review",
                   message=f"{self.scope_label(run)}提示词已保存，"
                           + ("已为出片段保存新草稿" if rewritten else "可核对提示词并生成视频"))

    def prompt_video_worker(self, key, directory, finished):
        while True:
            closing = finished.is_set()
            with self.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                run = json.loads(self.record(conn, key)["document"])
                job = run.get("prompt_video")
                queue = run.get("prompt_video_queue", [])
                if queue and job and job["state"] == "complete":
                    job = run["prompt_video"] = queue.pop(0)
                    self.write(conn, run)
                elif closing and (not job or job["state"] not in ACTIVE):
                    run["prompt_video_closed"] = True
                    self.write(conn, run)
                    return
            if job and job["state"] in ACTIVE:
                self.render_prompt_video(run, job, directory)
            else:
                finished.wait(0.5)

    def render_prompt_video(self, run, job, directory):
        position, number = job["episode"], job["shot"]
        shot = self.shot(run, position, number)

        def save_video(checkpoint):
            job["submitted"] = bool(shot.get("task"))
            if "video_poll" in checkpoint:
                job["poll"] = checkpoint["video_poll"]
            with self.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                saved = json.loads(self.record(conn, run["id"])["document"])
                self.copy_fields(self.shot(saved, position, number), shot, VIDEO_CHECKPOINT)
                saved["prompt_video"] = job
                self.write(conn, saved)

        try:
            check_run_active()
            if shot.get("submitting") and not shot.get("task"):
                shot.pop("submitting", None)
                raise SubmissionFailure("上次提交时工作台已退出，请先在供应商处核对任务")
            job.update(state="running", poll=dict(stage="preparing", checked_at=datetime.now(timezone.utc).isoformat()))
            save_video(run)
            if not self.shot_ready(run, self.episode(run, position), shot):
                settings = job["settings"]
                if not shot.get("task"):
                    self.require_video_review(run, [shot])
                with self.store.connect() as conn:
                    video, video_keys = self.generation_connections(conn, settings, [shot])
                videos = self.production.video_services(video, video_keys)
                gateway = SeedanceAssetLibrary(videos, self.production.root.parent / "seedance-assets") if (
                    video.uses_seedance_asset_library() and shot["references"]) else None
                destination = self.shot_path(editions.media_dir(directory, run), position, number)
                destination.parent.mkdir(exist_ok=True, parents=True)
                assets = {asset["id"]: asset for asset in run["assets"]}
                self.render_shot({**run, **settings}, shot, destination, assets, directory, videos, gateway, save=save_video)
            job.update(state="complete", finished_at=datetime.now(timezone.utc).isoformat())
        except DramaStopped:
            job["state"] = "stopped"
        except HTTPException as exc:
            job.update(state="failed", error=exc.detail)
        except ServiceFailure as exc:
            job.update(state="failed", error=str(exc))
        except httpx.HTTPError:
            job.update(state="failed", error="视频连接中断，可继续查询已提交的任务")
        except Exception:
            logging.exception("Script drama %s could not render segment %d-%d during prompt work", run["id"], position, number)
            job.update(state="failed", error="视频制作中断，请检查工作台日志后重试")
        save_video(run)

    def plan(self, run):
        try:
            config = self.production.settings().current_llm("default")
        except (NotFound, KeyError, ValueError) as exc:
            raise ServiceFailure("请先在模型配置中保存默认文本模型，再继续解析剧本") from exc
        self.merge_unplanned(run)
        previous = []
        registered = {name_key(asset["name"]): asset for asset in run["assets"]}
        by_id = {asset["id"]:asset for asset in run["assets"]}
        latest_outfits = {}

        def record_looks(shot):
            for key in shot["references"]:
                asset = by_id[key]
                if asset["kind"] == "outfit":
                    latest_outfits[asset["parent"]] = key
                elif asset["kind"] == "character":
                    latest_outfits.pop(key, None)

        for episode in run["episodes"]:
            for shot in episode["shots"]:
                record_looks(shot)
            for chunk in episode["chunks"][episode["planned"]:]:
                check_run_active()
                run["message"] = f"正在整集解析《{episode['title']}》" if not episode["planned"] else (
                    f"正在继续解析《{episode['title']}》的剩余原文")
                self.save(run)
                last_shots = (previous + episode["shots"])[-4:]
                same_episode = episode["shots"][-1] if episode["shots"] else None
                context = dict(title=run["title"], episode=episode["title"], language=run["language"],
                               ratio=run["ratio"], style=run["style"],
                               prior_context=[dict(title=shot["title"], direction=shot["direction"]) for shot in last_shots],
                               assets=relevant_assets(run["assets"], chunk, same_episode, latest_outfits),
                               source_lines=[dict(number=index, text=line) for index, line in enumerate(chunk, 1)])
                breakdown = director.ask(config, PLAN_INSTRUCTIONS, context, [], ScriptBreakdown)
                clash = next((asset for asset in breakdown.assets
                              if (existing := registered.get(name_key(asset.name))) and existing["kind"] != asset.kind), None)
                if clash:
                    raise ServiceFailure(f"资产「{clash.name}」与已有资产同名但类型不同，请继续解析以重试当前原文段")
                for asset in sorted(breakdown.assets, key=lambda item:item.kind == "outfit"):
                    name = name_key(asset.name)
                    if name in registered:
                        continue
                    number = len(run["assets"]) + 1
                    stored = dict(id=number, **asset.model_dump(exclude={"character"}))
                    if asset.character:
                        stored["parent"] = registered[name_key(asset.character)]["id"]
                    registered[name] = by_id[number] = stored
                    run["assets"].append(stored)
                offset = 0
                for shot in breakdown.shots:
                    data = shot.model_dump(exclude={"end_line", "references"})
                    data["references"] = [registered[name_key(name)]["id"] for name in shot.references]
                    data["source"] = "\n".join(chunk[offset:shot.end_line])
                    data["number"] = len(episode["shots"]) + 1
                    episode["shots"].append(data)
                    record_looks(data)
                    offset = shot.end_line
                episode["planned"] += 1
                self.save(run)
            previous = episode["shots"][-4:]
        self.finalize_looks(run)
        check_run_active()

    def prepare_prompts(self, run, directory):
        config = self.production.model_config("storyboard")
        assets = {asset["id"]: asset for asset in run["assets"]}
        jobs = run.get("prompt_jobs")
        if jobs is None:
            # Older fill-only jobs did not persist their target list.
            jobs = [(ep["position"], shot["number"]) for ep, group in self.render_plan(run) for shot in group
                    if not (shot.get("frames") or shot.get("task") or shot.get("custom_prompt") or self.prompt_ready(shot))]
            run.update(prompt_jobs=jobs, prompt_completed=[])
        # Older queues completed in order. Convert their count into explicit completed jobs.
        completed = run.setdefault("prompt_completed", jobs[:run["prompt_done"]])
        finished_keys = {tuple(job) for job in completed}
        remaining = iter(job for job in jobs if tuple(job) not in finished_keys)
        running = {}
        failure = None
        with ThreadPoolExecutor(max_workers=PROMPT_CONCURRENCY) as pool:
            while True:
                while failure is None and len(running) < PROMPT_CONCURRENCY:
                    job = next(remaining, None)
                    if job is None:
                        break
                    position, number = job
                    episode = self.episode(run, position)
                    shot = self.shot(run, position, number)
                    index = episode["shots"].index(shot)
                    previous_direction = None
                    if index:
                        previous = episode["shots"][index - 1]
                        previous_direction = previous.get("prompt_draft", previous)["direction"]
                    future = pool.submit(copy_context().run, self.analyze_prompt,
                                         config, run, shot, assets, directory, previous_direction)
                    label = f"{number}–{shot['last_number']}" if shot.get("parts") else str(number)
                    running[future] = (job, shot, f"《{episode['title']}》镜头 {label}")
                if not running:
                    break
                labels = "、".join(label for _, _, label in running.values())
                status = "正在保存已提交的提示词" if failure else "正在编写分镜提示词"
                run["message"] = f"{status} · {labels}"
                self.save(run)
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    job, shot, label = running.pop(future)
                    try:
                        result = future.result()
                        self.save_prompt_result(run, shot, result, assets, directory)
                    except Exception as exc:
                        # Stop taking new work, then keep successful results already in flight.
                        if failure is None:
                            failure = (exc, label)
                    else:
                        completed.append(job)
                        run["prompt_done"] += 1
                        self.save(run)
        check_run_active()
        if failure is not None:
            error, label = failure
            run["message"] = f"{label} · 分镜提示词生成中断"
            raise error

    def analyze_prompt(self, config, run, shot, assets, directory, previous_direction):
        check_run_active()
        try:
            self.require_asset_review(run, [shot], writing=True)
        except HTTPException as exc:
            raise ServiceFailure(exc.detail) from exc
        pictures = [(f"Picture {i} · {assets[key]['kind']} · {assets[key]['name']}", artwork.current_path(directory, assets[key]))
                    for i,key in enumerate(shot["references"],1)]
        fields = ("source","seconds","direction","dialogue")
        context = {key:shot[key] for key in fields}
        if parts := shot.get("parts"):
            original_refs = {key for part in parts for key in part["references"]}
            slots = {ref:i for i,ref in enumerate(shot["references"],1)}
            additions = [ref for ref in slots if ref not in original_refs]
            context = dict(windows=[dict(**{key:part[key] for key in fields}, number=part["number"],
                            pictures=[slots[ref] for ref in part["references"]+additions if ref in slots]) for part in parts])
            context["cast_by_picture"] = {
                i:assets[assets[key].get("parent",key)]["name"] for i,key in enumerate(shot["references"],1)
                if assets[key]["kind"] in {"character","outfit"}}
        context.update(style=run["style"],ratio=run["ratio"],language=run["language"])
        h3 = self.shot_video_scope(run, shot).get("video_family") == "minimax-h3"
        language_rule = H3_SHOOTING_LANGUAGE if h3 else SCRIPT_SHOOTING_LANGUAGE
        if h3:
            context["english_names"] = sorted({name for key in shot["references"]
                                               for name in (assets[key]["name"], actor_name(assets[key]))})
        if previous_direction is not None:
            context["previous_direction"] = previous_direction
        with self.prompt_capacity:
            check_run_active()
            plan = director.ask(config, SHOOTING_INSTRUCTIONS+"\n"+language_rule, context, pictures,
                                ShootingSequence if parts else ShootingPlan)
        if parts:
            takes, dialogue, directions = [], [], []
            offset = 0
            for part, take, window in zip(parts, plan.shots, context["windows"], strict=True):
                refs = [shot["references"][slot-1] for slot in window["pictures"]]
                takes.append(dict(**take.model_dump(),seconds=part["seconds"],references=refs))
                directions.append(f"镜头 {part['number']}（第 {offset} 秒起）\n"+take.staging.describe(part["seconds"]))
                dialogue.extend(dict(**line.model_dump(exclude={"start","end"}),start=round(line.start+offset,3),
                                     end=round(line.end+offset,3)) for line in take.dialogue)
                offset += part["seconds"]
            result = dict(takes=takes, direction="\n".join(directions),dialogue=dialogue,visual_style=plan.visual_style)
        else:
            result = dict(**plan.model_dump(), direction=plan.staging.describe(shot["seconds"]))
        return result

    def save_prompt_result(self, run, shot, result, assets, directory):
        if shot.get("frames"):
            # A completed take and its reconstructed legacy prompt remain immutable.
            result["versions"] = self.snapshot_references(directory, [assets[k] for k in shot["references"]])
            shot["prompt_draft"] = result
        else:
            if run.get("regenerating"):
                settings = self.shot_video_scope(run,shot)
                shot["previous_prompt"] = shot.get("custom_prompt") or self.make_prompt(
                    settings,shot,[assets[k] for k in shot["references"]])
            shot.pop("custom_prompt",None)
            shot.pop("prompt_stale",None)
            shot.update(**result, prompt_prepared=True)
        shot["prompt_revision"] = shot.get("prompt_revision",0)+1

    @classmethod
    def finalize_looks(cls, run):
        # Some planners still return a bare character. Give those shots a reusable
        # wardrobe without adding another image reference to the video request.
        shots = [shot for episode in run["episodes"] for shot in episode["shots"]]
        assets = run["assets"]
        defaults = {a["parent"]: a["id"] for a in assets if a.get("parent")
                    and name_key(a["name"]).endswith("/默认造型")}
        bare = {ref for shot in shots for ref in shot["references"]}
        next_id = max((a["id"] for a in assets), default=0)
        for actor in list(assets):
            if actor["kind"] != "character" or actor["id"] not in bare or actor["id"] in defaults:
                continue
            next_id += 1
            defaults[actor["id"]] = next_id
            assets.append(dict(id=next_id, name=actor["name"]+" / 默认造型", parent=actor["id"], kind="outfit",
                               description="沿用基础角色的身份和体型，根据剧情与人物设定设计一套固定服装。"+actor["description"]))
        for shot in shots:
            shot["references"] = [defaults.get(ref,ref) for ref in shot["references"]]
        run["assets"] = cls.referenced_assets(run, shots)

    @staticmethod
    def make_prompt(run, shot, assets):
        if shot.get("staging") or shot.get("takes"):
            return shooting_prompt(run, shot, assets)
        # Legacy plans lack timed direction. Keep historical reconstruction faithful.
        family = run["video_family"]
        prompt = [f"Visual style: {run['style']}" if run["style"] else "",
                  f"{shot['seconds']} seconds. {shot['direction']}"]
        for index, asset in enumerate(assets, 1):
            label = native_av.reference_label(family).format(index)
            prompt.append(f"{label} is the {asset['kind']} reference for {asset['name']}. Keep its visual identity consistent.")
        if shot["dialogue"]:
            prompt.append("Speak only the following lines in order, word for word in their original language. "
                          "Match each speaker and synchronize only on-screen dialogue.")
            modes = {"onscreen": "on-screen dialogue", "voiceover": "voice-over narration, no lip motion",
                     "offscreen": "heard from outside the frame, no visible speaker"}
            for line in shot["dialogue"]:
                dialogue = video_prompt.h3_dialogue_tag(line["text"], run["language"]) if family == "minimax-h3" else f"“{line['text']}”"
                prompt.append(f"{line['speaker']} ({modes[line['mode']]}): {dialogue}")
        else:
            prompt.append("This shot has no spoken dialogue.")
        prompt.append("Use only natural scene ambience and relevant sound effects. No music, captions, logos or watermarks.")
        return "\n".join(filter(None, prompt))

    @staticmethod
    def reference_path(directory, number, revision):
        return directory / f"reference-{number}-{revision}.image"

    @staticmethod
    def shot_path(directory, episode, number, version=1):
        suffix = f"-v{version}" if version>1 else ""
        return directory / f"episode-{episode}" / f"shot-{number}{suffix}.mp4"

    @staticmethod
    def output_path(directory, item):
        revision = item.get("output_revision",0)
        return directory / (f"final-{revision}.mp4" if revision else "final.mp4")

    def shot_ready(self, run, episode, shot):
        return bool(shot.get("frames") and not shot.get("retaking") and self.shot_path(
            editions.media_dir(self.root/run["id"],run), episode["position"], shot["number"],
            shot.get("selected_version",1)).is_file())

    def run_asset_queue(self, key, directory):
        # Load the latest document on either side of each slow model call. Other cards can
        # accept edits, approvals and queue additions without a stale worker overwriting them.
        while True:
            with self.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = self.record(conn, key)
                run = json.loads(row["document"])
                if run.get("busy_image"):
                    raise SubmissionFailure("上次图片请求中断，请在供应商处核对费用后继续")
                if "asset_queue" not in run:
                    assets = self.referenced_assets(run, self.pending_shots(run, self.render_plan(run)))
                    run["state"] = "review"
                    self.enqueue_assets(run, assets, run.get("render_scope", {}), run.get("redraw_asset_id"), False)
                if not run["asset_queue"]:
                    waiting = run.pop("asset_waiting", False)
                    message = "请先核准角色基础形象，再生成该角色的服装造型" if waiting else "参考图已就绪，请查看并核准"
                    if "asset_return" in run:
                        run.update(state="stopped", phase="render", render_scope=run.pop("asset_return"))
                    elif run.pop("prompt_output_available", False):
                        run.update(state="complete", phase="render")
                    else:
                        run.update(state="review")
                    run.update(message=message, finished_at=datetime.now(timezone.utc).isoformat())
                    self.write(conn, run)
                    return
                if row["stop_requested"]:
                    raise DramaStopped
                number = run["asset_queue"][0]
                asset = next(a for a in run["assets"] if a["id"] == number)
                parent = next((a for a in run["assets"] if a["id"] == asset.get("parent")), None)
                if asset.get("parent") and not (
                    parent and parent.get("approved") and artwork.available(directory, parent)
                ):
                    raise ServiceFailure("请先核准角色基础形象，再生成服装造型")
                edit = run.get("asset_edits", {}).get(str(number))
                verb = "编辑" if edit else "生成"
                run.update(state="running", active_asset=number, busy_image=True,
                           message=f"正在{verb}{ASSET_LABELS[asset['kind']]}参考图 · {asset['name']}")
                self.write(conn, run)
            with self.store.connect() as conn:
                profile, keys = self.production.profile(conn), self.production.keys(conn)
            image_key = "ark" if profile.image_provider == "seedream" else "openai"
            if not (profile.image_model() and keys.get(image_key)):
                raise ServiceFailure("请在模型配置中保存并应用图片模型，以生成分镜参考图")
            if edit:
                entry = artwork.find(asset, edit["source"])
                if not entry:
                    raise ServiceFailure("编辑底图已不可用，请重新选择图片")
                source = artwork.version_path(directory, asset, entry)
                prompt, size = storyboard.image_edit_request(source, edit["note"])
            else:
                prompt = asset.get("prompt") or self.asset_template(run, asset["kind"]).replace("{description}", asset["description"])
                size = (1536, 1024) if asset["kind"] in {"character","outfit"} else (
                    (1024, 768) if asset["kind"] == "location" else (1024, 1024))
                source = artwork.current_path(directory, parent) if parent else None
            candidate = directory / f"asset-{number}-candidate.image"
            candidate.unlink(missing_ok=True)
            self.render_image(self.production.media_services(profile, keys), candidate, prompt, size, source)
            with self.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                run = json.loads(self.record(conn, key)["document"])
                asset = next(a for a in run["assets"] if a["id"] == number)
                artwork.store_image(directory, asset, candidate, prompt, parent, edit)
                run.get("asset_edits", {}).pop(str(number), None)
                run["asset_queue"].pop(0)
                run.pop("busy_image", None)
                run.pop("active_asset", None)
                self.write(conn, run)

    def render(self, run, directory):
        self.render_scope(run, directory, run.get("render_scope", {}))
        while True:
            check_run_active()
            with self.store.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                saved = json.loads(self.record(conn, run["id"])["document"])
                self.copy_fields(run, saved, ("render_queue",))
                pending = next((entry for entry in run.get("render_queue", [])
                                if not self.queued_video_ready(run, entry)), None)
                if pending is None:
                    # Close admissions in the same transaction as checking for new work.
                    saved["render_queue_closed"] = run["render_queue_closed"] = True
                    self.write(conn, saved)
                    return
            scope = {"episode": pending["episode"], "shot": pending["shot"]}
            shot = self.shot(run, scope["episode"], scope["shot"])
            if "from_version_count" in pending and not shot.get("retaking"):
                editions.start_retake(shot)
                self.save(run)
            self.render_scope(run, directory, scope)

    def queued_video_ready(self, run, entry):
        episode = self.episode(run, entry["episode"])
        shot = self.shot(run, episode["position"], entry["shot"])
        if "from_version_count" in entry and len(editions.versions(shot)) <= entry["from_version_count"]:
            return False
        return self.shot_ready(run, episode, shot)

    def render_scope(self, run, directory, scope):
        plan = self.render_plan(run, scope)
        pending = {(episode["position"], shot["number"]): shot for episode, shots in plan for shot in shots
                   if not self.shot_ready(run, episode, shot)}
        if pending:
            # Future shots may acquire approved references during a running batch.
            assets = {asset["id"]: asset for asset in run["assets"]}
            try:
                self.require_video_review(run, [shot for shot in pending.values() if not shot.get("task")])
            except HTTPException as exc:
                raise ServiceFailure(exc.detail) from exc
        media = editions.media_dir(directory,run)
        combined = []
        for episode, shots in plan:
            position = episode["position"]
            episode_folder = media / f"episode-{position}"
            episode_folder.mkdir(exist_ok=True,parents=True)
            for shot in shots:
                check_run_active()
                if (position, shot["number"]) in pending:
                    take = len(shot["video_versions"])+1 if shot.get("retaking") else shot.get("selected_version",1)
                    destination = self.shot_path(media,position,shot["number"],take)
                    run["active_shot"] = dict(episode=position, shot=shot["number"])
                    end = f"–{shot['last_number']}" if shot.get("parts") else ""
                    run["message"] = f"《{episode['title']}》镜头 {shot['number']}{end}"
                    run["video_poll"] = dict(stage="preparing", checked_at=datetime.now(timezone.utc).isoformat())
                    self.save(run)
                    settings = self.shot_video_scope(run,shot)
                    with self.store.connect() as conn:
                        video, video_keys = self.generation_connections(conn,settings,[shot])
                    videos = self.production.video_services(video,video_keys)
                    gateway = SeedanceAssetLibrary(videos, self.production.root.parent / "seedance-assets") if (
                        video.uses_seedance_asset_library() and shot["references"]) else None
                    self.render_shot(run, shot, destination, assets, directory, videos, gateway)
                    run.pop("active_shot")
                    run.pop("video_poll", None)
            check_run_active()
            if not all(self.shot_ready(run, episode, shot) for shot in episode["shots"]):
                if not scope.get("shot"):
                    raise ServiceFailure(f"第 {position} 集有镜头文件缺失，请继续制作以补齐后合成")
                continue
            inputs = [(self.shot_path(media, position, shot["number"],shot.get("selected_version",1)), shot["frames"])
                      for shot in episode["shots"]]
            episode_output = self.output_path(episode_folder,episode)
            if not episode["complete"] or not episode_output.is_file():
                run["message"] = f"正在合成《{episode['title']}》"
                self.save(run)
                native_av.assemble_takes(inputs, {}, episode_output)
                episode.update(complete=True, frames=sum(frames for _, frames in inputs))
                self.save(run)
            combined.extend(inputs)
        if scope:
            return
        check_run_active()
        output = self.output_path(media,run)
        run["message"] = "正在合成整剧"
        self.save(run)
        if len(run["episodes"]) == 1:
            if not output.is_file():
                output.hardlink_to(self.output_path(media / "episode-1",run["episodes"][0]))
        elif not output.is_file():
            native_av.assemble_takes(combined, {}, output)
        run["frames"] = sum(frames for _, frames in combined)

    def render_image(self, services, destination, prompt, size, reference=None):
        with self.production.image_capacity:
            check_run_active()
            try:
                services.image(None, reference, prompt, size, destination)
                streams = render_media.probe(destination, "-show_entries", "stream=codec_type").get("streams", [])
                if not any(item["codec_type"] == "video" for item in streams):
                    raise ValueError("invalid image")
            except (ValueError, subprocess.CalledProcessError) as exc:
                destination.unlink(missing_ok=True)
                raise ServiceFailure("图片模型没有返回有效参考图，请继续制作以重试") from exc
            except httpx.HTTPError as exc:
                raise SubmissionFailure("图片请求中断，请在供应商处核对任务和费用后继续") from exc

    def snapshot_references(self, directory, selected):
        # Keep submitted references accessible even after deletion from the gallery.
        versions = []
        for asset in selected:
            reference = artwork.current_path(directory, asset)
            revision = asset.get("image_revision", 0)
            snapshot = self.reference_path(directory, asset["id"], revision)
            try:
                snapshot.hardlink_to(reference)
            except FileExistsError:
                pass
            versions.append(dict(id=asset["id"], revision=revision))
        return versions

    def render_shot(self, run, shot, destination, assets, directory, videos, gateway, *, save=None):
        save = save or self.save
        settings = self.shot_video_scope(run,shot)
        raw = destination.with_suffix(".raw.mp4")
        if not shot.get("task"):
            raw.unlink(missing_ok=True)
            selected = [assets[ref] for ref in shot["references"]]
            references = [artwork.current_path(directory, asset) for asset in selected]
            low, high, limit = VIDEO_LIMITS[settings["video_family"]]
            if not low <= shot["seconds"] <= high or len(references) > limit:
                raise ServiceFailure("镜头时长或参考图数量超出视频模型限制")
            if not references and videos.profile.video_protocol() == "h3-comfyui":
                raise ServiceFailure("自部署 H3 需要参考图，请先绑定并核准参考资产")
            versions = self.snapshot_references(directory,selected)
            if gateway and selected:
                references = gateway.prepare([GatewayReference(ref, asset["kind"] in {"character", "outfit"})
                                              for ref, asset in zip(references, selected)])
            prompt = shot.get("custom_prompt") or self.make_prompt(settings, shot, selected)
            shot.update(sent_prompt=prompt, sent_references=versions, sent_model=settings["video_model"],
                        sent_family=settings["video_family"], sent_resolution=settings["video_resolution"])
        with video_slot(self.production.root, self.production.video_concurrency):
            if not shot.get("task"):
                self.production.submit_once(run, shot, "task", lambda: videos.submit_video(
                    prompt, references, shot["seconds"], run["ratio"]), save=save)
            if not raw.is_file():
                try:
                    def report(stage, error=None, failures=0):
                        now = datetime.now(timezone.utc).isoformat()
                        poll = run.setdefault("video_poll", {})
                        poll.update(stage=stage, checked_at=now, error=error, failures=failures)
                        if not error and stage not in {"checking","unconfirmed","processing"}:
                            poll["last_success"] = now
                        save(run)
                    report("checking")
                    url = videos.await_video(shot["task"], on_poll=report)
                    report("downloading")
                except Rejected:
                    shot.pop("task", None)
                    save(run)
                    raise
                check_run_active()
                videos.download(url, raw)
            check_run_active()
            try:
                streams = render_media.probe(raw, "-show_entries", "stream=codec_type").get("streams", [])
                has_audio = any(stream["codec_type"] == "audio" for stream in streams)
                duration = shot["seconds"]
                frames = native_av.conform_av(raw, destination, {}, duration * render_media.FPS, duration,
                                              keep_duration=True,
                                              audio_mode="generate" if has_audio or shot["dialogue"] else "none")
            except (ValueError, subprocess.CalledProcessError, IndexError, StopIteration) as exc:
                shot.pop("task", None)
                raw.unlink(missing_ok=True)
                save(run)
                raise ServiceFailure("该镜头返回的画面、时长或对白音轨不完整，请继续制作以重试") from exc
            videos.record_video_duration(shot["task"], frames / render_media.FPS)
            shot["frames"] = frames
            if shot.get("retaking"):
                editions.finish_retake(run,self.episode(run,run["active_shot"]["episode"]),shot)
                run.pop("prompt_output_available",None)
            save(run)
            raw.unlink(missing_ok=True)


def drama_router(store, production):
    manager = ScriptDrama(store, production)

    @asynccontextmanager
    async def lifespan(_app):
        manager.recover()
        yield

    router = APIRouter(prefix="/api/script-dramas", lifespan=lifespan)

    @router.get("")
    def projects():
        return manager.list()

    @router.post("", status_code=201)
    def create(edit: ScriptImport):
        return manager.create(edit)

    @router.get("/video-models")
    def models():
        return manager.model_choices()

    @router.post("/import")
    async def upload(request: Request, filename: str = Query(min_length=1, max_length=255)):
        filename = Path(filename.replace("\\", "/")).name
        data = bytearray()
        try:
            async for chunk in request.stream():
                if len(data) + len(chunk) > UPLOAD_LIMIT:
                    raise HTTPException(413, "剧本文件不能超过 5 MB")
                data.extend(chunk)
        except ClientDisconnect as exc:
            raise HTTPException(400, "剧本上传已中断，请重试") from exc
        try:
            return dict(script=await run_in_threadpool(read_script, filename, bytes(data)), filename=filename)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @router.get("/{key}")
    def project(key: UUID):
        return manager.get(str(key))

    @router.delete("/{key}", status_code=204)
    def delete(key: UUID):
        manager.delete(str(key))
        return Response(status_code=204)

    @router.get("/{key}/source")
    def source(key: UUID):
        with store.connect() as conn:
            return dict(script=manager.record(conn, str(key))["script"])

    @router.put("/{key}/episodes/{position}/shots/{number}")
    def edit_shot(key: UUID, position: int, number: int, edit: ShotEdit):
        return manager.edit(str(key), position, number, edit)

    @router.get("/{key}/episodes/{position}/shots/{number}/prompt")
    def video_prompt_details(key: UUID, position: int, number: int, version: int | None = None, track: str | None = None):
        return manager.video_prompt_details(str(key),position,number,version,track)

    @router.put("/{key}/episodes/{position}/shots/{number}/prompt")
    def save_video_prompt(key: UUID, position: int, number: int, edit: ShotVideoEdit):
        return manager.edit_video(str(key),position,number,edit)

    @router.post("/{key}/generate")
    def generate(key: UUID, edit: GenerationEdit):
        return manager.command(str(key), "generate", edit)

    @router.post("/{key}/prepare-prompts")
    def prepare_prompts(key: UUID, edit: PromptRequest):
        return manager.command(str(key), "prepare prompts", edit)

    @router.post("/{key}/arrange")
    def arrange(key: UUID, edit: GenerationEdit):
        return manager.command(str(key), "arrange", edit)

    @router.post("/{key}/merge-preview")
    def merge_preview(key: UUID, edit: MergePreview):
        return manager.merge_preview(str(key), edit)

    @router.post("/{key}/tracks")
    def switch_track(key: UUID, edit: TrackSwitch):
        return manager.switch_track(str(key),edit)

    @router.post("/{key}/episodes/{position}/shots/{number}/select-version")
    def select_take(key: UUID, position: int, number: int, edit: TakeSelection):
        return manager.select_take(str(key),position,number,edit)

    @router.post("/{key}/prepare-assets")
    def prepare_assets(key: UUID, edit: AssetReviewEdit):
        return manager.command(str(key), "prepare assets", edit)

    @router.post("/{key}/confirm-assets")
    def confirm_assets(key: UUID, edit: AssetReviewEdit):
        return manager.command(str(key), "confirm assets", edit)

    @router.post("/{key}/resume")
    def resume(key: UUID):
        return manager.command(str(key), "resume")

    @router.post("/{key}/stop")
    def stop(key: UUID):
        return manager.command(str(key), "stop")

    @router.post("/{key}/cancel")
    def cancel(key: UUID):
        return manager.command(str(key), "cancel")

    @router.post("/{key}/restart")
    def restart(key: UUID):
        return manager.command(str(key), "restart")

    @router.post("/{key}/assets/{number}/outfits")
    def add_outfit(key: UUID, number: int, edit: OutfitEdit):
        return manager.add_outfit(str(key), number, edit)

    @router.put("/{key}/assets/{number}/prompt")
    def edit_asset_prompt(key: UUID, number: int, edit: AssetPromptEdit):
        return manager.edit_asset(str(key), number, edit)

    @router.post("/{key}/assets/{number}/versions")
    def edit_asset_version(key: UUID, number: int, edit: AssetVersionEdit):
        return manager.edit_asset(str(key), number, edit)

    @router.get("/{key}/assets/{number}/references/{revision}")
    def reference_image(key: UUID, number: int, revision: int):
        path = manager.reference_path(manager.root / str(key), number, revision)
        if not path.is_file():
            raise HTTPException(404, "找不到该镜头的参考图版本")
        with path.open("rb") as handle:
            return FileResponse(path, media_type=image_type(handle.read(16)))

    @router.get("/{key}/assets/{number}")
    def image(key: UUID, number: int, v: int | None = Query(default=None, ge=0)):
        with manager.store.connect() as conn:
            run = json.loads(manager.record(conn, str(key))["document"])
        asset = next((item for item in run["assets"] if item["id"] == number), None)
        if not asset or (v is None and not asset.get("ready")):
            raise HTTPException(404, "参考图尚未生成")
        entry = artwork.find(asset, v if v is not None else asset.get("image_revision", 0))
        if not entry:
            raise HTTPException(404, "找不到该图片版本")
        path = artwork.version_path(manager.root / str(key), asset, entry)
        if not path.is_file():
            raise HTTPException(404, "本地参考图文件缺失")
        with path.open("rb") as handle:
            return FileResponse(path, media_type=image_type(handle.read(16)))

    def video_file(path, title, download=False):
        if not path.is_file():
            raise HTTPException(404, "本地视频文件缺失")
        title = re.sub(r'[\r\n/\\]+', " ", title).strip()
        return FileResponse(path, media_type="video/mp4", filename=title + ".mp4",
                            content_disposition_type="attachment" if download else "inline")

    @router.get("/{key}/episodes/{position}/shots/{number}/video")
    def shot_video(key: UUID, position: int, number: int, version: int | None = None, track: str | None = None):
        run = manager.get(str(key))
        shot = manager.shot(run, position, number)
        if not shot.get("frames"):
            raise HTTPException(404, "镜头视频尚未生成")
        editions.check_track(run,track)
        take = shot["versions"]["selected"] if version is None else version
        if not 1 <= take <= len(shot["versions"]["items"]):
            raise HTTPException(404,"未找到该段视频版本")
        return video_file(manager.shot_path(editions.media_dir(manager.root/str(key),run),position,number,take),shot["title"])

    @router.get("/{key}/episodes/{position}/video")
    def episode_video(key: UUID, position: int, download: bool = False, track: str | None = None):
        run = manager.get(str(key))
        ep = manager.episode(run, position)
        if not ep["complete"]:
            raise HTTPException(404, "分集成片尚未生成")
        editions.check_track(run,track)
        folder = editions.media_dir(manager.root/str(key),run) / f"episode-{position}"
        return video_file(manager.output_path(folder,ep),
                          f"{run['title']} - {ep['title']}", download)

    @router.get("/{key}/video")
    def output(key: UUID, download: bool = False, track: str | None = None):
        run = manager.get(str(key))
        if run["state"] != "complete" and not run.get("prompt_output_available"):
            raise HTTPException(404, "整剧成片尚未生成")
        editions.check_track(run,track)
        return video_file(manager.output_path(editions.media_dir(manager.root/str(key),run),run),run["title"],download)

    return router
