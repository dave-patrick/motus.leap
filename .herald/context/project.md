# motus.leap: project context

## Overview
Software project in motus.leap. See existing project documentation for its purpose.

## Existing guidance
- Read `AGENTS.md` for existing project guidance; follow directory-specific instructions where present.
- Read `CLAUDE.md` for existing project guidance; follow directory-specific instructions where present.
- Read `README.md` for existing project guidance; follow directory-specific instructions where present.

## Stack evidence
- `package.json` is present; use it to confirm dependencies and supported commands.
- `pyproject.toml` is present; use it to confirm dependencies and supported commands.
- `requirements.txt` is present; use it to confirm dependencies and supported commands.

## Conventions
- Both CSP modes allow framing only by the arnés Control Center origins (local port 9130, GB5 Tailscale HTTPS, and the private hosted Hub). CSP frame-ancestors replaces X-Frame-Options so nested cross-origin framing works.
- Embedded Google login opens a popup. The callback dashboard sends its token only to the motus.leap opener origin; the frame checks sender identity and validates the token before saving it in its own storage, supporting partitioned browser storage.
- Shared mobile shell rules live in `web/static/shared-shell.js`: compact branding, document scrolling, stacked responsive toolbars and in-flow footer. Queue-specific rules remain scoped to maintenance.
- `web/static/ui-polish.js` supplies dialog focus/Escape behavior and library/schedule controls while preserving original form values and action safeguards. Programmatic ID/cron assignments must dispatch change/input events to keep displayed and submitted values synchronized.
- Android branding uses the existing transparent symbol and Deltha lettering; preserve both and the official Google sign-in artwork.
- Watch Later to 1~Sort is an explicit confirmed background operation. Browser creation, live collection and removal stay on one worker thread; source removal follows confirmed target membership/addition, never precedes it. No shared snapshot is used for selecting source videos.
- Preserve existing project instructions, configuration, credentials, and application data.
- Use Graft for code context when available, following the global and project Graft guidance.
- Keep this context accurate as project architecture and conventions are established.
- Herald compiler output replaces vendor files. Preserve and merge existing guidance before compiling.

- Android 0.5.0 starts at Dashboard (stats, activity, quota, scan actions). The user-supplied unframed artwork is android/app/src/main/res/drawable-nodpi/brand_symbol.png.
- Render browser repair: Playwright 1.63.0 is pinned to installed Chromium binaries. PLAYWRIGHT_BROWSERS_PATH=/app/data/ms-playwright persists them; failed startup closes context and stops Playwright before fallback. Watch Later still requires an authenticated browser profile, separate from app OAuth.


- Public landing/help source is site/; GitHub Pages publishes it independently of app hosting. See documentation/PUBLISHING.md. Preserve app branding, screenshots and existing build/device limitations.

- The app publisher is Atomic 22 Industries. Keep publisher.json, package metadata and first-party app/site credits consistent; preserve existing licence and third-party attribution.

- Public landing pages use dark app-specific compositions with real approved brand assets; shared Atomic 22 navigation links to the blue Notes directory. Publish only site/ via GitHub Pages. Never serve or publish private workspace data.

- Maintenance fixes invalidate the whole-library get_videos decorator cache as well as playlist caches. Bulk misplaced fixes move to the suggested destination, save before source removal, reuse existing target membership on retry, and invalidate caches after partial mutations. Queue polling must not infer scan completion from pre-existing findings.

- misplaced_videos is the canonical list from a complete misplaced/cluster scan. Fresh full misplaced scans clear legacy move_from_x_to_y aliases; duplicate-only and scoped scans preserve other pending findings. Do not persist identical findings to both arrays: maintenance combines them.

- Queued read-only scans/syncs have a 15-minute overall deadline. A timeout fails the job, discards the Google client before subsequent jobs, and keeps the consumer running. Do not impose this cancellation deadline on mutation jobs. Google discovery's OAuth transport already defaults to a 60-second socket timeout; that does not bound a complete scan.

- YouTube can return empty playlistItems pages with nextPageToken still set (AI playlist reproduced this). Stop pagination on empty or repeated-token pages in sync, item lookup and bulk resolution. Keep earlier pages on later failures. Sync stats.total_videos counts actual retained records; expected_total_videos tracks metadata. Surface video_fetch_failures as partial sync warnings. Unavailable move destinations must leave videos/queue intact and bulk partial errors must be visible.

- Bulk maintenance eligibility must match the visible queue: 1~Sort staging videos ignore legacy Keep Here exclusions; settled category playlists retain their exemptions. Missing destinations are deferred as needs_destination, not failed moves. The sorting queue shows ready-to-move and needs-destination counts separately.
