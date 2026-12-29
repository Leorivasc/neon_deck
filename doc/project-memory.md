# Project Memory

This file captures the working memory for future sessions. Keep it short, factual, and updated when the project direction changes.

## Identity

- App name: **Neonsonic**, for the web player and the optional server. The web player is shown as **Neonsonic Deck**. In code: `neonsonic`.
- **Neon Deck** is only the name of the p5.js interface framework (panels, layout, themes, controls), which other projects will use. Do not use it for the application or the server. The repository is still called `neon_deck`, and the framework has not been separated from the application code.
- Type: browser-only Subsonic-compatible music player.
- Runtime: static `index.html` app. It loads `lib/p5.js`, `lib/p5.sound.js`, and the app-owned bundle `dist/app.bundle.min.js`. It has an optional PWA layer for installable use.
- Bundle: `dist/build-bundle.sh` concatenates app-owned scripts in the original classic-script order into `dist/app.bundle.js`, then minifies with `terser` into `dist/app.bundle.min.js`.
- Build tooling: `terser` is installed under `dist/.tools/` with npm. That directory is local tooling, not runtime app data, and can be regenerated with `npm install --prefix dist/.tools terser`.
- Main libraries: p5.js and p5.sound.
- Documentation language: English.
- Code comments: English.

## Current Architecture

- `lib/sketch.js` should stay as the p5 lifecycle, orchestration, and main loop layer.
- `lib/layoutmanager.js` owns panel defaults, panel drag/resize, layout ownership, layout hit testing, and layout persistence helpers.
- `LayoutManager` filters drawable/interactive panels by asking the panel-bound component whether it is inactive.
- `LayoutManager.getDefaultPanels()` is the single source for default panel geometry. Add new default panels there.
- `lib/playercontrol.js` owns the transport panel controls: PREV, PLAY, PAUSE, STOP, NEXT.
- `lib/userappcontrol.js` owns USER CONTROL actions: theme cycling, Move Panels, Move Elements, fullscreen, and logout.
- `lib/audioeffects.js` owns p5.sound routing and audio effects: volume, balance, rate, EQ, reverb, and output analysis routing.
- `lib/subsonic.js` owns Subsonic REST calls and authenticated URL generation.
- `lib/theme.js` owns all theme-specific values, including colors, optional `panelFrame`, CSS shell shadow, and transport PNG filters.
- `index.html` must not define theme color values; it should only consume CSS variables that `lib/theme.js` applies on load. In the current test path it loads `dist/app.bundle.min.js` instead of each app-owned `lib/*.js` file individually.
- `manifest.webmanifest` and `sw.js` provide the PWA layer. The service worker must cache only local app-shell files and must not cache Subsonic streams, REST responses, cover art, or credentials.
- `doc/architecture.md` is the main architecture document and owns the Mermaid diagrams inline with the related explanations.
- `lib/textlistbox.js` is a reusable p5 fixed-row text/list primitive for future text panels, command-style tools, and logs.
- `lib/telemetrylog.js` owns the shared DATA FEED event buffer, timestamps, throttling, and dedupe.
- `lib/telemetrypanel.js` renders the DATA FEED panel through `TextListBox`.
- Visual modules own their own rendering logic, sizing rules, and minimum dimensions:
  - `lib/spectrum.js`
  - `lib/waveform.js`
  - `lib/vumeters.js`
  - `lib/vectorscope.js`
  - `lib/progressbar.js`

## Library Server

- `server/` is an optional Python server; `doc/db_engine.md` holds its design and phase status. All five phases are implemented and the server is in use on openSUSE 16. `doc/migration.md` is the guide for replacing Subsonic. Keep installation generic: no setting may assume one person's domain, paths, or distribution.
- The deck must keep working with any Subsonic-compatible server. No deck feature may require `server/`.

## Login

- `SubsonicClient.login()` retries with the server's API version after error 30; `config.apiVersion` stores the result. It returns `accepted`, `rejected`, or `unavailable`; only `rejected` (error codes 40 to 44) may clear the saved login, queue, and layout.
- The login form suggests the page's own origin only when it answers as a Subsonic server.

## Layout Behavior

- `Move Panels` lets panels move or resize.
- When a panel moves, elements owned by that panel move with it.
- `Move Elements` lets individual controls move between panels.
- If `Move Elements` is off, overlapping panels must not steal controls from each other.
- Turning both layout switches off locks normal use and saves the layout and ownership into `localStorage`.
- The canvas now uses the visible viewport size and avoids page scroll; panel defaults may still need tablet-specific refinement.
- Desktop and tablet are the current responsive targets. A 10-inch tablet works well with viewport sizing, no page scroll, `Skinny` ON, and filters OFF.
- Smartphone support is deferred and should likely be a separate view-based interface rather than a compressed full deck.
- Default panel/control coordinates were last synchronized from the supplied `getFullLayout()` dump that includes DATA FEED and USER CONTROL at the left edge.
- Spectrum, waveform, VU meters, POSITION/progress bar, PHASE, BROWSER, QUEUE, RADIO, and DATA FEED are panel-bound and should fit their panel after resizing.
- PHASE is panel-bound and resizable; keep its default position away from the bottom edge so it has room to grow.
- BROWSER, QUEUE, RADIO, and DATA FEED consume mouse wheel input while hovered; sliders keep their own wheel behavior while hovered.
- The canvas shell border needs 2px of reserved size in `resizeCanvasToAvailableSpace()` so the right border remains visible.

## Playback And Audio

- Transport buttons should prevent repeated PLAY from stacking multiple playback instances. PLAY should act only from stopped or paused state.
- Random play belongs to `PlayList`: it changes next/previous pointer selection without reordering the visible queue. The switch lives in TRANSPORT.
- File browser click behavior: normal song click replaces/starts playback and normal folder click navigates. Shift+Click or browser `+` add mode appends songs, or recursively appends complete folders, to QUEUE without interrupting playback. Folder rows are prefixed with `🗀`; song rows are prefixed with `♪`.
- Queue click behavior: normal click plays from that queue index; toolbar `X` clears the queue; Shift+Click or queue toolbar `-` remove mode removes clicked items without stopping the active audio buffer.
- Queue viewport behavior: clearing the queue resets its scroll position to page 0, and draw-time clamping prevents stale offsets after removals or large list changes.
- Queue persistence: `PlayList` emits compact queue snapshots and `sketch.js` stores them in `subsonicPlayerConfig.queueState` with version/server/user guards. Stored data is metadata-only and excludes audio buffers, stream URLs, cover pixels, runtime playback state, and DATA FEED history. Restore never autoplays.
- Visualizers expose `setInactive()` / `isInactive()`. When inactive, their `draw()` returns immediately; `VectorScope` also disconnects its analyser nodes.
- The `Skinny` switch lives in TRANSPORT. ON stores `skinnyMode: true`, hides/inactivates SPECTRUM, WAVEFORM, VU METERS, and PHASE, and skips their draw calls for low-power devices.
- `##SKINNY MODE` comments mark the code paths that own low-power behavior: switch state, draw skipping, module-level inactive handling, analyzer disconnection, and LayoutManager panel filtering.
- VU meters should analyze the final output signal, after EQ, reverb, volume, and balance.
- VU meters differ from the other visualizers because they use `p5.Amplitude`, which creates an AudioWorklet connected to p5.sound's output meter. Spectrum, waveform, and vector scope are treated more like analyzer/readout panels. This is why `VUMeters.recycleAudioNodes()` is part of the periodic Firefox GraphRunner maintenance patch.
- Vector scope should tap `p5.soundOut.input` so the PHASE panel reflects the final stereo output bus without rerouting audio.
- Spectrum bars should fill the available panel width rather than staying narrow with large gaps.
- DATA FEED presents telemetry as an upward-scrolling p5 text list. `SYSTEM` events render full date/time; other sources render time only.
- DATA FEED uses `TextListBox` autoscroll. User wheel/scrollbar interaction pins the view to history; returning to the bottom resumes autoscroll.
- Telemetry metrics should be exposed as data methods such as `getTelemetry()` on analyzer modules, then sampled/formatted centrally from `sketch.js` to avoid coupling visualizers to log text.
- Balance and Speed sliders emit explicit DATA FEED entries (`Balance :: ...` and `Speed :: ...`) instead of being hidden inside the volume snapshot. Slider release emits immediately; wheel changes use a short throttle so they feel responsive without flooding DATA FEED.
- Long-running playback disposes replaced `p5.SoundFile` objects before loading the next decoded buffer and clears audio routing while the new track is loading. Recreated `p5.Reverb` instances are disposed during routing rebuilds.
- Firefox can retain large decoded `AudioBuffer` allocations if old `p5.SoundFile` objects keep internal buffer/source references after `dispose()`. `Player.releaseSoundFileReferences()` aggressively nulls discarded buffers, source nodes, AudioWorklet tracking nodes, callbacks, and cues after each track handoff.
- Firefox `GraphRunner` can keep burning CPU while playback is paused/stopped if the shared p5.sound `AudioContext` remains running. `Player.suspendAudioContextWhenIdle()` now suspends it after idle pause/stop, and `resumeAudioContextForPlayback()` wakes it before playback. `AudioEffects` also creates `p5.Reverb` lazily only when filters are enabled.
- `Player.performMaintenance()` runs after every 50 completed playbacks before loading the next track. It inserts a 1s maintenance gap, detaches/disposes the ended `p5.SoundFile`, briefly suspends the shared AudioContext, logs a `SYSTEM` DATA FEED event, rebuilds `AudioEffects`, and asks VU meters to replace their `p5.Amplitude` worklet. Code comments use `PERF PATCH [audio-runtime-periodic-maintenance]`.
- Repeated rapid seeks through POSITION can create temporary Firefox/WebAudio memory pressure because p5.sound `jump()` stops/plays and creates fresh source/counter buffers. It usually releases after idle time, but future hardening should rate-limit/debounce seek requests in a centralized player method.
- `window.getRuntimeDiagnostics()` reports soundArray length, queue length, telemetry size, cover cache size, current decoded buffer MB, audio context state, maintenance counters, filters, and Skinny mode for long-session memory checks.
- Long-running in-memory histories must stay bounded: `TelemetryLog` caps entries and throttle/dedupe keys, `PlayList` caps random-play history, and `PlayingInfo` keeps only a small cover-art cache.
- Firefox performance profiles are local diagnostic artifacts. `.gitignore` ignores files matching `Firefox * profile.json`.
- Themes currently available: `CYBER`, `ICECREAM`, `FALLOUT`, `SUBMARINE`, `MATRIX`, and `VOLCANO`.
- `SUBMARINE` is the default theme through `DEFAULT_THEME_NAME` in `lib/theme.js`; saved user themes still override it.
- `SUBMARINE` uses `panelFrame` for yellow panel frames while keeping panel contents blue and component/signal colors green.
- Transport icon filters belong to each theme in `lib/theme.js` as `transportIconFilter`; `PlayerControl` only consumes `UI.transportIconFilter`.
- Cyber transport icon filter currently uses a bright saturated look:

```css
invert(0%) sepia(91%) saturate(4000%) hue-rotate(135deg) brightness(300%) contrast(105%)
```

- Fallout transport icon filter currently uses:

```css
sepia(0%) saturate(1400%) hue-rotate(408deg) brightness(500%) contrast(106%)
```

- Submarine transport icon filter currently uses:

```css
sepia(0%) saturate(1800%) hue-rotate(250deg) brightness(230%) contrast(108%)
```

- Matrix transport icon filter currently uses:

```css
sepia(100%) saturate(1800%) hue-rotate(62deg) brightness(190%) contrast(112%)
```

- Volcano transport icon filter currently uses:

```css
sepia(100%) saturate(2800%) hue-rotate(2deg) brightness(220%) contrast(110%)
```

## Radio Mode

- `lib/radio.js`, `lib/radiolist.js`, and `lib/radiostream.js` own internet radio; stations come from `getInternetRadioStations`.
- Pause is intentionally a no-op on radio because the broadcast is live.
- Keep server playback starting through `Player.playSongById()` so radio mode is left correctly.
- Not implemented: `.pls`/`.m3u` resolution, ICY or Shoutcast now-playing titles, automatic reconnect.
- Titles come only from Icecast `status-json.xsl` (`lib/radiometadata.js`). Some servers answer that path with endless audio, so keep the content-type check and timeout.
- For stations relayed by the optional server (`/radio/<id>/live` with `sig`), the status page is next to the stream and needs the same query. Do not request it at the root.

## Parked Features

- Lyrics are intentionally disabled and commented out.
- Do not delete lyrics code yet.
- The old external lyrics API path is not available, so no active runtime path should call `getLyrics()` or reserve UI space for lyrics.
- If lyrics are restored later, render external text safely with `textContent` or equivalent escaping, not raw `.html()`.

## Security Notes

- Passwords are only used to generate the Subsonic token and salt.
- Stored auth fields are `server`, `user`, `token`, `salt`, and `apiVersion` under `localStorage` key `subsonicPlayerConfig`.
- Logout clears auth plus saved `layout` and `layoutOwners`; theme and other non-layout preferences are kept.
- Stored token credentials are readable by anyone with the same browser profile, so this app should be used from a trusted local copy and preferably with HTTPS for remote servers.
- `SubsonicClient` should build authenticated URLs through `buildAuthenticatedUrl()` so query values are encoded with `URLSearchParams`.
- Avoid inserting variable text through `innerHTML`; prefer `textContent` or DOM node creation.

## Known Follow-Ups

- Panel abstraction can wait until panels become more dynamic. For now, `LayoutManager` plus module-owned layout metadata is enough.
- `FileBrowser` still mixes browsing, playlist mutation, and playback orchestration. It may be worth extracting later, but it is not urgent.
- A possible future upgrade is an audio wrapper/interface that mimics only the p5.sound methods the app actually uses. Start with a `P5AudioTrack`/`P5AudioEngine` adapter around current p5.sound behavior, then later swap the implementation for native Web Audio without rewriting the deck UI. This is not urgent while current performance is acceptable for normal sessions.
- Review old or legacy helper functions periodically and remove only when usage is clearly absent.
