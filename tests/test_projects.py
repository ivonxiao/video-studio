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


class ProjectTests(unittest.IsolatedAsyncioTestCase):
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
