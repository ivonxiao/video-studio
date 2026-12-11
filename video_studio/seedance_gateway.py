"""Prepare private reference images and character assets for the Seedance gateway."""

from dataclasses import dataclass
import hashlib
import json
import re
import time
from pathlib import Path
from threading import Lock
from urllib.parse import urlsplit

import httpx

from .llm_usage import check_run_active
from .model_errors import safe_text
from .object_storage import connect_storage, exclusive_upload, legacy_storage_host, storage_cache_name
from .render_services import ASSET_URI, Rejected, https_reference, image_type


@dataclass(frozen=True)
class GatewayReference:
    source: str | Path
    character: bool


class SeedanceAssetLibrary:
    def __init__(self, services, cache_root):
        self.services = services
        self.profile = services.profile
        service = self.profile.video_service()
        self.key = services.keys[service]
        base = urlsplit(self.profile.video_url())
        self.endpoint = f"{base.scheme}://{base.netloc}/v3"
        scope = hashlib.sha256(f"{self.endpoint}\n{self.key}".encode()).hexdigest()
        self.cache = cache_root / scope
        legacy_host=legacy_storage_host(self.profile)
        self.storage_cache=cache_root/"storage"/storage_cache_name(self.profile)
        if legacy_host:
            legacy_cache=cache_root/"cos"/hashlib.sha256(f"https://{legacy_host}".encode()).hexdigest()
            if legacy_cache.is_dir():self.storage_cache=legacy_cache
        self.headers = services.headers(service)
        self.storage = None
        self.storage_lock = Lock()

    def _request(self, path, body, group_id=None):
        check_run_active()
        headers = dict(self.headers, Accept="application/json")
        if group_id:
            headers["group_id"] = group_id
        try:
            response = httpx.post(self.endpoint + path, headers=headers, json=body, timeout=30)
        except httpx.HTTPError as exc:
            raise Rejected("无法连接 Seedance 素材库，请稍后重试") from exc
        if response.is_error:
            raise self.services.video_rejection(response, operation="素材库")
        try:
            payload = response.json()
        except ValueError as exc:
            raise Rejected("Seedance 素材库返回了无法读取的响应") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            raise self.services.video_rejection(response, operation="素材库")
        return payload["data"]

    @staticmethod
    def _write(path, value):
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(value), encoding="utf-8")
        temp.replace(path)

    @staticmethod
    def _read(path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            return {}

    def _group(self):
        path = self.cache / "group.json"
        group_id = self._read(path).get("id")
        if not group_id:
            group_id = self._request("/asset-groups", {
                "name": "video-studio-seedance-assets",
                "description": "Video Studio Seedance 参考图",
            }).get("groupId")
            if not isinstance(group_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,180}", group_id):
                raise Rejected("Seedance 素材库未返回有效的素材组 ID")
            self._write(path, {"id": group_id})
        return group_id

    def _signed_image(self, data, digest):
        secret = self.services.keys.get("storage")
        if not self.profile.storage_ready(secret):
            raise Rejected("请先配置对象存储的 Endpoint、桶名和访问密钥，再生成本段")
        from botocore.exceptions import BotoCoreError, ClientError

        mime = image_type(data)
        params = {"Bucket": self.profile.storage_bucket, "Key": f"video-studio/seedance/refs/{digest}.{mime.split('/')[1]}"}
        try:
            with self.storage_lock:
                if self.storage is None:
                    self.storage = connect_storage(self.profile,secret)
            self.storage_cache.mkdir(parents=True, mode=0o700, exist_ok=True)
            with exclusive_upload(self.storage_cache / (digest+".lock")):
                receipt=self.storage_cache / (digest+".json")
                if not receipt.is_file():
                    # Existing jobs may have uploaded this exact object before upload receipts were introduced.
                    try:
                        self.storage.head_object(**params)
                    except ClientError as exc:
                        status=exc.response.get("ResponseMetadata",{}).get("HTTPStatusCode")
                        if status not in {403,404}:
                            raise
                        self.storage.put_object(**params, Body=data, ContentType=mime)
                    self._write(receipt,{"key":params["Key"]})
            return self.storage.generate_presigned_url("get_object", Params=params, ExpiresIn=3600)
        except ClientError as exc:
            detail = safe_text(exc.response.get("Error", {}).get("Code"), secret)
            raise Rejected(f"参考图上传到对象存储失败（{detail or '存储接口拒绝'}）") from exc
        except BotoCoreError as exc:
            raise Rejected("参考图上传到对象存储失败，请检查存储连接") from exc

    def _reference_data(self, ref):
        if isinstance(ref, Path):
            try:
                data = ref.read_bytes()
            except OSError as exc:
                raise Rejected("无法读取当前分段的参考图，请检查资产定稿") from exc
            return data,hashlib.sha256(data).hexdigest()
        if https_reference(ref):
            return None,hashlib.sha256(ref.encode()).hexdigest()
        raise Rejected("Seedance 参考图需要本地图片或 HTTPS 公网地址")

    def _prepare(self, reference):
        ref=reference.source
        if isinstance(ref,str) and ASSET_URI.fullmatch(ref):
            if reference.character:
                return ref
            raise Rejected("道具、场景和构图参考需要本地图片或 HTTPS 公网地址")
        data,digest=self._reference_data(ref)
        if not reference.character:
            return ref if data is None else self._signed_image(data,digest)

        self.cache.mkdir(parents=True, mode=0o700, exist_ok=True)
        path = self.cache / f"{digest}.json"
        with exclusive_upload(path.with_suffix(".lock")):
            receipt = self._read(path)
            if receipt.get("active"):
                return f"asset://{receipt['id']}"
            if not receipt:
                url = ref if data is None else self._signed_image(data, digest)
                with exclusive_upload(self.cache/"group.lock"):
                    group_id = self._group()
                asset_id = self._request("/assets", {
                    "url": url, "name": f"studio-ref-{digest[:24]}", "assetType": "Image",
                }, group_id).get("id")
                if not isinstance(asset_id, str) or not ASSET_URI.fullmatch(f"asset://{asset_id}"):
                    raise Rejected("Seedance 素材库未返回有效的素材 ID")
                receipt = {"group": group_id, "id": asset_id}
                self._write(path, receipt)

            deadline = time.monotonic() + 180
            while True:
                result = self._request("/assets/detail", {"assetId": receipt["id"]}, receipt["group"])
                status = str(result.get("status") or "").strip().lower()
                if status == "active":
                    self._write(path, {**receipt, "active": True})
                    return f"asset://{receipt['id']}"
                if status in {"failed", "rejected"}:
                    path.unlink(missing_ok=True)
                    detail = safe_text(result.get("message") or result.get("reason"), self.key)
                    raise Rejected(f"Seedance 角色素材审核失败（{receipt['id']}）" + (f" · {detail}" if detail else ""))
                if time.monotonic() >= deadline:
                    raise Rejected(f"Seedance 角色素材仍在审核（{receipt['id']}），继续制作时会接着查询")
                time.sleep(5)

    def prepare(self, references):
        # Preserve every slot because the prompt refers to images by position.
        return [self._prepare(ref) for ref in references]
