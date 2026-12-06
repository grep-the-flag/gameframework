from fastapi import FastAPI

from gfagent.api.health import router as health_router


def create_app() -> FastAPI:
    # No schema route, which also takes /docs and /redoc with it: the agent's surface
    # is the command set and the one health route of the contract, and nothing the
    # framework adds on its own.
    app = FastAPI(openapi_url=None)
    app.include_router(health_router, prefix="/v1")
    return app


app = create_app()
