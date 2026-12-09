"""Resolve fictional people depicted inside photographic props before drawing the prop."""
import os
import re
from tempfile import NamedTemporaryFile
from typing import Literal
from uuid import UUID, uuid5

from pydantic import Field, ValidationInfo, model_validator

from .cast_appearance import ScreenAppearance
from .inventory_fields import InventoryFields
from .render_services import ServiceFailure


PHOTO = re.compile(r"照片|相片|合影|全家福|证件照|肖像|画像|\b(?:photo(?:graph)?|portrait)s?\b", re.I)
DOCUMENT = re.compile(r"证件|证书|工牌|护照|档案|\b(?:passport|badge|document|ID card)\b", re.I)
VISIBLE_PRINT = re.compile(r"照片(?:画面|里|中|上|完全展开)|照片内|相片(?:里|中|上)|证件(?:照|上)|肖像")
GUIDE = (
    "For a photo, portrait, or ID that depicts a fictional character, describe the contents of the image, "
    "including any name supported by the story. Distinguish the person pictured from the person holding or looking at it. "
    "Choose evidence where the image surface is visible."
)


class DepictedPerson(InventoryFields):
    role_id: str | None = None
    match_basis: Literal["story", "appearance"] | None = None
    source_name: str | None = Field(default=None,max_length=36)
    role: str = Field(min_length=1,max_length=120)
    pose_and_wardrobe: str = Field(default="",max_length=160)
    appearance: ScreenAppearance | None = None


class PhotoReading(InventoryFields):
    composition: str = Field(min_length=1,max_length=360)
    evidence_index: int = Field(ge=1)
    print_box: tuple[float,float,float,float] | None = None
    people: list[DepictedPerson] = Field(max_length=9)

    @model_validator(mode="after")
    def check_evidence_index(self,info: ValidationInfo):
        if info.context and self.evidence_index>len(info.context["evidence"]):
            raise ValueError("照片截图编号超出本次提供的证据范围")
        if self.print_box is not None:
            x,y,w,h=self.print_box
            if not (0<=x<1 and 0<=y<1 and 0<w<=1-x+1e-6 and 0<h<=1-y+1e-6):
                raise ValueError("照片边界应为归一化的 [x,y,宽,高]")
        return self


def is_photo(item):
    if item.get("kind")!="props":
        return False
    name=item.get("name","")
    return bool(item.get("photo_evidence") or PHOTO.search(name) or DOCUMENT.search(name) and PHOTO.search(item.get("note","")))


def print_reference(path):
    """Trim a verified white presentation mat from the video reference copy."""
    import cv2
    import numpy as np

    if not path.is_file():
        return path
    target=path.with_name(path.stem+"-print-reference.png")
    if target.is_file():
        return target
    image=cv2.imread(str(path),cv2.IMREAD_COLOR)
    if image is None or min(image.shape[:2])<100:
        return path
    height,width=image.shape[:2]
    scale=min(1,500/max(height,width))
    sample=cv2.resize(image,(round(width*scale),round(height*scale)),interpolation=cv2.INTER_AREA) if scale<1 else image
    light=np.min(sample,axis=2)>=242
    h,w=light.shape
    corners=[light[y:y+h//20,x:x+w//20] for y in (0,h-h//20) for x in (0,w-w//20)]
    if any(float(c.mean())<.94 for c in corners):
        return path
    ys=np.flatnonzero((~light).mean(axis=1)>.24)
    xs=np.flatnonzero((~light).mean(axis=0)>.24)
    if not len(xs) or not len(ys):
        return path
    left,top=int(xs[0]),int(ys[0])
    right,bottom=int(xs[-1])+1,int(ys[-1])+1
    if (right-left)<.55*w or (bottom-top)<.50*h:
        return path
    padding=round(.04*min(right-left,bottom-top))
    edges=(max(0,left-padding),max(0,top-padding),min(w,right+padding),min(h,bottom+padding))
    if (edges[2]-edges[0])*(edges[3]-edges[1])>=.86*w*h:
        return path
    x0,y0,x1,y1=(round(edge/scale) for edge in edges)
    ok,encoded=cv2.imencode(".png",image[y0:y1,x0:x1])
    if not ok:
        return path
    with NamedTemporaryFile(dir=target.parent,delete=False) as temp:
        temporary=temp.name
        try:
            temp.write(encoded.tobytes())
            temp.close()
            os.replace(temporary,target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
    return target


def source_samples(run,folder,item):
    from .visual_inventory import frame_path, prepare_frames

    episodes={ep["id"]:ep for ep in run["episodes"]}
    key=item.get("candidate") or item["id"]
    observations=[(o["episode"],o["index"],o["sample"]) for o in run["agent"].get("appearances",[])
                  if o["identity"]==key and not o.get("ignored") and o.get("sample") is not None]
    if item.get("sample") is not None:
        observations.insert(0,(item["episode"],item["index"],item["sample"]))
    eid,index=item["episode"],item["index"]
    clips=episodes[eid]["clips"]
    clip=clips[index]
    anchor=item.get("sample")
    if anchor is None:
        anchor=clip["start"]+clip["frames"]//2
    nearby=[(eid,index,anchor)]
    for offset in (-20,-36,16,32):
        frame=anchor+offset
        for n,other in enumerate(clips):
            if other["start"]<=frame<other["start"]+other["frames"]:
                nearby.append((eid,n,frame))
                break
    available=list(dict.fromkeys([*nearby,*observations]))
    clues={}
    for eid,index,_ in available:
        reading=episodes[eid]["clips"][index].get("source_reading",{})
        clues[eid,index]=" ".join(reading.get(field,"") for field in ("opening","change","closing"))
    selected=sorted(available,key=lambda at:not VISIBLE_PRINT.search(clues[at[:2]]))[:7]
    frames={(eid,sample):index for eid,index,sample in selected}
    prepare_frames(run,folder,[(eid,frames[eid,sample],sample) for eid,sample in sorted(frames)])
    context=[dict(index=n,episode=episodes[eid]["position"],seconds=round(sample/24,3),
                  action=clues[eid,index],
                  dialogue=[line["text"] for line in episodes[eid].get("source_lines",[])
                            if line["start"]-4<=sample/24<=line["end"]+4][:4])
             for n,(eid,index,sample) in enumerate(selected,1)]
    pictures=[(f"照片道具原片证据 {n}",frame_path(folder,eid,sample))
              for n,(eid,_,sample) in enumerate(selected,1)]
    return selected,context,pictures


def read(manager,run,folder,item,catalog,images):
    from . import director, storyboard
    from .visual_inventory import frame_path

    samples,evidence,pictures=source_samples(run,folder,item)
    roles=[a for a in catalog.values() if a.get("kind")=="characters" and not a.get("parent")
           and a["candidate"] in images]
    nearby=" ".join(row["action"]+" "+" ".join(row["dialogue"]) for row in evidence)
    roles.sort(key=lambda a:(a["name"] not in nearby,a["episode"]!=item["episode"]))
    gallery=[a for a in roles if a.get("sample") is not None and
             frame_path(folder,a["episode"],a["sample"]).is_file()][:18]
    for offset in range(0,len(gallery),9):
        group=gallery[offset:offset+9]
        paths=[director.source_crop(folder,a) for a in group]
        sheet=storyboard.ref_sheet(paths,folder/f"photo-cast-{item['id']}-{offset}.jpg")
        pictures.append(("原片角色按从左到右、从上到下排列 "+", ".join(a["candidate"] for a in group),sheet))
    result=director.ask(manager.model_config(),
        GUIDE+" From the supplied source evidence, describe only the printed image and its physical layout. "
        "Keep legible dates and plot clues. Choose evidence_index where the front of the physical print is visible. "
        "Return its outer bounds as normalized print_box [x,y,width,height]. If no supplied frame shows the printed side, return "
        "print_box=null and people=[]. Never use a reaction shot, a holder's face, or the back of the print. "
        "For each distinct person within those bounds, use a supplied role_id only if the story or source "
        "pictures support the match. A spoken identification of the pictured person takes precedence over resemblance. "
        "A childhood photo can depict an existing adult character. Use match_basis=story when dialogue or plot "
        "establishes that link across ages. Do not link people of different generations by resemblance alone. "
        "Use null for a person with no reliable match. Give source_name only for an evidenced fictional name. "
        "For each of these people record approximate life stage, gender if supported, body build, role and photo-specific "
        "pose and wardrobe. Record the life stage visible inside the print, even when it differs from the current role. "
        "Use appearance.gender male/female, life_stage and build with the schema labels, or null. "
        "Omit facial features and signatures of the original performers. List people in print order, left to right.",
        dict(prop=item["name"],evidence=evidence,roles=[dict(id=a["candidate"],name=a["name"],
             aliases=list(run.get("character_names",{}).get(a["candidate"],{}).get("aliases",{}))) for a in roles[:18]]),
        pictures,PhotoReading)
    return result,samples[result.evidence_index-1]


def evidence_signature(item):
    return [3,item["episode"],item.get("sample"),item.get("crop")]


def prepare(manager,run,folder,item):
    from . import storyboard

    if not is_photo(item) or (folder/("image-result-"+item["version"]+".bin")).exists():
        return
    if item.get("photo_evidence")==evidence_signature(item):
        return
    images=run["board"]["images"]
    assets=run["agent"]["assets"]
    catalog={a["candidate"]:a for a in assets}
    names={}
    for key,asset in catalog.items():
        if key not in images or asset["kind"]!="characters" or asset.get("parent"):
            continue
        aliases=run.get("character_names",{}).get(key,{}).get("aliases",[])
        for name in [asset["name"],*aliases]:
            names.setdefault(name.strip().casefold(),set()).add(key)
    result,(eid,index,sample)=read(manager,run,folder,item,catalog,images)
    if result.print_box is None:
        raise ServiceFailure("原片候选帧没有清晰露出印刷面，请先调整照片道具的原片截图。")
    crop=list(result.print_box)
    people=[]
    for number,person in enumerate(result.people,1):
        source_name=person.source_name.strip() if person.source_name else ""
        matches=names.get(source_name.casefold(),set())
        key=next(iter(matches)) if len(matches)==1 else None
        if key is None and (not source_name or person.match_basis=="story"):
            key=person.role_id
        if key in catalog and person.appearance and person.appearance.gender:
            gender=(catalog[key].get("appearance") or {}).get("gender")
            if gender and gender!=person.appearance.gender:
                key=None
        if not (key in images and images[key]["kind"]=="characters" and not images[key].get("parent")):
            seed=source_name.casefold() or f"{item['id']}/{number}"
            key=str(uuid5(UUID(run["id"]),"photo-role/"+seed))
            if key not in images:
                source=dict(episode=eid,index=index,sample=sample,box=crop)
                name=source_name or f"{item['name']}中的人物 {number}"
                asset=dict(candidate=key,kind="characters",name=name,episode=eid,index=index,sample=sample,
                           rect=source["box"],reference_kind="frame",parent=None,photo_only=True,
                           direction=person.role,reason="剧情照片中的人物",
                           appearance=person.appearance.model_dump() if person.appearance else {})
                assets.append(asset)
                images[key]=storyboard.asset_task(asset,source,"pending")
        life_stage=person.appearance.life_stage if person.appearance else None
        people.append(dict(role_id=key,direction=person.pose_and_wardrobe,life_stage=life_stage))
    item.update(episode=eid,index=index,sample=sample,crop=crop)
    item.update(photo_evidence=evidence_signature(item),photo_composition=result.composition,photo_people=people,
                refs=list(dict.fromkeys(p["role_id"] for p in people)))
    manager.save(run)


def prompt(item,refs,*,include_source=True):
    instructions=("Rebuild the complete physical prop with its printed picture for the target market. "
                  "Keep the story evidence, documented date and composition. "
                  "Adapt the pictured wardrobe and place to the target market and the documented period. "
                  "Depict pictured people only inside the print or frame.")
    if include_source:
        instructions+=" "+item["photo_composition"]
    if not item["photo_people"]:
        return instructions
    order={ref["id"]:n for n,ref in enumerate(refs,1)}
    people=[]
    for n,person in enumerate(item["photo_people"],1):
        sheet=order[person["role_id"]]
        description=f"Pictured person {n} uses performer sheet {sheet}."
        if include_source and person["direction"]:
            description+=" "+person["direction"]
        if stage:=person.get("life_stage"):
            description+=f" Depict this same localized character at the life stage visible in the photo: {stage}."
        if stage in {"儿童","少年"}:
            description+=(" Reconstruct age-appropriate facial and body proportions, skin and hair. "
                          "Use the localized sheet for recognizable identity cues such as relative eye spacing and "
                          "brow shape. The finished image must depict a child or teenager of the specified stage.")
        people.append(description)
    return (instructions+" @Assets shows the localized performer sheets in left-to-right, top-to-bottom order. "
            "The four views within one sheet show one person. Recreate each pictured person's face from "
            "their designated localized sheet, adjusting age and photographic style to the story date. "
            "Show one complete prop in its correct physical format. Omit the design-sheet layout. "+" ".join(people))
