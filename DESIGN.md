# DESIGN.md — Voenmeh Wrapped 2026 Poster

Single-file design system for the `1080×1350` editorial poster (`templates/wrapped_template.html`), aligned with SGX +VIBE rules (`frontend-designer`, `cover-designer`, `cover-designer-slides`, `tester`).

## Surface & Composition

- **Format:** `1080×1350` (`4:5`), rendered offline via Playwright Chromium under CSP `default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src 'self' file: data:; script-src 'unsafe-inline';`.
- **Two-Act Layout:**
  - **Act 1 (`520px`):** Theme artwork stage with a directional soft gradient strictly behind the left typography (`group`, `year` / anti-MAX tag, archetype headline, hero lesson count). The right side and horizon of the artwork remain unobstructed. On `standard`, the lower edge feathers smoothly from Voenmeh orange into the `#111014` obsidian sheet.
  - **Act 2 (`830px`):** Solid matte editorial sheet carrying one Russian lead sentence, 3 scannable pillars, an asymmetric editorial split (`1.12fr 0.88fr`: stacked `Главный предмет` + `Главный преподаватель` left, one flat matte `Ритм недели` tonal plate with 6 architectural weekday bars and DNA composition line right), and a quiet 2-row footer (`session + social`, `university + @bstu_timetable_bot`).

## Semantic Color Tokens

Each theme overrides these semantic roles (verified WCAG AA: body/secondary `>= 4.5:1` on both `--sheet-bg` and `--surface-elevated`):

- `--sheet-bg` — solid Act 2 background surface (`standard`: `#111014` warm obsidian).
- `--surface-elevated` — single flat matte tonal plate for `Ритм недели` (`standard`: `#1b1920`, zero blur, zero shadow, zero borders).
- `--ink` — primary text color on Act 2.
- `--ink-muted` — secondary labels and metadata on Act 2 (tinted from the theme hue).
- `--line` — crisp hairline divider separating Act 2 bands and free-day baseline dashes.
- `--bar-idle` — muted weekday bar fill for non-peak active days.
- `--hero-ink` — primary headline ink on Act 1 (plus `--hero-muted` and `--hero-accent`).
- `--accent` — single brand accent per theme (`standard`: `#ff6b35`).

### Accent Budget (Max 3 Hits — Lera Rule)

The accent color appears in **exactly three places** per poster:
1. `.hero-stat` (`{{ stats.total_lessons }} {{ stats.total_lessons_word }}`) in Act 1.
2. `.pillar-value.is-accent` (first pillar only) in Act 2.
3. `.r-bar.is-peak` (peak weekday bar(s) in `Ритм недели`).

Everything else stays in `--ink` / `--ink-muted` / `--hero-ink` / `--bar-idle`.

## Typography

- **Single Cyrillic Font:** `Onest` (`assets/fonts/Onest-Variable.ttf`, SIL Open Font License 1.1, variable weights `100–900`).
- **CJK Fallback:** Chinese (`lang == 'zh'`) prepends `font_family_body` (`Noto Sans CJK SC`) before `'Onest'`.
- **Strict 5-Size Scale (no other `font-size` values permitted):**
  - `--text-display`: `92px` (weight `800`, tracking `-0.035em`, line-height `0.98`) — archetype title & hero count.
  - `--text-h1`: `44px` (weight `800`, tracking `-0.025em`, line-height `1.08`, `tabular-nums`) — group code & pillar values.
  - `--text-h2`: `30px` (weight `500` lead / `700` anchors, tracking `-0.015em`, line-height `1.32–1.36`) — lead sentence, top subject & teacher.
  - `--text-body`: `22px` (weight `500`, line-height `1.40`) — top-right meta, pillar details, anchor counts, footer row 1.
  - `--text-caption`: `18px` (weight `500`/`700` peak day, line-height `1.35`) — field labels, weekday chart header/days/DNA, footer credits.

## Spacing Scale (8px Grid)

Only multiples of `8px`: `8`, `16`, `24`, `32`, `40`, `48`, `56`, `64`.

## Forbidden List

| Forbidden | Why |
| --- | --- |
| Tracked ALL-CAPS eyebrow labels (`text-transform: uppercase`) | Primary AI-slop tell |
| Middot / bullet separators (`·`, `•`) in meta strings | Second primary AI-slop tell |
| Glassmorphism / `backdrop-filter: blur(...)` on cards | Decorative blur over solid content kills clarity |
| More than 1 accent color or flooding >3 elements with accent | Destroys focal hierarchy |
| More than 5 font sizes or mixing unrelated Latin/Cyrillic fonts | Breaks editorial cohesion |
| Inline SVG ornaments, orbital rings, custom icons, emoji | Clutter and inconsistent stroke weights |
| Floating numbers over bars, gridlines, colored legend dots, progress bars, rounded pill badges, left-border stripes | SaaS telemetry dashboard cliché |
| Heavy dark scrim smothering scenic theme artwork | Hides the user's chosen bot theme |
