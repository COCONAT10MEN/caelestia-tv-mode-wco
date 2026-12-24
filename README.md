# WCO

A source plugin for [Caelestia TV Mode](https://github.com/COCONAT10MEN/caelestia-tv-mode)
that brings WatchCartoonOnline (WCO) — English dubbed anime, subbed anime, and cartoons — into Watch.

✅ Tested with TV mode 3.4.1

## Install

1. Open TV mode → Settings → **Source plugins** → **Add a plugin from a link**.
2. Paste `https://github.com/COCONAT10MEN/caelestia-tv-mode-wco` and confirm.
3. Its tab appears in Watch.

Or from a terminal:

```bash
python3 ~/.config/caelestia/plugins/caelestia-tv-mode/helpers/sources.py install https://github.com/COCONAT10MEN/caelestia-tv-mode-wco
```

## Update

Settings → **Source plugins** → WCO → **Update**.

## Remove

Settings → **Source plugins**, pick WCO and press **A** twice. Shows you added from it stay
in your library, and downloads stay on disk.

## Requirements

- TV mode 3.2.0 or newer
- Python 3 (nothing else)

## What it can do

- 8,000+ dubbed anime, subbed anime, and cartoons across all WCO mirrors (`wcostream.tv`, `wcoflix.tv`, `wcoforever.net`, `wcoanimedub.tv`, `wcoanimesub.tv`, `wco.tv`) with automatic failover
- Home-style rows on its tab (*Recent Releases*, *Latest Dubbed Anime*, *Latest Subbed Anime*, *Latest Cartoons*, *Popular & Ongoing*)
- Online search (including Japanese/romaji titles and typo-tolerant fuzzy matching)
- Filters: Order (Recent & Popular / A to Z / Z to A), Category (All / Dubbed Anime / Subbed Anime / Cartoons / Popular & Ongoing), and 25 live WCO Genres
- Settings: Default language (Dubbed / Subbed), Quality (1080p / 720p / 576p), Mirror (Auto failover or pinned mirror)
- Per-show option: Language (Dubbed / Subbed) on dual-audio anime
- Multi-resolution streaming and downloads (`1080p`, `720p`, `576p` with download sizes) and anime backdrops
- Skip intro and Skip credits are found by TV Mode itself (3.3 and newer), for every source

## Logging in (optional — WCO Premium only)

TV shows, anime, and cartoons stream free without an account. If you have a WCO Premium
account for Premium-gated videos, put your Cookie header in
`~/.cache/caelestia-tv-mode/sources/wco/own/config.json`:

```json
{
  "cookie": "your-wco-cookie-header"
}
```

## License

MIT. See [LICENSE](LICENSE).
