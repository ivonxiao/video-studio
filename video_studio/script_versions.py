"""Video edits are scoped to a model timeline. Only the script and assets are shared."""

from uuid import uuid4

from fastapi import HTTPException

from .script_segments import arrange_shots, source_shots


TRACK_FIELDS = ("track_id", "video_configuration", "video_family", "video_resolution", "video_resolutions",
                "video_snapshot", "video_model", "episodes", "state", "phase", "frames", "output_revision", "prompt_video",
                "render_queue", "render_queue_closed", "prompt_video_queue")
TAKE_FIELDS = ("frames", "task", "sent_prompt", "sent_references", "sent_family", "sent_resolution", "sent_model",
               "direction", "dialogue", "takes", "staging", "visual_style", "custom_prompt", "prompt_prepared")


def track_id(run):
    return run.get("track_id", "original")


def track_info(run):
    shots = [s for ep in run["episodes"] for s in ep["shots"]]
    return dict(id=track_id(run), preset_id=run.get("video_configuration", {}).get("id"),
                resolution=run.get("video_resolution"), model=run.get("video_model"),
                segments=len(shots), completed=sum(bool(s.get("frames")) for s in shots))


def check_track(run, expected):
    if expected and track_id(run) != expected:
        raise HTTPException(409, "视频模型或分段已切换，请刷新后重试")


def regroup(episodes, assets, family):
    result = []
    for ep in episodes:
        if not ep["shots"]:
            raise HTTPException(409, "请先完成分镜拆解")
        try:
            segments = arrange_shots(source_shots(ep["shots"]), assets, family)
        except ValueError as exc:
            raise HTTPException(422, f"《{ep['title']}》{exc}") from exc
        result.append(dict(position=ep["position"], title=ep["title"], chunks=ep["chunks"], planned=ep["planned"],
                           complete=False, arranged_family=family, shots=segments))
    return result


def switch_track(run, settings, target):
    tracks = run.setdefault("video_tracks", {})
    if target:
        if target == track_id(run):
            return
        if target not in tracks:
            raise HTTPException(409, "未找到该分段方案，请刷新页面")
        next_track = tracks.pop(target)
        for ep, old in zip(next_track["episodes"], run["episodes"], strict=True):
            ep["chunks"] = old["chunks"]
    else:
        episodes = regroup(run["episodes"], run["assets"], settings["video_family"])
        next_track = dict(track_id=str(uuid4()), state="review", phase="render", episodes=episodes, **settings)
    previous = {field:run.pop(field) for field in TRACK_FIELDS if field in run}
    for ep in previous["episodes"]:
        ep.pop("chunks")
    tracks[track_id(previous)] = previous
    for field in ("render_scope", "prompt_done", "prompt_total", "error", "video_poll", "active_shot"):
        run.pop(field, None)
    run.update(next_track, message="已切换视频方案", finished_at=None)


def media_dir(root, run):
    return root / "tracks" / run["track_id"] if track_id(run) != "original" else root


def snapshot(shot):
    return {key:shot[key] for key in TAKE_FIELDS if key in shot}


def versions(shot):
    return shot.get("video_versions") or ([snapshot(shot)] if shot.get("frames") else [])


def version_info(shot):
    items = versions(shot)
    return dict(selected=shot.get("selected_version", 1) if items else None,
                items=[dict(number=i, model=v.get("sent_model"), resolution=v.get("sent_resolution"),
                            frames=v["frames"]) for i,v in enumerate(items, 1)])


def version(shot, number):
    items = versions(shot)
    if not 1 <= number <= len(items):
        raise HTTPException(404, "未找到该段视频版本")
    return items[number-1]


def invalidate(run, episode):
    episode.update(complete=False, output_revision=episode.get("output_revision", 0)+1)
    episode.pop("frames", None)
    run.pop("frames", None)
    run["output_revision"] = run.get("output_revision", 0)+1


def restore(shot, number):
    take = version(shot, number)
    for field in TAKE_FIELDS:
        shot.pop(field, None)
    shot.update(take, selected_version=number, prompt_revision=shot.get("prompt_revision", 0)+1)
    shot.pop("retaking", None)


def start_retake(shot):
    shot.setdefault("video_versions", versions(shot))
    shot["retaking"] = True
    for field in ("task", "sent_prompt", "sent_references", "sent_family", "sent_model", "sent_resolution"):
        shot.pop(field, None)
    if draft := shot.get("prompt_draft"):
        for field in ("custom_prompt", "staging", "takes"):
            shot.pop(field, None)
        shot.update({k:v for k,v in draft.items() if k != "versions"})
    else:
        previous = version(shot, shot.get("selected_version", 1))
        if previous.get("sent_prompt"):
            shot["custom_prompt"] = previous["sent_prompt"]
    shot["prompt_prepared"] = True


def finish_retake(run, episode, shot):
    if shot.pop("retaking", False):
        shot["video_versions"].append(snapshot(shot))
        shot.pop("prompt_draft", None)
        shot.update(selected_version=len(shot["video_versions"]), prompt_revision=shot.get("prompt_revision", 0)+1)
        invalidate(run, episode)
