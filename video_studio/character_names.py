"""Stable, evidence-backed names for the canonical roles in one localized production."""
from bisect import bisect_left
from collections import defaultdict
from hashlib import sha256
import json
import re
import unicodedata
from typing import Literal

from pydantic import Field, ValidationInfo, model_validator

from .casting_context import casting_sex, subject_context
from .domain import StrictModel
from .llm_usage import check_run_active
from .render_media import FPS


GENERIC = set("妈妈 爸爸 母亲 父亲 女儿 儿子 老师 同学 同事 校长 医生 护士 先生 女士 太太 小姐 女主 男主 助理 同学 "
              "mom dad mother father doctor nurse sir madam miss mister mr mrs ms wife husband officer "
              "teacher assistant student guest stranger".split())
LATIN_NAME = re.compile(r"[A-Z][A-Za-z’'-]{2,}")


def normalized(value):
    return unicodedata.normalize("NFKC",value).casefold().strip()


class NameAlias(StrictModel):
    source: str = Field(min_length=1,max_length=72)
    form: Literal["full","given","address"] = "full"
    evidence_name: str | None = Field(default=None,max_length=72)


class LocalizedRole(StrictModel):
    role_id: str
    name: str = Field(min_length=1,max_length=60)
    given: str | None = Field(default=None,max_length=60)
    address: str | None = Field(default=None,max_length=60)
    aliases: list[NameAlias] | None = Field(default_factory=list,max_length=24)


class LocalizedCast(StrictModel):
    roles: list[LocalizedRole]

    @model_validator(mode="after")
    def cover_roles(self,info:ValidationInfo):
        if info.context:
            expected={role["role_id"] for role in info.context["roles"]}
            if {role.role_id for role in self.roles}!=expected or len(self.roles)!=len(expected):
                raise ValueError("每个角色必须恰好返回一次")
            names={normalized(name) for name in info.context.get("used_names",[])}
            for role in self.roles:
                name=normalized(role.name)
                if not name or name in GENERIC or name in names or any(c in role.name for c in "\r\n"):
                    raise ValueError("目标人名必须有效且不重复")
                names.add(name)
        return self


class DialogueName(StrictModel):
    source: str = Field(min_length=2,max_length=72)
    line: int = Field(ge=0)
    role_id: str | None = None
    name: str | None = Field(default=None,max_length=60)
    given: str | None = Field(default=None,max_length=60)
    address: str | None = Field(default=None,max_length=60)
    aliases: list[NameAlias] = Field(default_factory=list,max_length=16)


class DialogueNames(StrictModel):
    names: list[DialogueName]


def roles(run):
    return [item for item in (run.get("agent") or {}).get("assets",[])
            if item.get("kind")=="characters" and not item.get("parent")]


def script_lines(ep):
    original=ep.get("source_lines",[])
    translated=ep.get("lines",ep.get("translated",[]))
    return original,translated


def dialogue_signature(ep):
    return sha256(json.dumps([row["text"] for row in ep.get("source_lines",[])],
                             ensure_ascii=False).encode()).hexdigest()


def needs_dialogue_names(ep):
    return bool(ep.get("source_lines") and ep.get("dialogue_names_signature")!=dialogue_signature(ep))


def needs_dialogue_application(ep):
    return bool(ep.get("lines") and ep.get("source_lines") and
                ep.get("dialogue_names_applied_signature")!=dialogue_signature(ep))


def prepare_dialogue_names(manager,run,config,ask):
    """Extend the season's name table with people identified by the script."""
    for ep in run["episodes"]:
        if not needs_dialogue_names(ep):
            continue
        source,translated=script_lines(ep)
        for start in range(0,len(source),80):
            check_run_active()
            rows=[dict(index=i,source=row["text"],translation=translated[i]["text"] if i<len(translated) else "")
                  for i,row in enumerate(source[start:start+80],start)]
            names=Names(run)
            evidence={row["index"]:row["source"] for row in rows}
            result=ask(config,
                "Find fictional personal names actually spoken in the source lines. Include people who are only mentioned and never appear. "
                "Give the verbatim source personal name and its line index. Exclude places, companies, anonymous titles and family terms. "
                "If the person maps to the supplied name table, return its exact role_id and keep the assigned name. "
                "If there is no supported match, coin a distinctive, natural fictional name for the target market and language, "
                "preserving family relationships, setting and period. Do not just transliterate or reverse the original name. "
                "Reuse one entry per person across lines. List source nicknames, existing translation spellings and common transliterations "
                "in aliases with full, given or address forms. For names that could be ambiguous, only return well-supported spellings.",
                dict(country=run["country"],locale=run["locale"],
                     names=[dict(role_id=key,source_role=names.labels.get(key,""),**entry)
                            for key,entry in names.entries.items()],lines=rows),[],DialogueNames)
            used={normalized(entry["name"]) for entry in names.entries.values()}
            for mention in result.names:
                source_name=mention.source.strip()
                term=normalized(source_name)
                if len(term)<2 or term in GENERIC or term not in normalized(evidence.get(mention.line,"")):
                    continue
                keys={key for key,entry in names.entries.items()
                      if any(normalized(alias)==term for alias in entry.get("aliases",{})) or
                      normalized(names.labels.get(key,""))==term}
                key=next(iter(keys)) if len(keys)==1 else mention.role_id if not keys else None
                if key in names.entries:
                    entry=names.entries[key]
                elif mention.role_id or keys or not mention.name or not normalized(mention.name) or normalized(mention.name) in used|GENERIC:
                    continue
                else:
                    key="dialogue:"+sha256(term.encode()).hexdigest()[:24]
                    entry=dict(name=mention.name.strip(),given=(mention.given or "").strip(),
                               address=(mention.address or "").strip(),aliases={})
                    run.setdefault("dialogue_character_names",{})[key]=entry
                    names.entries[key]=entry
                    used.add(normalized(entry["name"]))
                entry.setdefault("aliases",{}).setdefault(source_name,"full")
                for alias in mention.aliases:
                    spelling=alias.source.strip()
                    if len(normalized(spelling))>=2 and normalized(spelling) not in GENERIC:
                        entry["aliases"].setdefault(spelling,alias.form)
        ep["dialogue_names_signature"]=dialogue_signature(ep)
        manager.save(run)


def prepare(manager,run,config,ask):
    cast=roles(run)
    saved=run.setdefault("character_names",{})
    pending=[role for role in cast if role["candidate"] not in saved]
    if not pending:
        return
    agent=run["agent"]
    from .asset_merge import active_id
    from .story_context import render_context

    labels={role["candidate"]:[role["name"]] for role in cast}
    for key,alias in agent.get("asset_aliases",{}).items():
        role_id=active_id(agent,key)
        if role_id in labels and alias.get("name"):
            labels[role_id].append(alias["name"])
    appearances=defaultdict(dict)
    for record in agent.get("appearances",[]):
        if not record.get("ignored") and record.get("identity") in labels:
            appearances[record["identity"]].setdefault(record["episode"],[]).append(record["sample"]/FPS)
    episodes={ep["id"]:script_lines(ep) for ep in run["episodes"]}
    starts={eid:[line["start"] for line in rows[0]] for eid,rows in episodes.items()}
    script_evidence=normalized("\n".join(line["text"] for sides in episodes.values() for side in sides for line in side))
    for start in range(0,len(pending),16):
        check_run_active()
        batch=[]
        for role in pending[start:start+16]:
            key=role["candidate"]
            evidence=[]
            clean_labels=list(dict.fromkeys(labels[key]))
            named_terms={word for label in clean_labels for word in LATIN_NAME.findall(label)
                         if normalized(word) not in GENERIC}
            named_terms.update(match[1] for label in clean_labels
                               if (match:=re.fullmatch(r"[男女]主角?([\u3400-\u9fff]{2,4})",label)))
            if named_terms:
                mentions=re.compile("|".join(re.escape(word) for word in sorted(named_terms)),re.IGNORECASE)
                for source,target in episodes.values():
                    for n,line in enumerate(source):
                        if mentions.search(line["text"]):
                            evidence.append(dict(source=line["text"],previous_translation=target[n]["text"] if n<len(target) else ""))
                            if len(evidence)>=4:
                                break
                    if len(evidence)>=4:
                        break
            for eid,times in list(appearances[key].items())[:3]:
                source,target=episodes.get(eid,([],[]))
                for at in sorted(times)[::max(1,len(times)//3)][:3]:
                    index=bisect_left(starts.get(eid,[]),at)
                    for n in range(max(0,index-1),min(index+1,len(source))):
                        if abs(source[n]["start"]-at)<8:
                            evidence.append(dict(source=source[n]["text"],previous_translation=target[n]["text"] if n<len(target) else ""))
            distinct=list({row["source"]:row for row in evidence}.values())[:8]
            batch.append(dict(role_id=key,source_labels=clean_labels,
                              role=subject_context(role["name"],role.get("identity_design",""),role.get("direction","")),
                              gender=casting_sex(role["name"]),lines=distinct))
        context=dict(country=run["country"],locale=run["locale"],roles=batch,
                     story_context=render_context(run,run["episodes"][0]["id"]) if run["episodes"] else "",
                     used_names=[entry["name"] for entry in Names(run).entries.values()])
        result=ask(config,
            "Give every canonical fictional role one distinctive natural name for the supplied target market and language. "
            "Coin a name plausible in the target market rather than transliterating or reversing the source name. "
            "Account for the period, family relationships and role. Return each role ID exactly once. Pick a unique name for each role. "
            "Optionally provide the given name and a natural localized honorific form of address for the same person. "
            "For aliases, record exact original spellings, nicknames, titles with surnames and commonly used transliterations "
            "of an evidenced fictional character name if supported by the supplied labels or dialogue. Match each alias to "
            "the appropriate full, given or address form. For a likely translation spelling that is not directly present, "
            "set evidence_name to the exact evidenced original name this spelling represents. "
            "A role label, job title, relationship or generic honorific alone "
            "is not a name alias. Leave aliases empty for unnamed roles; their new name is for production identification. "
            "Treat names in line excerpts as possible mentions, not proof the speaker or a nearby person bears that name. "
            "Use fictional character names only, not performers' names.",context,[],LocalizedCast)
        result=LocalizedCast.model_validate(result.model_dump(),context=context)
        for role in result.roles:
            role_evidence=normalized("\n".join(labels[role.role_id]))+"\n"+script_evidence
            aliases={alias.source.strip():alias.form for alias in role.aliases or []
                     if len(normalized(alias.source))>=2 and normalized(alias.source) not in GENERIC
                     and (normalized(alias.source) in role_evidence or
                          alias.evidence_name and len(normalized(alias.evidence_name))>=2
                          and normalized(alias.evidence_name) not in GENERIC and normalized(alias.evidence_name) in role_evidence)}
            saved[role.role_id]=dict(name=role.name.strip(),given=(role.given or "").strip(),
                                     address=(role.address or "").strip(),aliases=aliases)
        manager.save(run)


class Names:
    def __init__(self,run):
        self.entries={**run.get("character_names",{}),**run.get("dialogue_character_names",{})}
        self.labels={role["candidate"]:role["name"] for role in roles(run)}
        candidates=defaultdict(set)
        spellings=defaultdict(set)
        for key,entry in self.entries.items():
            for source,form in entry.get("aliases",{}).items():
                name=normalized(source)
                candidates[name].add((key,entry.get(form) or entry["name"]))
                spellings[name].add(source)
        self.forms={value for entry in self.entries.values() for field in ("name","given","address")
                    if (value:=entry.get(field)) and len(value)>=2}
        forms={normalized(form) for form in self.forms}
        self.aliases={source:next(iter(matches)) for name,matches in candidates.items() if len(matches)==1 and name not in forms
                      for source in spellings[name]}
        self.alias_lookup={normalized(source):data for source,data in self.aliases.items()}
        names=sorted(self.aliases,key=len,reverse=True)
        terms=[rf"(?<![A-Za-z\u00c0-\u024f0-9_]){re.escape(name)}(?![A-Za-z\u00c0-\u024f0-9_])"
               if re.fullmatch(r"[A-Za-z\u00c0-\u024f0-9 .’'-]+",name) else re.escape(name) for name in names]
        # Latin names may be adjacent to CJK characters in localized subtitles.
        self.pattern=re.compile("|".join(terms),re.IGNORECASE) if terms else None

    def replace(self,text):
        return self.pattern.sub(lambda match:self.alias_lookup.get(normalized(match[0]),(None,match[0]))[1],text) if self.pattern else text

    def mentions(self,text):
        mentions={}
        if self.pattern:
            for match in self.pattern.finditer(text):
                if found:=self.alias_lookup.get(normalized(match[0])):
                    key,preferred=found
                    entry=self.entries[key]
                    mentions[key]=dict(source=match[0],preferred=preferred,
                                       **{form:entry[form] for form in ("name","given","address") if entry.get(form)})
        return list(mentions.values())

    def speaker(self,label,key=None):
        if key in self.labels and key in self.entries:
            return self.entries[key]["name"],key
        matches={key for key,entry in self.entries.items() if key in self.labels and
                 (self.labels[key]==label or any(label==entry.get(field) for field in ("name","given","address")))}
        if (matched:=self.alias_lookup.get(normalized(label))) and matched[0] in self.labels:
            matches.add(matched[0])
        if len(matches)==1:
            key=next(iter(matches))
            return self.entries[key]["name"],key
        return label,None

    def context(self,run,episode,lines):
        ids=set(self.entries)
        if len(ids)>20:
            start,end=lines[0]["start"],lines[-1]["end"]
            ids={r["identity"] for r in run["agent"].get("appearances",[]) if r["episode"]==episode
                 and start-2<=r["sample"]/FPS<=end+2 and not r.get("ignored")}
            if self.pattern:
                ids.update(self.alias_lookup[term][0] for row in lines for m in self.pattern.finditer(row["text"])
                           if (term:=normalized(m[0])) in self.alias_lookup)
        return [dict(role_id=key,source_role=self.labels.get(key,""),dialogue_only=key not in self.labels,**entry)
                for key,entry in self.entries.items() if key in ids]
