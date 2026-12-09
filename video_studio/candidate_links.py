"""Link pending video detections to confirmed sightings without adding inferred frames."""
from collections import defaultdict

from .asset_merge import GENERIC_LABELS, active_id, normalized, overlap, terms
from .render_media import FPS


def nearby_evidence(item, sighting):
    return (sighting["episode"] == item["episode"] and abs(sighting["sample"] - item["sample"]) <= FPS
            and abs(sighting["index"] - item["index"]) <= 1
            and (sighting["sample"] != item["sample"] or not item.get("rect")
                 or overlap(item["rect"], sighting["box"]) >= .4))


def compatible_name(item, asset, same_shot):
    actor, separator, look = item["name"].replace("／", "/").partition("/")
    owner, _, wardrobe = asset["name"].replace("／", "/").partition("/")
    if bool(separator) != bool(asset.get("parent")) or normalized(actor) != normalized(owner):
        return False
    if not separator:
        return normalized(actor) not in GENERIC_LABELS
    look = normalized(look).removesuffix("造型")
    wardrobe = normalized(wardrobe).removesuffix("造型")
    if not look or not wardrobe:
        return False
    if look == wardrobe:
        return True
    if not same_shot:
        return False
    # Only compare costume wording after the actor is matched in the same shot.
    description = wardrobe + normalized(asset.get("direction", ""))
    if any(cue in look and cue not in description for cue in "红橙黄绿青蓝紫粉黑白灰棕金银裙裤"):
        return False
    words = terms(look)
    shared = words & (terms(wardrobe) | terms(asset.get("direction", "")))
    return len(shared) >= 3 and len(shared) * 2 >= len(words)


def link_pending_candidates(agent):
    pending = [item for item in agent.get("video_candidates", [])
               if not item.get("resolved") and item.get("sample") is not None]
    if not pending:
        return 0
    catalog = {a["candidate"]: a for a in agent.get("assets", [])}
    sightings = defaultdict(list)
    for sighting in agent.get("appearances", []):
        if not sighting.get("ignored") and not sighting.get("uncertain") and sighting.get("sample") is not None:
            sightings[sighting["episode"], sighting["sample"] // FPS].append(sighting)

    count = 0
    for item in pending:
        sample = item["sample"]
        matches = {}
        for second in range(sample // FPS - 1, sample // FPS + 2):
            for sighting in sightings[item["episode"], second]:
                distance = abs(sample - sighting["sample"])
                if not nearby_evidence(item, sighting):
                    continue
                for key in (sighting.get("look"), sighting["identity"]):
                    target = active_id(agent, key)
                    asset = catalog.get(target)
                    if not asset or asset["kind"] != item["kind"]:
                        continue
                    if not compatible_name(item, asset, sighting["index"] == item["index"]):
                        continue
                    if target not in matches or distance < matches[target][0]:
                        matches[target] = (distance, sighting)
        if len(matches) == 1:
            target, (_, evidence) = next(iter(matches.items()))
            item.update(resolved=True, disposition="auto_linked", asset_id=target,
                        reference={k: evidence[k] for k in ("episode","index","sample","box")})
            count += 1
    return count
