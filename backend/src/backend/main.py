from fastapi import FastAPI

from backend.api.onboarding import router as onboarding_router

app = FastAPI(title="IdentityFlow AI", version="0.1.0")
app.include_router(onboarding_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "healthy", "service": "identityflow-ai"}
