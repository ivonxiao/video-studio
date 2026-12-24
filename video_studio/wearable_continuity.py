"""Carry detachable wardrobe state through the source edit, before rendering segments."""
import re
from dataclasses import dataclass

from .casting_context import character_reference_names


WEARABLES = {
    "eyewear": ("太阳眼镜","护目镜","眼镜","墨镜","风镜","sunglasses","goggles","glasses","shades"),
    "headwear": ("棒球帽","遮阳帽","安全帽","礼帽","帽子","baseball cap","sun hat","helmet","hat"),
    "mask": ("口罩","面罩","face mask","mask"),
    "earwear": ("耳饰","耳环","耳钉","耳机","earrings","ear studs","earphones","earbuds"),
}
TERMS = {term:category for category,terms in WEARABLES.items() for term in terms}
ITEM = r"(?:透明|无框|有框|细框|防护)?(?:"+"|".join(re.escape(term) for term in sorted(TERMS,key=len,reverse=True))+")"
WEARING = re.compile(rf"(?P<action>佩戴着?|(?<![未没不])戴着|戴上|头戴|重新戴回|puts on|put on|putting on|puts back on|wears?|wearing)\s*(?:一[副顶对只]|(?:the|his|her|their)\s+)?(?P<item>{ITEM})",re.I)
NOT_WORN = re.compile(rf"(?:没有|没|未|不再)\s*(?:佩戴着?|戴着?)\s*(?P<item>{ITEM})|(?:is|are|was|were)?\s*(?:not wearing|no longer wearing)\s+(?:(?:the|his|her|their)\s+)?(?P<english_item>{ITEM})",re.I)
TAKING_OFF = re.compile(
    rf"(?:(?:用)?[左右]手)?(?:摘下|摘掉|取下|脱下|拿下)[^，。；、→]{{0,14}}?(?P<item>{ITEM})"
    rf"|(?:将|把)(?P<first_item>{ITEM})[^，。；、→]{{0,14}}?(?:摘下|摘掉|取下|脱下)"
    rf"|(?:takes? off|removes?|removed|removing|takes? out|takes? down)\s+(?:(?:the|his|her|their)\s+)?(?P<english_item>{ITEM})"
    rf"|(?P<english_first_item>{ITEM})[^,.;]{{0,18}}?(?:takes? off|removes?|removed|is removed)",re.I
)
PHASES = ("opening","change","closing")
CUT = re.compile(r"转场至|场景切换至|次日|第二天|数小时后|几小时后|多年后|闪回|scene changes to|the next day|hours later|years later|flashback",re.I)


@dataclass(frozen=True)
class State:
    worn: bool
    item: str
    look: str


def subjects(clip,catalog):
    people={}
    for key in clip.get("asset_ids",[]):
        actor=catalog.get(key,{})
        if actor.get("kind")=="characters":
            identity=actor.get("parent") or key
            if identity not in people or actor.get("parent"):
                people[identity]=key
    return people


def identify(text,people,names,fallback):
    matches={key for key in people if any(alias in text for alias in names[key])}
    if len(matches)==1:
        return next(iter(matches))
    if not matches and fallback in people:
        return fallback
    if not matches and len(people)==1:
        return next(iter(people))
    return None


def plan(ep,catalog):
    """Project worn/off state per character. Camera cuts and occlusions do not reset it."""
    carried={}
    scenes=set()
    rows=[]
    for clip in ep.get("clips",[]):
        reading=clip.get("source_reading",{})
        places={key for key in clip.get("asset_ids",[]) if catalog.get(key,{}).get("kind")=="settings"}
        if (places and scenes and places.isdisjoint(scenes)) or CUT.search(reading.get("opening","")):
            carried.clear()
        if places:
            scenes=places
        people=subjects(clip,catalog)
        names={key:character_reference_names(catalog.get(key,catalog[look])["name"]) for key,look in people.items()}
        before={key:state for key,state in carried.items() if people.get(key[0])==state.look}
        row=dict(before=before,after={},changes=set(),conflicts=set())
        rows.append(row)
        subject=None
        for phase in PHASES:
            value=reading.get(phase,"")
            phase_subject=identify(value,people,names,subject)
            absent=list(NOT_WORN.finditer(value))
            events=[(m,"put_on" if m["action"].lower() in {"戴上","重新戴回","puts on","put on","putting on","puts back on"} else "worn")
                    for m in WEARING.finditer(value) if not any(a.start()<=m.start()<a.end() for a in absent)]
            events.extend((m,"off") for m in absent)
            events.extend((m,"remove") for m in TAKING_OFF.finditer(value))
            for match,action in sorted(events,key=lambda event:event[0].start()):
                clause=re.split(r"[，。；→]",value[:match.start()])[-1]
                actor=identify(clause,people,names,phase_subject or subject)
                if actor is None:
                    continue
                look=people[actor]
                worn=action in {"worn","put_on"}
                item=next((match[name] for name in ("item","first_item","english_item","english_first_item")
                           if name in match.groupdict() and match[name]),None)
                family=next(TERMS[term] for term in sorted(TERMS,key=len,reverse=True)
                            if item.casefold().endswith(term.casefold()))
                key=(actor,family)
                prior=carried.get(key)
                if prior and prior.look!=look:
                    prior=None
                if prior and action in {"remove","put_on"} and prior.worn==worn:
                    row["conflicts"].add(key)
                name=prior.item if prior and (not worn or (prior.worn and action!="put_on")) else item
                state=State(worn,name,look)
                carried[key]=state
                if action in {"worn","off"} and phase=="opening":
                    before[key]=state
                elif action in {"remove","put_on"} and (not prior or prior.worn!=worn):
                    row["changes"].add(key)
            subject=phase_subject or subject
        row["after"]={key:state for key,state in carried.items() if people.get(key[0])==state.look}
    return rows


def prompt_lines(row,cast,*,includes_change,after_change,english=False):
    details=[]
    start=row["after"] if after_change else row["before"]
    for key in dict.fromkeys([*start,*row["after"]]):
        role,_=key
        if role not in cast or key in row["conflicts"]:
            continue
        before=start.get(key)
        after=row["after"].get(key)
        if includes_change and key in row["changes"] and after is not None:
            action=((" puts on" if after.worn else " removes")+f" the {after.item} in the observed order, matching its opening and closing state"
                    if english else f"的{after.item}按本镜记录的摘戴顺序和前后状态呈现")
        elif before is None or (after and before.worn!=after.worn):
            continue
        elif before.worn:
            action=(f" keeps the {before.item} on throughout the shot" if english else f"全镜保持佩戴{before.item}")
        else:
            action=(f" keeps the {before.item} off throughout the shot and shows only explicitly described accessory actions"
                    if english else f"全镜保持未佩戴{before.item}，画面只呈现本镜明确指定的配件动作")
        details.append(cast[role]+action)
    if not details:
        return ""
    if english:
        return "Accessory continuity: "+"; ".join(details)+"."
    return "配件佩戴以本镜状态为准："+"；".join(details)+"。"
