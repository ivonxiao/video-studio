"""Publish local media through signed S3-compatible URLs."""
from contextlib import closing, contextmanager
import fcntl
from hashlib import file_digest, sha256
import logging
import re
from time import sleep
from urllib.parse import urlsplit
from uuid import uuid4

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .llm_usage import check_run_active
from .model_errors import safe_text
from .render_services import COS_HOST, ServiceFailure, https_reference


REGIONAL_ENDPOINTS=(
    re.compile(r"s3(?:-fips)?[.-](?:dualstack\.)?(?P<region>[a-z]{2}(?:-[a-z]+)+-\d+)\.amazonaws\.com(?:\.cn)?"),
    re.compile(r"cos\.(?P<region>[a-z0-9-]+)\.myqcloud\.com"),
)


@contextmanager
def exclusive_upload(path):
    with path.open("a+") as handle:
        while True:
            check_run_active()
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                sleep(.25)
            else:
                break
        yield handle


def connect_storage(profile,secret,*,read_timeout=35):
    from boto3 import client

    host=urlsplit(profile.storage_base).hostname or ""
    region=profile.storage_region or next((match["region"] for pattern in REGIONAL_ENDPOINTS
                                          if (match:=pattern.fullmatch(host))),"us-east-1")
    return client("s3",endpoint_url=profile.storage_base,region_name=region,
                  aws_access_key_id=profile.storage_access_key_id.strip(),aws_secret_access_key=secret,
                  config=Config(signature_version="s3v4",s3={"addressing_style":profile.storage_addressing_style},
                                connect_timeout=10,read_timeout=read_timeout,retries={"total_max_attempts":2},
                                request_checksum_calculation="when_required"))


def legacy_storage_host(profile):
    endpoint=urlsplit(profile.storage_base)
    host=f"{profile.storage_bucket}.{endpoint.netloc}"
    return host if not endpoint.path and COS_HOST.fullmatch(host) else None


def storage_cache_name(profile):
    return legacy_storage_host(profile) or sha256(f"{profile.storage_base}\n{profile.storage_bucket}".encode()).hexdigest()


def _video_key(project_id, digest):
    return f"video-studio/analysis-videos/{project_id}/{digest}.mp4"


def _reuse_video(storage, bucket, cache, path):
    with path.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
        params = dict(Bucket=bucket, Key=_video_key(cache.parent.name, digest))
        # Keep a record before upload so project deletion also handles interrupted uploads.
        with exclusive_upload(cache / f"{digest}.lock") as record:
            record.seek(0)
            uploaded = bool(record.read(1))
            try:
                storage.head_object(**params)
            except ClientError as exc:
                status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if status == 403 and uploaded:
                    return params
                if status not in {403, 404}:
                    raise
                stream.seek(0)
                storage.put_object(**params, Body=stream, ContentType="video/mp4")
            if not uploaded:
                record.write("1")
        return params


@contextmanager
def analysis_video_urls(profile,secret,paths,*,project_cache=None):
    if not profile.storage_ready(secret):
        raise ServiceFailure("请先配置 S3 兼容对象存储的 Endpoint、桶名和访问密钥。")
    bucket=profile.storage_bucket
    cache_name=storage_cache_name(profile)
    try:
        client=connect_storage(profile,secret,read_timeout=120)
    except BotoCoreError as exc:
        raise ServiceFailure("无法连接对象存储，请检查连接配置。") from exc
    with closing(client) as storage:
        objects=[]
        urls={}
        try:
            for path in paths:
                check_run_active()
                try:
                    if project_cache is None:
                        params=dict(Bucket=bucket,Key=f"video-studio/analysis-videos/{uuid4()}.mp4")
                        objects.append(params)
                        with path.open("rb") as stream:
                            storage.put_object(**params,Body=stream,ContentType="video/mp4")
                    else:
                        cache=project_cache / cache_name
                        cache.mkdir(parents=True, mode=0o700, exist_ok=True)
                        params=_reuse_video(storage,bucket,cache,path)
                    url=storage.generate_presigned_url("get_object",Params=params,ExpiresIn=3600)
                except ClientError as exc:
                    code=safe_text(exc.response.get("Error",{}).get("Code"),secret)
                    raise ServiceFailure(f"原片视频上传到对象存储失败（{code or '存储接口拒绝'}）。") from exc
                except (BotoCoreError,OSError) as exc:
                    raise ServiceFailure("原片视频上传到对象存储失败，请检查文件和存储连接。") from exc
                if not https_reference(url):
                    raise ServiceFailure("对象存储未生成视频的 HTTPS 地址。")
                urls[path]=url
            yield urls
        finally:
            for params in objects:
                try:
                    storage.delete_object(**params)
                except (BotoCoreError,ClientError):
                    logging.warning("Analysis video cleanup failed for %s",params["Key"])


def delete_analysis_videos(profile, secret, project_cache):
    """Return whether every staged upload record has been cleared."""
    cache_name=storage_cache_name(profile)
    complete=True
    for cache in project_cache.iterdir():
        records = list(cache.glob("*.lock"))
        if not records:
            continue
        if cache.name!=cache_name or not profile.storage_ready(secret):
            logging.warning("Original storage connection required to clean up analysis videos for %s",project_cache.name)
            complete=False
            continue
        try:
            with closing(connect_storage(profile,secret)) as storage:
                for record in records:
                    storage.delete_object(Bucket=profile.storage_bucket,Key=_video_key(project_cache.name,record.stem))
                    record.unlink()
        except (BotoCoreError, ClientError):
            logging.warning("Analysis video cleanup failed for project %s in %s",project_cache.name,cache.name)
            complete=False
    return complete
