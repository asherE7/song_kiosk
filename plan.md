# Implementation Plan: Slide-Style Kiosk UI Transitions

## Goal

Add polished, kiosk-friendly slide transitions to the Song Kiosk's startup, main, sleep, modal, admin-pane, and song-grid experiences without disrupting touch interaction or existing startup and admin flows.

## Requirements

- Cover all requested areas: admin modal pane changes, modal opening and closing, startup/main/sleep screen changes, and song-grid updates.
- Choose visually consistent, kiosk-friendly motion defaults; no fixed direction or timing was requested.
- Keep interactions responsive and prevent overlapping transitions from leaving screens or controls in an incorrect state.
- Respect `prefers-reduced-motion`, including the existing reduced-motion styles in `index.html`.
- Preserve kiosk behavior, including the startup PIN gate, admin-session/idle locking, song loading, sleep/wake, and `startup.html` readiness checks and minimum splash duration.
- Keep controls and dialog accessibility correct while content is transitioning: hidden panes must not remain focusable or exposed as active dialog content.

## Approach

Implement transitions in the existing inline CSS and JavaScript rather than introducing a framework. The app in `index.html` is a single-page kiosk with panes switched by `display` changes, a `#modal` PIN/admin dialog, an inert `#kioskScreen` during startup, a `#sleepScreen` overlay, and a song grid rebuilt by `loadSongs()`. Add reusable transition handling for those existing state changes, with direction chosen to clarify navigation (for example, forward/back motion for admin panes and entering/exiting motion for overlays). Animate only meaningful grid changes, not repeated identical content. Treat the separate `startup.html` splash handoff carefully so its server polling and minimum display time remain intact.

## Implementation steps

1. Map existing UI states and entry/exit paths in `index.html` and `startup.html`, including startup PIN completion, modal cancellation/locking, admin-pane navigation, sleep/wake, and splash-to-kiosk navigation.
2. Add shared CSS transition states and a small JavaScript transition utility. Ensure transitions can be cancelled or superseded safely, and that display/visibility, `inert`, ARIA state, focus, and timers are updated consistently before and after motion.
3. Animate opening and closing the modal and moving between PIN, menu, volume, queue, and power panes. Preserve existing authentication, idle timeout, and admin-session behavior.
4. Animate startup-to-kiosk and kiosk-to-sleep/wake changes. If animating the separate splash-page handoff, start its exit only after readiness and the existing minimum splash duration are satisfied; do not change the local server check or its retry behavior.
5. Update song-grid rendering so newly loaded or changed songs receive a restrained slide-in treatment, while unchanged songs do not replay animations. Preserve button listeners, disabled states, and usable focus/scroll behavior when the grid changes.
6. Add reduced-motion handling that removes or minimizes slide movement and avoids waiting on transition-completion events when motion is disabled. Keep short-height and portrait/landscape kiosk layouts usable.
7. Review transition timing and direction on the actual kiosk-sized viewport and tune the defaults for clear feedback without delaying taps or startup.

## Validation

- Run the repository's existing tests with `python -m unittest discover -s tests`.
- In a browser/kiosk environment, exercise startup PIN success and failure, modal open/close, every admin-pane route, idle/session lock, sleep and wake, and splash-to-kiosk readiness.
- Verify song-grid initial load, failed-load retry, and any subsequent content change; confirm unchanged content is not repeatedly animated and buttons remain responsive.
- Check transitions at supported portrait and landscape sizes, including short viewports, and with `prefers-reduced-motion` enabled.
- Confirm no hidden pane can receive focus, dialog/screen accessibility state remains accurate, and transitions do not interfere with existing API or kiosk state updates.

## Open questions
