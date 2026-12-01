"""Tests for the v4 design stories (D1-D5) and the loose ends L1 and L3.

See docs/SPRINT4_DESIGN_STORIES.md for the acceptance criteria.
"""
import re
from pathlib import Path

from django.conf import settings
from django.templatetags.static import static
from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .models import Profile, Role

APP_DIR = Path(settings.BASE_DIR)
# Our templates only: skip installed packages (a virtualenv inside scheduler/,
# node_modules) and collectstatic output.
_NOT_OURS = {"node_modules", "staticfiles", "site-packages"}
TEMPLATES = [p for p in APP_DIR.rglob("*/templates/**/*.html")
             if not _NOT_OURS & set(p.parts)]
CSS = APP_DIR / "accounts" / "static" / "accounts" / "orion.css"


def make(username, role):
    user = User.objects.create_user(username, password="pw")
    Profile.objects.create(user=user, role=role)
    return user


def style_text(html):
    """Everything a template puts in <style> blocks and style="" attributes."""
    blocks = re.findall(r"<style[^>]*>(.*?)</style>", html, flags=re.S)
    attrs = re.findall(r'style="([^"]*)"', html)
    return "\n".join(blocks + attrs)


def luminance(hex_color):
    rgb = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a, b):
    la, lb = sorted([luminance(a), luminance(b)], reverse=True)
    return (la + 0.05) / (lb + 0.05)


def tokens(theme):
    """Hex tokens for one theme block in orion.css."""
    css = CSS.read_text()
    start = css.index(':root, html[data-theme="light"]' if theme == "light" else 'html[data-theme="dark"] {')
    block = css[start:css.index("}", start)]
    return dict(re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})", block))


class ThemeTests(TestCase):
    """D1: light and dark theme with a toggle."""

    def test_every_page_loads_the_theme_script_before_the_stylesheet(self):
        html = self.client.get(reverse("login")).content.decode()
        script = html.index("accounts/theme.js")
        css = html.index("accounts/orion.css")
        self.assertLess(script, css, "theme.js must run before paint, ahead of the CSS")
        self.assertNotIn("defer", html[html.rfind("<script", 0, script):script])

    def test_toggle_is_on_logged_out_and_logged_in_pages(self):
        self.assertContains(self.client.get(reverse("login")), 'id="theme-toggle"')
        self.client.force_login(make("tm", Role.TEAM_MEMBER))
        self.assertContains(self.client.get(reverse("home")), 'id="theme-toggle"')

    def test_both_themes_define_the_same_tokens(self):
        self.assertEqual(set(tokens("light")), set(tokens("dark")))

    def test_text_contrast_is_at_least_4_5_to_1_in_both_themes(self):
        pairs = [("text", "bg"), ("text", "surface"), ("muted", "bg"), ("muted", "surface"),
                 ("accent-text", "surface"), ("accent-text", "accent-soft"), ("on-accent", "accent"),
                 ("ok-text", "ok-bg"), ("warn-text", "warn-bg"), ("err-text", "err-bg"),
                 ("blocked-text", "blocked-bg"), ("neutral-text", "neutral-bg")]
        for theme in ("light", "dark"):
            t = tokens(theme)
            for fg, bg in pairs:
                with self.subTest(theme=theme, pair=(fg, bg)):
                    self.assertGreaterEqual(contrast(t[fg], t[bg]), 4.5)

    def test_timeline_marker_symbols_are_readable_on_their_color(self):
        for theme in ("light", "dark"):
            t = tokens(theme)
            for kind in ("created", "in_progress", "done", "blocked", "unblocked", "reassigned", "mixed"):
                with self.subTest(theme=theme, kind=kind):
                    self.assertGreaterEqual(contrast(t["on-kind"], t["kind-" + kind]), 3.0)


class VisualSystemTests(TestCase):
    """D2: one visual system across every page."""

    def test_templates_have_no_hard_coded_hex_colors(self):
        self.assertTrue(TEMPLATES)
        for path in TEMPLATES:
            with self.subTest(template=str(path.relative_to(APP_DIR))):
                found = re.findall(r"#[0-9a-fA-F]{3,8}\b", style_text(path.read_text()))
                self.assertEqual(found, [], "use a var(--token) from orion.css")

    def test_no_ai_look_patterns_in_templates(self):
        banned_css = ["linear-gradient", "radial-gradient", "background-clip: text", "drop-shadow"]
        hype = re.compile(r"\b(supercharge|revolutioni[sz]e|unleash|game[- ]changer|seamless(ly)?|"
                          r"effortless(ly)?|cutting[- ]edge|next[- ]gen)\b", re.I)
        emoji = re.compile("[\U0001F300-\U0001FAFF☀-➿]")
        for path in TEMPLATES:
            html = path.read_text()
            name = str(path.relative_to(APP_DIR))
            with self.subTest(template=name):
                styles = style_text(html)
                # The standup loading shimmer is the one allowed gradient (tokens only, off for reduced motion).
                if "standup_styles" not in name:
                    for pattern in banned_css:
                        self.assertNotIn(pattern, styles)
                text = re.sub(r"<[^>]+>", " ", html)
                self.assertIsNone(hype.search(text))
                self.assertIsNone(emoji.search(text))

    def test_one_primary_button_per_form(self):
        for path in TEMPLATES:
            for form in re.findall(r"<form.*?</form>", path.read_text(), flags=re.S):
                primaries = [b for b in re.findall(r"<button[^>]*>", form)
                             if not re.search(r'class="[^"]*(secondary|link|icon-btn)', b)
                             and 'type="button"' not in b]
                with self.subTest(template=str(path.relative_to(APP_DIR))):
                    self.assertLessEqual(len(primaries), 1)


class NavigationTests(TestCase):
    """D3: navigation that shows where you are."""

    def test_current_section_is_marked(self):
        self.client.force_login(make("pm", Role.PROJECT_MANAGER))
        html = self.client.get(reverse("employees")).content.decode()
        nav = html[html.index('<nav class="nav"'):html.index("</nav>")]
        current = re.findall(r'<a href="([^"]+)" aria-current="page"', nav)
        self.assertEqual(current, [reverse("employees")])

    def test_client_sees_no_staff_links(self):
        self.client.force_login(make("acme", Role.CLIENT))
        html = self.client.get(reverse("home"), follow=True).content.decode()
        for name in ("employees", "manage-users", "manage-projects"):
            self.assertNotIn(f'href="{reverse(name)}"', html)


class StatusColorTests(TestCase):
    """D4: status and risk colors come from tokens and always carry text."""

    def test_status_classes_use_tokens(self):
        css = CSS.read_text()
        for cls in ("todo", "in_progress", "complete", "critical", "bug", "blocked"):
            rule = re.search(r"\.status-%s \{([^}]*)\}" % cls, css).group(1)
            with self.subTest(status=cls):
                self.assertIn("var(--", rule)
                self.assertNotRegex(rule, r"#[0-9a-fA-F]{3,8}")

    def test_critical_path_uses_the_accent(self):
        gantt = (APP_DIR / "tasks/templates/tasks/_gantt_styles.html").read_text()
        self.assertIn(".gantt-bar.critical { box-shadow: 0 0 0 2px var(--accent); }", gantt)


class MotionTests(TestCase):
    """D5: fast feedback, nothing when reduced motion is asked for."""

    def test_transitions_are_short_and_reduced_motion_is_respected(self):
        css = CSS.read_text()
        self.assertIn("--fast: 120ms", css)
        for ms in re.findall(r"(\d+)ms", css):
            self.assertLess(int(ms), 300)
        self.assertIn("@media (prefers-reduced-motion: reduce)", css)


class SecurityHeaderTests(TestCase):
    """L1: ZAP findings fixed."""

    def test_security_headers(self):
        response = self.client.get(reverse("login"))
        self.assertEqual(response["X-Frame-Options"], "DENY")
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Referrer-Policy"], "same-origin")

    def test_cookies_are_httponly(self):
        self.assertTrue(settings.SESSION_COOKIE_HTTPONLY)
        self.assertTrue(settings.CSRF_COOKIE_HTTPONLY)
        response = self.client.get(reverse("login"))
        self.assertTrue(response.cookies["csrftoken"]["httponly"])

    def test_debug_is_off_and_404_does_not_list_urls(self):
        self.assertFalse(settings.DEBUG)
        response = self.client.get("/robots.txt")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn(b"URLconf", response.content)
        self.assertNotIn(b"api/projects", response.content)


class StaticFilesTests(TestCase):
    """L3: CSS and JS load with debug off."""

    def test_static_files_are_served(self):
        for path in ("accounts/orion.css", "accounts/theme.js", "tasks/standup.js"):
            with self.subTest(path=path):
                response = self.client.get(static(path))
                self.assertEqual(response.status_code, 200)

    def test_missing_static_file_is_a_404(self):
        response = self.client.get(static("accounts/nope.css"))
        self.assertEqual(response.status_code, 404)
