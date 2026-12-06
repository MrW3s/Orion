from django.contrib import admin
from django.http import JsonResponse
from django.urls import include, path


def healthz(request):
    """For the home lab's health checks (Docker, uptime monitors). No login needed."""
    return JsonResponse({"ok": True})


urlpatterns = [
    path("healthz", healthz, name="healthz"),
    path("admin/", admin.site.urls),
    path("", include("ai.urls")),  # MCP server, Settings > AI, AI insights
    path("api/", include("tasks.urls")),
    path("", include("accounts.urls")),  # story 4 pages: login, home, manage users
    path("", include("projects.urls")),  # new project (PMs + admins), project owners (admins)
    path("", include("clients.urls")),  # client dashboard: progress + notes for the team
    path("", include("tasks.page_urls")),  # story 1 page: project schedule + add task
]
