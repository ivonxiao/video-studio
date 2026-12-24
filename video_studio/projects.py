import fcntl
import json
import math
import os
import sqlite3
import subprocess
from contextlib import closing, contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated
from uuid import UUID

import anyio
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import Field, StringConstraints
from starlette.requests import ClientDisconnect

from .art_direction import ArtDirection
from .domain import StrictModel


MIME_TYPES = {
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
    ".webm": "video/webm", ".mkv": "video/x-matroska",
}
UPLOAD_LIMIT = 1024 ** 3


class ProjectInput(StrictModel):
    id: UUID
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class Target(StrictModel):
    art_direction: ArtDirection | None = None
    country: Annotated[str, StringConstraints(pattern=r"^[A-Z]{2}$")]
    locale: Annotated[
        str, StringConstraints(pattern=r"^[A-Za-z]{2,8}(?:-[A-Za-z0-9]{1,8}){0,7}$")
    ]


class StoryboardSampling(StrictModel):
    storyboard_sample_fps: float | None = Field(ge=1, le=12, allow_inf_nan=False)


class ProjectStore:
    def __init__(self, path: Path):
        self.path = path.resolve()
        self.path.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.locks = self.path / "project-locks"
        self.locks.mkdir(mode=0o700, exist_ok=True)
        self.trash = self.path / "project-trash"
        with self.connect() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    country TEXT,
                    locale TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS market_directions (
                    project_id TEXT NOT NULL REFERENCES projects(id), country TEXT NOT NULL,
                    locale TEXT NOT NULL, direction TEXT NOT NULL, PRIMARY KEY(project_id, country, locale)
                );
                CREATE TABLE IF NOT EXISTS videos (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(id),
                    position INTEGER NOT NULL,
                    filename TEXT NOT NULL,
                    extension TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    duration REAL NOT NULL,
                    UNIQUE (project_id, position)
                );
            """)
            conn.execute("BEGIN IMMEDIATE")
            if not any(row["name"]=="storyboard_sample_fps" for row in conn.execute("PRAGMA table_info(projects)")):
                conn.execute("ALTER TABLE projects ADD COLUMN storyboard_sample_fps REAL")

    @contextmanager
    def project_activity(self, project_id: str, *, exclusive=False, wait=False):
        """Keep project requests and workers out while its data is being removed."""
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        with (self.locks / project_id).open("a") as handle:
            try:
                fcntl.flock(handle, mode | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError as exc:
                detail = "该剧有操作正在进行，请完成或中止后再删除" if exclusive else "该剧正在删除，请稍后重试"
                raise HTTPException(409, detail) from exc
            yield

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path / "projects.sqlite3", timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn

    @staticmethod
    def require_project(conn, project_id: str) -> dict:
        row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if not row:
            raise HTTPException(404, "找不到该短剧项目")
        project = dict(row)
        project["market_directions"] = {
            f"{item['country']}/{item['locale']}": json.loads(item["direction"])
            for item in conn.execute("SELECT country,locale,direction FROM market_directions WHERE project_id=?",
                                     (project_id,))
        }
        return project

    def list(self):
        with self.connect() as conn:
            rows = conn.execute("""
                SELECT projects.*,
                       (SELECT COUNT(*) FROM videos WHERE project_id = projects.id) AS video_count
                FROM projects ORDER BY created_at DESC, rowid DESC
            """)
            return [dict(row) for row in rows]

    def get(self, project_id: str):
        with self.connect() as conn:
            project = self.require_project(conn, project_id)
            rows = conn.execute(
                "SELECT * FROM videos WHERE project_id = ? ORDER BY position", (project_id,)
            )
            project["videos"] = [dict(row) for row in rows]
            return project

    def create(self, project: ProjectInput):
        project_id = str(project.id)
        with self.project_activity(project_id), self.connect() as conn:
            if (self.trash / project_id).exists():
                raise HTTPException(409, "该项目有待清理的文件，请重新创建短剧")
            conn.execute(
                "INSERT INTO projects (id, title) VALUES (?, ?) ON CONFLICT DO NOTHING",
                (project_id, project.title),
            )
            return self.require_project(conn, project_id)

    def save_target(self, project_id: str, target: Target):
        with self.connect() as conn:
            self.require_project(conn, project_id)
            conn.execute(
                "UPDATE projects SET country = ?, locale = ? WHERE id = ?",
                (target.country, target.locale, project_id),
            )
            if target.art_direction is not None:
                conn.execute("INSERT OR REPLACE INTO market_directions VALUES (?, ?, ?, ?)",
                             (project_id, target.country, target.locale, target.art_direction.model_dump_json()))
            return self.require_project(conn, project_id)

    def upload_directory(self, project_id: str) -> Path:
        with self.connect() as conn:
            self.require_project(conn, project_id)
        directory = self.path / "videos" / project_id
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        return directory

    def video(self, project_id: str, video_id: str):
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM videos WHERE project_id = ? AND id = ?", (project_id, video_id)
            ).fetchone()
            return dict(row) if row else None

    def commit_video(
        self, project_id: str, video_id: str, filename: str, extension: str,
        size: int, duration: float, temporary_path: Path,
    ):
        final_path = temporary_path.with_name(video_id + extension)
        moved = False
        try:
            with self.connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
                if existing:
                    if existing["project_id"] != project_id:
                        raise HTTPException(409, "视频上传标识已使用")
                    return dict(existing)
                position = conn.execute(
                    "SELECT COALESCE(MAX(position), 0) + 1 FROM videos WHERE project_id = ?",
                    (project_id,),
                ).fetchone()[0]
                os.replace(temporary_path, final_path)
                moved = True
                row = conn.execute("""
                    INSERT INTO videos VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING *
                """, (video_id, project_id, position, filename, extension, size, duration)).fetchone()
                return dict(row)
        except Exception:
            if moved:
                final_path.unlink(missing_ok=True)
            raise


def video_duration(path: Path) -> float:
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-format_whitelist",
             "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm",
             "-show_format", "-show_streams", "-of", "json", str(path)],
            capture_output=True, text=True, check=True, timeout=20,
        )
        metadata = json.loads(result.stdout)
        duration = float(metadata["format"]["duration"])
        if not math.isfinite(duration) or duration <= 0 or not any(
            stream["codec_type"] == "video" and not stream.get("disposition", {}).get("attached_pic")
            for stream in metadata["streams"]
        ):
            raise ValueError("Invalid video")
        return duration
    except FileNotFoundError as exc:
        raise HTTPException(503, "服务器的视频检查服务尚未安装") from exc
    except (subprocess.SubprocessError, ValueError, KeyError) as exc:
        raise HTTPException(422, "无法读取视频，请检查文件或重新导出") from exc


def projects_router(store: ProjectStore) -> APIRouter:
    router = APIRouter(prefix="/api/projects")

    @router.get("")
    def list_projects():
        return store.list()

    @router.post("", status_code=201)
    def create_project(project: ProjectInput):
        return store.create(project)

    @router.get("/{project_id}")
    def get_project(project_id: UUID):
        return store.get(str(project_id))

    @router.put("/{project_id}/storyboard-sampling", response_model=StoryboardSampling)
    def save_storyboard_sampling(project_id: UUID, edit: StoryboardSampling):
        with store.connect() as conn:
            cursor=conn.execute("UPDATE projects SET storyboard_sample_fps=? WHERE id=?",
                                (edit.storyboard_sample_fps,str(project_id)))
            if not cursor.rowcount:
                raise HTTPException(404,"找不到该短剧项目")
        return edit

    @router.put("/{project_id}/target")
    def save_target(project_id: UUID, target: Target):
        return store.save_target(str(project_id), target)

    @router.put("/{project_id}/videos/{video_id}", status_code=201)
    async def upload_video(
        project_id: UUID, video_id: UUID, request: Request,
        filename: Annotated[str, Query(min_length=1, max_length=240)],
    ):
        if "/" in filename or "\\" in filename or any(ord(char) < 32 for char in filename):
            raise HTTPException(400, "视频文件名无效")
        extension = Path(filename).suffix.lower()
        if extension not in MIME_TYPES:
            raise HTTPException(415, "请选择 MP4、MOV、M4V、WebM 或 MKV 视频")

        project_key, video_key = str(project_id), str(video_id)
        directory = await run_in_threadpool(store.upload_directory, project_key)
        existing = await run_in_threadpool(store.video, project_key, video_key)
        if existing:
            return existing
        size_header = request.headers.get("content-length", "")
        if size_header.isdigit() and int(size_header) > UPLOAD_LIMIT:
            raise HTTPException(413, "单个视频不能超过 1 GB")

        with NamedTemporaryFile(dir=directory, prefix=".upload-", delete=False) as temporary:
            path = Path(temporary.name)
        try:
            size = 0
            async with await anyio.open_file(path, "wb") as destination:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > UPLOAD_LIMIT:
                        raise HTTPException(413, "单个视频不能超过 1 GB")
                    await destination.write(chunk)
            duration = await run_in_threadpool(video_duration, path)
            return await run_in_threadpool(
                store.commit_video, project_key, video_key, filename, extension, size, duration, path
            )
        except ClientDisconnect as exc:
            raise HTTPException(400, "上传已中断，请重试") from exc
        finally:
            path.unlink(missing_ok=True)

    @router.get("/{project_id}/videos/{video_id}/file")
    def video_file(project_id: UUID, video_id: UUID):
        media = store.video(str(project_id), str(video_id))
        if not media:
            raise HTTPException(404, "找不到该视频")
        path = store.path / "videos" / str(project_id) / (str(video_id) + media["extension"])
        if not path.is_file():
            raise HTTPException(404, "本地视频文件不存在")
        return FileResponse(
            path, filename=media["filename"], media_type=MIME_TYPES[media["extension"]],
            content_disposition_type="inline",
        )

    return router
