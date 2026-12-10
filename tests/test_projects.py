import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from httpx import ASGITransport, AsyncClient

from video_studio.admin import create_app
from video_studio.projects import ProjectStore


class ProjectTests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_entire_project_and_keep_other_projects(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"STUDIO_DATA_DIR": directory}):
            root = Path(directory).resolve()
            store = ProjectStore(root)
            transport = ASGITransport(app=create_app())
            project, other, video, first_run, second_run, other_run = [str(uuid4()) for _ in range(6)]
            project_url = f"/api/projects/{project}"
            upload_dir = root / "videos" / project
            first_output = root / "productions" / first_run
            second_output = root / "productions" / second_run
            other_output = root / "productions" / other_run

            async with AsyncClient(transport=transport, base_url="http://localhost") as client:
                for key, title in ((project, "待删除短剧"), (other, "其他短剧")):
                    response = await client.post("/api/projects", json={"id": key, "title": title})
                    self.assertEqual(response.status_code, 201)
                with store.connect() as conn:
                    conn.execute("INSERT INTO videos VALUES (?,?,?,?,?,?,?)",
                                 (video, project, 1, "原片.mp4", ".mp4", 4, 1))
                    conn.execute("INSERT INTO market_directions VALUES (?,?,?,?)", (project, "US", "en-US", "{}"))
                    conn.executemany("INSERT INTO productions VALUES (?,?,?,?,?)", [
                        (first_run, project, "first", "queued", "{}"),
                        (second_run, project, "second", "review", "{}"),
                        (other_run, other, "other", "review", "{}"),
                    ])
                    conn.execute("INSERT INTO prior_production_plans VALUES (?,?)", (second_run, "{}"))
                for folder in (upload_dir, first_output, second_output, other_output):
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / "video.mp4").write_bytes(b"data")

                self.assertEqual((await client.delete(project_url)).status_code, 409)
                with store.connect() as conn:
                    conn.execute("UPDATE productions SET state='cancelled' WHERE id=?", (first_run,))
                with store.project_activity(project):
                    self.assertEqual((await client.delete(project_url)).status_code, 409)

                original_rename = Path.rename

                def fail_one_move(path, destination):
                    if path == second_output:
                        raise OSError("cannot move production directory")
                    return original_rename(path, destination)

                with patch.object(Path, "rename", fail_one_move), self.assertLogs(level="ERROR"):
                    self.assertEqual((await client.delete(project_url)).status_code, 500)
                self.assertTrue(all((folder / "video.mp4").is_file() for folder in (upload_dir, first_output, second_output)))
                self.assertEqual((await client.get(project_url)).status_code, 200)

                self.assertEqual((await client.delete(project_url)).status_code, 204)
                self.assertEqual((await client.delete(project_url)).status_code, 204)
                self.assertEqual((await client.get(project_url)).status_code, 404)
                self.assertEqual([p["id"] for p in (await client.get("/api/projects")).json()], [other])
                self.assertTrue((other_output / "video.mp4").is_file())
                self.assertFalse(any(folder.exists() for folder in (upload_dir, first_output, second_output, store.trash / project)))
                with store.connect() as conn:
                    self.assertEqual([row[0] for row in conn.execute("SELECT id FROM productions")], [other_run])
                    for table in ("market_directions", "videos", "prior_production_plans"):
                        self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Requires FFmpeg")
    async def test_video_retry_target_and_storage_survive_restart(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"STUDIO_DATA_DIR": directory}):
            source = Path(directory) / "episode.mp4"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=160x90:d=1",
                 "-c:v", "mpeg4", str(source)], check=True,
            )
            project_id = str(uuid4())
            video_id = str(uuid4())
            project_path = f"/api/projects/{project_id}"
            video_path = f"{project_path}/videos/{video_id}"
            transport = ASGITransport(app=create_app())
            async with AsyncClient(transport=transport, base_url="http://localhost") as client:
                create = await client.post("/api/projects", json={"id": project_id, "title": "短剧测试"})
                self.assertEqual(create.status_code, 201)
                bad = await client.put(video_path, params={"filename": "invalid.mp4"}, content=b"invalid")
                self.assertEqual(bad.status_code, 422)
                for _ in range(2):
                    upload = await client.put(
                        video_path, params={"filename": "第 1 集.mp4"}, content=source.read_bytes()
                    )
                    self.assertEqual(upload.status_code, 201)
                    self.assertEqual(upload.json()["position"], 1)
                target = await client.put(f"{project_path}/target", json={"country": "MX", "locale": "en-GB"})
                self.assertEqual(target.status_code, 200)

            transport = ASGITransport(app=create_app())
            async with AsyncClient(transport=transport, base_url="http://localhost") as client:
                detail = (await client.get(project_path)).json()
                self.assertEqual((detail["country"], detail["locale"]), ("MX", "en-GB"))
                self.assertEqual(len(detail["videos"]), 1)
                read = await client.get(f"{video_path}/file", headers={"Range": "bytes=0-15"})
                self.assertEqual(read.status_code, 206)
                self.assertEqual(read.content, source.read_bytes()[:16])
