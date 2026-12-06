# Screensaver Art

A [Decky Loader](https://decky.xyz) plugin that makes Steam's screensaver worth looking at.

Steam's Game Mode / Big Picture screensaver shows the banner ("hero") art of your
20 most recently played games. Screensaver Art replaces that art with **official
in-game screenshots from each game's Steam store page**, optionally **AI-upscaled
to your screen's resolution**, and reshuffles them on a schedule, so the
screensaver shows something new every time.

## Features

- **Shuffle now** or automatically every 3, 6, 12 or 24 hours
- **Newly played games** get a picture within 30 minutes
- **AI upscaling** (Real-ESRGAN) of the 1080p store screenshots to 1440p or 4K,
  picked automatically from your screen. 1080p screens and the Steam Deck's own
  display need no upscaling, and nothing extra is downloaded for them.
- **Per-game control:** see each game's current picture, press it for a new one,
  or switch on "Keep my own art" to leave a game alone
- **Show my screenshots:** mix your own Steam screenshots into the screensaver
- **Restore original art:** puts every game's original banner back, including
  custom art you had set yourself
- Never runs, and never touches the GPU, while a game is running

## How it works

- Screenshots come from the public Steam store API.
- Art is applied through Steam's own client API, exactly like choosing
  "Set custom artwork" in the library. Each game's original hero art is backed
  up before the first change.
- The upscaler is the official [Real-ESRGAN](https://github.com/xinntao/Real-ESRGAN)
  ncnn-vulkan v0.2.5.0 release (BSD-3-Clause). It is downloaded once (47 MB) the
  first time upscaling is needed, verified against a pinned SHA-256 checksum, and
  runs on any Vulkan GPU.
- Changing art also changes the banner on each game's library page.
- Non-Steam shortcuts are skipped, since they have no store page.

## Files

- Settings: `~/homebrew/settings/screensaver-art/settings.json`
- Data (backups, cached pictures, upscaler): `~/homebrew/data/screensaver-art/`

Uninstalling the plugin does not undo the art. Use **Restore original art** first
if you want your old banners back.

## License

MIT © 2026 Jerrick Lewis. Screenshots are the property of their respective
publishers and are only fetched from Steam for display on your own device.
