# Spotify Desktop Widget

A small always-on-top widget for Windows showing your currently playing Spotify
track, with play/pause, next/previous, and volume control. Requires **Spotify
Premium** (the Web API can't remote-control playback on Free accounts).

This version uses Spotify's PKCE login flow, so there's no setup step and no
credentials to paste in — the app's identity is already baked in. You just
run it and log in with your own Spotify account.

## 1. Install Python dependencies

You need Python 3.9+ installed. Open a terminal (Command Prompt/PowerShell)
in this folder and run:

```
pip install -r requirements.txt
```

## 2. Run it

```
python Spotify.py
```

The first time you run it, your default web browser opens to Spotify's own
login page — this is normal, it's how the widget gets permission to control
playback. You log in there exactly as you would on spotify.com; the widget
itself never sees your password, only the authorization it's granted at the
end. Once you approve, the browser tab redirects back and the widget opens
automatically.

After that first login, the session is cached (in a `SpotifyWidget` folder
under your Windows user profile, not this folder) and every future launch
goes straight to the widget - no login step, no browser popup.

The widget appears in the top-right corner of your screen (it remembers
where you leave it, and whether it was in full or pill mode). Click and
drag anywhere on it to move it. The ✕ now hides it to the system tray —
use the tray icon (or right-click → Quit) to exit fully.

## Controls

- Hover: play/pause, next/previous, like (heart), search,
  minimize-to-pill, hide-to-tray.
- Pill mode rests as a small circle showing just the album art; hover it
  and it pops out into the full pill with its controls, then shrinks
  back when the mouse leaves.
- Scroll wheel over the widget: volume. Shift+scroll: skip tracks.
- Right-click: full menu — like, shuffle, repeat mode, up-next peek,
  device picker, open in Spotify, widget size (Small/Medium/Large),
  run-at-startup toggle, log out, quit.
- Tray icon: click to show/hide the widget; right-click for playback
  controls, startup toggle, log out, and quit.
- In search results, right-click a track to add it to the queue instead
  of playing it immediately.

## Notes

- The Spotify **desktop app (or web player) needs to be open** with an active
  device for playback commands to work — the widget controls whatever
  device Spotify considers "active," it doesn't play audio itself.
- The widget polls Spotify only as often as it needs to, to stay well
  under the API rate limit: not at all while hidden to the tray, every
  2 seconds while your pointer is on it, every 5 seconds while playing
  (plus one poll timed to each track's end), and every 20 seconds while
  paused. Hover the widget any time and it refreshes immediately.
  The POLL_* values at the top of Spotify.py are the dials if you want
  it snappier or lighter.
- If Spotify ever rate-limits the app, the widget shows "Rate limited"
  and waits exactly as long as Spotify's Retry-After header asks before
  trying again.
- "Run at startup" (right-click or tray menu) handles Windows startup for
  you — no manual shortcut needed.
- Only one instance runs at a time; launching it again just does nothing.
- If you upgraded from an older build: the widget now also asks for
  library permissions (for the like button), so Spotify will show the
  login/consent page once more on first launch after upgrading.

## Known limitation: who can currently log in

The underlying Spotify app is still in **Development Mode**, which caps it
at 25 Spotify accounts, explicitly allow-listed by email in the Spotify
Developer Dashboard under the app's **User Management** settings. Anyone not
on that list will get an access-denied error when they try to log in, even
though no credentials are needed on their end.

To open this up to any Spotify user without allow-listing them individually,
the app needs **Extended Quota Mode**, which requires submitting it for
Spotify's app review. That's a separate step to do later — not required for
personal use or a small group of allow-listed testers.

## Troubleshooting

- **"INVALID_CLIENT: Invalid redirect URI"** — this shouldn't happen since
  the redirect URI is baked in, but if it does, it means the app's
  registered Redirect URI was changed in the Spotify dashboard.
- **Access denied / not on the allow list** — see "Known limitation" above;
  ask the app owner to add your Spotify account email in the dashboard.
- **Nothing happens when I click play/pause** — make sure Spotify is open
  somewhere (desktop app, phone, or web player) so there's an active device.
- **Album art not loading** — check your internet connection; it fetches
  images directly from Spotify's CDN.
