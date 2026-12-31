"""Pack intact screenplay shots using the redraw workbench's video job planner."""

from . import native_av, render_media
from .script_plan import SCENE_HEADING
from .video_models import VIDEO_LIMITS


def source_shots(segments):
    """Rebuild editable cuts for a separate edition, without any prior job state."""
    cuts = []
    for segment in segments:
        parts = segment.get("parts") or [segment]
        # Manual prompt edits can change the ordered set of pictures for a segment.
        # Keep each cut's own bindings and make newly added pictures available to it.
        original = {ref for part in parts for ref in part["references"]}
        for part in parts:
            cut = {field:part[field] for field in ("number","title","source","direction","seconds")}
            cut["dialogue"] = [{k:line[k] for k in ("speaker","text","mode")} for line in part["dialogue"]]
            cut["references"] = [ref for ref in segment["references"] if ref in part["references"] or ref not in original]
            if not cut["references"] and segment.get("no_reference_confirmed"):
                cut["no_reference_confirmed"] = True
            cuts.append(cut)
    return cuts


def combine(parts):
    if len(parts) == 1:
        return parts[0]
    return dict(number=parts[0]["number"], last_number=parts[-1]["number"], parts=parts,
                title=" · ".join(part["title"] for part in parts),
                seconds=sum(part["seconds"] for part in parts),
                references=list(dict.fromkeys(key for part in parts for key in part["references"])),
                dialogue=[line for part in parts for line in part["dialogue"]],
                direction="\n".join(f"镜头 {p['number']}　{p['direction']}" for p in parts),
                source="\n".join(part["source"] for part in parts),
                prompt_revision=max(p.get("prompt_revision",0) for p in parts)+1)


def arrange_shots(shots, assets, family):
    low, high, limit = VIDEO_LIMITS[family]
    locations = {a["id"] for a in assets if a["kind"] == "location"}
    candidates = [dict(candidate=a["id"], kind="characters" if a["kind"] in {"character","outfit"} else a["kind"],
                       parent=a.get("parent")) for a in assets]
    parents = {a["id"]:a.get("parent",a["id"]) for a in assets if a["kind"] in {"character","outfit"}}
    result, block = [], []

    def flush():
        if not block:
            return
        clips = []
        start = 0
        for part in block:
            frames = part["seconds"] * render_media.FPS
            clips.append(dict(start=start, frames=frames, asset_ids=part["references"]))
            start += frames
        groups = [[block[i] for i in job["shots"]] for job in native_av.plan_jobs(dict(clips=clips), family, candidates)]
        # Move a complete cut, never half a spoken line, to balance a short tail.
        for left, right in zip(groups, groups[1:]):
            tail = sum(p["seconds"] for p in right)
            if tail > native_av.SHORT_DRAFT_MERGE_SECONDS or len(left) < 2:
                continue
            lead = sum(p["seconds"] for p in left[:-1])
            refs = {key for p in [left[-1], *right] for key in p["references"]}
            if lead > tail and tail + left[-1]["seconds"] <= high and len(refs) <= limit:
                right.insert(0,left.pop())
        result.extend(combine(group) for group in groups)
        block.clear()

    for shot in shots:
        # Never invalidate existing work or merge past an explicit per-shot setting.
        if any(shot.get(key) for key in ("frames","task","submitting","custom_prompt","prompt_prepared","video_override")):
            flush()
            result.append(shot)
            continue
        for part in shot.get("parts") or [shot]:
            if shot.get("parts"):
                part = dict(part,prompt_revision=shot.get("prompt_revision",0)+1)
            refs = part["references"]
            if not low <= part["seconds"] <= high or len(refs) > limit:
                raise ValueError(f"镜头 {part['number']} 超出模型限制（{low}–{high} 秒，最多 {limit} 张参考图）")
            if not refs:
                flush()
                result.append(part)
                continue
            if block:
                previous = block[-1]["references"]
                scene = locations.intersection(refs)
                if (scene != locations.intersection(previous) or not scene and not set(refs).intersection(previous)
                        or SCENE_HEADING.match(part["source"])):
                    flush()
                elif any(native_av.conflicting_looks(p["references"], refs, parents) for p in block):
                    flush()
            block.append(part)
    flush()
    return result
