"""Approval ledger for market design images and per-shot video keyframes."""
from copy import deepcopy
import json
import math
import subprocess
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import Field

from . import asset_discovery, currency, localized_art, photo_props, production_restart, render_media, story_context
from .brand_design import brand_guide
from .casting_context import casting_cues, casting_sex, scene_context, subject_context, without_clothing_colors
from .domain import StrictModel
from .render_services import ImageRejected, ServiceFailure


CHARACTER_TURNAROUND = "character_turnaround"
LOCALIZED_LOCATION = "localized_location"
LOCALIZED_PROP = "localized_prop"
ASSET_VERSION_FIELDS = (
    "design_format","casting_mode","casting_profile","localized_design","currency_conversions","redraw_note",
    "refs","reference_versions","photo_people","photo_composition","photo_evidence","edited_from_version",
    "generated_at","generation_mode",
)
WHITE_BACKGROUND = (
    "Use a uniform solid pure white (#FFFFFF) background across the entire canvas behind the subject, "
    "rendered as fully opaque white pixels in the delivered image. No transparent background or cutout. "
    "Include the floor and margins. Exclude colored backgrounds, gray tones, gradients, scenery, "
    "horizon lines, contact shadows and cast shadows."
)
EMPTY_LOCATION = (
    "Final requirement for this location asset: every part of the image must show an unoccupied environment. "
    "Use the story and design descriptions to establish the physical layout, including entrances, seating and "
    "clear routes. Leave all positions and seats empty. Exclude visible people, partial bodies, silhouettes, "
    "reflections of people, crowds, portraits and people on screens, including in doorways, windows and the distant background. "
    "Use unpopulated artwork and screen graphics. Omit every person or character action mentioned above."
)
STANDALONE_PROP = (
    "Final requirement for this prop asset: show the complete physical object by itself on the empty background. "
    "Omit holders, hands, fingers, all body parts, mannequins, human silhouettes and reflections around the object. "
    "Use any mentioned handling or interaction only to infer the object's shape, scale, condition or function."
)
TURNAROUND_LAYOUT_TEMPLATE = (
    "Create ONE wide {medium}character turnaround sheet (3:2 or wider), EXACTLY FOUR views. "
    "On the left, show a tight eye-level front-facing head-and-shoulders portrait with white space above the hair. "
    "Include the full head, neck, collarbones and collar. Crop at the upper chest at armpit height or higher, "
    "excluding torso, waist, hands and elbows. {skin_detail}"
    "On the right, show exactly three separate full-body views of the same person, ordered left to right: "
    "straight front, true 90-degree left-side profile, straight back. The three standing views must be "
    "equally scaled, aligned at the feet and visible from head to soles, with clear gaps between silhouettes. "
    "Use the identical face, age, build, hair, outfit and footwear in all views. Use even light, neutral poses, "
    "and clear fabric detail, including the same collar in the close-up. Separate all silhouettes with white space. "
    "Exclude captions, frames, dividers, bags, badge holders, lanyards, carried props and other people. "
    "Keep all hands open and empty. No edge glow or rim-light halos."
)
TURNAROUND_LAYOUT = TURNAROUND_LAYOUT_TEMPLATE.format(
    medium="photographic ", skin_detail="Keep realistic skin texture. "
)
STYLE_NEUTRAL_TURNAROUND_LAYOUT = TURNAROUND_LAYOUT_TEMPLATE.format(medium="", skin_detail="")


def character_context(run,item):
    catalog=run.get("agent",{}).get("assets",[])
    key=item.get("candidate") or item["id"]
    actor=next((a for a in catalog if a["candidate"]==key),{})
    looks=[a for a in catalog if a.get("parent")==key]
    role=subject_context(item["name"],item["note"],actor.get("direction",""))
    evidence=scene_context(actor.get("reason",""))
    lines=[]
    if role:
        lines.append("Role and life-stage cues for this performer: "+role)
    appearance=actor.get("appearance") or {}
    if stage:=appearance.get("life_stage"):
        lines.append("Apparent life stage in the source: "+stage+". Cast within this generation in every view.")
        if stage in {"中年","年长"}:
            lines.append("Choose a visibly mature performer. Keep the natural age cues around the eyes, "
                         "cheeks, mouth, neck and hands under even light.")
    if build:=appearance.get("build"):
        lines.append("Source body build: "+build+". Represent this build in the shoulders, torso, hips and limbs "
                     "consistently in every view, at natural proportions in simple clothing.")
    if presence:=appearance.get("presence"):
        lines.append("Source screen presence: "+presence+". Convey this overall casting impression with natural "
                     "grooming, bearing and expression, using the newly designed face.")
    if evidence:
        lines.append("Scene or family action performed by this character: "+evidence)
    if any("校服" in look["name"]+look.get("direction","") for look in looks):
        lines.append("A school uniform appears in this character's wardrobe. Use the school setting as context.")
    return "\n".join(lines)


def character_gender(item, catalog):
    key=item.get("candidate") or item["id"]
    actor=catalog.get(key,{})
    return (actor.get("appearance") or {}).get("gender") or casting_sex(item.get("name",""))


class CandidateChoice(StrictModel):
    id: UUID
    name: str = Field(min_length=1,max_length=64)

class DesignEdit(StrictModel):
    no_recurring_cast: bool = False
    candidates: list[CandidateChoice] = Field(default_factory=list)
    revision: int = Field(ge=0)
    reset_downstream: bool = False
    action: Literal["asset", "shot", "approve", "activate_version", "delete_version", "redraw", "redraw_all", "redraw_selected", "release","candidates"]
    redraw_mode: Literal["regenerate", "edit"] = "regenerate"
    kind: Literal["characters", "settings", "props"] | None = None
    name: str = Field(default="", max_length=64)
    note: str = Field(default="", max_length=160)
    episode: UUID | None = None
    index: int = Field(default=0, ge=0)
    image_version: UUID | None = None
    image_ids: list[UUID] = Field(default_factory=list)
    approve_parents: list[UUID] = Field(default_factory=list)
    image_id: UUID | None = None
    identity: Literal["recast"] | None = None
    references: list[UUID] = Field(default_factory=list, max_length=12)


def require(condition, message):
    if not condition:
        raise HTTPException(409, message)


def locate(run, eid, index):
    ep = next((e for e in run["episodes"] if e["id"] == str(eid)), None)
    require(ep and 0 <= index < len(ep.get("clips", [])), "找不到该分集的片段")
    return ep, ep["clips"][index]


def asset_task(asset, source, status):
    key=asset["candidate"]
    parent=asset.get("parent")
    return dict(id=key,candidate=key,version=str(uuid4()),kind=asset["kind"],name=asset["name"],
                episode=source["episode"],index=source["index"],sample=source["sample"],note=asset["direction"],
                crop=source["box"],parent=parent,refs=[parent] if parent else [],status=status)


def asset_version_entries(item):
    versions=item.get("asset_versions",[])
    previous=item.get("previous_version")
    if previous and all(entry["version"]!=previous for entry in versions):
        return [*versions,{"version":previous}]
    return versions


def retained_versions(item):
    return [entry for entry in asset_version_entries(item) if not entry.get("deleted")]


def asset_version_snapshot(item, *, approved_refs=None):
    snapshot=dict(version=item["version"],**deepcopy({field:item[field] for field in ASSET_VERSION_FIELDS if field in item}))
    if approved_refs is not None and item.get("refs") and "reference_versions" not in snapshot:
        snapshot["reference_versions"]=approved_refs
    return snapshot


def remember_current_version(item, *, approved_refs=None):
    if item["kind"]=="shot" or item["status"] not in {"ready","approved"}:
        return
    snapshot=asset_version_snapshot(item,approved_refs=approved_refs)
    versions=asset_version_entries(item)
    saved=next((entry for entry in versions if entry["version"]==item["version"]),None)
    if item["status"]=="approved" or (saved and saved.get("approved")):
        snapshot["approved"]=True
    item["asset_versions"]=([snapshot if entry is saved else entry for entry in versions]
                            if saved else [snapshot,*versions])
    sync_previous_version(item)


def sync_previous_version(item):
    alternative=next((entry for entry in retained_versions(item) if entry["version"]!=item["version"]),None)
    if alternative:
        item["previous_version"]=alternative["version"]
    else:
        item.pop("previous_version",None)


def select_asset_edit_source(item, version_id):
    if version_id==item.get("version") and item["status"] in {"ready","approved"}:
        return asset_version_snapshot(item)
    return next((entry for entry in retained_versions(item) if entry["version"]==version_id),None)


def version_dependency_error(item, version, images):
    for ref in version.get("refs",item.get("refs",[])):
        dependency=images.get(ref,{})
        expected=version.get("reference_versions",{}).get(ref)
        if not expected:
            return "该版缺少关联角色的版本记录，请重新生成。"
        name=dependency.get("name","关联角色")
        if dependency.get("version")==expected:
            if dependency.get("status")!="approved":
                return f"请先核准「{name}」当前的基础形象。"
        elif any(entry["version"]==expected for entry in retained_versions(dependency)):
            return f"请先切换并核准「{name}」对应的备选基础形象。"
        else:
            return f"「{name}」对应的基础形象已超出保留范围，请按当前形象重新生成。"
    return None


def clear_asset_render(item):
    fields=set(ASSET_VERSION_FIELDS)-{"refs"}
    for field in fields|{"reference_changed","image_task","redraw_status","redraw_error","redraw_failure","provider_asset"}:
        item.pop(field,None)


def activate_asset_version(run, item, version_id, folder):
    board=run["board"]
    require(item and item["kind"]!="shot" and not item.get("submitting"),"当前资产无法切换版本")
    version=next((entry for entry in retained_versions(item) if entry["version"]==version_id),None)
    require(version and item["version"]!=version_id,"备选版已更新，请刷新后重试")
    error=version_dependency_error(item,version,board["images"])
    require(not error,error)
    file=image_file(folder,version)
    require(file.is_file() and file.stat().st_size>0,"该版设计图文件缺失，请重新生成")
    # Freeze the version being replaced before restoring the selected version's render metadata.
    remember_current_version(item)
    clear_asset_render(item)
    item.update({field:deepcopy(version[field]) for field in ASSET_VERSION_FIELDS if field in version},
                version=version_id,status="approved")
    item.setdefault("refs",[])
    remember_current_version(item)
    invalidate_image_dependents(run,item)
    if not board["released"] and run.get("agent",{}).get("phase")=="identities" and not any(
            asset["status"]=="waiting_base" for asset in board["images"].values()):
        run["agent"]["phase"]="art"
    run["last_redraw_image"]=item["id"]


def delete_asset_version(run, item, version_id):
    require(item and item["kind"]!="shot" and not item.get("submitting"),"当前资产无法删除版本")
    active=item["version"]==version_id
    require(not active or item["status"]!="approved","请先切换核准版，再删除此版本")
    if active:
        remember_current_version(item)
    version=next((entry for entry in retained_versions(item) if entry["version"]==version_id),None)
    require(version,"此版本已删除或不可用")
    # Keep the file and version identifier available to existing production records.
    item["asset_versions"]=[dict(entry,deleted=True) if entry is version else entry
                            for entry in asset_version_entries(item)]
    if active:
        clear_asset_render(item)
        item.update(status="pending",version=str(uuid4()))
    sync_previous_version(item)


def edit(run, body, *, folder=None):
    board = run.get("board")
    redrawing=body.action in {"redraw","redraw_all","redraw_selected"}
    if board and body.action in {"redraw_all","redraw_selected"} and production_restart.has_storyboards(run):
        require(production_restart.idle(run) and board["revision"]==body.revision,
                "当前制作任务已更新，请刷新")
        require(body.reset_downstream,"请确认清空全剧分镜、提示词和视频版本")
        production_restart.clear_storyboards(run)
        board["released"]=False
        run["agent"]["phase"]="art"
        run.update(state="design",note="",missing=[])
    version_action=body.action in {"activate_version","delete_version"}
    states = {"design","failed","needs_services","cancelled"} if redrawing or version_action else {"design"}
    if board and board.get("released") and (version_action or body.action in {"redraw","approve"}) and production_restart.idle(run):
        states.add(run["state"])
    if body.action=="redraw" and (run.get("image_redraw") or run.get("asset_image_batch")):
        states.update({"queued","running"})
    version_matches=False
    if board and body.action=="redraw" and body.image_version:
        item=board["images"].get(str(body.image_id),{})
        version_matches=(bool(item and select_asset_edit_source(item,str(body.image_version)))
                         if body.redraw_mode=="edit" else item.get("version")==str(body.image_version))
        require(version_matches,"这张图已更新，请刷新后重试")
    require(board and run["state"] in states and (version_matches or board["revision"]==body.revision),
            "图片状态已更新，请刷新后重试")
    images = board["images"]
    action = body.action
    if action == "candidates":
        selected = {v["id"]:v for v in board.get("discovery",{}).get("items",[])}
        require(body.candidates,"请选择资产候选")
        for choice in body.candidates:
            candidate = selected.get(str(choice.id))
            require(candidate and choice.name.strip(),"候选已变更，请刷新")
            require(not any(it.get("candidate")==str(choice.id) or
                            (it["kind"]==candidate["kind"] and it["name"]==choice.name.strip())
                            for it in images.values()),"候选或同名资产已提交")
            token=str(uuid4())
            images[token]=dict(id=token,version=str(uuid4()),kind=candidate["kind"],name=choice.name.strip(),
                episode=candidate["episode"],index=candidate["index"],refs=[],note="",status="pending",
                candidate=candidate["id"],crop=candidate["rect"])
        run["state"]="queued"
    elif action == "release":
        if board.get("shared"):
            assets = [item for item in images.values() if item["kind"] != "shot"]
            require(assets and all(item["status"] == "approved" for item in assets),"请核准全剧共用的资产定稿")
            cast_seen = any(c["kind"] == "characters" for c in board.get("discovery",{}).get("items",[]))
            require(not cast_seen or any(i["kind"]=="characters" for i in assets) or body.no_recurring_cast,
                    "已检测到人物，请为重复出场角色核准定稿，或确认没有需锁定的角色")
        for ep in run["episodes"]:
            for clip in ep["clips"]:
                if board.get("shared") and not clip.get("keyframe"):
                    continue
                require(images.get(clip.get("keyframe"), {}).get("status") == "approved", "每个片段都需要已核准的关键帧")
        board["released"] = True
        run["state"] = "queued"
    elif action == "approve":
        item = images.get(str(body.image_id))
        require(item and item["status"] in {"ready","approved"}, "图片尚未就绪")
        if board["released"] and item["status"]=="ready" and item.get("redraw_status",{}).get("state")=="completed":
            invalidate_image_dependents(run,item)
        item["status"] = "approved"
        remember_current_version(item)
    elif action == "activate_version":
        activate_asset_version(run,images.get(str(body.image_id)),str(body.image_version),folder)
    elif action == "delete_version":
        delete_asset_version(run,images.get(str(body.image_id)),str(body.image_version))
    elif action in {"redraw_all","redraw_selected"}:
        assets=[item for item in images.values() if item["kind"] in {"characters","settings","props"}]
        require(assets and run.get("agent",{}).get("phase") in {"identities","art"} and not board["released"],
                "当前版本不在资产定稿阶段")
        require(not run.get("image_redraw") and not run.get("evidence_reparse") and
                not any(item.get("submitting") for item in images.values()),"请先完成或核对进行中的任务")
        require(not any(clip.get("done") or clip.get("parts") for ep in run["episodes"] for clip in ep["clips"]),
                "已有片段使用当前定稿，请从成片复核进入返工")
        selected={str(key) for key in body.image_ids} if action=="redraw_selected" else {i["id"] for i in assets}
        require(selected and selected<={i["id"] for i in assets},"请选择当前版本的有效资产")
        waiting={i["id"] for i in assets if selected.intersection(i["refs"])}
        parents={ref for k in selected-waiting for ref in images[k]["refs"]}
        approvals=parents-{k for k in parents if images[k]["status"]=="approved"}
        require(approvals=={str(key) for key in body.approve_parents} and
                all(images[k]["status"]=="ready" for k in approvals),"请先核准所选造型的基础形象")
        for key in approvals:
            images[key]["status"]="approved"
        previous_waiting=set(run.pop("redraw_waiting_ids",[]))
        run.pop("redraw_batch_ids",None)
        if action=="redraw_selected":
            run["redraw_batch_ids"]=sorted(selected-waiting)
            deferred=(selected & waiting) | {k for k in previous_waiting-selected
                                            if k in images and images[k]["status"]=="waiting_base"}
            if deferred:
                run["redraw_waiting_ids"]=sorted(deferred)
        affected=selected|waiting
        for item in assets:
            if item["id"] not in affected:
                continue
            if item["status"] in {"ready","approved"}:
                remember_current_version(item)
                item["previous_version"]=item["version"]
            for field in ("image_task","provider_asset","identity_reference","reference_changed","design_format",
                          "casting_mode","redraw_note","redraw_status","design_rejections","design_feedback","redraw_error","redraw_failure",
                          "currency_conversions","reference_versions","generated_at","edited_from_version"):
                item.pop(field,None)
            item.update(version=str(uuid4()),generation_mode="regenerate",
                        status="waiting_base" if item["id"] in waiting else "pending")
        run.pop("last_redraw_image",None)
        run["agent"]["phase"]="identities" if any(item["status"]=="waiting_base" for item in assets) else "art"
        run.update(state="queued",missing=[],note="")
    elif action == "redraw":
        appending=bool(run.get("image_redraw") or run.get("asset_image_batch") and run["state"] in {"queued","running"})
        queue_redraw(run,board,body,folder=folder)
        if appending:
            return
    else:
        ep, clip = locate(run, body.episode, body.index)
        refs = list(dict.fromkeys(str(v) for v in body.references))
        if action == "asset":
            require(body.kind and body.name.strip(), "请指定定稿类别和名称")
            require(not any(x["kind"] == body.kind and x["name"] == body.name.strip()
                            for x in images.values()), "此名称已有定稿，请直接修改或使用已有图片")
            require(not refs, "资产定稿以所选原片画面为依据")
        else:
            require(refs and all(ref in images and images[ref]["status"] == "approved" and
                                images[ref]["kind"] != "shot" for ref in refs), "请选择镜头中出现的已核准定稿")
            require(any(images[ref]["kind"] == "settings" for ref in refs), "请关联此片段的场景定稿")
            old = clip.get("keyframe")
            if old:
                require(not clip.get("done"), "已制作片段应从成片复核进入返工")
                images.pop(old)
        token = str(uuid4())
        images[token] = dict(id=token, version=str(uuid4()), kind=body.kind if action == "asset" else "shot",
                             episode=ep["id"], index=body.index, refs=refs, name=body.name.strip(),
                             note=body.note.strip(), status="pending")
        if action == "shot":
            clip["keyframe"] = token
        run["state"] = "queued"
    board["revision"] += 1


def queue_redraw(run, board, body, *, folder=None):
    images=board["images"]
    item=images.get(str(body.image_id))
    require(not board["released"] or (item and item["kind"]!="shot"),"请选择要重新转绘的资产定稿")
    available={"ready","approved","pending","waiting_base"} if board["released"] else {"ready","approved","pending"}
    if item and photo_props.is_photo(item):
        available.add("waiting_base")
    require(item and item["status"] in available and not item.get("submitting"),
            "这张图尚未就绪，请先核准对应角色或核对图片任务")
    editing = body.redraw_mode == "edit"
    note = body.note.strip()
    if editing:
        require(item["kind"]!="shot","请先生成可编辑的资产定稿")
        source=select_asset_edit_source(item,str(body.image_version))
        require(source,"请刷新并选择要编辑的图片版本")
        require(note,"请填写图片修改要求")
        require(folder is not None and image_file(folder,source).is_file(),"编辑底图文件缺失，请重新选择图片")
    for ref in item["refs"]:
        require(images[ref]["status"]=="approved","请先核准所引用的定稿")
    for ep in run["episodes"] if not board["released"] else ():
        for clip in ep["clips"]:
            key=images.get(clip.get("keyframe"),{})
            uses_asset=(board.get("shared") and item["kind"]!="shot") or item["id"] in [key.get("id"),*key.get("refs",[])]
            require(not uses_asset or not (clip.get("parts") or clip.get("done")),
                    "已有片段引用此图，请从成片复核进入返工")
    candidate={k:v for k,v in item.items()
               if k not in {"provider_asset","image_task","design_format","casting_mode","identity_reference",
                            "redraw_error","redraw_failure","redraw_status","design_rejections","design_feedback",
                            "edited_from_version","generated_at"}}
    if item["status"] in {"ready","approved"}:
        # The previous active version stays selectable even if the queued request fails.
        remember_current_version(item,approved_refs={ref:images[ref]["version"] for ref in item["refs"]})
        if "asset_versions" in item:
            candidate["asset_versions"]=item["asset_versions"]
        candidate["previous_version"]=item["version"]
    candidate.update(status="pending",version=str(uuid4()),redraw_note=note,generation_mode=body.redraw_mode)
    if editing:
        # Freeze the exact version the user saw, independent of the current selection at execution time.
        candidate["edit_source_version"] = str(body.image_version)
        for field in ASSET_VERSION_FIELDS:
            if field not in {"redraw_note","generated_at","generation_mode","edited_from_version","refs"}:
                candidate.pop(field,None)
                if field in source:
                    candidate[field]=source[field]
        candidate["refs"]=source.get("refs",item["refs"])
        require(not any(ref not in images for ref in candidate["refs"]),"这张底图关联的资产已不可用")
        candidate.setdefault("reference_versions",{ref:images[ref]["version"] for ref in candidate["refs"]}
                             if source["version"]==item["version"] else {})
    else:
        candidate.pop("reference_versions",None)
    batch_running=run.get("asset_image_batch") and run["state"] in {"queued","running"}
    if run.get("image_redraw") or batch_running:
        tasks=[*redraw_items(run),*run.get("redraw_queue",[])]
        if batch_running:
            take=set(run.get("redraw_batch_ids",[]))
            tasks.extend(a for a in images.values() if a["status"]=="pending" and (not take or a["id"] in take))
        require(all(task["id"]!=item["id"] for task in tasks),"这张图已经提交转绘")
        require(all(task["id"] not in candidate["refs"] and item["id"] not in task["refs"] for task in tasks),
                "关联定稿正在转绘，请在核准后提交")
        run.setdefault("redraw_queue",[]).append(candidate)
        return
    start_redraw(run,candidate)


def start_redraw(run,candidate):
    item=run["board"]["images"][candidate["id"]]
    item.pop("redraw_error",None)
    item.pop("redraw_failure",None)
    item.pop("redraw_status",None)
    run["last_redraw_image"]=item["id"]
    run["image_redraw"]={"item":candidate,"state":run["state"],"note":run.get("note",""),"missing":run.get("missing",[])}
    run["state"]="queued"


def redraw_items(run):
    if redraw:=run.get("image_redraw"):
        return [redraw["item"],*redraw.get("workers",[])]
    return []


def finish_redraw_item(run,item,error=None,failure=None,*,cancelled=False):
    board=run["board"]
    images=board["images"]
    current=images[item["id"]]
    if error:
        current["redraw_error"]=error
        if failure:
            current["redraw_failure"]=failure
    elif item["kind"]!="shot" and current["status"]=="approved" and item["status"]=="ready":
        remember_current_version(item)
        current["asset_versions"]=item["asset_versions"]
        sync_previous_version(current)
    else:
        images[item["id"]]=item
        if not board["released"]:
            invalidate_image_dependents(run,item)
    delayed=item["status"]=="waiting_base"
    status="cancelled" if cancelled else "failed" if error else "waiting_base" if delayed else "completed"
    images[item["id"]]["redraw_status"]=dict(state=status,finished_at=datetime.now(timezone.utc).isoformat())
    if item.pop("edit_source_version", None):
        images[item["id"]]["redraw_status"]["mode"] = "edit"
    run["last_redraw_image"]=item["id"]
    board["revision"]+=1
    return delayed


def finish_redraw(run, error=None, failure=None, *, cancelled=False):
    redraw=run.pop("image_redraw")
    run["_finished_redraw"]=True
    item=redraw["item"]
    board=run["board"]
    images=board["images"]
    delayed=finish_redraw_item(run,item,error,failure,cancelled=cancelled)
    run.update(state=redraw["state"],note=redraw["note"],missing=redraw["missing"])
    if not error and not board["released"]:
        if run.get("agent",{}).get("phase")=="identities" and not any(i["status"]=="waiting_base" for i in images.values()):
            run["agent"]["phase"]="art"
        if delayed or not any(i["status"]=="pending" for i in images.values()):
            run.update(state="design",note="",missing=[])


def invalidate_image_dependents(run,item):
    board=run["board"]
    for other in board["images"].values():
        if other.get("parent")==item["id"] or (other.get("photo_people") and item["id"] in other["refs"]):
            if other.get("reference_versions",{}).get(item["id"])==item["version"]:
                continue
            if other["status"] in {"ready","approved"}:
                remember_current_version(other)
                other["previous_version"]=other["version"]
            other.update(status="pending" if board["released"] else "waiting_base",
                         version=str(uuid4()),generation_mode="regenerate")
            for field in ("image_task","provider_asset","reference_versions","redraw_error","redraw_failure","redraw_status",
                          "generated_at","edited_from_version"):
                other.pop(field,None)
            if not board["released"]:
                run["agent"]["phase"]="identities"
        elif not board["released"] and other["kind"]=="shot" and item["id"] in other.get("refs",[]):
            other["status"]="stale"


def redraw_status(run, *, stop_requested=False):
    if redraw := run.get("image_redraw"):
        item=redraw["item"]
        status = dict(image_id=item["id"],name=item["name"],state="stopping" if stop_requested else run["state"])
        if item.get("edit_source_version"):
            status["mode"] = "edit"
        return status
    images=(run.get("board") or {}).get("images",{})
    item=images.get(run.get("last_redraw_image"))
    if item and item.get("redraw_status"):
        return dict(image_id=item["id"],name=item["name"],**item["redraw_status"])
    if not run.get("last_redraw_image"):
        legacy=[i for i in images.values() if "redraw_note" in i and i["status"] in {"ready","approved"}]
        if len(legacy)==1:
            item=legacy[0]
            return dict(image_id=item["id"],name=item["name"],state="failed" if item.get("redraw_error") else "completed")
    return None


def image_file(folder, item):
    original=folder/("image-result-"+item["version"]+".bin")
    return original if original.is_file() else folder/("design-"+item["version"]+".jpg")


def ref_sheet(paths, target):
    if len(paths) == 1:
        return paths[0]
    cols = math.ceil(math.sqrt(len(paths)))
    args, filters, layout = [], [], []
    for i, path in enumerate(paths):
        args.extend(["-i", str(path)])
        filters.append(f"[{i}:v]scale=448:448:force_original_aspect_ratio=decrease,pad=448:448:(ow-iw)/2:(oh-ih)/2[v{i}]")
        layout.append(f"{448*(i%cols)}_{448*(i//cols)}")
    inputs = "".join(f"[v{i}]" for i in range(len(paths)))
    filters.append(f"{inputs}xstack=inputs={len(paths)}:layout=" + "|".join(layout) + ":fill=black")
    subprocess.run(["ffmpeg","-nostdin","-v","error","-y",*args,"-filter_complex",";".join(filters),
                    "-frames:v","1","-q:v","3",str(target)], check=True, capture_output=True, timeout=120)
    return target


def image_edit_request(source, note):
    if not source.is_file():
        raise ServiceFailure("编辑底图文件缺失，请重新选择资产版本。")
    try:
        streams = render_media.probe(source, "-select_streams", "v:0", "-show_entries", "stream=width,height")["streams"]
        size = (streams[0]["width"], streams[0]["height"])
    except (ValueError, KeyError, IndexError, subprocess.SubprocessError) as exc:
        raise ServiceFailure("无法读取编辑底图的尺寸，请核对当前图片。") from exc
    prompt = (
        "Edit reference image 1 in place. Apply only the changes specified below. Preserve all other "
        "visual details, including the composition, aspect ratio, layout, lighting, style, character identity, "
        "wardrobe, background and visible lettering. Where the image shows multiple views of the same subject, "
        "apply each requested change consistently across the applicable views. Return the complete edited image."
        f"\nRequested changes: {note}"
    )
    return prompt, size


def generate_image_edit(manager, run, folder, services, item, raw):
    source = image_file(folder, {"version": item["edit_source_version"]})
    prompt, size = image_edit_request(source, item["redraw_note"])
    manager.submit_once(run,item,"image_task",lambda: services.image(source,None,prompt,size,raw) or item["version"])


def generate(manager, run, folder, services, item):
    from .llm_usage import check_run_active
    check_run_active()
    ep, clip = locate(run, item["episode"], item["index"])
    raw=folder/("image-result-"+item["version"]+".bin")
    if item.pop("submitting",None) and not raw.exists():
        from .render_services import SubmissionFailure
        raise SubmissionFailure("上次图片生成请求未完成。可以重新生成。")
    if item.get("identity_reference") and raw.exists():
        raise ServiceFailure("这张旧任务使用了上一版脸部参考，请重新提交选角。")
    item.pop("identity_reference",None)
    if item.get("edit_source_version") and not raw.exists():
        try:
            generate_image_edit(manager,run,folder,services,item,raw)
        except ImageRejected as exc:
            exc.diagnostic.update(asset_id=item["id"],asset_name=item["name"])
            raise
    if not raw.exists():
        if item.get("edit_source_version"):
            raise ServiceFailure("图片服务未返回可用的编辑结果。")
        item.pop("edited_from_version",None)
        character=item["kind"]=="characters"
        fresh_cast=character and not item.get("parent")
        prop=item["kind"]=="props"
        localized_asset=prop or item["kind"]=="settings"
        photo=photo_props.is_photo(item)
        if photo:
            photo_props.prepare(manager,run,folder,item)
            if any(run["board"]["images"][key]["status"]!="approved" for key in item["refs"]):
                if item["status"]!="waiting_base":
                    run["board"]["revision"]+=1
                item["status"]="waiting_base"
                if not run["board"].get("released"):
                    run["agent"]["phase"]="identities"
                return
        shot=None
        if not character and not localized_asset:
            shot=folder/ep["id"]/f"source-{item['index']}.jpg"
            if item.get("sample") is not None:
                shot=folder/"inventory"/(item["episode"]+"-"+str(item["sample"])+".jpg")
            if item.get("crop"):
                source=folder/("subject-"+item["id"]+".jpg")
                if not source.exists():
                    asset_discovery.crop(shot,source,item["crop"])
                shot=source
        refs = [run["board"]["images"][r] for r in item["refs"]]
        use_refs=photo or bool(item.get("parent")) or item["kind"]=="shot"
        paths=[image_file(folder,r) for r in refs] if use_refs else []
        if item["kind"]!="shot":
            item["reference_versions"]={r["id"]:r["version"] for r in refs} if use_refs else {}
        repair=item.get("repair_reference") if item["kind"]=="shot" else None
        if repair:
            paths.append(folder / ep["id"] / (repair["id"] + ".jpg"))
        sheet = ref_sheet(paths,folder / f"asset-sheet-{item['version']}.jpg") if paths else None
        market=localized_art.market_label(run["country"])
        plan=localized_art.current_design(item)
        if item.get("parent"):
            require(refs and refs[0]["status"]=="approved","角色身份须先核准")
            brief = ("Design an original wardrobe for the target market, the role and the occasion. "
                     "Use precisely the same face, age and facial structure as the locked character in @Assets. "
                     "Use @Assets for performer identity and build. Give this look its own wardrobe. "
                     "Preserve the function of any plot-relevant garment or accessory. "+TURNAROUND_LAYOUT)
        elif character:
            brief=(f"Cast a new fictional performer for a locally produced drama in {market}. "
                   "Design the face, grooming and appearance for this specific market and role. Give the performer "
                   "individual features visible at shot scale. Invent the face independently of the original performer "
                   "or any previous casting. Use simple neutral clothing for the base identity. "+TURNAROUND_LAYOUT)
            if context:=character_context(run,item):
                brief+="\nStory facts for this performer:\n"+context
        elif prop:
            brief = (f"Create an original prop appropriate to {market} and the story's period. "
                     "Use unbranded surfaces and put any required inscriptions in locally plausible typography. "
                     "Retain the meaning of clues, dates and amounts, and any exact colors, markings or shapes "
                     "required by the story. Produce one square production reference with the entire object "
                     "clearly visible. Show a face-on view for flat items or packaging, or a clear three-quarter view "
                     "for dimensional objects. Exclude hands and unrelated objects.")
            if photo:
                brief+="\n"+photo_props.prompt(item,refs,include_source=not plan)
        elif item["kind"]=="settings":
            brief = (f"Design an original location appropriate to {market} and the story's period. "
                     "Create the architecture, finishes, furnishings, artwork, lighting fixtures and signs anew. "
                     "Carry over the story's usable floor plan, entrances, passages, landmarks and time of day. "
                     "Preserve the spatial relationships and clear routes needed for actor movement and shot continuity. "
                     "Produce one wide landscape establishing view, with the set empty and visual landmarks in view. "
                     "Exclude people, isolated plot props and page layouts.")
        elif refs:
            brief = ("Keep @Shot camera, pose and composition. Restage this frame using the designs in @Assets "
                     "in reading order: " + ", ".join(r["name"][:22] for r in refs))
        else:
            brief = (f"Design one local {item['kind']} asset named {item['name']} from @Shot. "
                     "Show the subject clearly as a reusable production design reference. " +
                     run["art_direction"].get(item["kind"], ""))
        if repair:
            brief += ". Last reference shows the approved " + repair["label"]
        note=""
        conversions=[]
        amounts=set()
        asset_brands=[]
        if localized_asset:
            asset=next((a for a in run.get("agent",{}).get("assets",[]) if a["candidate"]==item.get("candidate")),item)
            source="\n".join(text for text in (item["note"],asset.get("reason","")) if text)
            amounts=currency.observed_amounts(asset,source)
            asset_brands=asset.get("story_brands",[])
            source,target_currency,conversions=currency.localize_visual_money(run,asset,source)
            if not plan:
                note=("Develop the local design from the following source evidence. Carry over function, plot clues and "
                      "required layout. Choose visual details independently for the target market.\n"
                      +item["name"]+"\n"+source)
        elif item.get("parent") and not plan:
            note="Source wardrobe context: "+casting_cues(without_clothing_colors(item["name"]),without_clothing_colors(item["note"]))
        elif item["kind"]=="shot":
            note=item["note"]
        prompt=f"Target market and setting: {market}. Use {run['locale']} for any required visible text. {brief}"
        if plan:
            prompt+="\nLocalized design: "+plan["design"]
            if plan["continuity"]:
                prompt+="\nRequired story details: "+plan["continuity"]
        elif note:
            prompt+="\n"+note
        if background:=story_context.render_context(run,item["episode"],include_place=item["kind"]=="shot"):
            prompt+="\n"+background
        if item["kind"]!="shot" and (direction:=run["art_direction"].get(item["kind"],"")):
            prompt+="\nProject art direction: "+direction
        if item.get("redraw_note"):
            prompt += "\nSpecific revision for this image: " + item["redraw_note"]
        if character and not fresh_cast:
            prompt += "\nDesign the localized performer independently of the source actor’s face or likeness."
        if character or item["kind"]=="props":
            prompt += "\nRequired background. " + WHITE_BACKGROUND
        if amounts and target_currency:
            prompt += (f"\nDepict money, currency symbols and banknotes using the target-market currency {target_currency}. "
                       "Preserve legibility of money-related plot clues. Do not invent readings for illegible amounts.")
            domestic=[currency.display_amount(amount,code,run["locale"]) for code,amount in sorted(amounts) if code==target_currency]
            if domestic:
                prompt+="\nRequired amounts already in the target currency: "+", ".join(domestic)+"."
        if conversions:
            amounts = "\n".join(f"{row['source_currency']} {row['source_amount']} becomes {row['display']} ({row['target_currency']})."
                                for row in conversions)
            prompt += "\nUse each precomputed target amount exactly where its source amount appears. Print only the target value.\n" + amounts
            item["currency_conversions"]=conversions
        else:
            item.pop("currency_conversions",None)
        referenced_amounts=currency.reference_amounts(refs)
        if referenced_amounts:
            prompt += "\nUse these exact localized amounts when they appear in the referenced assets: " + "; ".join(referenced_amounts)
        prompt+="\n"+brand_guide(run,asset_brands=asset_brands if prop else None)
        if prop:
            inscriptions=[entry["text"] for entry in plan.get("inscriptions",[])]
            if inscriptions:
                exact=json.dumps(inscriptions,ensure_ascii=False)
                prompt+="\nRender exactly these confirmed inscriptions, one time each: "+exact+"."
            if inscriptions or amounts or asset_brands:
                prompt+=("\nShow only the required inscriptions, amounts or fictional marks explicitly supplied above. "
                         "Leave all other surfaces blank and unmarked. Exclude extra writing, signatures, addresses, "
                         "stamps, numbers, logos and decorative pseudo-text.")
            else:
                prompt+=("\nKeep the entire prop blank and unmarked. No visible writing, addresses, signatures, "
                         "stamps, postmarks, letters, numbers, logos, watermarks or imitation lettering. "
                         "Ignore decorative suggestions for text anywhere in the design.")
        if character:
            identity=refs[0] if item.get("parent") else item
            catalog={asset["candidate"]:asset for asset in run.get("agent",{}).get("assets",[])}
            if gender:=character_gender(identity,catalog):
                prompt+=(f"\nThe character being cast is {gender}. Cast a {gender} performer in the portrait "
                         "and all three full-body views. Treat the character's gender as a fixed casting requirement "
                         "across the whole sheet.")
        size = (ep["width"],ep["height"])
        if character:
            size = (1536,1024)
            item["design_format"] = CHARACTER_TURNAROUND
            item["casting_mode"]="text_localized" if fresh_cast else "design_reference"
            item.pop("casting_profile",None)
        elif item["kind"]=="settings":
            size=(1536,1024)
            item["design_format"]=LOCALIZED_LOCATION
            prompt+="\n"+EMPTY_LOCATION
        elif item["kind"]=="props":
            size=(1024,1024)
            item["design_format"]=LOCALIZED_PROP
            prompt+="\n"+STANDALONE_PROP
            if photo and item.get("photo_people"):
                prompt+=" Confine the specified pictured people to the physical image area of the prop."
            else:
                prompt+=" Exclude all human figures, portraits and human imagery from the prop and its surroundings."
        if not plan:
            item.pop("localized_design",None)
        try:
            manager.submit_once(run,item,"image_task",lambda: services.image(shot,sheet,prompt,size,raw) or item["version"])
        except ImageRejected as exc:
            exc.diagnostic.update(asset_id=item["id"],asset_name=item["name"])
            raise
    if not raw.is_file() or raw.stat().st_size==0:
        raise ServiceFailure("图片服务未返回可用文件")
    for key in ("submitting","reference_changed","design_rejections","design_feedback","redraw_error"):
        item.pop(key,None)
    item["status"]="ready"
    if original := item.get("edit_source_version"):
        item["edited_from_version"] = original
    if item["kind"]=="shot":
        item.pop("previous_version",None)
    else:
        item.setdefault("generated_at",datetime.now(timezone.utc).isoformat())
        remember_current_version(item)
    if item.get("redraw_status",{}).get("state")=="waiting_base":
        item["redraw_status"]=dict(state="completed",finished_at=datetime.now(timezone.utc).isoformat())
    run["board"]["revision"]+=1


def public(board):
    if board is None:
        return None
    images={}
    for key,item in board["images"].items():
        image={name:value for name,value in item.items() if name not in {"image_task","submitting","asset_versions","provider_asset"}}
        image["is_photo"]=photo_props.is_photo(item)
        if item.get("kind")!="shot":
            entries=asset_version_entries(item)
            if item["status"] in {"ready","approved"} and not any(entry["version"]==item["version"] for entry in entries):
                entries=[asset_version_snapshot(item),*entries]
            numbers={entry["version"]:len(entries)-index for index,entry in enumerate(entries)}
            versions=[]
            for entry in entries:
                if entry.get("deleted"):
                    continue
                version=entry["version"]
                active=version==item["version"]
                versions.append(dict(
                    version=version,number=numbers[version],generated_at=entry.get("generated_at"),
                    generation_mode=entry.get("generation_mode"),note=entry.get("redraw_note"),
                    source_number=numbers.get(entry.get("edited_from_version")),
                    status=item["status"] if active else
                    "ready" if entry.get("generation_mode") and not entry.get("approved") else "history",
                    current=active,error=None if active else
                    version_dependency_error(item,entry,board["images"]),
                ))
            image["version_history"]=versions
            image["alternative_versions"]=[entry for entry in versions if not entry["current"]]
        images[key]=image
    return {**board,"images":images}
