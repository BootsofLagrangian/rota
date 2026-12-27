# ROTA Visual Design Philosophy & Semantic System

`rota` is designed to sit open for hours beside active terminal sessions (`tmux`, SSH, split panes) without visual fatigue while delivering sub-second pre-attentive recognition across both **Board** (live operational headroom) and **Pulse** (retrospective value & burn rhythm).

## 1. Core Principles

1. **Two-Level Family Chromatics (One Hue Per Family, Stepped by Tier)**
   - Chromatic identity is allocated once at the provider family level:
     - **Claude**: Terracotta / Copper (`#e0825a`)
     - **Codex**: Viridian / Teal (`#4fd1b5`)
     - **Antigravity**: Celestial Cobalt (`#7fb3ff`)
   - Plan badges (`Edu`, `Pro`, `Max`, `Ultra`, `Ultra-`) use **lightness/saturation steps of their own provider's hue** (`BADGE_<FAMILY>_LITE` vs `BADGE_<FAMILY>_HIGH`) rather than dead monochrome grey pills or cross-cutting rainbow colors.
   - Antigravity logins without a subscription step outside the paid scale: `Starter` is a faded slate (`BADGE_AGY_STARTER`), `Special` (quota granted by Google) a violet (`BADGE_AGY_SPECIAL`).
   - Only outlier `$500/month` (`Pro+`) receives the cross-family **Antique Crown Gold** (`BADGE_APEX = "bold #fff0ad on #9e7316"`).

2. **Orthogonal Identity vs. Status Channels + Color-Vision Deficiency (CVD) Redundancy**
   - Provider hues never encode quota health, preventing warm provider frames (`Claude`) from mimicking `70%+` caution states.
   - Quota bars combine **CVD-safe S-cone chromatic separation** (Viénot Deuteranopia/Protanopia verified) with **redundant box-drawing/block glyph textures**:
     - `< 70%` (Nominal): Cool Seafoam-Teal (`#2eb8ac`, `8-bit 37`) + single rail `━`
     - `70–89%` (Caution): Bright Gold-Amber (`#f5be41`, `8-bit 215`) + double rail `═` + bold `%`
     - `≥ 90%` (Critical): Signal Vermilion-Coral (`#ff5964`, `8-bit 203`) + dense stipple `▓` + bold underlined `%` (`!` at `95%`, `x` at `100%`)

3. **Dual 24-Bit Truecolor & `tmux-256color` (`EIGHT_BIT`) Calibration**
   - Every pill background, split-bar dim segment (`FAMILY_DIM`), and alert tag (`ALERT_*`) is verified against Rich's 8-bit downgrader so no surface ever collapses into `PANEL` (`#10141b` -> `idx 16`) or snaps to an unintended primary hue.

4. **Unified `Pulse` Telemetry Grammar & Zero-Jank Rendering**
   - `PulsePanel` ties top models back to their provider family via colored `●` markers, separates new tokens (`━`) from cache reads (`╍`) using 256-color-safe family tints, renders the 24-hour rhythm on a 3-step sequential thermal ramp (`#5f78a8` -> `#2eb8ac` -> `#f5be41`) with a live `▲` current-hour cursor, and shares semantic alert pills (` SLOW DOWN `, ` BLACKOUT `, ` PRE-WARM `, ` CACHE COLD `) with `#top`; their levels, wording and colors follow the alert conventions in `docs/maintenance.md` §6.
   - `RunningPanel` holds only what the cards and Pulse cannot show: the sessions themselves and who started whom. A fact about one account goes to its card or its details dialog, never to a pane that repeats the selected card.
   - Rest and movement are painted in one place, from the state of that moment, and a frame repaints only the rows that changed; the clock stands still when nothing moves or the graph is out of sight. Measure a change with the graph on screen: a window too small to show it costs nothing and proves nothing.
   - Card rendering memoizes per `(CardData, peers, width, density, 15s bucket)` and precomputes full-window `CardData` off the main UI event loop so mouse movement and split-pane `tmux` redraws incur near-zero CPU.
