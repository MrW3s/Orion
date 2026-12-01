# What's new in Orion 4.0

Version 4.0 = GitHub `main` (CI + Docker, Nov 29) + the employee search branch + the security fixes + the redesign.
Stories and acceptance criteria are in `SPRINT4_DESIGN_STORIES.md`.

## Loose ends closed
- **Employee search merged.** It had only been on `story3-employee-search` and was never merged into `main`.
- **ZAP / Semgrep fixes are now in the code** (`config/settings.py`):
  - `X-Frame-Options: DENY`, `nosniff` and `Referrer-Policy: same-origin`
  - HttpOnly session and CSRF cookies, marked Secure when `ORION_HTTPS=1`
  - DEBUG is off unless `ORION_DEBUG=1`
  - the secret key comes from `ORION_SECRET_KEY`
  - allowed hosts come from `ORION_ALLOWED_HOSTS`
- **CSS and JS still load with DEBUG off.** WhiteNoise was added. Without it, turning debug off would have broken the standup page.
- **Dockerfile runs `collectstatic`.**

## Redesign
- **Light and dark themes.** They follow the system setting, the header toggle switches them, and the choice is remembered (`accounts/static/accounts/theme.js`).
- **All colors are tokens** in `accounts/static/accounts/orion.css`:
  - tinted grays
  - teal accent, used only for the primary button, the current nav item, the critical path and focus rings
  - status colors checked for 4.5:1 contrast in both themes
- **Header:**
  - the current page is marked
  - line icons instead of a solid navy bar
  - the theme toggle also shows on the login page
- **One filled button per form.** Row-level "Save" and "Mark resolved" buttons are now secondary.
- **Status labels:**
  - Bug and Slipped are red
  - Critical is teal, the same as the critical-path outline on the Gantt chart
- **Motion:** feedback within 120 ms, and turned off entirely when the system asks for reduced motion.

## Tests
- **`accounts/test_design.py`** (18 new tests) fails if:
  - a template hard-codes a hex color
  - a page uses gradients, glows, emoji or hype copy
  - a form gets two primary buttons
  - contrast falls below 4.5:1
  - a security header goes missing
- **`accounts/test_employees.py`:** "+ Add a user" is now "Add a user".

## Run it
```
cd scheduler
pip install -r requirements.txt
python manage.py migrate
python manage.py seed_standup_demo      # demo users: sam, alice, bob, carol, dan / orion-demo
ORION_DEBUG=1 python manage.py runserver  # ORION_DEBUG is optional
```

Docker:
```
docker build -t orion ./scheduler
docker run -p 8000:8000 --name orion orion
docker exec -it orion python manage.py seed_standup_demo
```
