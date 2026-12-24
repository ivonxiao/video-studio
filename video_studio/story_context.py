"""Evidence-backed story context shared by inventory, the workbench and render prompts."""
from collections import defaultdict

from pydantic import Field

from .domain import StrictModel
from .inventory_fields import InventoryFields


class Finding(StrictModel):
    value: str = Field(min_length=1,max_length=40)
    evidence: str = Field(min_length=1,max_length=160)


class StoryBackground(InventoryFields):
    genre: Finding | None = None
    period: Finding | None = None
    environment: Finding | None = None
    place: Finding | None = None


LABELS={"genre":"题材","period":"故事时代","environment":"城乡环境","place":"主要发生地"}
GUIDE="""Report story_background in Chinese from the supplied source evidence. Each supported finding needs
a short label and a specific observable reason. Use null when unsupported. Genre describes the main dramatic
conflict, not the visual style. Use a simple reusable category such as 家庭, 爱情, 职场 or 悬疑 where appropriate.
For period prefer a broad era (e.g. 当代) unless a date is established. For environment distinguish 都市、城镇、乡村
or 城乡混合 only when supported. For place give the principal recurring or story-central setting at the
most specific supported level. Never invent a city, province, date or a person's origin. A passing location,
a single building's decor, target country/language and art direction are not evidence of the original story."""


def summary(episodes):
    grouped={field:defaultdict(dict) for field in LABELS}
    for ep in episodes:
        for segment in ep.get("story_segments",{}).values():
            for field,entry in segment.items():
                if field in grouped and entry:
                    grouped[field][entry["value"]].setdefault(ep["position"],entry["evidence"])
    return {field:[dict(value=value,episodes=[dict(position=n,evidence=by_ep[n]) for n in sorted(by_ep)])
                   for value,by_ep in sorted(values.items(),key=lambda row:-len(row[1]))]
            for field,values in grouped.items()}


def render_context(run,episode_id,*,include_place=True):
    # Prefer this episode's period and location (a flashback or a move may differ from the series).
    episodes=run.get("episodes",[])
    series=summary(episodes)
    local=summary(ep for ep in episodes if ep.get("id")==episode_id)
    parts=[]
    for field,label in LABELS.items():
        if field=="place" and not include_place:
            continue
        rows=local[field] or series[field]
        if rows:
            best=len(rows[0]["episodes"])
            parts.append(label+"："+ "、".join(row["value"] for row in rows[:3] if len(row["episodes"])==best))
    if not parts:
        return ""
    return ("原作剧情背景（"+"；".join(parts)+"）。按目标市场和项目设定转换为当地对应的时代与生活环境。"
            "城乡环境描述故事发生地，人物籍贯、居住地和阶层须有角色本人的剧情依据。")


def backfill(manager,run,config,ask):
    from .llm_usage import check_run_active
    for ep in run["episodes"]:
        check_run_active()
        if ep.get("story_segments"):
            continue
        agent=run["agent"]
        saved=ep.get("scan_inventory") or {}
        assets=saved.get("assets") or [a for a in agent["assets"] if a["episode"]==ep["id"]]
        staging=saved.get("staging") or [s for s in agent.get("staging",[]) if s["episode"]==ep["id"]]
        def sample(rows,limit):
            if len(rows)<=limit:
                return rows
            return [rows[i*(len(rows)-1)//(limit-1)] for i in range(limit)]
        evidence=dict(episode=ep["position"],
                      assets=[(a["kind"],a["name"],a.get("reason","")) for a in sample(assets,80)],
                      events=sample(list(dict.fromkeys(s["note"] for s in staging if s.get("note"))),80))
        if assets or evidence["events"]:
            result=ask(config,GUIDE+" Return the story background fields at the top level. Use only these previously "
                       "saved observations. Do not infer an ending or genre from a lone prop.",evidence,[],StoryBackground)
        else:
            result=StoryBackground()
        ep["story_segments"]={"saved":result.model_dump(exclude_none=True)}
        manager.save(run)
