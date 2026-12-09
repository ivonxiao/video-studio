"""Incremental discovery from explicitly selected episodes."""
from collections import defaultdict
from copy import deepcopy

from . import asset_merge as merge, episode_scan, native_av, storyboard, visual_inventory as vi
from . import render_media as media
from .candidate_links import link_pending_candidates, nearby_evidence
from .model_errors import ModelFailure


PROMPT=episode_scan.PROMPT+"""
This is a fresh discovery pass for the selected episode. Look for assets and appearances missed earlier,
including brief appearances and costume changes. The catalogue and unresolved names are clues, not a list
of what is visible. Report confidently visible assets even when they are missing from both lists.
Use existing IDs for the same asset; report a new ID only for a genuinely different asset or look.
If an unresolved name is confirmed, use that name in the asset description while reusing any matching ID.
"""


def merge_new_assets(agent,folder,original,scope,history_size):
    catalog=merge.asset_catalog(agent)
    new=[a["candidate"] for a in agent["assets"] if a["candidate"] not in original]
    if not new:
        return set()
    local=merge.LocalEvidence(folder)
    signatures={key:local.signature(asset) for key,asset in catalog.items()}
    trusted={key for item in agent["appearances"][history_size:] if not item["uncertain"]
             for key in (item["identity"],item["look"]) if key}
    previous=list(original)
    deferred=set()
    for key in sorted(new,key=lambda key:bool(catalog[key].get("parent"))):
        item=catalog[key]
        if item.get("parent") in deferred or key not in trusted:
            deferred.add(key)
            continue
        ranked=merge.candidates_for(agent,catalog,key,previous,signatures)
        if ranked:
            score,strong,target=ranked[0]
            if strong and (len(ranked)==1 or score-ranked[1][0]>=.35):
                merge.merge(agent,key,target,"指定分集重新解析，原片证据一致")
                catalog=merge.asset_catalog(agent)
            else:
                deferred.add(key)
        else:
            previous.append(key)
    for key in deferred:
        item=catalog[key]
        if item["kind"]=="characters" and not item.get("parent"):
            continue
        agent["video_candidates"].append(dict(candidate=f"{item['episode']}/{scope}/{key}",
            episode=item["episode"],index=item["index"],sample=item["sample"],kind=item["kind"],name=item["name"],
            reason="重新解析已定位出场，资产归属待确认。",rect=item["rect"],pending_evidence=True))
    return deferred


def resolve_legacy_candidates(agent,definitions,bindings,accepted,legacy):
    observed=defaultdict(list)
    for item in accepted:
        observed[item["identity"],item.get("look")].append(item)
    names=defaultdict(lambda:defaultdict(list))
    for key,(identity,look) in bindings.items():
        pair=(merge.active_id(agent,identity),merge.active_id(agent,look))
        sightings=observed.get(pair)
        if not sightings:
            continue
        definition=definitions[key]
        kind,name=definition.kind,definition.name
        names[kind,merge.normalized(name)][pair[0]].extend(sightings)
        if definition.look_name:
            names[kind,merge.normalized(name+"／"+definition.look_name)][pair[1]].extend(sightings)
    for item in legacy:
        matches=names.get((item["kind"],merge.normalized(item["name"])),{})
        if len(matches)==1:
            target,sightings=next(iter(matches.items()))
            evidence=sightings[0]
            if item.get("sample") is not None:
                nearby=[o for o in sightings if nearby_evidence(item,o)]
                if not nearby:
                    continue
                evidence=min(nearby,key=lambda o:abs(o["sample"]-item["sample"]))
            item.update(resolved=True,disposition="auto_linked",asset_id=target,
                        reference={k:evidence[k] for k in ("episode","index","sample","box")})


def deduplicate_candidates(agent,previous_count):
    candidates=agent.get("video_candidates",[])
    kept=candidates[:previous_count]
    unresolved=defaultdict(list)
    for item in kept:
        if not item.get("resolved"):
            unresolved[item["episode"],item["kind"],merge.normalized(item["name"])].append(item)
    for item in candidates[previous_count:]:
        group=unresolved[item["episode"],item["kind"],merge.normalized(item["name"])]
        if any(earlier.get("sample")==item.get("sample") for earlier in group):
            continue
        if len(group)==1 and group[0].get("sample") is None and item.get("sample") is not None:
            group[0].update(sample=item["sample"],index=item["index"])
            continue
        group.append(item)
        kept.append(item)
    agent["video_candidates"]=kept


def apply_batch(run,folder,ep,start,end,result,scope):
    agent=run["agent"]
    original=merge.asset_catalog(agent)
    history=agent.get("appearances",[])
    history_size=len(history)
    issues=agent.get("issues",[])
    issues_size=len(issues)
    staging_size=len(agent.get("staging",[]))
    previous_candidates=len(agent.get("video_candidates",[]))
    legacy=[item for item in agent.get("video_candidates",[]) if item["episode"]==ep["id"] and not item.get("resolved")]
    bindings=episode_scan.apply_episode(run,ep,start,end,result,folder,scope=scope)
    deferred=merge_new_assets(agent,folder,original,scope,history_size)
    existing={(o["episode"],o["sample"],o["identity"],o.get("look")) for o in history[:history_size] if not o.get("ignored")}
    looks={(epid,sample,identity):look for epid,sample,identity,look in existing if look}
    accepted=[]
    additions=[]
    for item in agent["appearances"][history_size:]:
        identity,look=item["identity"],item.get("look")
        if item["uncertain"] or identity in deferred or look in deferred:
            continue
        actor=(item["episode"],item["sample"],identity)
        if look and actor in looks and looks[actor]!=look:
            continue
        accepted.append(item)
        key=(*actor,look)
        if key not in existing:
            additions.append(item)
            existing.add(key)
            if look:
                looks[actor]=look
    referenced={key for item in accepted for key in (item["identity"],item.get("look"))}
    for asset in agent["assets"]:
        key=asset["candidate"]
        if key in original and key in referenced and asset.get("appearance"):
            original[key]["appearance"]=vi.combine_appearance(original[key].get("appearance"),asset["appearance"])
    agent["assets"]=[original.get(a["candidate"],a) for a in agent["assets"]
                     if a["candidate"] in original or a["candidate"] in referenced]
    agent["appearances"]=history[:history_size]+additions
    agent["issues"]=issues[:issues_size]
    staging=agent.get("staging",[])
    known_notes={(s["episode"],s["sample"],s["note"]) for s in staging[:staging_size]}
    agent["staging"]=staging[:staging_size]+[
        s for s in staging[staging_size:] if (s["episode"],s["sample"],s["note"]) not in known_notes]
    definitions,_=result.definitions()
    resolve_legacy_candidates(agent,definitions,bindings,accepted,legacy)
    deduplicate_candidates(agent,previous_candidates)
    link_pending_candidates(agent)
    added=[a for a in agent["assets"] if a["candidate"] not in original]
    if agent["phase"] in {"identities","art"}:
        images=run["board"]["images"]
        missing=[a for a in agent["assets"] if a["candidate"] in referenced and a["candidate"] not in images]
        for asset in sorted(missing,key=lambda asset:bool(asset.get("parent"))):
            parent=asset.get("parent")
            waiting=parent and images.get(parent,{}).get("status")!="approved"
            source=dict(episode=asset["episode"],index=asset["index"],sample=asset["sample"],box=asset["rect"])
            images[asset["candidate"]]=storyboard.asset_task(asset,source,"waiting_base" if waiting else "pending")
            if asset["kind"]=="characters" and not parent:
                agent["phase"]="identities"
    native_av.refresh_jobs(run,{ep["id"]})
    return len(added),len(additions)


def reparse(manager,run,folder,config,ask):
    task=run["evidence_reparse"]
    for ep in run["episodes"]:
        eid=ep["id"]
        if eid not in task["positions"]:
            continue
        limits=task.setdefault("limits",{})
        retries=task.setdefault("retries",{})
        while (start:=task["positions"][eid])<len(ep["clips"]):
            limit=limits.get(eid,ep.get("video_batch_size") or len(ep["clips"]))
            end,first,duration=episode_scan.video_span(ep,start,limit)
            agent=run["agent"]
            context=dict(episode=ep["position"],duration_seconds=duration,market=run["country"],language=run["locale"],
                art_direction=run["art_direction"], brief=agent.get("brief",""),
                catalog=[{k:a.get(k) for k in ("candidate","kind","name","parent","reason")} for a in agent["assets"]],
                unresolved_names=[a["name"] for a in agent.get("video_candidates",[])
                                  if a["episode"]==eid and not a.get("resolved")])
            task["current_episode"]=ep["position"]
            with episode_scan.video_input(folder,ep,start,end,first,duration) as video:
                try:
                    result=ask(config,PROMPT,context,[("指定分集原片",video)],episode_scan.EpisodeScan)
                except ModelFailure as exc:
                    exc.diagnostic["location"]=f"第 {ep['position']} 集 {first/media.FPS:.2f}–{first/media.FPS+duration:.2f} 秒"
                    attempts=retries.get(eid,0)
                    if (exc.diagnostic.get("detail")=="达到输出长度限制" and end-start>1
                            and attempts<agent.get("max_attempts",3)):
                        limits[eid]=max(1,(end-start)//2)
                        retries[eid]=attempts+1
                        manager.save(run)
                        continue
                    raise
            staged=dict(run,agent=deepcopy(agent),board=deepcopy(run["board"]),episodes=deepcopy(run["episodes"]))
            added,appearances=apply_batch(staged,folder,ep,start,end,result,task["id"])
            run.update(agent=staged["agent"],board=staged["board"],episodes=staged["episodes"])
            if result.story_background is not None:
                task.setdefault("story_segments",{}).setdefault(eid,{})[str(start)]=result.story_background.model_dump(exclude_none=True)
            if end==len(ep["clips"]) and eid in task.get("story_segments",{}):
                next(e for e in run["episodes"] if e["id"]==eid)["story_segments"]=task["story_segments"].pop(eid)
            task["positions"][eid]=end
            retries.pop(eid,None)
            task["added"]+=added
            task["appearances"]+=appearances
            run["board"]["revision"]+=1
            manager.save(run)
