# -*- coding: utf-8 -*-
"""PA 页面最小渲染服务：只挂 PA 路由 + 模板 + 静态资源。

用途：浏览器渲染自检（`scripts/pa_browser_check.py`）时，避免启动完整
dashboard 触发 agent session 索引/文件锁。不是生产入口；生产仍是 app.py。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import HTMLResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from fastapi.templating import Jinja2Templates  # noqa: E402

from routes.pa_analysis import router as pa_router  # noqa: E402


def build_app() -> FastAPI:
    app = FastAPI(title="PA render check")
    app.mount("/static", StaticFiles(directory=str(ROOT / "static")), name="static")
    templates = Jinja2Templates(directory=str(ROOT / "templates"))
    templates.env.auto_reload = True
    templates.env.globals["app_ver"] = "rendercheck"
    app.include_router(pa_router, prefix="/api/pa-analysis")

    @app.get("/pa-analysis", response_class=HTMLResponse)
    def page_pa_analysis(request: Request):
        return templates.TemplateResponse(request, "pa_analysis.html", {"active": "pa-analysis"})

    @app.get("/health")
    def health():
        return {"ok": True}

    return app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=7866)
    args = parser.parse_args()
    import uvicorn

    uvicorn.run(build_app(), host=args.host, port=args.port, log_level="warning", access_log=False)


if __name__ == "__main__":
    main()
