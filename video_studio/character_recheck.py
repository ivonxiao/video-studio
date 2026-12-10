"""Prepare reviewable character merges from original source evidence."""
from collections import defaultdict
from copy import deepcopy
import hashlib
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
from typing import Literal

from fastapi import HTTPException
from pydantic import Field

from . import asset_discovery, asset_merge, character_review, director, visual_inventory
from .domain import StrictModel
from .llm_usage import check_run_active
from .render_media import FPS
from .render_services import ServiceFailure
from .storyboard import require


class GroupMove(StrictModel):
    group: int = Field(ge=1)
    role: str = Field(min_length=1,max_length=72)


class IdentityGrounding(StrictModel):
    basis: Literal["same_identity","distinct_identity","same_frame"]
    source_frame: int = Field(ge=1)
    target_frame: int = Field(ge=1)


class CharacterRecheck(StrictModel):
    decision: Literal["merge","separate","unclear"]
    reason: str = Field(min_length=1,max_length=400)
    moves: list[GroupMove]
    retained: list[int] = Field(default_factory=list)
    grounding: IdentityGrounding | None = None


EVIDENCE_VERSION=2


def group_conflicts(run,source,target):
    conflict_rows=character_review.preview(run,source,target)["conflicts"]
    rows_by_group=defaultdict(list)
    def group_key(row):
        return (row["episode"],row["identity"],row.get("look"),
                row.get("original_name"),None if row.get("look") else row["row"])

    for role in (source,target):
        for row in character_review.preview(run,role)["appearances"]:
            rows_by_group[group_key(row)].append(row)
    groups={}
    def register(row):
        key=group_key(row)
        if key not in groups:
            groups[key]=dict(id=len(groups)+1,anchor=row,asset=row.get("look") or row["identity"],
                             rows=[o["row"] for o in rows_by_group[key]])
        return groups[key]["id"]

    frames=[]
    for rows in conflict_rows:
        frames.append([dict(group=register(row),evidence=row) for row in rows])
    for rows in rows_by_group.values():
        if rows[0].get("original_name"):
            anchor=next((row for row in rows if not row.get("uncertain") and row["box"]!=[0,0,1,1]),rows[0])
            register(anchor)
    return list(groups.values()),frames


def additional_roles(catalog,source,target,groups):
    names=[group["anchor"].get("original_name") for group in groups]
    names=[name for name in names if name]
    candidates=[role for role in catalog.values() if role["kind"]=="characters" and not role.get("parent")
                and role["candidate"] not in (source,target)]
    def strength(role):
        label=asset_merge.label(role)
        return max((len(asset_merge.terms(label)&asset_merge.terms(name)) for name in names),default=0)
    return sorted(candidates,key=strength,reverse=True)[:6]


def apply(run,folder,proposal,*,automatic=False):
    require(proposal.get("decision")=="merge","复核没有提出可确认的归集方案")
    reason="模型复核自动修正出场" if automatic else character_review.REASSIGNED
    for move in proposal["moves"]:
        character_review.reassign(run,folder,move["asset"],move["role"],move["rows"],reason=reason)
    character_review.merge(run,proposal["source"],proposal["target"],
                           reason="模型复核自动归集角色" if automatic else character_review.MERGED)


def keep_separate(agent,result):
    catalog=asset_merge.asset_catalog(agent)
    source=character_review.character(catalog,result["source"],base_only=True)
    target=character_review.character(catalog,result["target"],base_only=True)
    pair={source["candidate"],target["candidate"]}
    for case in agent.get("issues",[]):
        if case.get("type")=="asset_merge" and not case.get("resolved"):
            owner=asset_merge.active_id(agent,case["asset"])
            remaining=[key for key in case["candidates"] if pair!={owner,asset_merge.active_id(agent,key)}]
            if len(remaining)==len(case["candidates"]):
                continue
            if not remaining:
                case.update(resolved=True,decision="keep",resolution=result["reason"])
            else:
                case["candidates"]=remaining
    agent.setdefault("issues",[]).append(dict(type="asset_merge",asset=source["candidate"],
        candidates=[target["candidate"]],episode=source["episode"],index=source["index"],sample=source.get("sample"),
        reason=result["reason"],resolution=result["reason"],resolved=True,decision="keep",character_reviewed=True))
    director.record(agent,f"已确认「{source['name']}」与「{target['name']}」分别保留。")


def grounded_identity(result,references,source,target):
    grounding=result.grounding
    if not grounding:
        return False
    left=references.get(grounding.source_frame)
    right=references.get(grounding.target_frame)
    if not left or not right or (left["role"],right["role"])!=(source,target):
        return False
    if result.decision=="merge":
        moved={move.group for move in result.moves}
        return grounding.basis=="same_identity" and all(
            ref["group"] not in moved and (not ref["foreign_origin"] or ref["group"] in result.retained)
            for ref in (left,right))
    if left["foreign_origin"] or right["foreign_origin"]:
        return False
    if grounding.basis=="same_frame":
        return (left["episode"],left["sample"])==(right["episode"],right["sample"]) and asset_merge.overlap(
            left["box"],right["box"])<.4
    return grounding.basis=="distinct_identity"


def propose(run,folder,config,ask,source,target,*,variant=0,seen_evidence=()):
    # The worker owns this revision while the public production state is running.
    plan=dict(run,state="design",agent=dict(run["agent"],phase="plan"))
    catalog=asset_merge.asset_catalog(run["agent"])
    required=[character_review.character(catalog,key,base_only=True) for key in (source,target)]
    groups,conflict_frames=group_conflicts(plan,source,target)
    foreign_rows={index for group in groups if group["anchor"].get("original_name") for index in group["rows"]}
    observations=run["agent"]["appearances"]
    foreign_points={character_review.evidence_key(observations[index])+(observations[index]["identity"],)
                    for index in foreign_rows}
    proposal=dict(source=source,target=target,moves=[])
    others=additional_roles(catalog,source,target,groups) if groups else []
    episodes={ep["id"]:ep for ep in run["episodes"]}
    video=config.inventory_mode=="video"
    pictures=[]
    references={}
    evidence_parts=set()
    with TemporaryDirectory(dir=folder) as scratch:
        temp=Path(scratch)

        def evidence(label,row,box,*,role=None,group=None,foreign_origin=False):
            check_run_active()
            point=(row["episode"],row["index"],row["sample"])
            evidence_parts.add(str((point,tuple(box))))
            visual_inventory.prepare_frames(run,folder,[point])
            path=temp/f"evidence-{len(pictures)}.jpg"
            asset_discovery.crop(visual_inventory.frame_path(folder,point[0],point[2]),path,box)
            number=len(pictures)+1
            pictures.append((f"证据 {number} · {label}",path))
            references[number]=dict(role=role,episode=episodes[row["episode"]]["position"],sample=row["sample"],
                                    box=box,group=group,foreign_origin=foreign_origin)

        roster=[]
        for role in [*required,*others]:
            key=role["candidate"]
            roster.append(dict(id=key,name=role["name"],episode=episodes[role["episode"]]["position"],
                               reason=role.get("reason","")))
            foreign=character_review.evidence_key(role,"rect")+(key,) in foreign_points
            evidence(f"角色 {key} 原片参考框",role,role["rect"],role=key,foreign_origin=foreign)
            rows=[row for i,row in character_review.sightings(run["agent"],role) if not row.get("uncertain") and i not in foreign_rows
                  and row["box"]!=[0,0,1,1]
                  and (row["episode"],row["index"])!=(role["episode"],role["index"])]
            by_episode=defaultdict(list)
            for row in rows:
                by_episode[row["episode"]].append(row)
            ordered=sorted(by_episode,key=lambda eid:(eid==role["episode"],episodes[eid]["position"]))
            for eid in ordered[:2 if role in required else 1]:
                alternatives=sorted(by_episode[eid],key=lambda row:row["box"][2]*row["box"][3],reverse=True)
                row=alternatives[variant%len(alternatives)]
                evidence(f"角色 {key} 第 {episodes[eid]['position']} 集另一处原片出场",row,row["box"],role=key)
            ep=episodes[role["episode"]]
            if video and role in required:
                path=temp/f"reference-{len(pictures)}.mp4"
                radius=3+variant*2
                meta=asset_merge.extract_evidence(folder,ep,role,radius,path)
                evidence_parts.add(str((ep["id"],max(0,role["sample"]-radius*FPS),
                                        min(ep["frames"],role["sample"]+radius*FPS+1))))
                pictures.append((f"角色 {key} 第 {ep['position']} 集原片片段，参考框在片内 {meta['asset_seconds']:.2f} 秒",path))

        for group in groups:
            anchor=group["anchor"]
            metadata=dict(role=anchor["identity"],group=group["id"],foreign_origin=bool(anchor.get("original_name")))
            evidence(f"出场组 {group['id']} 原片人物框",anchor,anchor["box"],**metadata)
            rows=[observations[index] for index in group["rows"]]
            alternatives=[row for row in rows if row["box"]!=[0,0,1,1] and row["index"]!=anchor["index"]]
            if alternatives:
                alternate=alternatives[variant%len(alternatives)]
                evidence(f"出场组 {group['id']} 在同集的另一处人物框",alternate,alternate["box"],**metadata)
        frames=[]
        start=min(variant*4,max(0,len(conflict_frames)-4))
        for frame in conflict_frames[start:start+4]:
            row=frame[0]["evidence"]
            evidence("同框冲突原片，人物框坐标与 context 对应",row,[0,0,1,1])
            frames.append(dict(episode=episodes[row["episode"]]["position"],seconds=row["sample"]/FPS,
                boxes=[dict(group=item["group"],box=item["evidence"]["box"]) for item in frame]))

        evidence_hash=hashlib.sha256("\n".join(sorted(evidence_parts)).encode()).hexdigest()
        if evidence_hash in seen_evidence:
            return dict(proposal,decision="unclear",reason="没有找到不同的出场证据可复核。")
        proposal["evidence_hash"]=evidence_hash
        result=ask(config,
            "Review whether the two nominated character IDs are the same story character. Compare the original "
            "frames and any original video, dialogue, episode continuity and role evidence. Names and current "
            "ownership are hypotheses. Do not decide from matching names or differences in clothes, age, "
            "makeup or appearance alone. For every merge or separate decision, give grounding with one numbered "
            "portrait evidence ID for the source and one for the target. Use same_frame only if those two "
            "portraits come from the exact same frame and each truly depicts its nominated identity. "
            "Another person in a crop or video, or an appearance group with the wrong owner, does not "
            "establish that the two nominees appeared together. Use distinct_identity only for other "
            "positive evidence of two story identities, not for a name or wardrobe mismatch. "
            "If merging, classify every listed appearance group: explicitly retain it with the merged identity "
            "or assign it to the correct registered third character. Groups with a different original label "
            "may be aliases or a different person. Compare the group images to the roster before deciding. "
            "Ground a merge on portraits of the nominated identities, never on a group being moved away. "
            "If evidence for the identity or any required group is insufficient, choose unclear. "
            "Return retained and moves only with merge. Explain the evidence in Chinese.",
            dict(source=source,target=target,roles=roster,frames=frames,
                 references=[dict(id=key,**ref) for key,ref in references.items()],groups=[
                dict(id=g["id"],current_role=g["anchor"]["identity"],
                     original_name=g["anchor"].get("original_name"),evidence=g["anchor"].get("reason"),
                     look=catalog[g["asset"]]["name"],episode=episodes[g["anchor"]["episode"]]["position"],
                     count=len(g["rows"])) for g in groups]),pictures,CharacterRecheck)

    if result.decision=="unclear":
        return dict(proposal,decision=result.decision,reason=result.reason)
    if not grounded_identity(result,references,source,target):
        return dict(proposal,decision="unclear",reason="模型的身份判断没有同时对应到两位候选的有效人物框。")
    if result.decision=="separate":
        return dict(proposal,decision=result.decision,reason=result.reason)
    group_by_id={group["id"]:group for group in groups}
    allowed_roles={role["candidate"] for role in others}
    moved=set()
    for move in result.moves:
        group=group_by_id.get(move.group)
        if not group or move.role not in allowed_roles or move.group in moved:
            return dict(proposal,decision="unclear",reason="模型给出的归属方案无法与现有角色和出场证据对应。")
        moved.add(move.group)
        proposal["moves"].append(dict(asset=group["asset"],role=move.role,rows=group["rows"],
                                      episode=group["anchor"]["episode"],name=catalog[group["asset"]]["name"],
                                      target_name=catalog[move.role]["name"]))
    retained=set(result.retained)
    if retained&moved or (retained|moved)!=group_by_id.keys():
        return dict(proposal,moves=[],decision="unclear",reason="还有原片出场组未确认归属，不能直接合并。")
    proposal.update(decision="merge",reason=result.reason)
    try:
        apply(deepcopy(plan),None,proposal)
    except HTTPException as exc:
        return dict(proposal,moves=[],decision="unclear",reason=f"复核方案仍有出场冲突。{exc.detail}")
    return proposal


def pair_key(source,target):
    return "/".join(sorted((source,target)))


def conclusion(proposal):
    ownership=sorted((row,move["role"]) for move in proposal["moves"] for row in move["rows"])
    return dict(decision=proposal["decision"],ownership=[list(item) for item in ownership])


def commit_agreement(run,folder,proposal):
    staged=deepcopy(run)
    if proposal["decision"]=="separate":
        keep_separate(staged["agent"],proposal)
    else:
        apply(staged,None,proposal,automatic=True)
        original=asset_merge.asset_catalog(run["agent"])
        for key,asset in asset_merge.asset_catalog(staged["agent"]).items():
            if key in original and character_review.evidence_key(asset,"rect")!=character_review.evidence_key(original[key],"rect"):
                (folder/"analysis"/(key+".jpg")).unlink(missing_ok=True)
    # Keep the live review counters while replacing the validated asset plan.
    run["agent"].update({key:value for key,value in staged["agent"].items() if key!="character_auto_result"})


def run_automatic(run,folder,get_config,ask,save):
    from .candidate_links import link_pending_candidates

    agent=run["agent"]
    settings=agent.get("auto_character_review") or {}
    budget=settings.get("total_attempts",0)
    if not budget:
        return
    report=agent.setdefault("character_auto_result",dict(status="running",used=0,cases={},merged=0,separate=0))
    if report["status"]=="done":
        return
    report.update(status="running",error=None)
    maximum=settings["attempts_per_pair"]
    config=None
    while report["used"]<budget:
        check_run_active()
        pairs=character_review.review_pairs(run)
        pending=next((pair for pair in pairs if len(report["cases"].get(
            pair_key(pair["source"],pair["target"]),[]))<maximum),None)
        if not pending:
            break
        source,target=pending["source"],pending["target"]
        history=report["cases"].setdefault(pair_key(source,target),[])
        comparable=[attempt for attempt in history if attempt.get("evidence_version")==EVIDENCE_VERSION]
        prior=[attempt for attempt in comparable if attempt.get("conclusion")]
        seen={attempt["evidence_hash"] for attempt in comparable if attempt.get("evidence_hash")}
        variant=len(history)
        attempt=dict(status="checking",evidence_version=EVIDENCE_VERSION)
        history.append(attempt)
        report["used"]+=1
        report["current"]={"source":source,"target":target,"attempt":variant+1}
        save(run)
        try:
            if config is None:
                config=get_config()
            proposal=propose(run,folder,config,ask,source,target,variant=variant,seen_evidence=seen)
            check_run_active()
            attempt.update(status="complete",reason=proposal["reason"],evidence_hash=proposal.get("evidence_hash"))
            if (proposal["decision"] in {"merge","separate"} and proposal.get("evidence_hash")
                    and proposal["evidence_hash"] not in seen):
                vote=conclusion(proposal)
                attempt["conclusion"]=vote
                if prior and all(row["conclusion"]==vote for row in prior):
                    commit_agreement(run,folder,proposal)
                    report["merged" if proposal["decision"]=="merge" else "separate"]+=1
                    link_pending_candidates(agent)
        except (ServiceFailure,HTTPException,OSError,SubprocessError) as exc:
            if isinstance(exc,ServiceFailure):
                message=str(exc)
            elif isinstance(exc,HTTPException):
                message=str(exc.detail)
            else:
                message="读取角色原片证据失败，请核对原片文件后再复核。"
            attempt.update(status="failed",reason=message)
            report["error"]=message
            break
        save(run)
    report.update(status="interrupted" if report["error"] else "done",
                  remaining=len(character_review.review_pairs(run)))
    report.pop("current",None)
    director.record(agent,f"自动角色复核已用 {report['used']} 次，归集 {report['merged']} 组，"
                          f"确认分别保留 {report['separate']} 组，待处理 {report['remaining']} 组。")
    save(run)
