# Orion v4: design and loose-end user stories

These stories cover the Orion v4 redesign and the loose ends left over from Sprint 4.
The design rules come from the team's saved references on UI design:
- the "unslop" checklist (no purple gradients, glows, glossy blobs, emoji in the nav, hype copy or centred-everything layouts)
- the 60/30/10 color rule with tinted grays
- dashboard cleanup (even spacing, real icons, trends that say what they are compared to)
- the UX motion principles (under 300 ms, Doherty threshold, frequency of use, reduced motion)

Decisions made with the product owner:
- the redesign covers the whole app
- light and dark themes, plus a toggle
- teal is the single accent color

| # | Story | Points | Owner |
|---|---|---|---|
| D1 | Light and dark theme with a toggle | 3 | |
| D2 | One visual system across every page | 5 | |
| D3 | Navigation that shows where you are | 2 | |
| D4 | Status and risk colors that work in both themes | 3 | |
| D5 | Motion that helps and never gets in the way | 1 | |
| L1 | Security headers and cookie flags (ZAP findings) | 3 | Logan |
| L2 | Employee search merged into main | 1 | Seth |
| L3 | Styles and scripts still load with debug off and in Docker | 2 | |

---

## D1: Light and dark theme with a toggle

**As** any Orion user, **I want** the app in a light or dark theme that follows my system setting and that I can switch, **so that** it's comfortable to use in a bright office or late at night.

**Success**
- **Given** I have never picked a theme, **when** I open any page, **then** it uses my operating system's light or dark setting.
- **Given** I am on any page, **when** I click the theme button in the header, **then** the whole page switches at once and the button's label says which theme it will switch to next.
- **Given** I picked a theme, **when** I reload or open another page, **then** my choice is kept and the page does not flash the other theme first.

**Failure**
- **Given** my browser blocks local storage, **when** I click the theme button, **then** the theme still switches for this page and nothing breaks. On the next page it falls back to the system setting.
- **Given** either theme, **when** any page shows body text, **then** the contrast is at least 4.5:1 against its background.

## D2: One visual system across every page

**As** a project manager, **I want** every page to use the same colors, spacing and type, **so that** Orion looks like one product I can trust rather than a set of AI-generated pages.

**Success**
- **Given** any page, **when** it renders, **then** the colors follow 60/30/10:
  - about 60% is the tinted background
  - about 30% is surfaces (cards, header)
  - at most 10% is the teal accent (the primary button, the active nav item, the critical path and focus rings)
- **Given** any page, **when** it renders, **then** spacing uses the 4 px scale (4, 8, 12, 16, 24, 32) and type uses one scale (13, 15, 17, 22, 28 px). Numbers in tables and tiles use tabular figures.
- **Given** a page with actions, **when** it renders, **then** at most one button per form is the filled teal primary. The rest are neutral secondary buttons or links.

**Failure**
- **Given** the template and stylesheet sources, **when** the test suite runs, **then** it fails if any template contains a hard-coded hex color. Colors live only in the token stylesheet.
- **Given** any page, **then** it has none of these: purple gradients, gradient text, glows, glossy blobs, emoji in navigation, a "pill" above a headline, or hype words such as "supercharge" or "revolutionary".

## D3: Navigation that shows where you are

**As** any logged-in user, **I want** the header to show which section I'm in, **so that** I never lose my place.

**Success**
- **Given** I am logged in, **when** I open Home, Employees, Manage users or Projects, **then** that nav item is marked as current, both visually and with `aria-current="page"`.
- **Given** I use the keyboard, **when** I tab through the header, **then** every link and button shows a visible teal focus ring.

**Failure**
- **Given** I am logged in as a client, **when** I look at the header, **then** Employees, Manage users and Projects are not shown.

## D4: Status and risk colors that work in both themes

**As** a team member reading the schedule, Gantt chart or standup page, **I want** status and risk colors that are readable in both themes and never the only signal, **so that** I can spot problems at a glance.

**Success**
- **Given** either theme, **when** I view the Gantt chart, **then**:
  - Not started, In progress and Complete bars use the theme's status colors
  - critical tasks have a teal outline
  - the legend uses the same colors as the bars
- **Given** either theme, **when** I view status labels, **then** each one shows its text (Not started, In progress, Complete, Blocked, Critical) as well as its color.
- **Given** the standup page, **when** a tile shows a change, **then** it says what it's compared to ("+2 vs previous").

**Failure**
- **Given** the dark theme, **when** a status label or timeline marker is shown, **then** its text contrast against its own background is at least 4.5:1.

## D5: Motion that helps and never gets in the way

**As** a frequent user, **I want** small, fast feedback on what I press, **so that** the app feels responsive without slowing me down.

**Success**
- **Given** any button or link, **when** I hover over or press it, **then** the feedback finishes within 150 ms.
- **Given** controls I use often (nav, table rows, filters), **then** they have no entrance animations.

**Failure**
- **Given** my system asks for reduced motion, **when** any page loads, **then** transitions and the loading shimmer are turned off.

## L1: Security headers and cookie flags (ZAP findings)

**As** an admin, **I want** Orion to refuse to be framed and to keep its cookies away from scripts, **so that** another site can't trick me into clicking a role change.

**Success**
- **Given** any page, **when** it is requested, **then** the response has `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff` and `Referrer-Policy: same-origin`.
- **Given** I log in, **then** the session and CSRF cookies are marked HttpOnly. They are also marked Secure when `ORION_HTTPS=1`.

**Failure**
- **Given** `ORION_DEBUG` is not set, **when** someone requests a page that doesn't exist (for example `/robots.txt`), **then** they get a plain 404 that does not list Orion's URL patterns.

## L2: Employee search merged into main

**As** an admin or project manager, **I want** the employee search and filters on main, **so that** the version CI tests and Docker runs is the version we demo.

**Success**
- **Given** the merged code, **when** CI runs, **then** the employee search tests run and pass alongside the other 200+ tests.

## L3: Styles and scripts still load with debug off and in Docker

**As** a developer, **I want** CSS and JavaScript served when debug is off, **so that** turning debug off for security doesn't break the standup page or the theme.

**Success**
- **Given** `ORION_DEBUG` is not set, **when** I run the dev server or the Docker image and open any page, **then** `orion.css` and `theme.js` load with status 200.

**Failure**
- **Given** a static file that doesn't exist, **when** it is requested, **then** the response is a 404, not a server error.
