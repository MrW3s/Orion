from django.urls import path

from . import mcp, views, views_assist

urlpatterns = [
    path("mcp", mcp.endpoint, name="mcp"),
    path("mcp/", mcp.endpoint),
    path("settings/ai/", views.save_model, name="settings-ai"),
    path("settings/ai/test/", views.test_model, name="settings-ai-test"),
    path("settings/ai/disconnect/", views.disconnect_model, name="settings-ai-disconnect"),
    path("settings/tokens/", views.create_token, name="settings-token-create"),
    path("settings/tokens/<int:token_id>/revoke/", views.revoke_token, name="settings-token-revoke"),
    path("projects/<int:project_id>/insights/", views.project_insights, name="project-insights"),
    path("projects/<int:project_id>/insights/assign/", views.assign_from_suggestion,
         name="insights-assign"),
    path("projects/<int:project_id>/insights/dependency/", views.add_suggested_dependency,
         name="insights-dependency"),
    path("projects/<int:project_id>/insights/deadline/", views.set_deadline, name="insights-deadline"),
    path("insights/capacity/", views.capacity, name="capacity"),
    # v5.1 assistant
    path("projects/<int:project_id>/standup/summary/", views_assist.standup_summary, name="standup-summary"),
    path("projects/<int:project_id>/plan/", views_assist.plan, name="plan-from-brief"),
    path("projects/<int:project_id>/client-update/", views_assist.client_update, name="client-update"),
    path("projects/<int:project_id>/describe-task/", views_assist.describe_task, name="describe-task"),
]
