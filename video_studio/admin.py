import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from openai import APIConnectionError, APIStatusError, APITimeoutError
from pydantic import ValidationError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .llm import LLMAdapter, LLMEdit, LLMProfileEdit, LLMPublic, LLMRoutingEdit
from .model_errors import ModelFailure, diagnostic
from .productions import Production, production_router
from .director import probe_vision
from .render_services import ServiceFailure
from .projects import ProjectStore, projects_router
from .store import Conflict, NotFound, Store


def create_app():
    app = FastAPI(title="Video Studio", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])
    root = Path(__file__).resolve().parent.parent
    web = root / "web" / "dist"
    data_path = Path(os.environ.get("STUDIO_DATA_DIR", root / ".studio-data"))
    if os.getenv("STUDIO_DATABASE_URL"):
        Store().init()
    projects = ProjectStore(data_path)
    app.include_router(projects_router(projects))
    manager = Production(projects)
    app.include_router(production_router(projects,manager))

    def settings_store():
        try:
            store = manager.settings()
            store.cipher()
            return store
        except (KeyError, ValueError) as exc:
            raise HTTPException(503, "模型设置服务尚未启用") from exc

    @app.middleware("http")
    async def protect_settings(request: Request, call_next):
        if request.url.path.startswith("/api/"):
            origin = request.headers.get("origin")
            expected = f"{request.url.scheme}://{request.url.netloc}"
            if origin is not None and origin != expected:
                return JSONResponse({"detail": "请求来源不匹配"}, status_code=403)
            response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            return response
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_request, exc: RequestValidationError):
        return JSONResponse(
            {"detail": "；".join(error["msg"] for error in exc.errors())},
            status_code=422,
        )

    @app.exception_handler(Conflict)
    async def config_conflict(_request, _exc):
        return JSONResponse({"detail": "配置已更新，请刷新页面后重试"}, status_code=409)

    @app.exception_handler(NotFound)
    async def not_found(_request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.get("/api/llm/usage")
    def usage(page:int=Query(default=1,ge=1),size:int=Query(default=20,ge=1,le=100),run_id:str|None=None):
        return manager.settings().ledger.report(page,size,run_id)

    @app.get("/api/llm", response_model=LLMPublic | None)
    def read_settings():
        return settings_store().public_llm()

    @app.put("/api/llm", response_model=LLMPublic)
    def save_settings(edit: LLMEdit):
        try:
            return settings_store().save_llm(edit)
        except ValueError as exc:
            raise HTTPException(422, "请输入当前接口的 API 密钥") from exc

    @app.get("/api/llm/profiles")
    def list_models():
        return settings_store().list_profiles()

    @app.put("/api/llm/profiles")
    def save_profile(edit: LLMProfileEdit):
        try:
            return settings_store().save_llm(edit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    @app.put("/api/llm/routing")
    def assign_model(edit: LLMRoutingEdit):
        try:
            return settings_store().assign(edit)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    def test_text(edit):
        try:
            config = settings_store().proposed_llm(edit)
        except ValueError as exc:
            raise HTTPException(422, "请输入当前接口的 API 密钥") from exc
        adapter = LLMAdapter(config)
        try:
            adapter.probe()
        except (APIConnectionError,APIStatusError,ValidationError) as exc:
            status=504 if isinstance(exc,APITimeoutError) else 422 if isinstance(exc,ValidationError) else 502
            raise HTTPException(status, diagnostic(exc,config,"文本连接测试",0).for_test()) from exc
        except ValueError as exc:
            raise HTTPException(422, "模型响应未通过结构化决策验证") from exc
        finally:
            adapter.client.close()
        return {"model": config.model}

    def test_vision(edit):
        try:
            config=settings_store().proposed_llm(edit)
            probe_vision(config)
        except ModelFailure as exc:
            raise HTTPException(422,exc.for_test()) from exc
        except (ValueError,ServiceFailure) as exc:
            raise HTTPException(422,str(exc)) from exc
        return {"model": config.model}

    @app.post("/api/llm/test")
    def test_settings(edit: LLMEdit):
        return test_text(edit)

    @app.post("/api/llm/test-vision")
    def test_vision_settings(edit: LLMEdit):
        return test_vision(edit)

    @app.post("/api/llm/profiles/test")
    def test_profile(edit: LLMProfileEdit, vision: bool = False):
        return test_vision(edit) if vision else test_text(edit)

    @app.get("/settings/models")
    def model_settings_page():
        return FileResponse(web / "index.html")

    app.mount("/", StaticFiles(directory=web, html=True), name="workbench")
    return app
