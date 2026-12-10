"""Manual ownership and identity corrections before asset generation."""
from collections import defaultdict
from itertools import combinations
from uuid import uuid4

from . import asset_merge, director, production_restart
from .render_media import FPS
from .storyboard import require

MERGED = "人工归集角色"
REASSIGNED = "人工修正出场归属"


def can_edit(run):
    agent=run.get("agent") or {}
    board=run.get("board") or {}
    return (run.get("pipeline")=="native_av" and run["state"]=="design" and agent.get("vision")
            and agent.get("phase")=="plan" and agent.get("inventory_stage")!="episodes"
            and board.get("shared") and not board["images"] and not production_restart.has_storyboards(run))


def character(catalog,key,*,base_only=False):
    asset=catalog.get(key)
    require(asset and asset["kind"]=="characters" and (not base_only or not asset.get("parent")),
            "请选择当前计划中已登记的角色"+("基础形象" if base_only else "或造型"))
    return asset


def sightings(agent,asset):
    field="look" if asset.get("parent") else "identity"
    return [(i,row) for i,row in enumerate(agent.get("appearances",[]))
            if row.get(field)==asset["candidate"] and not row.get("ignored")]


def conflicts(left,right):
    return asset_merge.conflicting_frames((row for _,row in left),(row for _,row in right))


def review_pairs(run):
    agent=run["agent"]
    roles=[a for a in agent["assets"] if a["kind"]=="characters" and not a.get("parent")]
    labels={a["candidate"]:asset_merge.label(a) for a in roles}
    linked=set()
    excluded=set()
    previously_separate=set()
    for issue in agent.get("issues",[]):
        if issue.get("type")!="asset_merge":
            continue
        source=asset_merge.active_id(agent,issue["asset"])
        pairs={frozenset((source,asset_merge.active_id(agent,key))) for key in issue["candidates"]}
        if not issue.get("resolved"):
            linked.update(pairs)
        elif issue.get("decision")=="keep":
            previously_separate.update(pairs)
            if issue.get("character_reviewed"):
                excluded.update(pairs)
    by_role=defaultdict(list)
    for row in agent.get("appearances",[]):
        if row["identity"] in labels and not row.get("ignored") and not row.get("uncertain"):
            by_role[row["identity"]].append(row)
    order={ep["id"]:ep["position"] for ep in run["episodes"]}
    def frame_order(row):
        return order.get(row["episode"],len(order)+1),row.get("sample") or 0

    reviews=[]
    for left,right in combinations(roles,2):
        left_id,right_id=left["candidate"],right["candidate"]
        pair=frozenset((left_id,right_id))
        short,long=sorted((labels[left_id],labels[right_id]),key=len)
        names_match=len(short)>=2 and short in long
        if pair in excluded or not names_match and pair not in linked:
            continue
        if not by_role[left_id] or not by_role[right_id]:
            continue
        frames=asset_merge.conflicting_frames(by_role[left_id],by_role[right_id])
        kept,source=sorted((left,right),key=lambda a:(frame_order(a)[0],len(labels[a["candidate"]]),frame_order(a)[1]))
        first=min((rows[0] for rows,_ in frames),key=frame_order) if frames else source
        review=dict(source=source["candidate"],target=kept["candidate"],episode=first["episode"],
                    sample=first.get("sample"),count=len(frames))
        if pair in previously_separate:
            review["previously_separate"]=True
        reviews.append(review)
    return sorted(reviews,key=lambda row:(not row["count"],*frame_order(row)))


def original_names(run,episodes):
    agent=run["agent"]
    names=defaultdict(set)
    for ep in run["episodes"]:
        if ep["id"] not in episodes:
            continue
        scan=ep.get("scan_inventory") or {}
        roles={a["candidate"]:a["name"] for a in scan.get("assets",[]) if a["kind"]=="characters" and not a.get("parent")}
        for row in scan.get("appearances",[]):
            if row["identity"] in roles and not row.get("ignored"):
                key=evidence_key(row)+(asset_merge.active_id(agent,row.get("look")),)
                names[key].add(roles[row["identity"]])
    return {key:next(iter(values)) for key,values in names.items() if len(values)==1}


def preview(run,source,against=None):
    require(can_edit(run),"请在确认资产计划前调整角色")
    agent=run["agent"]
    catalog=asset_merge.asset_catalog(agent)
    asset=character(catalog,source,base_only=against is not None)
    rows=sightings(agent,asset)
    positions={ep["id"]:ep["position"] for ep in run["episodes"]}
    revision=run["board"]["revision"]
    def show(row,index,names):
        name=names.get(evidence_key(row)+(row.get("look"),))
        return dict(row,row=index,original_name=name if name!=catalog[row["identity"]]["name"] else None)

    if against is None:
        names=original_names(run,{row["episode"] for _,row in rows})
        return dict(revision=revision,appearances=[
            show(row,i,names) for i,row in sorted(rows,key=lambda entry:(
                positions[entry[1]["episode"]],entry[1]["sample"],entry[0]))])
    target=character(catalog,against,base_only=True)
    require(source!=against,"请选择另一个角色")
    other=sightings(agent,target)
    indices={id(row):i for i,row in rows+other}
    pairs=conflicts(rows,other)
    pairs.sort(key=lambda pair:(positions[pair[0][0]["episode"]],pair[0][0]["sample"]))
    names=original_names(run,{a[0]["episode"] for a,_ in pairs})
    return dict(revision=revision,conflicts=[
        [show(row,indices[id(row)],names) for side in pair for row in side] for pair in pairs])


def require_no_conflicts(run,pairs):
    if pairs:
        row=pairs[0][0][0]
        position=next(ep["position"] for ep in run["episodes"] if ep["id"]==row["episode"])
        require(False,f"第 {position} 集 {row['sample']/FPS:.2f} 秒有两个不同的出场框，请先修正出场归属。")


def merge(run,source,target,*,reason=MERGED):
    agent=run["agent"]
    catalog=asset_merge.asset_catalog(agent)
    old=character(catalog,source,base_only=True)
    kept=character(catalog,target,base_only=True)
    require(source!=target,"请选择另一个角色")
    require_no_conflicts(run,conflicts(sightings(agent,old),sightings(agent,kept)))
    asset_merge.merge(agent,source,target,reason,manual=True)
    for case in agent.get("issues",[]):
        if case.get("type")=="asset_merge" and not case.get("resolved"):
            key=asset_merge.active_id(agent,case["asset"])
            if key==target and any(asset_merge.active_id(agent,k)==key for k in case["candidates"]):
                case.update(resolved=True,decision=target,resolution=reason)
    director.record(agent,f"已将「{old['name']}」归集到「{kept['name']}」，出场和造型已迁移。")


def evidence_key(row,box="box"):
    return row.get("episode"),row.get("index"),row.get("sample"),tuple(row.get(box) or ())


def set_reference(asset,row):
    for key in ("episode","index","sample"):
        asset[key]=row[key]
    asset.update(rect=row["box"],reference_kind="crop")
    for key in ("manual_reference","reference_anchor","appearance"):
        asset.pop(key,None)


def repair_aliases(run,catalog,source,target,reason):
    # An episode's old identity label follows its looks only when every raw look moved.
    agent=run["agent"]
    aliases=agent.get("asset_aliases",{})
    for ep in run["episodes"]:
        scan=ep.get("scan_inventory") or {}
        roles_with_unstyled_rows={o["identity"] for o in scan.get("appearances",[]) if not o.get("look")}
        owners=defaultdict(set)
        for look in scan.get("assets",[]):
            if look.get("parent"):
                active=catalog.get(asset_merge.active_id(agent,look["candidate"]))
                owners[look["parent"]].add(active.get("parent") if active else None)
        for key,parents in owners.items():
            if (parents=={target} and key in aliases and key not in roles_with_unstyled_rows
                    and asset_merge.active_id(agent,key)==source):
                aliases[key].update(target=target,reason=reason)


def reassign(run,folder,source,target,indices,*,reason=REASSIGNED):
    agent=run["agent"]
    catalog=asset_merge.asset_catalog(agent)
    old=character(catalog,source)
    old_name=old["name"]
    new=character(catalog,target,base_only=True)
    owner=old.get("parent") or source
    require(owner!=target,"请选择另一个角色")
    available=dict(sightings(agent,old))
    selected=set(indices)
    require(selected and selected<=available.keys(),"请选择当前角色的出场记录")
    require_no_conflicts(run,conflicts(((i,available[i]) for i in selected),sightings(agent,new)))
    by_look=defaultdict(list)
    for i,row in available.items():
        if i in selected:
            by_look[row.get("look")].append(row)

    moved={}
    split_looks=[]
    for key,rows in by_look.items():
        new_look=key
        if key:
            asset=catalog[key]
            moved_all=len(rows)==len(sightings(agent,asset))
            name=new["name"]+"／"+asset["name"].split("／")[-1]
            if moved_all:
                asset.update(parent=target,name=name)
            else:
                new_look=str(uuid4())
                copy=dict(asset,candidate=new_look,parent=target,name=name)
                set_reference(copy,next((row for row in rows if not row.get("uncertain")),rows[0]))
                agent["assets"].append(copy)
                catalog[new_look]=copy
                split_looks.append(asset)
        for row in rows:
            moved[evidence_key(row)+(key,)]=new_look
            row.update(identity=target,look=new_look,uncertain=False)

    moved_frames={key[:-1] for key in moved}
    for asset in [catalog[owner],*split_looks]:
        if evidence_key(asset,"rect") in moved_frames:
            remaining=[row for _,row in sightings(agent,asset)]
            if remaining:
                set_reference(asset,next((row for row in remaining if not row.get("uncertain")),remaining[0]))
                if folder is not None:
                    (folder/"analysis"/(asset["candidate"]+".jpg")).unlink(missing_ok=True)
    for item in agent.get("video_candidates",[]):
        key=item.get("asset_id")
        frame=evidence_key(item.get("reference") or {})
        if key==owner and frame in moved_frames:
            item["asset_id"]=target
        elif frame+(key,) in moved:
            item["asset_id"]=moved[frame+(key,)] or target
    for issue in agent.get("issues",[]):
        if not issue.get("resolved") and issue.get("identity")==owner:
            key=evidence_key(issue)+(issue.get("look"),)
            if key in moved:
                issue.update(resolved=True,decision=moved[key] or target,resolution=reason)
    repair_aliases(run,catalog,owner,target,reason)
    director.record(agent,f"已将「{old_name}」的 {len(selected)} 条出场归给「{new['name']}」。")
