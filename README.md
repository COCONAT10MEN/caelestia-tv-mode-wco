# WCO

A source plugin for [Caelestia TV Mode](https://github.com/COCONAT10MEN/caelestia-tv-mode)
that brings WatchCartoonOnline (WCO) — English dubbed anime, subbed anime, and cartoons — into Watch on both PC and Android.

✅ Tested with TV mode 3.5.2 & 4.0 (PC & Android)

## Install

### On PC (TV Mode)

1. Open TV mode → Settings → **Plugins** → **Add a plugin from a link**.
2. Paste `https://github.com/COCONAT10MEN/caelestia-tv-mode-wco` and confirm.
3. Its tab appears in Watch.

Or from a terminal:

```bash
python3 ~/.config/caelestia/plugins/caelestia-tv-mode/helpers/sources.py install https://github.com/COCONAT10MEN/caelestia-tv-mode-wco
```

### On Android (TV Mode 4.0)

1. Open the app → **Plugins** → **Add from a link**, and paste `https://github.com/COCONAT10MEN/caelestia-tv-mode-wco`.
2. Or download `wco.tvplugin` from [Releases](https://github.com/COCONAT10MEN/caelestia-tv-mode-wco/releases) and choose **Add from a file**.

## Update

Settings → **Plugins** → WCO → **Update** (or **Look for an update** on Android).

## Remove

Settings → **Plugins**, pick WCO and press **A** twice. Shows you added from it stay
in your library, and downloads stay on disk.

## Requirements

- TV mode 3.5.0 or newer (4.0+ for Android phone support)
- Python 3 standard library only (no pip packages or external tools)

## What it can do

- Runs on both **PC** (`command`) and **Android** (`main` / `answer(args, tv)`)
- 8,000+ dubbed anime, subbed anime, and cartoons across all WCO mirrors (`wcostream.tv`, `wcoflix.tv`, `wcoforever.net`, `wcoanimedub.tv`, `wcoanimesub.tv`, `wco.tv`) with automatic failover
- Home-style rows on its tab (*Recent Releases*, *Latest Dubbed Anime*, *Latest Subbed Anime*, *Latest Cartoons*, *Popular & Ongoing*)
- Online search (including Japanese/romaji titles and typo-tolerant fuzzy matching)
- Filters: Order (Recent & Popular / A to Z / Z to A), Category (All / Dubbed Anime / Subbed Anime / Cartoons / Popular & Ongoing), and 25 live WCO Genres
- Settings: Default language (Dubbed / Subbed), Quality (1080p / 720p / 576p), Mirror (Auto failover or pinned mirror)
- Per-show option: Language (Dubbed / Subbed) on dual-audio anime
- Multi-resolution streaming and downloads (`2160p`, `1080p`, `720p`, `576p`)
- Anime backdrops, season backdrops, and YouTube trailers (AniList)
- Skip intro and Skip credits are found by TV Mode itself, for every source

## Logging in (optional — WCO Premium only)

TV shows, anime, and cartoons stream free without an account. If you have a WCO Premium
account for Premium-gated videos, put your Cookie header in `config.json` inside the
plugin's cache folder (`~/.cache/caelestia-tv-mode/sources/wco/own/config.json` on PC):

```json
{
  "cookie": "your-wco-cookie-header"
}
```

## License

MIT. See [LICENSE](LICENSE).
