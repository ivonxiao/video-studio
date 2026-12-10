"""Reconcile provisional episode assets with local evidence and bounded video checks."""
import hashlib
import unicodedata
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from contextvars import copy_context
from functools import lru_cache
from itertools import groupby, islice
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock
from typing import Literal

import cv2
import numpy as np
from pydantic import Field

from . import render_media as media, visual_inventory as vi
from .cast_appearance import combine_appearance
from .currency import combine_source_money
from .domain import StrictModel
from .llm_usage import check_run_active, request_guard
from .model_errors import ModelFailure

CANDIDATE_LIMIT = 3
REVIEW_CONCURRENCY = 3
REVIEW_REQUEST_LIMIT = 60
MAX_REVIEW_REQUEST_LIMIT = 1000
REVIEW_STAGE = "跨集资产疑点核查"


class ReviewBudgetExhausted(Exception):
    pass


def review_request_limit(agent):
    return agent.get("asset_merge_request_limit",REVIEW_REQUEST_LIMIT)


class MergeDecision(StrictModel):
    action: Literal["merge","keep","inspect"]
    target: str
    reason: str = Field(min_length=1,max_length=240)


def normalized(text):
    return "".join(c for c in unicodedata.normalize("NFKC",text).casefold() if c.isalnum())


def label(asset):
    return normalized(asset["name"].split("／")[-1])


def active_id(agent,key):
    aliases=agent.get("asset_aliases",{})
    while key in aliases:
        key=aliases[key]["target"]
    return key


def asset_catalog(agent):
    return {a["candidate"]:a for a in agent["assets"]}


def overlap(a,b):
    x1,y1,w1,h1=a
    x2,y2,w2,h2=b
    shared=max(0,min(x1+w1,x2+w2)-max(x1,x2))*max(0,min(y1+h1,y2+h2)-max(y1,y2))
    return shared/max(min(w1*h1,w2*h2),1e-9)


def conflicting_frames(left,right):
    sightings={}
    for side,rows in enumerate((left,right)):
        for o in rows:
            if not o.get("ignored") and not o.get("uncertain"):
                sightings.setdefault((o["episode"],o["sample"]),[[],[]])[side].append(o)
    return [(a,b) for a,b in sightings.values() if a and b
            and not any(overlap(x["box"],y["box"])>=.4 for x in a for y in b)]


def can_merge(agent,catalog,source,target):
    a,b=catalog.get(source),catalog.get(target)
    if not a or not b or source==target or (a["kind"],a.get("parent"))!=(b["kind"],b.get("parent")):
        return False
    for case in agent.get("issues",[]):
        if case.get("type")=="asset_merge" and case.get("decision")=="keep":
            kept=active_id(agent,case["asset"])
            if any({kept,active_id(agent,k)}=={source,target} for k in case["candidates"]):
                return False
    if a["kind"]=="settings":
        return True
    key="look" if a.get("parent") else "identity"
    observations=agent.get("appearances",[])
    return not conflicting_frames((o for o in observations if o.get(key)==source),
                                  (o for o in observations if o.get(key)==target))


def merge(agent,source,target,reason,*,manual=False):
    catalog=asset_catalog(agent)
    source_asset,target_asset=catalog[source],catalog[target]
    if source_asset.get("appearance") is not None:
        target_asset["appearance"]=combine_appearance(target_asset.get("appearance"),source_asset["appearance"])
    if source_asset.get("story_identities"):
        target_asset["story_identities"]={**target_asset.get("story_identities",{}),**source_asset["story_identities"]}
    if source_asset.get("story_brands"):
        target_asset["story_brands"]=list(dict.fromkeys([*target_asset.get("story_brands",[]),*source_asset["story_brands"]]))
    if source_asset.get("source_money"):
        target_asset["source_money"]=combine_source_money(target_asset.get("source_money",[]),source_asset["source_money"])
    if not manual and source_asset.get("manual_reference") and not target_asset.get("manual_reference"):
        target_asset.update(episode=source_asset["episode"],index=source_asset["index"],sample=source_asset["sample"],
                            rect=source_asset["rect"],manual_reference=True,reference_kind="crop")
    elif (not manual and not target_asset.get("manual_reference") and target_asset.get("reference_kind")=="frame"
          and source_asset.get("reference_kind")!="frame"):
        target_asset.update(episode=source_asset["episode"],index=source_asset["index"],sample=source_asset["sample"],
                            rect=source_asset["rect"],reference_kind="crop",reference_anchor=source_asset.get("reference_anchor",False))
    if not manual and source_asset["kind"]=="characters" and not source_asset.get("parent") and agent.get("inventory_complete"):
        remaining=agent.setdefault("look_recheck",[])
        remaining.extend(a["candidate"] for a in agent["assets"] if a.get("parent")==source
                         and a["candidate"] not in remaining)
    for asset in agent["assets"]:
        if asset.get("parent")==source:
            asset["parent"]=target
            asset["name"]=target_asset["name"]+"／"+asset["name"].split("／")[-1]
    del catalog[source]
    agent["assets"]=list(catalog.values())
    for entry in [*agent.get("appearances",[]),*agent.get("issues",[])]:
        for key in ("identity","look"):
            if entry.get(key)==source:
                entry[key]=target
        if source in entry.get("conflicts",[]):
            entry["conflicts"]=list(dict.fromkeys(target if k==source else k for k in entry["conflicts"]))
    agent.setdefault("asset_aliases",{})[source]=dict(target=target,reason=reason,name=source_asset["name"])
    for item in agent.get("video_candidates",[]):
        if item.get("asset_id")==source:
            item["asset_id"]=target


class LocalEvidence:
    def __init__(self,folder):
        self.folder=folder
        self.faces=None
        models=Path(__file__).with_name("models")
        detection=models/"face_detection_yunet_2023mar.onnx"
        recognition=models/"face_recognition_sface_2021dec.onnx"
        if detection.is_file() and recognition.is_file():
            self.faces=(cv2.FaceDetectorYN.create(str(detection),"",(320,320),.82),
                        cv2.FaceRecognizerSF.create(str(recognition),""))

    def signature(self,asset):
        if asset.get("reference_kind")=="frame":
            return None,None,None
        path=vi.frame_path(self.folder,asset["episode"],asset["sample"])
        if not path.is_file():
            return None,None,None
        frame=cv2.imread(str(path))
        if frame is None:
            return None,None,None
        h,w=frame.shape[:2]
        x,y,bw,bh=asset["rect"]
        crop=frame[int(y*h):round((y+bh)*h),int(x*w):round((x+bw)*w)]
        if crop.size==0:
            return None,None,None
        image=cv2.resize(crop,(48,48),interpolation=cv2.INTER_AREA)
        digest=hashlib.sha256(image.tobytes()).digest()
        thumbnail=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
        blocks=cv2.dct(thumbnail.astype(np.float32))[:8,:8].flatten()[1:]
        visual=blocks>np.median(blocks)
        face=None
        if self.faces and asset["kind"]=="characters" and not asset.get("parent") and min(crop.shape[:2])>=32:
            detector,encoder=self.faces
            detector.setInputSize((crop.shape[1],crop.shape[0]))
            _,rows=detector.detect(crop)
            if rows is not None and len(rows)==1 and min(rows[0][2:4])>=24:
                vector=encoder.feature(encoder.alignCrop(crop,rows[0])).reshape(-1)
                face=vector/max(np.linalg.norm(vector),1e-9)
        return digest,visual,face


@lru_cache(maxsize=2048)
def terms(text):
    value=normalized(text)
    return frozenset(value[i:i+2] for i in range(len(value)-1))


def story_identity_keys(asset):
    if asset["kind"]!="characters" or asset.get("parent"):
        return set()
    return {normalized(name) for name in asset.get("story_identities",{})}-{''}


def shared_story_identity(a,b):
    left=story_identity_keys(a)
    right=story_identity_keys(b)
    return len(left)==1 and left==right


def match_strength(a,b,a_sig,b_sig):
    digest,visual,face=a_sig
    other_digest,other_visual,other_face=b_sig
    name=label(a)
    same_name=bool(name and name==label(b))
    appearance=float(np.mean(visual==other_visual)) if visual is not None and other_visual is not None else 0
    identity=float(np.dot(face,other_face)) if face is not None and other_face is not None else 0
    exact=bool(digest and digest==other_digest)
    story_match=shared_story_identity(a,b)
    strong=story_match or same_name and exact
    a_terms,b_terms=terms(a["name"]+" "+a.get("reason","")),terms(b["name"]+" "+b.get("reason",""))
    shared=len(a_terms&b_terms)
    semantic=shared/max(len(a_terms|b_terms),1)
    if not (story_match or same_name or identity>=.35 or appearance>=.86 or exact or shared>=3 and semantic>=.4):
        return None
    return (3.0 if strong else 0)+max(identity,0)+.5*appearance+.6*same_name+exact+.3*semantic+2*story_match, strong


def candidates_for(agent,catalog,key,previous,signatures):
    asset=catalog[key]
    ranked=[]
    for target in previous:
        other=catalog[target]
        if (asset["kind"],asset.get("parent"))!=(other["kind"],other.get("parent")):
            continue
        strength=match_strength(asset,other,signatures[key],signatures[target])
        if strength:
            ranked.append((*strength,target))
    ranked.sort(reverse=True)
    return list(islice((entry for entry in ranked if can_merge(agent,catalog,key,entry[2])),CANDIDATE_LIMIT))


def case_targets(agent,case):
    catalog=asset_catalog(agent)
    source=active_id(agent,case["asset"])
    targets=dict.fromkeys(active_id(agent,k) for k in case["candidates"])
    return source,[k for k in targets if can_merge(agent,catalog,source,k)]


def resolve_case(agent,case,target,reason):
    source,targets=case_targets(agent,case)
    if target=="keep":
        case.update(resolved=True,decision="keep",resolution=reason)
    elif target in targets:
        merge(agent,source,target,reason)
        case.update(resolved=True,decision=target,resolution=reason)
    else:
        return False
    return True


def extract_evidence(folder,ep,asset,radius,destination):
    focus=asset["sample"]
    start=max(0,focus-radius*media.FPS)
    end=min(ep["frames"],focus+radius*media.FPS+1)
    duration=(end-start)/media.FPS
    media.ffmpeg(["-ss",str(start/media.FPS),"-i",str(folder/ep["id"]/"source.mp4"),"-t",str(duration),
                  "-map","0:v:0","-map","0:a:0?","-vf","scale='min(800,iw)':-2",
                  "-c:v","libx264","-preset","veryfast","-crf","24","-c:a","aac","-b:a","64k"],destination)
    return dict(episode=ep["position"],start_seconds=start/media.FPS,asset_seconds=(focus-start)/media.FPS)


def investigate_case(manager,run,folder,config,ask,case,*,lock=None,stop=None):
    from .director import attempt_limit, reserve_attempt
    agent=run["agent"]
    episodes={ep["id"]:ep for ep in run["episodes"]}
    lock=lock or nullcontext()

    def reserve_request():
        with lock:
            used=agent.get("asset_merge_requests",0)
            if used>=review_request_limit(agent):
                raise ReviewBudgetExhausted
            agent["asset_merge_requests"]=used+1
            manager.save(run)

    while not (stop and stop.is_set()):
        check_run_active()
        with lock:
            if case.get("resolved"):
                return
            if "asset_merge_requests" not in agent and (ledger:=getattr(config,"_ledger",None)) and run.get("id"):
                agent["asset_merge_requests"]=ledger.count_stage_requests(run["id"],REVIEW_STAGE)
            source,targets=case_targets(agent,case)
            if not targets:
                case.update(resolved=True,decision="separate",resolution="当前没有符合归并条件的候选。")
                manager.save(run)
                return
            if (len(case.get("attempts",[]))>=attempt_limit(agent)
                    or agent.get("asset_merge_requests",0)>=review_request_limit(agent)):
                return
            catalog=asset_catalog(agent)
            assets=[dict(catalog[k]) for k in (source,*targets)]
            radius=min(7,2+len(case.get("attempts",[]))*2)
        with TemporaryDirectory(dir=folder) as tmp:
            pictures,items=[],[]
            for n,asset in enumerate(assets):
                video=Path(tmp)/f"evidence-{n}.mp4"
                context=extract_evidence(folder,episodes[asset["episode"]],asset,radius,video)
                nearby=sorted((row for row in agent.get("staging",[]) if row["episode"]==asset["episode"]
                               and abs(row["index"]-asset["index"])<=1 and row.get("note")),
                              key=lambda row:abs(row["sample"]-asset["sample"]))
                items.append(dict(context,id=asset["candidate"],name=asset["name"],kind=asset["kind"],
                                  role=bool(asset["kind"]=="characters" and not asset.get("parent")),box=asset["rect"],
                                  source_observation=asset.get("reason",""),
                                  story_identity=asset.get("story_identities",{}),
                                  nearby_story=[row["note"] for row in nearby[:3]]))
                pictures.append((asset["candidate"],video))
            check_run_active()
            with lock:
                if stop and stop.is_set():
                    return
                attempt=reserve_attempt(manager,run,case,[a["sample"] for a in assets])
                attempt["clips"]=items
            token=request_guard.set(reserve_request)
            try:
                result=ask(config,"Compare the source asset with the listed candidate IDs using the short original videos. "
                    "Treat asset labels as hypotheses. Consider the original dialogue, named relationships and continuity "
                    "around each appearance. A side or back view can identify the same person when these clues establish "
                    "who is visibly present. A name spoken about someone off-screen does not identify a person on screen. "
                    "For a role, decide story identity even if clothing changes; for a look, "
                    "match the same wardrobe. For a set require the same story location. For a prop require the same "
                    "story object, not just the same product type. Merge only with clear evidence and cite it in Chinese. "
                    "Choose keep only when evidence distinguishes the source from all candidates. If unclear choose inspect.",
                    dict(source=source,candidates=items[1:],original=items[0]),pictures,MergeDecision)
            except ReviewBudgetExhausted:
                with lock:
                    attempt.update(action="budget_exhausted",reason="已达到全剧跨集资产核查请求上限。")
                    manager.save(run)
                return
            except ModelFailure as exc:
                exc.diagnostic["location"]=f"第 {items[0]['episode']} 集跨集归并 · {items[0]['name']}"
                with lock:
                    attempt.update(action="error",reason=exc.diagnostic["title"])
                    manager.save(run)
                raise
            finally:
                request_guard.reset(token)
        with lock:
            attempt.update(action=result.action,reason=result.reason)
            if result.action=="keep":
                resolve_case(agent,case,"keep",result.reason)
            elif result.action=="merge" and not resolve_case(agent,case,result.target,result.reason):
                attempt.update(action="invalid",reason="模型引用了无效候选。"+result.reason)
            manager.save(run)


def compare_asset(manager,run,folder,config,ask,key,ranked,*,lock=None,stop=None):
    agent=run["agent"]
    lock=lock or nullcontext()
    with lock:
        case=next((i for i in agent["issues"] if i.get("type")=="asset_merge" and i["asset"]==key),None)
        if case is None:
            if not ranked:
                return
            score,strong,target=ranked[0]
            if strong and (len(ranked)==1 or score-ranked[1][0]>=.35):
                catalog=asset_catalog(agent)
                if shared_story_identity(catalog[key],catalog[target]):
                    reason="原片对白或画内文字确认是同一剧情人物"
                else:
                    reason="本地视觉证据与资产名称一致"
                merge(agent,key,target,reason)
                return
            asset=asset_catalog(agent)[key]
            case=dict(type="asset_merge",asset=key,candidates=[r[2] for r in ranked],
                      episode=asset["episode"],index=asset["index"],sample=asset["sample"],
                      reason=f"「{asset['name']}」可能与其他资产重复。")
            agent["issues"].append(case)
    investigate_case(manager,run,folder,config,ask,case,lock=lock,stop=stop)


def comparison_dependencies(agent, catalog, signatures, order, indices):
    # Include all potential candidates, even those below the current top three.
    # Earlier merges may remove higher-ranked candidates or change co-occurrence evidence.
    peers={}
    saved_candidates={}
    for case in agent.get("issues",[]):
        if case.get("type")=="asset_merge" and not case.get("resolved"):
            saved_candidates.setdefault(case["asset"],set()).update(active_id(agent,k) for k in case["candidates"])
    dependencies={index:set() for index in indices}
    last_touch={}
    possible_names={key:story_identity_keys(asset) for key,asset in catalog.items()}
    possible_targets={}
    for index,key in enumerate(order[:indices[-1]+1]):
        if key not in catalog:
            continue
        asset=catalog[key]
        group=peers.setdefault((asset["kind"],asset.get("parent")),[])
        if index in dependencies:
            saved=saved_candidates.get(key,())
            targets={target for target in group if possible_names[key]&possible_names[target]
                     or match_strength(asset,catalog[target],signatures[key],signatures[target])}
            targets.update(target for target in saved if target in catalog)
            targets.update(alias for target in saved for alias in possible_targets.get(target,()))
            related={key,*targets}
            dependencies[index]={last_touch[target] for target in related if target in last_touch}
            last_touch.update(dict.fromkeys(related,index))
            possible_targets[key]=targets
            for target in targets:
                possible_names[target].update(possible_names[key])
        group.append(key)
    return dependencies


def reconcile(manager,run,folder,config,ask):
    agent=run["agent"]
    catalog=asset_catalog(agent)
    order=agent.setdefault("asset_merge_order",[])
    scheduled=set(order)
    order.extend(sorted((key for key in catalog if key not in scheduled),key=lambda key:bool(catalog[key].get("parent"))))
    start=agent.setdefault("asset_merge_cursor",0)
    if start>=len(order):
        return
    evidence=LocalEvidence(folder)
    signatures={k:evidence.signature(a) for k,a in catalog.items()}
    lock=Lock()
    stop=Event()
    completed=set()

    def process(index):
        try:
            if stop.is_set():
                return
            check_run_active()
            with lock:
                key=order[index]
                current=asset_catalog(agent)
                if key in current:
                    previous=[k for k in order[:index] if k in current]
                    ranked=candidates_for(agent,current,key,previous,signatures)
            if key in current:
                compare_asset(manager,run,folder,config,ask,key,ranked,lock=lock,stop=stop)
            if stop.is_set():
                return
            with lock:
                completed.add(index)
                cursor=agent["asset_merge_cursor"]
                while cursor in completed:
                    completed.remove(cursor)
                    cursor+=1
                agent["asset_merge_cursor"]=cursor
                manager.save(run)
        except Exception:
            stop.set()
            raise

    # Finish role merges before matching looks. A role merge can change a look's parent and name.
    with ThreadPoolExecutor(max_workers=REVIEW_CONCURRENCY) as pool:
        for _,batch in groupby(range(start,len(order)),lambda i:bool(catalog.get(order[i],{}).get("parent"))):
            dependencies=comparison_dependencies(agent,asset_catalog(agent),signatures,order,list(batch))
            followers={index:[] for index in dependencies}
            ready=deque()
            for index,parents in dependencies.items():
                if not parents:
                    ready.append(index)
                for parent in parents:
                    followers[parent].append(index)
            futures={}
            while ready or futures:
                while ready and len(futures)<REVIEW_CONCURRENCY and not stop.is_set():
                    index=ready.popleft()
                    futures[pool.submit(copy_context().run,process,index)]=index
                finished,_=wait(futures,return_when=FIRST_COMPLETED)
                for future in finished:
                    future.result()
                    index=futures.pop(future)
                    for follower in followers[index]:
                        dependencies[follower].remove(index)
                        if not dependencies[follower]:
                            ready.append(follower)


def investigate_pending(manager,run,folder,config,ask):
    agent=run["agent"]
    for case in agent.get("issues",[]):
        if case.get("type")=="asset_merge" and not case.get("resolved"):
            investigate_case(manager,run,folder,config,ask,case)
    if not agent.get("look_recheck"):
        return
    evidence=LocalEvidence(folder)
    while agent["look_recheck"]:
        key=agent["look_recheck"][0]
        catalog=asset_catalog(agent)
        if key in catalog:
            siblings=[k for k,a in catalog.items() if k!=key and a.get("parent")==catalog[key]["parent"]]
            signatures={k:evidence.signature(catalog[k]) for k in [key,*siblings]}
            ranked=candidates_for(agent,catalog,key,siblings,signatures)
            compare_asset(manager,run,folder,config,ask,key,ranked)
        agent["look_recheck"].pop(0)
        manager.save(run)


def retain_unconfirmed(manager,run):
    agent=run["agent"]
    remaining=[case for case in agent.get("issues",[]) if case.get("type")=="asset_merge" and not case.get("resolved")]
    if remaining:
        from .director import record
        for case in remaining:
            case.update(resolved=True,decision="unconfirmed",resolution="自动核查后证据仍不足，暂时保留各自资产。")
        limit=review_request_limit(agent)
        if limit==0:
            record(agent,"本版本已关闭跨集资产的模型核查。")
        elif agent.get("asset_merge_requests",0)>=limit:
            record(agent,f"跨集资产核查已达到全剧 {limit} 次请求上限。")
        record(agent,f"已暂时分别保留 {len(remaining)} 项证据不足的资产，继续准备资产定稿。")
        manager.save(run)
