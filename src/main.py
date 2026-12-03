import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.middleware.sessions import SessionMiddleware

from src.admin import setup_admin
from src.core.config import settings
from src.domains.auth.router import router as auth_router
from src.domains.auth.signup import router as signup_router
from src.domains.billing.router import router as billing_router
from src.domains.evaluations.router import router as evaluations_router
from src.domains.knowledge.router import router as knowledge_router
from src.domains.metrics.router import router as metrics_router
from src.domains.notifications.router import router as notifications_router
from src.domains.onboarding.router import router as onboarding_router
from src.domains.platform.router import router as platform_router
from src.domains.progress.router import router as progress_router
from src.domains.scenarios.router import router as scenarios_router
from src.domains.scenarios.suggestions import router as suggestions_router
from src.domains.simulations import idle
from src.domains.simulations.router import router as simulations_router
from src.domains.teams.router import router as teams_router
from src.domains.tenants.router import router as organizations_router
from src.domains.users.router import router as users_router

API_DESCRIPTION = """
Backend for **Usus** — an AI simulation platform where staff practise realistic
customer conversations and get scored feedback.

### Signing in
1. `POST /api/v1/auth/token` with your email and password (click **Authorize**).
2. Send the returned token as `Authorization: Bearer <token>`.

### Trainee onboarding
Companies sign up with `POST /api/v1/auth/signup` and confirm the emailed code
with `POST /api/v1/auth/verify-email`.

Trainees do not sign up themselves. A company admin or manager adds them
(`/api/v1/users/trainees`, `/bulk`, or an Excel `/import`). Each trainee is
emailed a temporary password and must call `POST /api/v1/auth/change-password`
on first sign-in — until then other endpoints return **403 Password change
required**.
"""

OPENAPI_TAGS = [
    {"name": "Auth", "description": "Company signup, sign in and change password."},
    {
        "name": "Getting started",
        "description": "Company setup checklist.",
    },
    {
        "name": "Organizations",
        "description": "Platform admins onboard and manage client organizations.",
    },
    {
        "name": "Platform",
        "description": "Platform admins: status, activity, alerts, maintenance "
        "mode and the Usus team's accounts.",
    },
    {
        "name": "Users & Trainees",
        "description": "Your profile, and how organizations add and manage trainees.",
    },
    {
        "name": "Teams",
        "description": "Group users into teams; trainees see their teams' scenarios.",
    },
    {"name": "Scenarios", "description": "Training scenarios for your organization."},
    {
        "name": "Knowledge base",
        "description": "Your policies and documents (PDF / Word).",
    },
    {
        "name": "Metrics",
        "description": "What sessions are scored on: 7 defaults plus your own.",
    },
    {
        "name": "Simulations",
        "description": "Role-play sessions with the AI customer, and their evaluation.",
    },
    {
        "name": "Progress",
        "description": "Trainee progress, and a team overview for managers.",
    },
    {"name": "Evaluations", "description": "Evaluation jobs."},
    {"name": "Notifications", "description": "In-app notifications (the bell)."},
    {
        "name": "Billing",
        "description": "Plans, your subscription and the billing portal (Bachs).",
    },
]


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Ends sessions the trainee left without ending them.
    sweep = asyncio.create_task(idle.run_forever())
    yield
    sweep.cancel()


def create_app() -> FastAPI:
    """Factory function to create the Usus Backend"""

    app = FastAPI(
        title="Usus Backend API",
        description=API_DESCRIPTION,
        version="0.1.0",
        openapi_tags=OPENAPI_TAGS,
        lifespan=lifespan,
    )

    # SessionMiddleware is required by Starlette-Admin for cookie-based auth sessions.
    # It must be added before the admin is mounted.
    app.add_middleware(SessionMiddleware, secret_key=settings.SECRET_KEY)

    # Register domain routers
    app.include_router(auth_router)
    app.include_router(signup_router)
    app.include_router(onboarding_router)
    app.include_router(organizations_router)
    app.include_router(platform_router)
    app.include_router(users_router)
    app.include_router(teams_router)
    app.include_router(simulations_router)
    app.include_router(evaluations_router)
    app.include_router(suggestions_router)
    app.include_router(scenarios_router)
    app.include_router(metrics_router)
    app.include_router(knowledge_router)
    app.include_router(progress_router)
    app.include_router(notifications_router)
    app.include_router(billing_router)

    # Mount the admin panel at /admin
    setup_admin(app)

    @app.get("/health")
    async def root_health_check():
        return {"status": "ok", "service": "usus-backend"}

    return app


app = create_app()

if __name__ == "__main__":
    import asyncio
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "cli":
        from src.cli.runner import run_cli

        try:
            asyncio.run(run_cli())
        except KeyboardInterrupt:
            print("\nExiting CLI...")
    else:
        import uvicorn

        uvicorn.run("src.main:app", host="0.0.0.0", port=8000, reload=True)
