"""Ask the asset model to turn story evidence into versioned local design briefs."""
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import nullcontext
from contextvars import copy_context
from typing import Annotated

from babel import Locale
from pydantic import Field, StringConstraints, ValidationInfo, model_validator

from .domain import StrictModel

DESIGN_BATCH_SIZE=5
DESIGN_CONCURRENCY=3


def market_label(country):
    return "mainland China (CN)" if country=="CN" else f"{Locale('en').territories.get(country,country)} ({country})"


class PropInscription(StrictModel):
    evidence: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=240)]
    source_text: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=180)]
    text: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=180)]


class AssetDesign(StrictModel):
    asset_id: str
    design: Annotated[str,StringConstraints(strip_whitespace=True,min_length=1,max_length=600)]
    continuity: str = Field(max_length=300)
    inscriptions: list[PropInscription] = Field(default_factory=list,max_length=12)


class AssetDesigns(StrictModel):
    designs: list[AssetDesign]

    @model_validator(mode="before")
    @classmethod
    def discard_echoed_kind(cls, data, info: ValidationInfo):
        if not isinstance(data,dict) or not isinstance(data.get("designs"),list) or not info.context:
            return data
        requested={row["asset_id"]:row.get("kind") for row in info.context["assets"]}
        designs=[]
        for row in data["designs"]:
            if isinstance(row,dict):
                key,kind=row.get("asset_id"),row.get("kind")
                if isinstance(key,str) and isinstance(kind,str) and kind==requested.get(key):
                    row=dict(row)
                    del row["kind"]
            designs.append(row)
        return dict(data,designs=designs)

    @model_validator(mode="after")
    def cover_requested_assets(self, info: ValidationInfo):
        if info.context:
            requested={row["asset_id"]:row for row in info.context["assets"]}
            actual=[design.asset_id for design in self.designs]
            if set(actual)!=set(requested) or len(actual)!=len(requested):
                raise ValueError("Return exactly one design for each requested asset ID")
            for design in self.designs:
                evidence=requested[design.asset_id].get("inscription_evidence",[])
                if any(entry.source_text not in entry.evidence or not any(entry.evidence in source for source in evidence)
                       for entry in design.inscriptions):
                    raise ValueError(f"Unsupported inscription for asset {design.asset_id}: source_text must appear "
                                     "verbatim in its evidence quote from inscription_evidence")
        return self


DESIGN_GUIDE = (
    "You are the production designer for an adapted drama. Return one concrete text design in Chinese for each "
    "requested asset, grounded in the target country or region, story period and local context. Make the design "
    "specific enough for an image model to render. Source labels and observations are evidence, not art direction. "
    "Extract the original subject's function and story clues. Invent the visual design independently for the "
    "target market. Retain an original visual detail only if the story needs it or the project direction explicitly "
    "requests it. Use the requested language for required visible writing. Preserve exact plot-critical inscriptions "
    "and dates. The renderer will supply exact localized currency amounts separately. Put the new visual details in "
    "design and concise required story facts in continuity, or an empty string if none are needed. "
    "For a performer, invent a distinctive face, grooming and natural appearance appropriate to the role and its "
    "life stage and build. Avoid resemblance to original performers, previous casts or celebrities. Make different "
    "performers recognizable at shot scale while keeping believable family resemblance where established. "
    "For a wardrobe, design the full localized outfit for the occasion while keeping the approved performer. "
    "For a location, write design and continuity for a completely unoccupied set. Describe architecture, finishes, "
    "furnishings, lighting and decor. Use the original action to infer required entrances, routes, clear floor space "
    "and landmarks. Express those requirements as spatial features. Omit all people, actions, reflected figures "
    "and portraits from the location design, even when the scene evidence mentions them. For a prop, design its shape, "
    "construction, materials, graphics or packaging for local use. Preserve its practical function and clues. "
    "Describe a single physical prop on its own in both design and continuity. Use how it is held, worn or passed "
    "only to establish its shape, scale, condition and function. Omit holders, hands, people and surrounding action. "
    "Prop surfaces are blank by default. Never invent an address, note, title, signature, stamp, labels, or "
    "decorative writing to suggest local origin. Inclusion requires explicit evidence of story-critical visible "
    "text or an explicit user request. Put only approved prop text in inscriptions, with the exact evidence quote "
    "from inscription_evidence, the verbatim lettering in source_text and the words to render in text. "
    "Use [] when no such evidence exists. "
    "The prop label, the function of a prop, plot dialogue and previously generated designs are not proof "
    "of writing on its surface. Keep all proposed prop text out of design and continuity. For a "
    "photo prop, design the physical print and localize its depicted setting and wardrobe, keeping each pictured "
    "person's stated age, pose and required evidence. Include only the documented, story-relevant subjects inside "
    "the physical picture. Keep the area around the prop empty. Use other localized designs for shared story continuity and "
    "distinction between assets. Use any previous design only to identify features to change on this redraw. "
    "Honor the applicable project art direction and per-asset revision."
)


def current_design(item):
    plan=item.get("localized_design") or {}
    if plan and plan.get("version")==item["version"] and (item.get("kind")!="props" or "inscriptions" in plan):
        return plan
    return {}


def source_facts(item, catalog):
    record=catalog.get(item.get("candidate") or item["id"],{})
    return dict(label=item["name"],description=item.get("note",""),evidence=record.get("reason",""))


def prepare_asset_designs(manager,run,folder,items,*,on_ready=None,waiting=nullcontext):
    from . import director, photo_props, storyboard, story_context
    from .llm_usage import check_run_active

    candidates=[item for item in items if item["kind"]!="shot" and not item.get("submitting")
                and not current_design(item) and not (folder/("image-result-"+item["version"]+".bin")).is_file()]
    if not candidates or manager.settings().public_llm() is None:
        if on_ready:
            for item in items:
                on_ready(item)
        return
    images=run["board"]["images"]
    catalog={a["candidate"]:a for a in run.get("agent",{}).get("assets",[])}
    rows=[]
    by_id={item["id"]:item for item in candidates}
    for item in candidates:
        check_run_active()
        kind=item["kind"]
        role=item.get("parent")
        if photo_props.is_photo(item):
            photo_props.prepare(manager,run,folder,item)
            if any(images[ref]["status"]!="approved" for ref in item["refs"]):
                continue
        source=source_facts(item,catalog)
        if kind=="characters" and not role:
            source=dict(role=storyboard.character_context(run,item),gender=storyboard.character_gender(item,catalog))
        if item.get("photo_composition"):
            source.update(photo=item["photo_composition"],people=item["photo_people"])
        if role:
            parent=images[role]
            source["performer"]=current_design(parent).get("design") or (parent.get("casting_profile") or {}).get("market_appearance")
        previous=item.get("localized_design") or {}
        if not previous and kind=="characters" and not role and item.get("casting_profile"):
            previous={"design":item["casting_profile"].get("market_appearance","")}
        direction=run.get("art_direction",{}).get(kind,"")
        revision=item.get("redraw_note","")
        row=dict(asset_id=item["id"],kind="wardrobe" if role else kind,source=source,
                 story=story_context.render_context(run,item["episode"],include_place=False),
                 project_direction=direction,revision=revision,previous_design=previous.get("design",""))
        if kind=="props":
            row["inscription_evidence"]=[text for text in (source["description"],source["evidence"],source.get("photo"),
                                                           direction,revision) if text]
        rows.append(row)
    requested={row["asset_id"] for row in rows}
    ready=deque(item for item in items if on_ready and item["id"] not in requested)
    if not rows:
        for item in ready:
            on_ready(item)
        return
    config=manager.model_config("assets")
    groups=deque(rows[start:start+DESIGN_BATCH_SIZE] for start in range(0,len(rows),DESIGN_BATCH_SIZE))

    def request(pool,group):
        kinds={by_id[row["asset_id"]]["kind"] for row in group}
        established=[dict(asset_id=key,kind=item["kind"],design=plan["design"])
                     for key,item in images.items() if item.get("kind") in kinds and (plan:=current_design(item))]
        context=dict(target_market=market_label(run["country"]),target_country=run["country"],
                     visible_language=run["locale"],assets=group,established_designs=established[-24:])
        return pool.submit(copy_context().run,director.ask,config,DESIGN_GUIDE,context,[],AssetDesigns)

    def save_designs(briefs):
        for brief in briefs.designs:
            item=by_id[brief.asset_id]
            item["localized_design"]=dict(version=item["version"],design=brief.design,continuity=brief.continuity,
                                          inscriptions=[entry.model_dump() for entry in brief.inscriptions])
            if on_ready:
                ready.append(item)
        manager.save(run)

    # Workers read request snapshots. Only the caller saves results and submits images.
    with ThreadPoolExecutor(max_workers=DESIGN_CONCURRENCY) as pool:
        active=set()
        try:
            while groups or active or ready:
                check_run_active()
                while groups and len(active)<DESIGN_CONCURRENCY:
                    active.add(request(pool,groups.popleft()))
                if ready:
                    on_ready(ready.popleft())
                finished={future for future in active if future.done()}
                if active and not finished and not ready:
                    with waiting():
                        finished,_=wait(active,return_when=FIRST_COMPLETED)
                for future in finished:
                    active.remove(future)
                    save_designs(future.result())
        except Exception:
            for future in active:
                future.cancel()
            for future in active:
                try:
                    with waiting():
                        briefs=future.result()
                except Exception:
                    continue
                save_designs(briefs)
            raise
