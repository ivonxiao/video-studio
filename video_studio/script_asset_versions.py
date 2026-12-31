"""Immutable script artwork, shared by the gallery and production workers."""

from datetime import datetime, timezone

from fastapi import HTTPException


def history(asset):
    if "image_history" in asset:
        return asset["image_history"]
    # Before versioning, each asset had one file and some had no revision counter.
    if not asset.get("ready") and not asset.get("image_revision"):
        return []
    revision = asset.get("image_revision", 0)
    entry = dict(version=revision, number=max(1, revision), approved=bool(asset.get("approved")),
                 prompt=asset.get("image_prompt", asset.get("prompt")), original=True)
    if asset.get("parent") and asset.get("stale"):
        entry["parent_revision"] = None
    return [entry]


def find(asset, revision):
    return next((entry for entry in history(asset) if entry["version"] == revision), None)


def version_path(directory, asset, entry):
    suffix = "" if entry.get("original") else f"-v{entry['version']}"
    return directory / f"asset-{asset['id']}{suffix}.image"


def current_path(directory, asset):
    if "image_history" not in asset:
        return directory / f"asset-{asset['id']}.image"
    entry = find(asset, asset.get("image_revision", 0))
    if entry is None:
        raise HTTPException(409, "该资产没有可用的参考图")
    return version_path(directory, asset, entry)


def available(directory, asset):
    return bool(asset.get("ready") and not asset.get("stale") and current_path(directory, asset).is_file())


def dependency_error(entry, parent):
    if not parent:
        return None
    if not parent.get("approved"):
        return "请先核准角色基础形象"
    current = parent.get("image_revision", 0)
    expected = entry.get("parent_revision", current)
    if expected != current:
        required = find(parent, expected)
        if required is None:
            return "此造型对应的基础形象已不可用，请重新生成造型"
        return f"请先将「{parent['name']}」切回版本 {required['number']}，再使用此造型"
    return None


def public_asset(directory, asset, parent):
    result = {key: value for key, value in asset.items() if key not in {"image_history", "image_serial"}}
    if asset.get("ready") and not available(directory, asset):
        result.update(ready=False, approved=False)
    versions = []
    for entry in history(asset):
        current = bool(result.get("ready") and entry["version"] == asset.get("image_revision", 0))
        approved = current and asset.get("approved")
        error = dependency_error(entry, parent)
        if not version_path(directory, asset, entry).is_file():
            error = "该版本的图片文件缺失，请重新生成"
        version = {k:v for k,v in entry.items() if k not in {"original", "prompt", "approved"}}
        status = "approved" if approved else "history" if entry.get("approved") else "ready"
        versions.append(dict(version, current=current, error=error, status=status))
    result["version_history"] = versions
    return result


def store_image(directory, asset, candidate, prompt, parent, edit):
    versions = history(asset)
    serial = asset.get("image_serial", asset.get("image_revision", 0)) + 1
    if versions:
        serial = max(serial, versions[0]["number"] + 1)
    entry = dict(version=serial, number=serial,
                 generated_at=datetime.now(timezone.utc).isoformat(), prompt=prompt,
                 generation_mode="regenerate" if versions else "generate")
    if not versions and not asset.get("image_serial"):
        entry["original"] = True
    if parent:
        entry["parent_revision"] = parent.get("image_revision", 0)
    if edit:
        entry.update(generation_mode="edit", note=edit["note"], source_number=edit["source_number"])
    # Publish by committing the new pointer in the project transaction. A failed
    # commit leaves the old image intact and the same destination can be retried.
    candidate.replace(version_path(directory, asset, entry))
    asset.update(image_history=[entry, *versions], image_serial=serial, revision=asset.get("revision", 0)+1)
    if not (asset.get("approved") and available(directory, asset)):
        select(asset, entry, approved=False)


def select(asset, entry, *, approved):
    asset.update(ready=True, approved=approved, image_revision=entry["version"])
    asset.pop("stale", None)
    if entry.get("prompt"):
        asset["image_prompt"] = entry["prompt"]
    else:
        asset.pop("image_prompt", None)
    if approved:
        entry["approved"] = True


def remove(asset, entry):
    current = asset.get("ready") and entry["version"] == asset.get("image_revision", 0)
    if current and asset.get("approved"):
        raise HTTPException(409, "请先切换核准版，再删除此版本")
    asset["image_serial"] = max(entry["number"], asset.get("image_serial", asset.get("image_revision", 0)))
    asset["image_history"] = [v for v in history(asset) if v["version"] != entry["version"]]
    if current:
        asset.update(ready=False, approved=False)
        asset.pop("image_prompt", None)
