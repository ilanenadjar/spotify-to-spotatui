#!/usr/bin/env python3
"""
Spotify -> spotatui (playlists YouTube locales). Zéro dépendance : stdlib seule.

Pourquoi : spotatui ne sait pas lire un compte Spotify Free via librespot
(Spotify Connect = Premium). Sa source YouTube, elle, est 100 % anonyme
(recherche YouTube Music + yt-dlp) et ses playlists sont LOCALES, dans
~/.config/spotatui/youtube_playlists.yml (src/infra/youtube/playlists.rs :
"no Google account required", "cookies are fragile"). Ton compte YouTube
n'apparaîtra donc jamais dans spotatui — mais ce fichier YAML, si.

Ce script :
  1. lit tes titres Spotify (export officiel / Web API OAuth lecture seule /
     fichier texte / CSV) — la Web API en lecture nécessite (depuis fév. 2026) un Premium actif sur le compte propriétaire de l'app ;
  2. retrouve chaque titre sur YouTube Music via la même API anonyme que
     spotatui utilise (src/infra/youtube/music.rs), avec un cache reprenable ;
  3. écrit le résultat dans youtube_playlists.yml de spotatui (+ rapport CSV).

spotatui doit être FERMÉ pendant l'écriture (sinon il peut écraser le fichier).
"""
import argparse
import base64
import csv
import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
CACHE_FILE = PROJECT_DIR / "match_cache.json"
TOKEN_FILE = PROJECT_DIR / ".spotify_token.json"   # jeton OAuth local, 0600
SPOTATUI_PLAYLISTS = Path.home() / ".config/spotatui/youtube_playlists.yml"
REPORTS_DIR = PROJECT_DIR / "rapports"
REDIRECT_URI = "http://127.0.0.1:8888/callback"
SCOPES = "user-library-read playlist-read-private playlist-read-collaborative"

# --- YouTube Music (repris de spotatui src/infra/youtube/music.rs) ----------
YT_BASE = "https://music.youtube.com"
YT_CLIENT_VERSION = "1.20261206.14.00"
YT_SONGS_PARAMS = "EgWKAQIIAWoMEA4QChADEAQQCRAF"
YT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:140.0) "
         "Gecko/20100101 Firefox/140.0")
YT_COVER_SIZE = "=w544-h544-l90-rj"
_last_yt_call = 0.0
_visitor_id = None


class RateLimited(Exception):
    pass


# ---------------------------------------------------------------------------
# Utilitaires
# ---------------------------------------------------------------------------

def die(msg):
    print(f"\n❌ {msg}\n", file=sys.stderr)
    sys.exit(1)


def slugify(name):
    s = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", s).strip("-").lower() or "playlist"


def norm_tokens(text):
    # Unicode-aware : plie les accents latins mais garde les autres écritures
    # (hébreu, arabe, cyrillique, CJK…) que la recherche YT Music peut rendre.
    s = unicodedata.normalize("NFKD", text or "")
    s = "".join(c for c in s if unicodedata.category(c) != "Mn")
    s = s.lower().replace("&", " and ")
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    return set(re.findall(r"[^\W_]+", s, flags=re.UNICODE))


def dice(a, b):
    if not a or not b:
        return 0.0
    return 2 * len(a & b) / (len(a) + len(b))


def parse_duration_ms(text):
    """'3:14' / '1:01:03' -> ms (None si invalide), comme spotatui."""
    parts = str(text).split(":")
    if not 2 <= len(parts) <= 3:
        return None
    seconds = 0
    for i, p in enumerate(parts):
        if not p.isdigit():
            return None
        v = int(p)
        if i > 0 and (len(p) != 2 or v > 59):
            return None
        seconds = seconds * 60 + v
    return seconds * 1000 if seconds > 0 else None


# ---------------------------------------------------------------------------
# 1a. Spotify : export officiel (ZIP de https://www.spotify.com/account/privacy)
# ---------------------------------------------------------------------------

def _track_from_obj(obj):
    if not isinstance(obj, dict):
        return None
    t = obj.get("track") if isinstance(obj.get("track"), dict) else obj
    title = t.get("name") or t.get("track_name") or t.get("trackName") or t.get("title")
    if not title:
        return None
    artists = []
    raw = t.get("artists") or t.get("artist") or t.get("artistName")
    if isinstance(raw, str):
        artists = [a.strip() for a in re.split(r",|feat\.|&", raw) if a.strip()]
    elif isinstance(raw, list):
        artists = [a["name"] if isinstance(a, dict) else str(a) for a in raw]
    elif isinstance(raw, dict):
        artists = [raw.get("name", "")]
    album = t.get("album")
    if isinstance(album, dict):
        album = album.get("name", "")
    dur = t.get("durationMs") or t.get("duration_ms") or 0
    return {"title": str(title), "artists": [a for a in artists if a],
            "duration_ms": int(dur) if str(dur).isdigit() else 0, "album": album or ""}


def _collect_tracks(obj, out):
    if isinstance(obj, dict):
        tr = _track_from_obj(obj)
        if tr and ("track" in obj or "artists" in obj or "artist" in obj
                   or "track_name" in obj or "trackName" in obj):
            out.append(tr)
            return
        for k, v in obj.items():
            if k in ("albums", "shows", "artists", "episodes"):
                continue
            _collect_tracks(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _collect_tracks(item, out)


def read_takeout_dir(folder: Path):
    playlists = []
    for f in sorted(folder.rglob("*.json")):
        if f.name.startswith(("StreamingHistory", "Audiobook")):
            continue  # historique d'écoute, pas une bibliothèque
        try:
            data = json.loads(f.read_text(encoding="utf-8", errors="ignore"))
        except Exception as e:
            print(f"⚠️  {f.name} illisible ({e}), ignoré")
            continue
        tracks = []
        _collect_tracks(data, tracks)
        if not tracks:
            continue
        if re.search(r"liked|yourlibrary|library", f.stem, re.I):
            name = "Liked Songs"
        elif isinstance(data, dict) and isinstance(data.get("name"), str):
            name = data["name"]
        else:
            name = re.sub(r"^\d+_?", "", f.stem) or f.stem
        seen, uniq = set(), []
        for t in tracks:
            k = (t["title"].lower(), tuple(a.lower() for a in t["artists"]))
            if k not in seen:
                seen.add(k)
                uniq.append(t)
        playlists.append({"name": name, "tracks": uniq})
        print(f"📥 {f.name} -> playlist '{name}' ({len(uniq)} titres)")
    if not playlists:
        die(f"Aucun titre Spotify trouvé dans {folder}. "
            "Vérifie que c'est bien le ZIP d'export Spotify dézipé.")
    return playlists


# ---------------------------------------------------------------------------
# 1b. Spotify : Web API OAuth PKCE (lecture ; propriétaire Premium requis depuis fév. 2026)
# ---------------------------------------------------------------------------

def http_json(method, url, data=None, headers=None):
    body = urllib.parse.urlencode(data).encode() if data else None
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"User-Agent": "spotify-to-yt/1.0", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "ignore")[:300]
        raise RuntimeError(f"HTTP {e.code} sur {url.split('?')[0]} : {detail}") from e


def spotify_token(client_id):
    if TOKEN_FILE.exists():
        tok = json.loads(TOKEN_FILE.read_text())
        if tok.get("expires_at", 0) > time.time() + 60:
            return tok["access_token"]
        if tok.get("refresh_token"):
            try:
                r = http_json("POST", "https://accounts.spotify.com/api/token",
                              {"grant_type": "refresh_token", "client_id": client_id,
                               "refresh_token": tok["refresh_token"]},
                              {"Content-Type": "application/x-www-form-urlencoded"})
                tok.update(access_token=r["access_token"],
                           expires_at=int(time.time()) + r["expires_in"],
                           refresh_token=r.get("refresh_token", tok["refresh_token"]))
                TOKEN_FILE.write_text(json.dumps(tok))
                TOKEN_FILE.chmod(0o600)
                return tok["access_token"]
            except Exception:
                pass
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    url = "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode({
        "client_id": client_id, "response_type": "code", "redirect_uri": REDIRECT_URI,
        "scope": SCOPES, "code_challenge_method": "S256", "code_challenge": challenge})
    print("\n🔐 Ouvre cette URL dans ton navigateur et accepte les scopes de lecture :\n   " + url)
    got = {}

    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            got.update(code=q.get("code", [None])[0], error=q.get("error", [None])[0])
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write("<h1>OK — tu peux fermer cet onglet.</h1>".encode())

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(("127.0.0.1", 8888), H)
    srv.timeout = 300
    try:
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass
    srv.handle_request()
    srv.server_close()
    if not got.get("code"):
        die(f"OAuth Spotify sans code (erreur={got.get('error')}). "
            "Vérifie la Redirect URI dans le dashboard : " + REDIRECT_URI)
    r = http_json("POST", "https://accounts.spotify.com/api/token",
                  {"grant_type": "authorization_code", "code": got["code"],
                   "redirect_uri": REDIRECT_URI, "client_id": client_id,
                   "code_verifier": verifier},
                  {"Content-Type": "application/x-www-form-urlencoded"})
    tok = {"access_token": r["access_token"], "refresh_token": r.get("refresh_token"),
           "expires_at": int(time.time()) + r["expires_in"]}
    TOKEN_FILE.write_text(json.dumps(tok))
    TOKEN_FILE.chmod(0o600)
    return tok["access_token"]


def _spotify_track(t):
    return {"title": t["name"], "artists": [a["name"] for a in t.get("artists", [])],
            "duration_ms": t.get("duration_ms", 0),
            "album": (t.get("album") or {}).get("name", "")}


def read_spotify_api(mode, playlist_ref, client_id):
    token = spotify_token(client_id)
    H = {"Authorization": f"Bearer {token}"}

    def get(url):
        return http_json("GET", url, headers=H)

    def liked_tracks():
        tracks, url = [], "https://api.spotify.com/v1/me/tracks?limit=50&offset=0"
        while url:
            page = get(url)
            tracks += [_spotify_track(i["track"]) for i in page["items"] if i.get("track")]
            url = page.get("next")
        return tracks

    if mode == "liked":
        return [{"name": "Liked Songs", "tracks": liked_tracks()}]
    if mode == "playlists":
        out = [{"name": "Liked Songs", "tracks": liked_tracks()}]
        url = "https://api.spotify.com/v1/me/playlists?limit=50&offset=0"
        while url:
            page = get(url)
            for pl in page["items"]:
                tracks, u = [], pl["tracks"]["href"]
                while u:
                    p = get(u)
                    tracks += [_spotify_track(i["track"]) for i in p["items"]
                               if i.get("track") and i["track"].get("type") == "track"]
                    u = p.get("next")
                out.append({"name": pl["name"], "tracks": tracks})
            url = page.get("next")
        return out
    m = re.search(r"playlist[/:]([A-Za-z0-9]+)", playlist_ref or "")
    pid = m.group(1) if m else playlist_ref
    pl = get(f"https://api.spotify.com/v1/playlists/{pid}")
    tracks, url = [], pl["tracks"]["href"]
    while url:
        p = get(url)
        tracks += [_spotify_track(i["track"]) for i in p["items"]
                   if i.get("track") and i["track"].get("type") == "track"]
        url = p.get("next")
    return [{"name": pl["name"], "tracks": tracks}]


# ---------------------------------------------------------------------------
# 1b-bis. Spotify public : page embed anonyme (token web + __NEXT_DATA__)
#   Même principe que le spotify-importer de BloomeeTunes : aucun compte,
#   aucune app. La page embed contient un accessToken (valide ~1 h) et la
#   trackList complète rendue côté serveur. L'API publique avec ce token
#   sert de secours (pagination au-delà de la limite d'affichage embed) et
#   répond souvent 429 QUOTA_EXCEEDED pour le client web partagé.
# ---------------------------------------------------------------------------

def read_public_ref(ref, kind):
    m = re.search(r"(playlist|album)[/\:]([A-Za-z0-9]+)", ref or "")
    kind = (m.group(1) if m else kind) or kind
    pid = m.group(2) if m else ref
    req = urllib.request.Request(
        f"https://open.spotify.com/embed/{kind}/{pid}",
        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                               "Chrome/120 Safari/537.36"})
    html = urllib.request.urlopen(req, timeout=20).read().decode("utf-8", "ignore")
    data_m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
    if not data_m:
        die("Page embed Spotify sans __NEXT_DATA__ : la playlist est-elle publique ?")
    entity = json.loads(data_m.group(1))["props"]["pageProps"]["state"]["data"]["entity"]
    name = entity.get("name") or entity.get("title") or pid
    embed_tracks = []
    for t in entity.get("trackList") or []:
        if not t.get("title"):
            continue
        subtitle = t.get("subtitle") or ""
        embed_tracks.append({
            "title": t["title"],
            "artists": [a.strip() for a in subtitle.split(", ") if a.strip()],
            "duration_ms": int(t.get("duration") or 0),
            "album": ""})
    # Secours API (pagination complète) si le client web partagé n'est pas saturé.
    tok_m = re.search(r'"accessToken":"([^"]+)"', html)
    if tok_m:
        try:
            H = {"Authorization": f"Bearer {tok_m.group(1)}"}
            tracks, url = [], f"https://api.spotify.com/v1/{kind}s/{pid}"
            first = http_json("GET", url, headers=H)
            container = first.get("tracks") or {}
            name = first.get("name") or name
            while True:
                for i in container.get("items") or []:
                    tr = i.get("track") if kind == "playlist" else i
                    if tr and tr.get("type") == "track":
                        tracks.append(_spotify_track(tr))
                if not container.get("next"):
                    break
                container = http_json("GET", container["next"], headers=H)
            if tracks:
                print(f"📥 API publique : '{name}' ({len(tracks)} titres)")
                return [{"name": name, "tracks": tracks}]
        except Exception as e:
            print(f"ℹ️ API publique indisponible ({e}) — repli sur la liste embed.")
    if not embed_tracks:
        die(f"Aucun titre dans la page embed de '{name}' : playlist publique requise.")
    print(f"📥 embed public : '{name}' ({len(embed_tracks)} titres)")
    return [{"name": name, "tracks": embed_tracks}]


# ---------------------------------------------------------------------------
# 1b-ter. Playlist YouTube / YouTube Music publique : extraction plate yt-dlp
#   Les entrées portent déjà le video_id : aucun matching à faire. C'est le
#   même format que la recherche de secours de spotatui (--flat-playlist).
# ---------------------------------------------------------------------------

def read_youtube_playlist(ref):
    m = re.search(r"[?&]list=([A-Za-z0-9_-]+)", ref or "")
    list_id = m.group(1) if m else (ref or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{6,}", list_id):
        die(f"ID de playlist YouTube invalide : {ref!r}")
    url = f"https://music.youtube.com/playlist?list={list_id}"
    ytdlp = os.environ.get("YTDLP_PATH", "yt-dlp")
    print(f"📥 yt-dlp (extraction plate) : {url}")
    try:
        proc = subprocess.run(
            [ytdlp, "--flat-playlist", "--dump-json", "--no-warnings",
             "--no-config", url],
            capture_output=True, text=True, timeout=300)
    except FileNotFoundError:
        die("yt-dlp introuvable : installe-le (sudo apt install yt-dlp) "
            "ou définis YTDLP_PATH.")
    if proc.returncode != 0:
        die(f"yt-dlp a échoué : {(proc.stderr or '')[-400:]}")
    tracks, name, seen = [], None, set()
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            e = json.loads(line)
        except Exception:
            continue
        name = name or e.get("playlist") or e.get("playlist_title")
        vid = e.get("id") or ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid) or vid in seen:
            continue
        seen.add(vid)
        channel = e.get("channel") or e.get("uploader") or ""
        creators = [c.get("name") for c in (e.get("creators") or [])
                    if isinstance(c, dict) and c.get("name")]
        artists = creators or ([channel] if channel else [])
        dur = e.get("duration")
        tracks.append({"title": e.get("title") or vid,
                       "artists": artists, "duration_ms": int(dur * 1000) if dur else 0,
                       "album": "", "video_id": vid, "channel": channel,
                       "cover_url": None})
    if not tracks:
        die("Aucune entrée lisible dans cette playlist (publique requise ?).")
    print(f"📥 playlist YouTube '{name or list_id}' ({len(tracks)} titres)")
    return [{"name": name or list_id, "tracks": tracks}]


# ---------------------------------------------------------------------------
# 1c. Texte / CSV
# ---------------------------------------------------------------------------

def read_text_file(path: Path):
    tracks = []
    for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = re.split(r"\s[-–—]\s", line, maxsplit=1)
        if len(parts) == 2:
            tracks.append({"title": parts[1].strip(), "artists": [parts[0].strip()],
                           "duration_ms": 0, "album": ""})
        else:
            tracks.append({"title": line, "artists": [], "duration_ms": 0, "album": ""})
    return tracks


def read_csv_file(path: Path):
    tracks = []
    with path.open(newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            low = {k.lower(): v for k, v in row.items() if k}
            title = low.get("title") or low.get("track_name") or low.get("name") or low.get("track")
            if not title:
                continue
            art = low.get("artists") or low.get("artist") or low.get("artist_name") or ""
            tracks.append({"title": title.strip(),
                           "artists": [a.strip() for a in re.split(r",|;", art) if a.strip()],
                           "duration_ms": 0, "album": (low.get("album") or "").strip()})
    return tracks


# ---------------------------------------------------------------------------
# 2. Recherche YouTube Music anonyme (portage de spotatui music.rs)
# ---------------------------------------------------------------------------

def _dig(obj, *keys):
    for k in keys:
        if isinstance(obj, list) and isinstance(k, int) and 0 <= k < len(obj):
            obj = obj[k]
        elif isinstance(obj, dict) and k in obj:
            obj = obj[k]
        else:
            return None
    return obj


def _column_runs(row, col):
    return _dig(row, "flexColumns", col, "musicResponsiveListItemFlexColumnRenderer", "text", "runs")


def _is_album_group(group):
    for run in group:
        browse = _dig(run, "navigationEndpoint", "browseEndpoint", "browseId")
        if isinstance(browse, str) and browse.startswith("MPRE"):
            return True
    return False


def parse_row(row):
    if row.get("musicItemRendererDisplayPolicy") == "MUSIC_ITEM_RENDERER_DISPLAY_POLICY_GREY_OUT":
        return None
    watch = _dig(row, "overlay", "musicItemThumbnailOverlayRenderer", "content",
                 "musicPlayButtonRenderer", "playNavigationEndpoint", "watchEndpoint")
    if not watch:
        return None
    kind = _dig(watch, "watchEndpointMusicSupportedConfigs", "watchEndpointMusicConfig",
                "musicVideoType")
    if kind not in ("MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_PRIVATELY_OWNED_TRACK"):
        return None
    video_id = watch.get("videoId")
    if not (video_id and re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id or "")):
        return None
    title_runs = _column_runs(row, 0)
    if not title_runs:
        return None
    title = "".join(r.get("text", "") for r in title_runs).strip()
    details = _column_runs(row, 1) or []
    groups, cur = [], []
    for run in details:
        if run.get("text") == " • ":
            groups.append(cur)
            cur = []
        else:
            cur.append(run)
    groups.append(cur)
    groups = [g for g in groups if g]
    if not groups:
        return None
    duration_ms = 0
    last = groups[-1]
    if len(last) == 1 and "navigationEndpoint" not in last[0]:
        duration_ms = parse_duration_ms(last[0].get("text", "")) or 0
    body_groups = groups[:-1] if duration_ms else groups
    artists = []
    if body_groups and not _is_album_group(body_groups[0]):
        artists = [r["text"].strip() for r in body_groups[0]
                   if r.get("text") and r["text"].strip() not in ("", "&", ",")]
    album = None
    for g in body_groups:
        if _is_album_group(g) and g and g[0].get("text"):
            album = g[0]["text"]
            break
    cover = None
    thumbs = _dig(row, "thumbnail", "musicThumbnailRenderer", "thumbnail", "thumbnails")
    if thumbs:
        url = thumbs[-1].get("url", "")
        base, sep, _ = url.rpartition("=w")
        cover = base + YT_COVER_SIZE if sep else url
    return {"video_id": video_id, "title": title, "artists": artists,
            "duration_ms": duration_ms, "album": album, "cover_url": cover}


def parse_songs(body):
    sections = _dig(body, "contents", "tabbedSearchResultsRenderer", "tabs", 0,
                    "tabRenderer", "content", "sectionListRenderer", "contents")
    if sections is None:
        return None
    shelf = None
    for sec in sections:
        if isinstance(sec, dict) and "musicShelfRenderer" in sec:
            shelf = sec["musicShelfRenderer"].get("contents") or []
            break
    if shelf is None:
        return []
    out = []
    for item in shelf:
        row = item.get("musicResponsiveListItemRenderer") if isinstance(item, dict) else None
        if row:
            parsed = parse_row(row)
            if parsed:
                out.append(parsed)
    return out


def yt_search_songs(query):
    """Une requête YouTube Music, espacée d'1 s comme chez spotatui."""
    global _last_yt_call, _visitor_id
    wait = 1.0 - (time.time() - _last_yt_call)
    if wait > 0:
        time.sleep(wait)
    _last_yt_call = time.time()
    body = json.dumps({
        "context": {"client": {"clientName": "WEB_REMIX",
                               "clientVersion": YT_CLIENT_VERSION, "hl": "en"}},
        "query": query, "params": YT_SONGS_PARAMS}).encode()
    headers = {"Content-Type": "application/json", "User-Agent": YT_UA,
               "Origin": YT_BASE, "Cookie": "SOCS=CAI"}
    if _visitor_id:
        headers["X-Goog-Visitor-Id"] = _visitor_id
    req = urllib.request.Request(
        f"{YT_BASE}/youtubei/v1/search?prettyPrint=false",
        data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            status, ctype = r.status, r.headers.get_content_type()
            data = r.read()
            loc = r.headers.get("Location", "")
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            raise RateLimited(f"HTTP {e.code}")
        raise RuntimeError(f"HTTP {e.code}")
    if status in (403, 429) or "/sorry" in loc:
        raise RateLimited(f"HTTP {status}")
    if "json" not in ctype:
        text = data.decode("utf-8", "ignore")
        if "unusual traffic" in text or "<title>Sorry" in text:
            raise RateLimited("page Sorry")
        raise RuntimeError("réponse non-JSON")
    payload = json.loads(data)
    vid = _dig(payload, "responseContext", "visitorData")
    if vid:
        _visitor_id = vid
    songs = parse_songs(payload)
    if songs is None:
        raise RuntimeError("forme de réponse inconnue")
    return songs


def score_candidate(spot, cand):
    title_d = dice(norm_tokens(spot["title"]), norm_tokens(cand.get("title", "")))
    cand_art = " ".join(cand.get("artists") or [])
    artist_d = dice(norm_tokens(" ".join(spot["artists"])), norm_tokens(cand_art))
    if spot["artists"] and cand_art:
        if any(a.lower() in cand_art.lower() for a in spot["artists"]):
            artist_d = max(artist_d, 0.85)
    adj = 0.0
    if spot["duration_ms"] and cand.get("duration_ms"):
        diff = abs(spot["duration_ms"] - cand["duration_ms"]) / 1000
        adj = 0.12 if diff <= 2 else 0.06 if diff <= 5 else -0.35 if diff > 30 else -0.12 if diff > 15 else 0.0
    return max(0.0, min(1.0, 0.55 * title_d + 0.33 * artist_d + adj))


def load_cache():
    if CACHE_FILE.exists():
        try:
            return json.loads(CACHE_FILE.read_text())
        except Exception:
            return {}
    return {}


def save_cache(cache):
    CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False, indent=1))


def match_track(spot, cache, min_score):
    if spot.get("video_id"):  # import direct YouTube : déjà résolu, aucun matching
        artists = spot["artists"] or ([spot["channel"]] if spot.get("channel") else [])
        return {"video_id": spot["video_id"], "title": spot["title"],
                "channel": spot.get("channel") or (artists[0] if artists else ""),
                "artists": artists, "duration_ms": spot["duration_ms"],
                "album": spot.get("album") or None,
                "cover_url": spot.get("cover_url"), "score": 1.0}
    query = " ".join(spot["artists"] + [spot["title"]]).strip()
    key = query.lower() + "|v2"
    if key in cache:
        return cache[key]
    candidates = yt_search_songs(query)  # RateLimited se propage : on s'arrête, cache sauvé
    best, best_score = None, 0.0
    for cand in candidates:
        s = score_candidate(spot, cand)
        if s > best_score:
            best, best_score = cand, s
    if best is None or best_score < min_score:
        result = None
    else:
        result = {"video_id": best["video_id"], "title": best["title"],
                  "channel": (best["artists"] or [""])[0],
                  "artists": best["artists"], "duration_ms": best["duration_ms"],
                  "album": best.get("album"), "cover_url": best.get("cover_url"),
                  "score": round(best_score, 3)}
    cache[key] = result
    return result


# ---------------------------------------------------------------------------
# 3. youtube_playlists.yml : lecture minimale + écriture (format spotatui)
# ---------------------------------------------------------------------------

def _yaml_str(s):
    return json.dumps(str(s), ensure_ascii=False)


def _yaml_value(raw):
    raw = raw.strip()
    if raw.startswith('"'):
        try:
            return json.loads(raw)
        except Exception:
            return raw.strip('"')
    if raw.startswith("["):
        try:
            return json.loads(raw)
        except Exception:
            return []
    return int(raw) if raw.isdigit() else raw


def parse_spotatui_file(text):
    """Parseur minimal pour le format émis ici même (structure fixe de spotatui)."""
    data = {"version": 2, "playlists": []}
    cur_pl, cur_tr = None, None
    for line in text.splitlines():
        m = re.match(r'\s*-\s+video_id:\s*(.*)', line)
        if m:
            cur_tr = {"video_id": _yaml_value(m.group(1))}
            if cur_pl is not None:
                cur_pl.setdefault("tracks", []).append(cur_tr)
            continue
        m = re.match(r'\s*-\s+id:\s*(.*)', line)
        if m:
            cur_pl = {"id": _yaml_value(m.group(1)), "tracks": []}
            data["playlists"].append(cur_pl)
            cur_tr = None
            continue
        m = re.match(r'\s+(name|title|channel|duration_ms|album|cover_url|artists):\s*(.*)', line)
        if m and (cur_tr is not None or cur_pl is not None):
            target = cur_tr if cur_tr is not None else cur_pl
            target[m.group(1)] = _yaml_value(m.group(2))
    return data


def dump_spotatui_file(data):
    lines = [f"version: {data.get('version', 2)}", "playlists:"]
    for pl in data["playlists"]:
        lines.append(f"- id: {_yaml_str(pl['id'])}")
        lines.append(f"  name: {_yaml_str(pl['name'])}")
        lines.append("  tracks:")
        for t in pl.get("tracks", []):
            lines.append(f"  - video_id: {_yaml_str(t['video_id'])}")
            lines.append(f"    title: {_yaml_str(t.get('title', ''))}")
            lines.append(f"    channel: {_yaml_str(t.get('channel', ''))}")
            lines.append(f"    duration_ms: {int(t.get('duration_ms') or 0)}")
            if t.get("artists"):
                lines.append(f"    artists: {json.dumps(t['artists'], ensure_ascii=False)}")
            if t.get("album"):
                lines.append(f"    album: {_yaml_str(t['album'])}")
            if t.get("cover_url"):
                lines.append(f"    cover_url: {_yaml_str(t['cover_url'])}")
            if t.get("legacy"):
                lines.append("    legacy: true")
    return "\n".join(lines) + "\n"


def spotatui_running():
    # Motif ancré : un pgrep -f libre matcherait la ligne de commande des
    # processus parents dont le texte contient ce chemin (faux positifs).
    return bool(subprocess.run(["pgrep", "-f", "^/usr/bin/spotatui-desktop$"],
                               capture_output=True, text=True).stdout.strip())


def write_spotatui(playlists_out, target: Path, replace: bool):
    target.parent.mkdir(parents=True, exist_ok=True)
    data = {"version": 2, "playlists": []}
    if target.exists():
        backup = target.with_name(f"youtube_playlists.yml.bak-{datetime.now():%Y%m%d-%H%M%S}")
        shutil.copy2(target, backup)
        print(f"💾 sauvegarde : {backup}")
        data = parse_spotatui_file(target.read_text(encoding="utf-8"))
    by_name = {p["name"]: p for p in data["playlists"]}
    for pl in playlists_out:
        stored = []
        for t in pl["tracks"]:
            tr = {"video_id": t["video_id"], "title": t["title"], "channel": t["channel"],
                  "duration_ms": t["duration_ms"]}
            if len(t["artists"]) > 1:
                tr["artists"] = t["artists"]
            if t.get("album"):
                tr["album"] = t["album"]
            if t.get("cover_url") and "i.ytimg.com/vi/" not in t["cover_url"]:
                tr["cover_url"] = t["cover_url"]
            stored.append(tr)
        if pl["name"] in by_name:
            existing = by_name[pl["name"]]
            if replace:
                existing["tracks"] = stored
                print(f"🔁 '{pl['name']}' remplacée ({len(stored)} titres)")
            else:
                have = {t["video_id"] for t in existing.get("tracks", [])}
                added = [t for t in stored if t["video_id"] not in have]
                existing.setdefault("tracks", []).extend(added)
                print(f"➕ '{pl['name']}' : +{len(added)} titres (total {len(existing['tracks'])})")
        else:
            pid = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(12))
            new_pl = {"id": pid, "name": pl["name"], "tracks": stored}
            data["playlists"].append(new_pl)
            by_name[pl["name"]] = new_pl
            print(f"🆕 '{pl['name']}' créée ({len(stored)} titres) id={pid}")
    tmp = target.with_suffix(".yml.tmp")
    tmp.write_text(dump_spotatui_file(data), encoding="utf-8")
    tmp.replace(target)  # rename atomique, comme spotatui lui-même


def write_report(playlist_name, rows, unmatched):
    REPORTS_DIR.mkdir(exist_ok=True)
    path = REPORTS_DIR / f"{slugify(playlist_name)}-rapport.csv"
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["spotify_titre", "spotify_artiste", "statut", "yt_titre", "yt_artiste",
                    "duree_yt_s", "score", "video_id", "url"])
        for r in rows:
            m = r["matched"]
            w.writerow([r["spotify"]["title"], ", ".join(r["spotify"]["artists"]), "OK",
                        m["title"], ", ".join(m["artists"]), m["duration_ms"] // 1000,
                        m["score"], m["video_id"],
                        f"https://music.youtube.com/watch?v={m['video_id']}"])
        for u in unmatched:
            w.writerow([u["title"], ", ".join(u["artists"]), "NON_TROUVE", "", "", "", "", "", ""])
    print(f"📄 rapport : {path} ({len(rows)} OK, {len(unmatched)} non trouvés)")
    return path


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Export Spotify -> playlists locales spotatui (YouTube)")
    src = ap.add_argument_group("source Spotify (une seule)")
    src.add_argument("--input", type=Path, help="dossier d'export officiel Spotify dézipé")
    src.add_argument("--spotify-api", choices=["liked", "playlist", "playlists"],
                     help="liked = titres aimés ; playlist = une playlist ; playlists = tout")
    src.add_argument("--playlist-ref", help="URL ou ID Spotify (avec --spotify-api playlist)")
    src.add_argument("--public-playlist", metavar="URL_OR_ID",
                     help="playlist Spotify publique (lien ou ID) — anonyme, via la page embed")
    src.add_argument("--public-album", metavar="URL_OR_ID",
                     help="album Spotify public (lien ou ID) — anonyme, via la page embed")
    src.add_argument("--youtube-playlist", metavar="URL_OR_ID",
                     help="playlist YouTube/YT Music publique — yt-dlp, video_id directs")
    src.add_argument("--text-file", type=Path, help="fichier texte, 'Artiste - Titre' par ligne")
    src.add_argument("--csv-file", type=Path, help="CSV avec colonnes titre/artiste")
    ap.add_argument("--client-id", default=os.environ.get("SPOTIFY_CLIENT_ID"),
                    help="Client ID de ton app developer.spotify.com (ou env SPOTIFY_CLIENT_ID)")
    ap.add_argument("--name", help="nom de la playlist (défaut : selon la source)")
    ap.add_argument("--spotatui-path", type=Path, default=SPOTATUI_PLAYLISTS)
    ap.add_argument("--min-score", type=float, default=0.55)
    ap.add_argument("--limit", type=int, help="ne traiter que N titres (test rapide)")
    ap.add_argument("--replace", action="store_true", help="remplacer une playlist spotatui de même nom")
    ap.add_argument("--dry-run", action="store_true", help="matching + rapport seulement, rien écrit dans spotatui")
    ap.add_argument("--force", action="store_true", help="écrire même si spotatui est ouvert")
    args = ap.parse_args()

    if not any([args.input, args.spotify_api, args.public_playlist,
                args.public_album, args.youtube_playlist,
                args.text_file, args.csv_file]):
        ap.error("choisis une source : --input DIR | --public-playlist URL | --spotify-api … | --text-file F")

    if args.input:
        playlists = read_takeout_dir(args.input)
    elif args.public_playlist or args.public_album:
        playlists = read_public_ref(args.public_playlist or args.public_album,
                                    "playlist" if args.public_playlist else "album")
    elif args.youtube_playlist:
        playlists = read_youtube_playlist(args.youtube_playlist)
    elif args.spotify_api:
        if not args.client_id:
            die("Il faut un Client ID Spotify : crée une app sur https://developer.spotify.com/dashboard\n"
                "Redirect URI : " + REDIRECT_URI + "\n"
                "puis relance avec --client-id XXX (ou vérifie SPOTIFY_CLIENT_ID).\n"
                "Astuce sans app : demande l'export officiel (bouton « Download your data » sur "
                "spotify.com/account/privacy) et utilise --input.")
        playlists = read_spotify_api(args.spotify_api, args.playlist_ref, args.client_id)
    elif args.text_file:
        playlists = [{"name": args.name or "Import", "tracks": read_text_file(args.text_file)}]
    else:
        playlists = [{"name": args.name or "Import", "tracks": read_csv_file(args.csv_file)}]

    if args.name and len(playlists) == 1:
        playlists[0]["name"] = args.name
    if args.limit:
        for pl in playlists:
            pl["tracks"] = pl["tracks"][:args.limit]

    cache = load_cache()
    final = []
    try:
        for pl in playlists:
            print(f"\n🎧 {pl['name']} : {len(pl['tracks'])} titres…")
            rows, unmatched, seen = [], [], set()
            for i, spot in enumerate(pl["tracks"], 1):
                m = match_track(spot, cache, args.min_score)
                save_cache(cache)
                if m and m["video_id"] not in seen:
                    seen.add(m["video_id"])
                    rows.append({"spotify": spot, "matched": m})
                elif not m:
                    unmatched.append(spot)
                if i % 25 == 0:
                    print(f"   …{i}/{len(pl['tracks'])}")
            write_report(pl["name"], rows, unmatched)
            final.append({"name": pl["name"], "tracks": [r["matched"] for r in rows]})
    except RateLimited as e:
        save_cache(cache)
        die(f"YouTube Music nous a rate-limités ({e}) après {sum(1 for v in cache.values() if v)} matchs en cache.\n"
            "Attends quelques minutes et relance la même commande : le cache reprendra où on s'est arrêtés.")

    if args.dry_run:
        print("\n🧪 --dry-run : rien écrit dans spotatui. Relance sans --dry-run pour écrire.")
        return

    if spotatui_running() and not args.force:
        die("spotatui-desktop est OUVERT : ferme-le d'abord (il peut écraser "
            "youtube_playlists.yml), puis relance ce script.")
    write_spotatui(final, args.spotatui_path, args.replace)
    print("\n✅ Terminé. Relance spotatui : onglet YouTube → sidebar → tes playlists sont là, "
          "jouables via yt-dlp, sans aucun compte.")


if __name__ == "__main__":
    main()
