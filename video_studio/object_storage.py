"""Publish local analysis videos through signed Tencent COS URLs."""
from contextlib import closing, contextmanager
import fcntl
from hashlib import file_digest
import logging
from time import sleep
from urllib.parse import urlsplit
from uuid import uuid4

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from .llm_usage import check_run_active
from .model_errors import safe_text
from .render_services import COS_HOST, ServiceFailure, https_reference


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


def connect_cos(region,secret_id,secret,*,read_timeout=35):
    from boto3 import client

    return client("s3",endpoint_url=f"https://cos.{region}.myqcloud.com",region_name=region,
                  aws_access_key_id=secret_id.strip(),aws_secret_access_key=secret,
                  config=Config(signature_version="s3v4",s3={"addressing_style":"virtual"},
                                connect_timeout=10,read_timeout=read_timeout,retries={"total_max_attempts":2},
                                request_checksum_calculation="when_required"))


def _video_key(project_id, digest):
    return f"video-studio/analysis-videos/{project_id}/{digest}.mp4"


def _reuse_video(cos, bucket, cache, path):
    with path.open("rb") as stream:
        digest = file_digest(stream, "sha256").hexdigest()
        params = dict(Bucket=bucket, Key=_video_key(cache.parent.name, digest))
        # Keep a record before upload so project deletion also handles interrupted uploads.
        with exclusive_upload(cache / f"{digest}.lock") as record:
            record.seek(0)
            uploaded = bool(record.read(1))
            try:
                cos.head_object(**params)
            except ClientError as exc:
                status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
                if status == 403 and uploaded:
                    return params
                if status not in {403, 404}:
                    raise
                stream.seek(0)
                cos.put_object(**params, Body=stream, ContentType="video/mp4")
            if not uploaded:
                record.write("1")
        return params


@contextmanager
def analysis_video_urls(profile,secret,paths,*,project_cache=None):
    host=urlsplit(profile.cos_base).netloc
    settings=COS_HOST.fullmatch(host)
    if not settings or not profile.cos_secret_id.strip() or not secret:
        raise ServiceFailure("请先配置腾讯云 COS 的存储桶域名和访问密钥。")
    bucket,region=settings.group("bucket","region")
    try:
        client=connect_cos(region,profile.cos_secret_id,secret,read_timeout=120)
    except BotoCoreError as exc:
        raise ServiceFailure("无法连接腾讯云 COS，请检查对象存储配置。") from exc
    with closing(client) as cos:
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
                            cos.put_object(**params,Body=stream,ContentType="video/mp4")
                    else:
                        cache=project_cache / host
                        cache.mkdir(parents=True, mode=0o700, exist_ok=True)
                        params=_reuse_video(cos,bucket,cache,path)
                    url=cos.generate_presigned_url("get_object",Params=params,ExpiresIn=3600)
                except ClientError as exc:
                    code=safe_text(exc.response.get("Error",{}).get("Code"),secret)
                    raise ServiceFailure(f"原片视频上传腾讯云 COS 失败（{code or '存储接口拒绝'}）。") from exc
                except (BotoCoreError,OSError) as exc:
                    raise ServiceFailure("原片视频上传腾讯云 COS 失败，请检查文件和存储连接。") from exc
                if not https_reference(url):
                    raise ServiceFailure("腾讯云 COS 未生成视频的 HTTPS 地址。")
                urls[path]=url
            yield urls
        finally:
            for params in objects:
                try:
                    cos.delete_object(**params)
                except (BotoCoreError,ClientError):
                    logging.warning("COS analysis video cleanup failed for %s",params["Key"])


def delete_analysis_videos(profile, secret, project_cache):
    """Return whether every staged upload record has been cleared."""
    for cache in project_cache.iterdir():
        settings = COS_HOST.fullmatch(cache.name)
        records = list(cache.glob("*.lock"))
        if not records or not settings:
            continue
        if not profile.cos_secret_id or not secret:
            logging.warning("COS credentials required to clean up analysis videos for %s", project_cache.name)
            return False
        try:
            with closing(connect_cos(settings["region"], profile.cos_secret_id, secret)) as cos:
                for record in records:
                    cos.delete_object(Bucket=settings["bucket"], Key=_video_key(project_cache.name, record.stem))
                    record.unlink()
        except (BotoCoreError, ClientError):
            logging.warning("COS analysis video cleanup failed for project %s in %s", project_cache.name, cache.name)
            return False
    return True
