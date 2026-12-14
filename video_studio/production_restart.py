"""Clear persisted results when an operator restarts an earlier stage."""


def idle(run):
    return run["state"] not in {"queued", "running", "uncertain", "archived"}


def has_storyboards(run):
    return bool(run["board"].get("released") or run.get("storyboard_format") or has_video_results(run)
                or any(ep.get("prompt_edits") or any(job.get("prompt") for job in ep.get("jobs", []))
                       for ep in run["episodes"]))


def has_video_results(run):
    return any(any(v.get("items") for v in ep.get("segment_versions",{}).values()) or ep.get("generation")
               or any(job.get("done") or job.get("task") or job.get("submitting") for job in ep.get("jobs", []))
               for ep in run["episodes"])


def reusable_scans(run):
    if (run.get("agent") or {}).get("inventory_strategy") != "independent":
        return set()
    return {ep["id"] for ep in run["episodes"] if ep.get("scan_complete") and ep.get("scan_inventory")}


def clear_storyboards(run):
    for key in ("storyboard_format", "video_confirmed", "video_episode_id", "video_profile",
                "segment_request", "segment_workers", "segment_queue", "segment_mode",
                "segment_return_state", "segment_changed", "video_preparing_references", "model_failure"):
        run.pop(key, None)
    for ep in run["episodes"]:
        for key in ("jobs", "video_plans", "segment_versions", "prompt_edits", "prompt_timebases",
                    "shot_reference_edits", "generation", "assemble_again"):
            ep.pop(key, None)
        ep["stage"] = "prepared" if ep.get("clips") else "queued"
        for cue in ep.get("lines", []):
            cue.pop("speech_fit", None)
        for clip in ep.get("clips", []):
            for key in ("source_reading", "performance_reading", "confirmed_asset_ids", "keyframe", "approval", "audit",
                        "attempts", "correction", "done", "parts", "submitting", "task",
                        "reference_request", "repair_reference"):
                clip.pop(key, None)
    images = run["board"]["images"]
    for key in [key for key, item in images.items() if item.get("kind") == "shot"]:
        del images[key]


def clear_inventory(run, selected):
    clear_storyboards(run)
    for ep in run["episodes"]:
        for key in ("source_lines", "lines", "translated", "transcribed", "transcribed_to"):
            ep.pop(key, None)
        for clip in ep.get("clips", []):
            clip.pop("asset_ids", None)
            clip.pop("look_spans", None)
        if ep["id"] in selected:
            for key in ("scan_inventory", "scan_complete", "scanned_shots", "video_recheck_shots",
                        "video_batch_size", "video_retries", "video_checkpoint_schema", "story_segments"):
                ep.pop(key, None)
    for key in ("image_profile", "image_failure", "last_redraw_image", "redraw_waiting_ids",
                "redraw_batch_ids", "redraw_queue", "asset_image_batch", "dialogue_plan_pending", "background_error",
                "evidence_reparse", "evidence_reparse_result", "episode_reparse_result", "character_names",
                "character_names_applied", "character_names_pending", "character_recheck_result", "character_auto_pending"):
        run.pop(key, None)
    board = run["board"]
    board.update(released=False, images={})
    board.pop("discovery", None)
