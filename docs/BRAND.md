# MeshHound brand

Source: `assets/brand/meshhound-logo-sheet.png` (the original logo sheet). The web GUI, README, installer
banner and docs follow this style. When a new design choice comes up, match the logo first.

## Mark
- Beagle with an orange ear, orange signal waves, a dark green arc, mountains + house, mesh nodes.
- Wordmark: **Mesh** in dark navy + **Hound** in orange, set as one word.
- Tagline: **OFF-GRID MONITORING & ALERTS** (all caps, letter-spaced, muted grey).
- App icon: the hound on a dark green rounded square. Dark variant: the logo on the navy banner.
- App icon file: `assets/brand/icon-512.png` (transparent corners, no white rim). The web icons
  (`meshhound/web/static/icon-512.png`, `icon-192.png`, `favicon.png`) are scaled from it.

## Colour tokens (sampled from the logo sheet)
| Token | Hex | Use |
|---|---|---|
| `--mh-navy` | `#091A23` | "Mesh" text, body text on light, dark-mode page background |
| `--mh-navy-2` | `#0C1F28` | Banner / header bar, dark-mode cards |
| `--mh-green` | `#163A2C` | Icon background, nav/sidebar, primary buttons |
| `--mh-orange` | `#E78B4B` | "Hound", links, highlights, focus rings |
| `--mh-orange-deep` | `#D85A0A` | Signal waves; hover/pressed state of orange |
| `--mh-signal` | `#FDAD01` | Bolt yellow: "warning"/degraded, power/battery |
| `--mh-mist` | `#BDC2C6` | Tagline grey, muted text, borders on dark |
| `--mh-paper` | `#FAF9F9` | Light-mode page background |

Status colours (kept distinct from the brand orange so "down" never looks like decoration):
up `#2E9E5B`, degraded `--mh-signal`, down `#D93B3B`, unknown `--mh-mist`.

## UI guidance
- Header: navy-2 bar, logo + wordmark left; orange only for the active item and alerts.
- Default to the dark theme (navy/green) for the phone GUI; offer light (paper) too.
- Rounded corners like the app icon (~12-16 px on cards, full pill on buttons).
- Motif: thin node-and-link lines (mesh) as dividers / empty states; signal waves for "sending".
- Type: a friendly geometric sans with heavy weight for headings (system stack first:
  `Inter, "Segoe UI", Roboto, system-ui, sans-serif`); no web-font download needed offline.
- Contrast: check orange text on paper (use `--mh-orange-deep` for small text on light backgrounds).
