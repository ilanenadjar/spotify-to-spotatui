# Spotify → spotatui (playlists YouTube locales)

Convertit tes playlists Spotify (Liked Songs inclus, via ton export officiel)
en playlists de la source YouTube de spotatui, **sans connexion à un compte
YouTube** : le script écrit directement
`~/.config/spotatui/youtube_playlists.yml`, le fichier que spotatui lit dans
l'onglet YouTube (format vérifié dans les sources :
`src/infra/youtube/playlists.rs`, v2).

Zéro dépendance à installer (bibliothèque standard Python 3). Il faut `yt-dlp`
pour la lecture dans spotatui (déjà installé sur cette machine).

## Cadre d'utilisation (important)

> **Usage personnel uniquement.** Cet outil sert à importer, pour un usage
> privé, des playlists **publiques** ou issues de **ton propre export Spotify**
> vers le format local de spotatui. Il n'est affilié ni à Spotify, ni à
> YouTube/Google, ni à spotatui.
>
> Il **ne contourne pas** l'abonnement Spotify Premium : aucun flux audio
> Spotify n'est lu ni téléchargé par ce script (uniquement des références
> `video_id` YouTube sont écrites). Le mode Web API requiert un compte
> propriétaire Premium (depuis fév. 2026) et l'autorisation du titulaire du
> compte ; les modes publics ne lisent que des pages/playlist publiques.
>
> La lecture se fait ensuite dans spotatui via YouTube/`yt-dlp`, soumis à leurs
> conditions d'utilisation : à toi de vérifier la conformité de ton usage.
> Aucune redistribution de contenu. Fourni « tel quel », sans garantie ;
> l'utilisateur est seul responsable de son usage et du respect des conditions
> des plateformes et des lois applicables.
>
> *Personal use only. Not affiliated with Spotify, YouTube/Google or spotatui.
> This tool does not bypass Spotify Premium: it writes YouTube `video_id`
> references only and downloads no audio. Use at your own responsibility,
> in compliance with each platform's terms.*

## Prérequis avant l'écriture réelle

**Ferme spotatui-desktop** pendant que le script écrit le YAML (le script le
détecte et refuse sinon, sauf `--force`). Sauvegarde datée automatique.

## Utilisation

### Option A — Web API Spotify (lecture seule ; ⚠️ compte propriétaire Premium requis depuis fév. 2026 — les appels répondent 403 sinon, testé le 2026-12-12)

1. Crée une app sur https://developer.spotify.com/dashboard
   - Redirect URI : `http://127.0.0.1:8888/callback`
   - Dans **User Management**, ajoute ton propre email Spotify (mode dev =
     seuls les utilisateurs listés peuvent se connecter).
2. Récupère le **Client ID** et lance (le navigateur s'ouvre pour l'OAuth) :

```bash
cd ~/spotify-to-yt
python3 export.py --spotify-api liked --client-id TON_CLIENT_ID
# ou tout ton compte (Liked Songs + chaque playlist) :
python3 export.py --spotify-api playlists --client-id TON_CLIENT_ID
# ou une seule playlist :
python3 export.py --spotify-api playlist --playlist-ref "https://open.spotify.com/playlist/XXXX" --client-id TON_CLIENT_ID
```

Le jeton est gardé dans `.spotify_token.json` (refresh automatique).
Test d'abord avec `--dry-run` (+ `--limit 20`) : ça remplit le cache et le
rapport sans toucher à spotatui.

### Option B — Export officiel Spotify (sans app développeur)

Sur https://www.spotify.com/account/privacy : « Download your data »
(`Your library data` suffit), dézipe le ZIP reçu, puis :

```bash
python3 export.py --input /chemin/vers/export-spotify
```

### Option C — Liste manuelle

Une ligne `Artiste - Titre` par ligne dans un fichier texte :

```bash
python3 export.py --text-file titres.txt --name "Liked Songs"
```

(CSV avec colonnes `title`/`artist` accepté aussi via `--csv-file`.)

### Option D — Playlist/album Spotify **public** par son lien (anonyme)

Même principe que le `spotify-importer` de BloomeeTunes : le script lit la page
embed publique de Spotify (`__NEXT_DATA__` : titre, artiste, durée), retrouve
chaque titre sur YouTube Music, et écrit la playlist locale spotatui.
Aucun compte, aucune app, pas de Premium. Les playlists privées et les
Liked Songs ne sont **pas** accessibles par ce biais (voir Option B).

```bash
python3 export.py --public-playlist "https://open.spotify.com/playlist/XXXXXXXXXXXXXXXXXXXXXX"
python3 export.py --public-album    "https://open.spotify.com/album/XXXXXXXXXXXXXXXXXXXXXX"
```

### Option E — Playlist YouTube / YouTube Music publique par son lien

Lecture directe des `video_id` via yt-dlp en extraction plate (aucun matching) :
```bash
python3 export.py --youtube-playlist "https://music.youtube.com/playlist?list=PLxxxxxx"
```
spotatui ne sachant ouvrir que ses playlists locales, c'est le moyen d'y faire
entrer une playlist YouTube publique (synchrone au moment de l'import : un
clic droit « copier le lien public » puis réimporter pour rafraîchir).

## Options utiles

| Option | Effet |
|---|---|
| `--dry-run` | matching + rapport CSV, n'écrit rien dans spotatui |
| `--limit N` | N premiers titres (test) |
| `--min-score 0.55` | seuil de confiance du matching (défaut 0.55) |
| `--replace` | si le nom existe déjà dans spotatui, remplace ses titres (défaut : ajout sans doublon) |
| `--name "…"` | force le nom de la playlist |

## Comportement

- Matching YouTube Music anonyme (même API que spotatui), 1 requête/seconde max.
- Cache `match_cache.json` : un titre déjà cherché n'est jamais re-cherché.
- En cas de rate-limit YouTube (HTTP 429) le script s'arrête proprement ;
  relance la même commande quelques minutes plus tard, il reprend du cache.
- Rapport détaillé par playlist dans `rapports/<nom>-rapport.csv`
  (statut OK / NON_TROUVE, score, URL) pour corriger les rares ratés à la main :
  ajoute-les dans `youtube_playlists.yml` ou relance avec un `--min-score` plus bas.

## Pourquoi pas le « Playlist sync » intégré (touche `m`) ?

Le mirroring intégré exige une playlist **master** déjà visible dans la sidebar
d'une source connectée. Pour Spotify, la session est refusée aux comptes Free
(`ctx.spotify` absent → `SpotifyNotConnected`, voir
`src/infra/playlist_sync/mod.rs`) : tes playlists Spotify n'apparaissent jamais,
donc rien à surligner, en GUI comme en TUI. Quand ça marche, le miroir YouTube
écrit exactement le même `youtube_playlists.yml` que ce script
(`src/infra/playlist_sync/youtube.rs`).
