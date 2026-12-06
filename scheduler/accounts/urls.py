from django.contrib.auth import views as auth_views
from django.urls import path

from . import views

urlpatterns = [
    path("", views.home, name="home"),
    path("login/", auth_views.LoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("settings/", views.settings_page, name="settings"),
    path("settings/profile/", views.update_profile, name="settings-profile"),
    path("settings/password/", views.change_password, name="password-change"),
    path("password/", views.change_password),  # old address from v4
    path("users/", views.manage_users, name="manage-users"),
    path("users/<int:user_id>/role/", views.change_role, name="change-role"),
    path("users/<int:user_id>/details/", views.employee_details, name="employee-details"),
    path("employees/", views.employees, name="employees"),
]
