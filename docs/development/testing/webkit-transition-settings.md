# WebKit preview — saved transition styles and timings

Issue #94, development Pi only. This checks saved Settings against the ephemeral WebKit renderer. The accepted forced Cover preview is a separate comparison. Native Plexamp cross-window transitions are a later integration gate.

## Current round and results

**Round 1 uses page 2000ms and drawer open/close 1000ms for all nine styles.** The drawer value is its opening/closing animation, not its inactivity timeout. Faster timings follow only after this round passes.

[Results CSV](webkit-transition-results.csv) is the maintained attempt log: one row per style/attempt, with timings, Settings/API evidence, visual result, next action and attachment names. Preserve failed attempts when appending retests. Blank measurements mean no result, not zero or PASS. Earlier preview acceptance is separate from this standardized round.

**Three of nine styles have passed. Retest Vertical lift (VL-002).** [Grow and fade](test-catalogue.md#18-november-2026--grow-and-fade-passes-round-1), [Crossfade](test-catalogue.md#22-december-2026--crossfade-passes-round-1) and [Horizontal slide](test-catalogue.md#22-december-2026--horizontal-slide-passes-round-1) passed on both inputs. [VL-001](test-catalogue.md#22-december-2026--vertical-lift-and-settings-cog-retest) showed both the old-page flash and the line through the News menu. A separate Settings visit showed a crossed box in the heading.

## Start the Settings-driven preview

Close any older preview with Escape. Keep **Vertical lift**, **page transition 2000ms** and **navigation transition 1000ms** under **Settings → Display → Motion** in the normal ACP window. The command below restarts the dashboard service once to load the changed templates for VL-002. Let Clock finish appearing before pressing F2.

```bash
cd ~/A-Clockwork-Plex &&
git pull --ff-only &&
git rev-parse --short=8 HEAD &&
sudo systemctl restart a-clockwork-plex.service &&
curl -fsSI --retry 10 --retry-connrefused --retry-delay 1 http://127.0.0.1:8088/clock >/dev/null &&
env -u WEBKIT_DISABLE_DMABUF_RENDERER \
  WEBKIT_DMABUF_RENDERER_FORCE_SHM=1 \
  /usr/bin/python3 scripts/try-webkit-gtk-shell.py \
  --show --page clock \
  --surface-transition-trial \
  --surface-transition-mode configured \
  --rain-width-trial --weather-flick-trial \
  --seconds 300 --width 853 --height 480 --fullscreen
```

The configured profile reads the saved style and both timings. It enables F11 navigation, F10 for Spatial routes, covered content preparation and News copies for Cover Reveal. Grow and fade, Crossfade, Horizontal slide and Vertical lift update two full-size page copies on each animation frame. Grow and fade scales and moves them. Crossfade changes only their opacity. Horizontal slide moves them sideways and Vertical lift moves them up while blending. The outgoing copy is hidden before the live destination paints underneath the opaque incoming copy.

Leave F6/F7/F10/F11 untouched during this matrix so the accepted comparison settings stay consistent.

F8 fetches the saved settings and resets the route counters for the new document. A fresh launch also reads the saved settings. Each session lasts up to 300s. Escape exits.

## Style matrix

For each style, run **F2 → F3 → F1** from Clock, then **drawer Weather → News → Home**. Let each transition finish and watch for one further second. Record the selected style, page motion, any flash or stutter, News card alignment, selected navigation button and final pill. Pause the round if a style fails.

| Settings label | Effective style | Expected distinction |
| --- | --- | --- |
| Grow and fade | `grow-fade` | Small page grow/fade |
| Crossfade | `crossfade` | Opacity change |
| Horizontal slide | `horizontal-slide` | Small horizontal slide/fade |
| Vertical lift | `vertical-lift` | Vertical lift/fade |
| Cover reveal | `cover-reveal` | Direct wipe to target; News uses accepted DOM copies |
| Zoom | `zoom` | Larger scale/fade |
| Blur dissolve | `blur-dissolve` | Blur/fade |
| Spatial row (prototype) | `spatial-row` | Clock↔News traverses Weather; configured duration covers the whole movement |
| Instant | `none` | No timed page animation; a stored page duration does not enable one |

**VL-002 checks.** The outgoing page fades as it moves up by 4% of the screen height. The next page fades in from 5% below its resting position. News returns directly to Clock. On both News entries watch the BBC logo, category buttons and story cards. A scrollbar at the right edge of the menu is expected. Look for a line through the menu or a brief return of the previous page after any of the six lifts. Check the drawer selection and final pill.

After the final Home route, check for `configuredSettings.matches` set to true, style `vertical-lift`, CSS timings of 2000ms/1000ms and a 1s drawer/handle. Expect `changed`, `settled` and `pageCopiesApplied` to reach 6, with zero failures and zero native transitions. Check for `frame-transform`, phase `released`, no attached copies or guards and a fully opaque destination at zero offset.

**Separate cog check.** After the drawer closes on Clock, reopen it and choose Settings. The heading at the top left should show a cog in the text colour matching the shape on the drawer button. Check it during the lift and after the drawer closes. Expect a seventh settled route and seven page-copy transitions. Keep this visit separate from the six routes in the results CSV. Save the recording and command output, then exit with Escape.

For later normal day-renderer tests: the remaining ordinary styles use **6 native transitions**, Cover **4 native + 2 News copy reveals**, Spatial **6 frame-strip movements**, Instant **no native/copy/strip animation**. No retained guard/mask/strip at rest. Record `astronomyNightActive` and actual renderer: the existing Astronomy Red live-DOM path can legitimately replace native capture. Native promise failures, incomplete content waits, incorrect style/duration, visual artifacts or missing route completion are not passes.

## Timing checks

**Deferred until all nine styles pass Round 1 at 2000/1000ms.** Then use Crossfade and Cover Reveal to compare page **300ms → 1200ms** while keeping navigation **1000ms**. Hold page **2000ms** when comparing navigation **100ms → 800ms**. Repeat one Spatial Clock→News movement at a short/long page duration to check the whole multi-page movement. Finish with page **0ms / navigation 0ms**, verifying no timed movement; restore the preferred Settings afterwards.

Page and drawer timing must vary independently. Total request time includes preparation, network, layout and capture overhead; it need not equal animation duration. Slow scheduling or a nominal 120fps recording does not prove display FPS. Do not lengthen settled content waits to hide a renderer issue.

## Read the output

- `configuredSettings.source:'server-template'`, `raw`, normalized `saved`, and **`matches:true`** verify the effective preference choice/page/nav values against that document's saved settings. A local override must report a mismatch.
- `cssPageDuration` / `cssNavigationDuration` expose the actual root CSS timing variables; `navChrome` includes computed drawer/handle transition durations. Page values normalize in 50ms steps, navigation in 20ms steps, retaining zero.
- `nativeTransitions.lastPresentation` reports the style/requested duration/CSS value at capture and samples available `acp-in-*` / `acp-out-*` animation timings once at native readiness. `not-exposed` / `unavailable` explicitly means no effect-level timing evidence, not a fabricated success. `coverReveal` remains a compatibility alias for these native counters in configured mode.
- `newsLiveCover.durationMs` and `frameStripLast.durationMs` report the copy/Spatial renderer's actual configured animation budget. `prefersReducedMotion` records the system preference; note any legitimate reduced-motion override.
- `pageCopies` reports the route, renderer, phase, preparation time, duration budget and frame timings for each copy animation. **Grow and fade**, **Horizontal slide** and **Vertical lift** use `frame-transform`. Crossfade uses `frame-opacity`. Samples record computed opacity and transform at the start, near the middle when a callback is available, and at the end. Zero duration or reduced motion produces just a final sample. The incoming copy ends at opacity 1 and the outgoing copy at 0. `pageCopiesApplied` counts uses and `pageCopyCount` counts copies still attached.
- The CSV records whether the old page returned, the fewest frame callbacks, the longest callback gap and the longest frame loop. These three frame statistics use only routes with final frame timings. The last column gives the number of such routes. A route can settle between log samples. Its in-progress values belong in the per-route notes.
- F8 is an intentional document boundary. Ordinary F1–F5/drawer changes must remain same-document. Check completion/errors and video per style, rather than adding counters across F8 resets.

Keep command output and a recording with the chosen styles/timings identified. Passing lifecycle tests does not close this Pi visual/timing gate or overall resource acceptance.
