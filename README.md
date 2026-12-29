# BBC Radio Playlists → YouTube Music (CLI & MCP Server)

A Python CLI tool, reusable library, and MCP server that syncs **BBC Radio playlists** — including **BBC Radio 6 Music**, **BBC Radio 2**, **Radio 1**, **1Xtra**, and other BBC programmes playlist pages — to your YouTube Music library via `ytmusicapi` and the YouTube Data API v3.

It defaults to the [BBC Radio 6 Music weekly playlist](https://www.bbc.co.uk/6music/playlist) (creating `6 Music Playlist - {date range}`), accepts any BBC playlist URL with an optional custom `playlist_name`, and includes generic `match_track_on_ytmusic` + `create_playlist` MCP tools — so it will also likely work with **other non-BBC playlists you point it at**, depending on how your AI agent of choice reads or extracts track lists from them.

## Features

- **All BBC Radio playlists (and beyond):** Uses a dedicated A/B/C tier parser for structured BBC playlist pages (capturing **new** bold additions and **moved** `↑` entries while ignoring non-single sections like *Albums of the Year* and *Album of the Week*), and automatically falls back to a generic `"Artist - Track title"` parser for tier-less BBC playlist articles. Combined with the `match_track_on_ytmusic` and `create_playlist` MCP tools, your agent can also read tracks from other web playlists and sync them to YouTube Music.
- Searches YouTube Music with `filter="songs"` first and falls back to an unfiltered search only when no confident song match is found.
- Tolerates `feat.` credits, apostrophe/punctuation differences, diacritics, and minor spelling variants while strictly rejecting wrong-artist matches.
- Reports any tracks that cannot be confidently matched in an explicit unmatched list at the end of every run.
- Idempotent updates: re-running in the same week updates the existing playlist in place (adding missing tracks and removing tracks no longer listed) instead of creating duplicates.
- Clean separation between the `sixmusic/` library and the thin `main.py` CLI so it can later be wrapped by an MCP server or scheduled job without rewriting core logic.

## Requirements

- Python **3.11+**
- A Google Cloud project with the **YouTube Data API v3** enabled and a **TVs and Limited Input devices** OAuth 2.0 client.

## Installation

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Google Cloud Setup (One-Time)

1. Open the [Google Cloud Console](https://console.cloud.google.com/) and create (or select) a project.
2. Go to **APIs & Services → Library**, search for **YouTube Data API v3**, and click **Enable**.
3. Go to **APIs & Services → OAuth consent screen**:
   - Choose **External** (or **Internal** if using Google Workspace) and fill in the required app name and email fields.
   - While in **Testing** publishing status, add your own Google account email under **Test users** (otherwise Google will block the OAuth sign-in).
4. Go to **APIs & Services → Credentials → Create Credentials → OAuth client ID**:
   - Set **Application type** to **TVs and Limited Input devices**.
   - Name the client (e.g. `6music-ytmusic-sync`) and click **Create**.
5. Copy the generated **Client ID** and **Client Secret**.

## Configuration & One-Time OAuth Sign-In

Export your Google Cloud OAuth client credentials as environment variables (see `.env.example`):

```bash
export YTMUSIC_CLIENT_ID="your-client-id.apps.googleusercontent.com"
export YTMUSIC_CLIENT_SECRET="your-client-secret"
```

*(Alternatively, copy `.env.example` to `.env`, fill in your values locally, and run `set -a; source .env; set +a` before running the commands below. Both `.env` and `oauth.json` are gitignored.)*

Run the one-time device-flow OAuth setup from the project root to generate `oauth.json`:

```bash
ytmusicapi oauth \
  --client-id "$YTMUSIC_CLIENT_ID" \
  --client-secret "$YTMUSIC_CLIENT_SECRET"
```

Follow the printed URL and device code to sign in with the Google account linked to your YouTube Music library. `ytmusicapi` will save `oauth.json` in the project root and automatically refresh access tokens on future runs.

> **Security Warning:** `oauth.json` contains a long-lived OAuth refresh token scoped to your YouTube account. Treat it like a password: **never commit it to git, share it, paste it into logs/issues, or upload it anywhere.** Keep `oauth.json` and `.env` strictly local (both are listed in `.gitignore`).

## Usage

Run the sync:

```bash
python main.py
```

Preview BBC parsing and YouTube Music matching without creating or editing any playlist:

```bash
python main.py --dry-run
```

Example output:

```text
Playlist: 6 Music Playlist - 7-13 Dec 2026
Status:   Created private playlist (id: PLxxxxxxxxxxxxxxxx)
BBC tracks found: 29 (A List: 12, B List: 14, C List: 3; new: 8, moved: 4)
Matched on YouTube Music: 28/29
Tracks added: 28
Unmatched tracks (1):
  - [B List] Example Artist - Unreleased Demo
```

### How Authentication Works (and Why It Avoids `HTTP 400 invalid argument`)

YouTube's unofficial `music.youtube.com/youtubei/v1/` endpoints reject `ytmusicapi` OAuth Bearer tokens server-side with `HTTP 400: Bad Request (invalid argument)` on **both playlist writes and library writes** such as `rate_playlist` and `edit_song_library_status` (tracked in [`sigma67/ytmusicapi` Discussion #682](https://github.com/sigma67/ytmusicapi/discussions/682)).

To keep OAuth working reliably without browser cookies — and to ensure no write tool ever hits `ytmusicapi`'s authenticated write endpoints:
- **All catalog search and strict resolution** (`match_track_on_ytmusic`, `search_ytmusic`, `get_artist`, `get_album`, and artist/album/track resolution before writes) use an unauthenticated `YTMusic()` client, which is unaffected by the `youtubei` OAuth block.
- **All write operations (playlists AND library writes)** use the official **YouTube Data API v3** (`https://www.googleapis.com/youtube/v3/`) authenticated with your existing `oauth.json` token (auto-refreshed via `ytmusicapi`'s `RefreshingToken` and `OAuthCredentials`):
  - **Playlist CRUD** (`sync_sixmusic_to_ytmusic`, `create_playlist`, `edit_playlist`, `add_to_playlist`, `remove_from_playlist`, `delete_playlist`) → `playlists` and `playlistItems`.
  - **Artist subscriptions** (`save_artists`, `unsubscribe_artists`) → `subscriptions`.
  - **Song ratings** (`rate_song`) → `videos/rate` (true equivalent; adds/removes Liked Songs).
  - **Saving albums and songs** (`save_album`, `save_song_to_library`) → because YouTube Data API v3 does not expose native YouTube Music library-album or library-song endpoints (and `videos.rate` would pollute Liked Songs), `save_album` appends album tracks in album order to a private **`"Saved Albums"`** playlist and `save_song_to_library` appends tracks to a private **`"Saved Songs"`** playlist. Both create the playlist if missing, dedupe against existing items idempotently, report exact YouTube Data API v3 quota units spent (`50` units per `playlists.insert` / `playlistItems.insert` / `playlistItems.delete`, `1` unit per list page), stop immediately with an explicit landed-track report if daily quota runs out mid-album, and state plainly in tool results that tracks were written to those playlists rather than native library shelves.
- **Library reads** use Data API v3 for `playlists`, `subscriptions`, and `liked_songs`, and `ytmusicapi` OAuth read-only calls only for YouTube Music-specific shelves (`get_library(kind="artists" | "albums" | "songs")`).

Do not reintroduce `ytmusicapi` authenticated write calls (`rate_playlist`, `edit_song_library_status`, etc.) under OAuth. If an OAuth token expires, is revoked, or YouTube Data API v3 is not enabled on your Google Cloud project, `main.py` and `mcp_server.py` fail cleanly with a clear error message rather than a stack trace.

## MCP Server Usage

`mcp_server.py` wraps the same `sixmusic` library as a standard **stdio MCP server** using the official Python MCP SDK (`mcp`).

### Exposed Tools

**BBC Sync & Playlists**
- `get_bbc_6music_playlist(bbc_url=...)` — Fetch and parse the BBC Radio 6 Music A/B/C playlist or any other BBC programmes-article playlist page (read-only, no OAuth required).
- `match_track_on_ytmusic(artist, title)` — Search YouTube Music for a single `artist` + `title` (read-only, no OAuth required).
- `preview_sixmusic_sync(bbc_url=..., playlist_name=None)` — Dry-run the full BBC fetch + YouTube Music matching without touching any playlist, reporting the resolved playlist name and matched/unmatched tracks (read-only, no OAuth required).
- `sync_sixmusic_to_ytmusic(bbc_url=..., dry_run=False, playlist_name=None)` — Create or idempotently update a private playlist on YouTube Music (defaults to `"6 Music Playlist - {date range}"`, or uses `playlist_name` verbatim when supplied).
- `create_playlist(name, video_ids, description="", privacy="PRIVATE")` — Create or idempotently update any named YouTube Music playlist (`PRIVATE`, `PUBLIC`, or `UNLISTED`) to contain the exact `video_ids` in order.
- `get_playlist(playlist_id=None, playlist_name=None)` — Read back the tracks currently in a YouTube Music playlist by ID or name (read-only).
- `edit_playlist(playlist_id=None, playlist_name=None, title=None, description=None, privacy=None)` — Rename or update metadata/privacy on an existing playlist (preserving unspecified fields).
- `add_to_playlist(playlist_id=None, playlist_name=None, video_ids=None, tracks=None, allow_duplicates=False)` — Append tracks (by video ID or `{artist, title}`) without replacing existing items, skipping duplicates by default and reporting any unmatched tracks.
- `remove_from_playlist(playlist_id=None, playlist_name=None, video_ids=None, tracks=None)` — Remove specific tracks from an existing playlist.

**Library, Artists, Ratings & Catalog**
- `save_artists(artists, dry_run=False)` — Subscribe to one or more artists with strict name matching (case/diacritic/apostrophe-insensitive, leading `"The"` tolerance), upfront dedupe against existing subscriptions, per-artist outcomes (`subscribed`, `already_subscribed`, `would_subscribe`, `unmatched`, `ambiguous`, `error`), and rate-limit spacing.
- `get_library_subscriptions(limit=50, order=None)` — List artists/channels currently subscribed in your library (read-only).
- `search_ytmusic(query, filter=None, limit=10)` — Search YouTube Music across `songs`, `videos`, `albums`, `artists`, or `playlists` (read-only, no OAuth required).
- `rate_song(rating="LIKE", artist=None, title=None, video_id=None)` — Like, dislike, or clear rating (`INDIFFERENT`) on a track via YouTube Data API v3 `videos.rate` (adds/removes from Liked Songs; reports quota units spent).
- `save_song_to_library(artist=None, title=None, video_id=None, remove=False)` — Add or remove a track in a private **`"Saved Songs"`** playlist via YouTube Data API v3 (strict match or direct `video_id`, create-if-missing, dedupe, quota reporting; does not touch Liked Songs).
- `save_album(artist, album, remove=False)` — Resolve an album's tracklist strictly via unauthenticated search + `get_album`, then add or remove its tracks in album order in a private **`"Saved Albums"`** playlist via YouTube Data API v3 (create-if-missing, dedupe, per-track outcomes, quota reporting, and explicit partial reporting if quota runs out mid-album).
- `get_library(kind, limit=50, order=None)` — Read library collections (`playlists`, `subscriptions`, `liked_songs`, `artists`, `albums`, `songs`) (read-only).
- `get_artist(artist_name=None, channel_id=None)` — Get an artist's top songs, albums, singles, and related artists (read-only, no OAuth required).
- `get_album(artist=None, album=None, browse_id=None)` — Get an album's metadata, `audio_playlist_id`, and full tracklist (read-only, no OAuth required).

**Destructive Cleanup (confirmation-gated)**
- `delete_playlist(playlist_id=None, playlist_name=None, confirm=False)` — Permanently delete an owned playlist (`confirm=False` previews safely without deleting).
- `unsubscribe_artists(artists=None, channel_ids=None, confirm=False)` — Unsubscribe from artists/channels (`confirm=False` previews safely without unsubscribing).

### Running / Registering the MCP Server

Point your MCP client (Antigravity, Claude Desktop, Cursor, etc.) at the virtualenv Python and `mcp_server.py`, passing your OAuth credentials via `env` (never commit real secrets to shared config files):

```json
{
  "mcpServers": {
    "sixmusic-ytmusic": {
      "command": "/ABSOLUTE/PATH/TO/.venv/bin/python",
      "args": ["/ABSOLUTE/PATH/TO/mcp_server.py"],
      "env": {
        "YTMUSIC_CLIENT_ID": "your-client-id.apps.googleusercontent.com",
        "YTMUSIC_CLIENT_SECRET": "your-client-secret",
        "YTMUSIC_OAUTH_PATH": "/ABSOLUTE/PATH/TO/oauth.json"
      }
    }
  }
}
```

*(If `YTMUSIC_OAUTH_PATH` is omitted, `mcp_server.py` automatically falls back to `oauth.json` in the project directory even when launched from another working directory.)*

### Deploying Remotely to Fly.io

The repository includes a production-ready `Dockerfile`, `.dockerignore`, and `fly.toml` configured for stateless **Streamable HTTP** (`/mcp`), constant-time Bearer token authentication (`MCP_API_KEY`), `/healthz`, and scale-to-zero (`min_machines_running = 0`, London `lhr` region).

1. **Install and sign in to `flyctl`** (if you haven't already):
   ```bash
   brew install flyctl
   fly auth login
   ```

2. **Create the Fly app** (pick a globally unique name and update `app = "..."` in `fly.toml` to match):
   ```bash
   fly apps create your-6music-ytmusic-mcp
   ```

3. **Set Fly Secrets** (never bake `oauth.json` or `.env` into Docker images—`.dockerignore` blocks them automatically):
   ```bash
   MCP_API_KEY="$(openssl rand -hex 32)"
   echo "Save this MCP_API_KEY for your MCP client: $MCP_API_KEY"

   fly secrets set \
     YTMUSIC_CLIENT_ID="$YTMUSIC_CLIENT_ID" \
     YTMUSIC_CLIENT_SECRET="$YTMUSIC_CLIENT_SECRET" \
     YTMUSIC_OAUTH_JSON="$(cat oauth.json)" \
     MCP_API_KEY="$MCP_API_KEY"
   ```
   *(Because `YTMUSIC_OAUTH_JSON` holds your refresh token in Fly Secrets and refreshes access tokens automatically in memory, no persistent Fly Volume is needed.)*

4. **Deploy:**
   ```bash
   fly deploy
   ```

5. **(Optional) Attach a custom domain** (e.g. `ytmusic-mcp.example.com`):
   ```bash
   fly certs add ytmusic-mcp.example.com
   ```
   Then add the DNS record in your domain's DNS zone:
   - **Type:** `CNAME`
   - **Name:** `ytmusic-mcp`
   - **Target:** `your-6music-ytmusic-mcp.fly.dev`
   - **Proxy status (if using Cloudflare DNS):** **DNS only (grey cloud)** so Fly.io can issue/renew TLS certificates and Streamable HTTP isn't buffered.

   Check certificate issuance with:
   ```bash
   fly certs show ytmusic-mcp.example.com
   ```

6. **Verify the health check:**
   ```bash
   curl https://your-6music-ytmusic-mcp.fly.dev/healthz
   ```

7. **Connect your remote MCP client** using your Fly URL (or custom domain):
   - **URL:** `https://your-6music-ytmusic-mcp.fly.dev/mcp` (or `https://ytmusic-mcp.example.com/mcp`)
   - **Header:** `Authorization: Bearer <your-MCP_API_KEY>`

   ```json
   {
     "mcpServers": {
       "sixmusic-ytmusic": {
         "url": "https://ytmusic-mcp.example.com/mcp",
         "headers": {
           "Authorization": "Bearer YOUR_MCP_API_KEY"
         }
       }
     }
   }
   ```

## Project Structure

- `main.py` — Thin CLI wrapper around `sixmusic.sync_sixmusic_playlist`.
- `mcp_server.py` — Dual-mode MCP server (`stdio` locally, stateless `streamable-http` with Bearer auth on Fly.io).
- `Dockerfile`, `.dockerignore`, `fly.toml` — Fly.io container deployment config (scale-to-zero, non-root user, secrets excluded from build context).
- `sixmusic/bbc.py` — Fetches and parses the BBC Radio 6 Music HTML page.
- `sixmusic/matcher.py` — Track normalization, song-first search, unfiltered fallback, and artist/title verification.
- `sixmusic/ytmusic_client.py` — Unauthenticated search client, OAuth token loader, YouTube Data API v3 playlist client, and idempotent sync.
- `sixmusic/sync.py` — Reusable orchestration entrypoint (`sync_sixmusic_playlist`) and summary formatter.
- `sixmusic/models.py` — Typed dataclasses and exceptions.
- `tests/` — Offline unit tests with a saved BBC HTML fixture and mocked API responses.

## Running Tests

All tests run completely offline (no live network calls):

```bash
python -m unittest discover -s tests -v
```
