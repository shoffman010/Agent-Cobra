from fastapi import FastAPI

from agent_cobra.api.github_routes import router as webhook_router

app = FastAPI()

app.include_router(webhook_router)