"""Plugin-Endpoints für das Navidrome-Plugin (Repo tonus-navidrome-plugin):
Health, Sync-Status, Mix-/LB-Weekly-/LB-Fresh-Discovery und
finished-tracks. Dazu der Playlist-Reconcile, der fertige Downloads in
Subsonic-Playlists einsortiert; app.py (Hintergrund-Thread, URL-Download),
routers/imports.py und der Import-Worker rufen ihn von hier auf.
"""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from pydantic import BaseModel

import config
from core import (
    _resolve_track_for_queue,
    get_duplicate_download_reason,
    navidrome_service,
    resolve_navidrome_library_path_optional,
)
from utils.auth import auth_required, require_token
from utils.job_store import (
    _db,
    _now_ms,
    get_import_library_matches_with_playlists,
    upsert_job,
)

router = APIRouter()

# Plugin-Sync-State: wird von /api/plugin/sync-status gelesen, damit das
# Navidrome-Plugin den Status des letzten Runs anzeigen kann. Module-global
# statt DB, weil es immer nur einen Eintrag gibt (letzter Run) und FastAPI
# mit BackgroundTasks im selben Prozess läuft.
_plugin_sync_lock = threading.Lock()
_plugin_sync_state: Dict[str, Any] = {
    "last_status": None,         # None | "running" | "ok" | "error"
    "last_started_ms": 0,
    "last_finished_ms": 0,
    "last_candidates": 0,
    "last_queued": 0,
    "last_skipped": 0,
    "last_failed": 0,
    "last_error": None,
}


class PluginMixDiscoveryRequest(BaseModel):
    """Trigger-Body für /api/plugin/mix/discovery — vom Navidrome-Plugin
    (Mix-Discovery-Job) gepostet, einmal pro Genre-Mix.

    Anders als `/api/plugin/sync` (klassischer LB-Top-Artist-Pfad) holt dieser
    Endpoint Tracks per Genre-Tag aus den ListenBrainz-Charts. Workflow:
      1. LB-Top-Recordings pro Genre fetchen (über `count` × Faktor 2 als
         Pool, damit nach Library-Dedup genug übrig bleiben)
      2. Pro Track: in-Library-Check via Navidrome-Subsonic-search3
      3. Existierende Tracks → Liste zurück (für Plugin-Build-Phase)
      4. Fehlende Tracks → in download_jobs queuen mit Mix-Marker im Payload
         (damit `/api/plugin/finished-tracks` sie später dem Mix zuordnen kann)

    `mix_name` + `navidrome_user` werden als Marker im Payload jedes gequeuten
    Tracks gespeichert, damit beim späteren Build-Job nur die richtigen Tracks
    in die Mix-Playlist gehen.
    """
    navidrome_user: str
    mix_name: str
    genre: str
    count: int = 25
    discovery_ratio: float = 0.4   # 0.0 = nur familiars, 1.0 = nur new


class PluginLbWeeklyDiscoveryRequest(BaseModel):
    """Trigger-Body für /api/plugin/lbweekly/discovery — eine der vier
    LB-'createdfor'-Playlists pro Call. Quelle ist eine fertig kuratierte
    LB-Playlist (source_patch + occurrence), nicht artist-radio.

    Gequeute Tracks tragen die BESTEHENDEN sync-Marker
    (plugin_sync_playlist_name + plugin_sync_navidrome_user), damit der
    vorhandene finished-tracks/Build-Pfad sie unverändert verarbeitet.
    """
    navidrome_user: str
    listenbrainz_user: str
    source_patch: str            # "weekly-exploration" | "weekly-jams"
    occurrence: int = 0          # 0 = aktuelle Woche, 1 = "Last Week's …"
    playlist_name: str           # Navidrome-Playlist-Name (z.B. "Weekly Exploration")
    location: str = "navidrome"
    max_tracks: int = 60


class PluginLbFreshDiscoveryRequest(BaseModel):
    """Trigger-Body für /api/plugin/lbfresh/discovery — die persönlichen
    LB-Fresh-Releases eines Users als Playlist. Pro Release werden die
    populärsten `tracks_per_release` Tracks (Deezer-rank) genommen.

    Gequeute Tracks tragen dieselben sync-Marker wie bei lbweekly."""
    navidrome_user: str
    listenbrainz_user: str
    listenbrainz_token: Optional[str] = None
    playlist_name: str = "Fresh Releases"
    days: int = 7
    max_releases: int = 15
    tracks_per_release: int = 2
    location: str = "navidrome"
    max_tracks: int = 60


# Response models


# ---------------------------------------------------------------------------
# Plugin-spezifische Endpoints
#
# Diese drei Routen sind die einzige Schnittstelle, die das Navidrome-Plugin
# (separates Repo `tonus-navidrome-plugin`) braucht. Alles andere kann es
# über die bestehenden /api/import/csv + /api/import/jobs + /api/download* Endpoints erreichen.
# Bewusst klein gehalten, damit Plugin-Wartung minimal bleibt.
# ---------------------------------------------------------------------------


@router.get("/api/plugin/health")
async def plugin_health():
    """Liveness-Check für das Plugin. Verrät, ob das Backend einen Bearer-Token
    erzwingt — Plugin nutzt das, um in der Settings-Page klar zu machen ob ein
    Token-Feld nötig ist."""
    return {
        "ok": True,
        "version": "1.0.0",
        "auth_required": auth_required(),
        "now_ms": _now_ms(),
    }


@router.get("/api/plugin/sync-status", dependencies=[Depends(require_token)])
async def plugin_sync_status():
    """Kompaktes Status-Aggregat für den Read-Only-Block in der Plugin-
    Settings-Page (Navidrome-UI). Polling-freundlich: ein DB-Trip, kleine
    Antwort, Error-Snippet truncated. Ergänzt /api/queue/stats um die letzte
    Fehlermeldung als String, damit das Plugin die User direkt anzeigen kann."""
    from utils.job_store import _db as _stats_db

    now = _now_ms()
    conn = _stats_db()
    try:
        agg = conn.execute(
            "SELECT status, COUNT(*) AS n FROM download_jobs GROUP BY status"
        ).fetchall()
        by_status = {r["status"]: r["n"] for r in agg}
        oldest = conn.execute(
            "SELECT MIN(created_at_ms) AS m FROM download_jobs "
            "WHERE status IN ('queued','processing')"
        ).fetchone()
        oldest_age = ((now - oldest["m"]) / 1000.0) if oldest and oldest["m"] else 0
        last_ok = conn.execute(
            "SELECT MAX(updated_at_ms) AS m FROM download_jobs WHERE status='completed'"
        ).fetchone()
        last_err_row = conn.execute(
            "SELECT updated_at_ms, error, message FROM download_jobs "
            "WHERE status='error' ORDER BY updated_at_ms DESC LIMIT 1"
        ).fetchone()

        last_err_ms = last_err_row["updated_at_ms"] if last_err_row else None
        last_err_msg = (
            (last_err_row["error"] or last_err_row["message"])
            if last_err_row
            else None
        )
        if last_err_msg and len(last_err_msg) > 200:
            last_err_msg = last_err_msg[:197] + "..."

        with _plugin_sync_lock:
            plugin_snapshot = dict(_plugin_sync_state)

        return {
            "queue": {
                "queued": by_status.get("queued", 0),
                "processing": by_status.get("processing", 0),
                "completed": by_status.get("completed", 0),
                "error": by_status.get("error", 0),
                "oldest_age_s": round(oldest_age, 1),
            },
            "last_completed_ms": (last_ok["m"] if last_ok else None),
            "last_error_ms": last_err_ms,
            "last_error_message": last_err_msg,
            "now_ms": now,
            "auth_required": auth_required(),
            "plugin_sync": plugin_snapshot,
        }
    finally:
        conn.close()


def _resolve_playlist_name_template(template: Optional[str]) -> Optional[str]:
    """Substituiert ``{date}`` in einem playlist_name-Template gegen das
    aktuelle Datum (YYYY-MM-DD, lokale Server-Zeit). Leerstring/None → None,
    damit der Caller weiß: keine Playlist-Funktion."""
    if not template or not template.strip():
        return None
    from datetime import date
    return template.replace("{date}", date.today().isoformat()).strip()


def _reconcile_imported_playlists(max_age_days: int = 60) -> Dict[str, int]:
    """Findet alle 'completed'-Tracks der letzten N Tage die einen Playlist-
    Marker tragen, und fügt sie idempotent zu ihrer Subsonic-Playlist in
    Navidrome hinzu.

    Phase I: zwei Marker werden akzeptiert:
    - ``plugin_sync_playlist_name`` (Single-String) — vom Navidrome-Plugin
      gesetzt, ein Track gehört zu genau einer Sync-Run-Playlist
    - ``import_playlist_names`` (List[str]) — vom CSV-Import (TuneMyMusic)
      gesetzt, ein Track kann auf mehreren Playlists landen wenn das
      CSV multiple Memberships kommasepariert in einer Zelle hat

    Architektur: Wir tracken keine separate Sync-Run-Tabelle, sondern lesen
    die Marker aus ``download_jobs.payload_json``. Idempotenz greift über
    read-before-write in ``add_tracks_to_playlist`` — der Helper kann beliebig
    oft laufen ohne Duplikate zu erzeugen.

    Tracks deren Subsonic-Index-Eintrag noch nicht existiert (Scanner war
    noch nicht durch) werden beim nächsten Reconcile-Lauf nachgezogen.

    Backward-Compat: alter Funktionsname `_reconcile_plugin_playlists` ist
    unten als Alias verfügbar.
    """
    import json as _json
    from collections import defaultdict

    cutoff_ms = _now_ms() - max_age_days * 24 * 3600 * 1000
    conn = _db()
    try:
        rows = conn.execute(
            """
            SELECT job_id, payload_json FROM download_jobs
            WHERE status = 'completed'
              AND created_at_ms >= ?
              AND (payload_json LIKE '%plugin_sync_playlist_name%'
                   OR payload_json LIKE '%import_playlist_names%')
            """,
            (cutoff_ms,),
        ).fetchall()
    finally:
        conn.close()

    by_playlist: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    for r in rows:
        if not r["payload_json"]:
            continue
        try:
            payload = _json.loads(r["payload_json"])
        except Exception:
            continue

        # Sammle alle Playlist-Memberships dieses Tracks. Plugin-Marker ist
        # Single-String, Import-Marker ist List — wir vereinheitlichen zu
        # einer Liste damit der Track auf alle ihre Playlists landet.
        playlist_names: List[str] = []
        plugin_name = payload.get("plugin_sync_playlist_name")
        if plugin_name:
            # Multi-User-Modus: Tracks mit `plugin_sync_navidrome_user`-Marker
            # werden vom Plugin via Subsonic-API im Namen dieses Users gepushed.
            # Backend-Reconcile skippt diese Tracks, sonst würden Playlists
            # doppelt entstehen (einmal Admin-owned, einmal user-owned).
            if not payload.get("plugin_sync_navidrome_user"):
                playlist_names.append(plugin_name)
        import_names = payload.get("import_playlist_names") or []
        if isinstance(import_names, list):
            playlist_names.extend(p for p in import_names if isinstance(p, str) and p.strip())

        if not playlist_names:
            continue
        track_obj = payload.get("track") or {}
        artist = (track_obj.get("artist") or "").strip()
        title = (track_obj.get("name") or "").strip()
        if not artist or not title:
            continue
        # Memo (v0.5.2): Paare (Job, Playlist) die schon erfolgreich in
        # Navidrome bestätigt wurden, überspringen — sonst hämmern wir bei
        # jedem 15-min-Lauf tausende Subsonic-Lookups für längst
        # reconcilierte Tracks und spammen "+0"-Logzeilen.
        memo = payload.get("reconciled_playlists") or []
        for pl_name in playlist_names:
            if pl_name in memo:
                continue
            by_playlist[pl_name].append(
                {"artist": artist, "title": title, "job_id": r["job_id"]}
            )

    if not by_playlist:
        return {"playlists": 0, "tracks_added": 0}

    total_added = 0
    unresolved_total = 0
    unresolved_playlists = 0
    # Memo-Updates: {job_id: [playlist_name, ...]} — nach dem Loop in einem
    # einzigen Batch in payload_json gemerged (eine Transaction statt N).
    memo_updates: Dict[str, List[str]] = defaultdict(list)
    for playlist_name, items in by_playlist.items():
        existing = navidrome_service.find_playlist_by_name(playlist_name)
        if existing:
            playlist_id = existing.get("id")
        else:
            playlist_id = navidrome_service.create_playlist(playlist_name)
        if not playlist_id:
            print(f"[plugin-reconcile] could not get/create playlist '{playlist_name}'")
            continue

        # Subsonic-IDs auflösen — Misses (Track noch nicht im Index) werden
        # beim nächsten Reconcile-Lauf nachgezogen.
        sub_ids: List[str] = []
        resolved_items: List[Dict[str, str]] = []
        unresolved = 0
        for it in items:
            sid = navidrome_service.find_track_id_by_artist_title(it["artist"], it["title"])
            if sid:
                sub_ids.append(sid)
                resolved_items.append(it)
            else:
                unresolved += 1
        if not sub_ids:
            # Nicht pro Playlist loggen (v0.5.4): dauerhaft unauflösbare
            # Marker (Download fehlte, Tags matchen nicht) würden sonst
            # jede 15 min dutzende Zeilen wiederholen — Summary unten.
            unresolved_total += unresolved
            unresolved_playlists += 1
            continue

        result = navidrome_service.add_tracks_to_playlist(playlist_id, sub_ids)
        added = result.get("added", 0)
        total_added += added
        if added > 0:
            print(
                f"[plugin-reconcile] '{playlist_name}' (pid={playlist_id}): "
                f"+{added} tracks (already in playlist: {result.get('already_present', 0)}, "
                f"unresolved: {unresolved})"
            )
        # Resolved + in der Playlist (frisch oder schon drin) → memoizen.
        # Unresolved Items bleiben ohne Memo und werden nachgezogen.
        # Guard: bei API-Fehler liefert add_tracks_to_playlist added=0 obwohl
        # to_add nicht leer war — dann NICHT memoizen, sonst gehen die Tracks
        # verloren. Erfolg ⇔ added + already_present deckt alle sub_ids ab.
        if added + result.get("already_present", 0) >= len(sub_ids):
            for it in resolved_items:
                jid = it.get("job_id")
                if jid:
                    memo_updates[jid].append(playlist_name)

    if memo_updates:
        from utils.job_store import bulk_merge_reconciled_playlists

        bulk_merge_reconciled_playlists(dict(memo_updates))

    if unresolved_total:
        print(
            f"[plugin-reconcile] {unresolved_total} track(s) across "
            f"{unresolved_playlists} playlist(s) not resolvable in Navidrome yet "
            f"(missing download or tag mismatch) — will retry"
        )

    return {"playlists": len(by_playlist), "tracks_added": total_added}


# Backward-Compat-Alias: existing Plugin-Sync-Code ruft die Funktion unter
# dem alten Namen auf. Beide Namen zeigen auf dieselbe Implementation —
# `_reconcile_imported_playlists` ist der semantisch breitere Name (deckt
# Plugin- und CSV-Import-Pfade ab), `_reconcile_plugin_playlists` bleibt
# als no-op-Alias damit Aufrufer nicht synchron migriert werden müssen.
_reconcile_plugin_playlists = _reconcile_imported_playlists


def _reconcile_import_library_matches(
    job_id: str,
    on_playlist_progress: Optional[Any] = None,
) -> Dict[str, int]:
    """Phase I-Edge-Case-Fix: für library_match-Tracks eines CSV-Imports
    direkt zu den Subsonic-Playlists hinzufügen.

    Hintergrund: `_reconcile_imported_playlists()` liest aus `download_jobs`,
    aber Library-Match-Tracks erzeugen keinen Download-Job (queue_all
    filtert auf result_type='matched'). Sie würden ohne diesen Helper
    nie zu ihren Subsonic-Playlists hinzugefügt — obwohl sie schon in
    Navidrome liegen und der User explizit `playlist`-Memberships im
    CSV angegeben hat.

    Diese Funktion ist job-scoped (kein Cutoff über Zeit, nur dieser
    eine Import) und idempotent (read-before-write in
    `add_tracks_to_playlist`).

    on_playlist_progress: optionaler Callable(idx, total, playlist_name)
    der bei jedem Playlist-Schritt aufgerufen wird — Worker nutzt das
    um die UI-Status-Message live mit dem aktuellen Reconcile-Schritt
    zu aktualisieren ("Reconciling playlist 42/197: Favorite Songs").
    """
    from collections import defaultdict

    rows = get_import_library_matches_with_playlists(job_id)
    if not rows:
        return {"playlists": 0, "tracks_added": 0, "library_tracks_processed": 0}

    by_playlist: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    for r in rows:
        artist = r["requested_artist"].strip()
        title = r["requested_title"].strip()
        if not artist or not title:
            continue
        for pl_name in r["playlist_names"]:
            by_playlist[pl_name].append({"artist": artist, "title": title})

    if not by_playlist:
        return {"playlists": 0, "tracks_added": 0, "library_tracks_processed": len(rows)}

    total_playlists = len(by_playlist)
    total_added = 0
    for idx, (playlist_name, items) in enumerate(by_playlist.items()):
        if on_playlist_progress is not None:
            try:
                on_playlist_progress(idx, total_playlists, playlist_name)
            except Exception:
                pass
        existing = navidrome_service.find_playlist_by_name(playlist_name)
        if existing:
            playlist_id = existing.get("id")
        else:
            playlist_id = navidrome_service.create_playlist(playlist_name)
        if not playlist_id:
            print(f"[csv-library-reconcile] could not get/create playlist '{playlist_name}'")
            continue

        # Subsonic-IDs auflösen — sollten alle existieren (Tracks sind ja
        # bereits in Library), aber falls Subsonic-Index noch nicht durchge-
        # zogen ist (frisch gescant), gibt's Misses wie im normalen Reconcile.
        sub_ids: List[str] = []
        unresolved = 0
        for it in items:
            sid = navidrome_service.find_track_id_by_artist_title(it["artist"], it["title"])
            if sid:
                sub_ids.append(sid)
            else:
                unresolved += 1
        if not sub_ids:
            print(
                f"[csv-library-reconcile] '{playlist_name}': "
                f"no resolvable subsonic IDs ({unresolved} unresolved of {len(items)})"
            )
            continue

        result = navidrome_service.add_tracks_to_playlist(playlist_id, sub_ids)
        added = result.get("added", 0)
        total_added += added
        print(
            f"[csv-library-reconcile] '{playlist_name}' (pid={playlist_id}): "
            f"+{added} library tracks (already in playlist: {result.get('already_present', 0)}, "
            f"unresolved: {unresolved})"
        )

    return {
        "playlists": len(by_playlist),
        "tracks_added": total_added,
        "library_tracks_processed": len(rows),
    }


def _check_mix_tracks_in_library(req: PluginMixDiscoveryRequest) -> List[Dict[str, str]]:
    """Synchroner Library-Lookup für die existing-Liste eines Mix-Discovery-Calls.

    Holt LB-Top-Recordings für das Genre, fragt pro Track navidrome_service
    ab, returnt nur die in-Library-vorhandenen Tracks mit ihrer Subsonic-ID.
    Diese Liste kommt direkt im Endpoint-Response zurück und wird vom Plugin
    im KVStore persistiert für die Build-Phase.

    Performance: ~25 Tracks × ~50 ms Subsonic-search3 = ~1.5 s. Bleibt damit
    klar im 30 s-Plugin-Hostlimit.
    """
    from services.discovery import lb_genre_top_recordings

    # Pool 2× count, weil viele Tracks NICHT in Library sind und wir trotzdem
    # genug existing für die Mix-Build-Phase brauchen wollen.
    pool_size = max(req.count * 2, 50)
    items = lb_genre_top_recordings(req.genre, count=pool_size)
    if not items:
        return []

    existing: List[Dict[str, str]] = []
    target_existing = int(req.count * (1.0 - req.discovery_ratio))
    for it in items:
        if len(existing) >= target_existing:
            break
        try:
            sid = navidrome_service.find_track_id_by_artist_title(
                it.get("artist", ""), it.get("title", "")
            )
            if sid:
                existing.append({
                    "subsonic_id": sid,
                    "artist": it.get("artist", ""),
                    "title": it.get("title", ""),
                })
        except Exception:
            continue
    return existing


def _run_plugin_mix_discovery(req: PluginMixDiscoveryRequest) -> None:
    """Background-Task hinter POST /api/plugin/mix/discovery.

    Holt LB-Top-Recordings pro Genre, dedupliziert gegen Library, queued
    fehlende Tracks (= discovery_ratio-Anteil) als download_jobs mit
    Mix-Markern (mix_name + navidrome_user) im Payload, sodass
    /api/plugin/finished-tracks sie später dem Mix zuordnen kann.

    Schreibt sich nicht in _plugin_sync_state, weil Mix-Runs unabhängig
    vom Default-Discovery-Pfad laufen — ein Mix-Run hat seinen eigenen
    Lebenszyklus (Wed-Discovery → Fr-Build).
    """
    from services.discovery import lb_genre_top_recordings, deezer_search_track

    started = _now_ms()
    pool_size = max(req.count * 2, 50)
    target_missing = int(req.count * req.discovery_ratio)

    try:
        items = lb_genre_top_recordings(req.genre, count=pool_size)
    except Exception as e:
        print(f"[plugin-mix-discovery] LB fetch failed: {e}")
        return

    if not items:
        print(f"[plugin-mix-discovery] no LB results for genre={req.genre!r}")
        return

    location = "navidrome"
    output_format = config.OUTPUT_FORMAT
    provider = "deezer"
    navidrome_path = resolve_navidrome_library_path_optional(None)
    run_id = f"plugin-mix-{req.navidrome_user}-{req.mix_name}-{started}"

    queued = 0
    skipped_existing = 0
    failed = 0

    for it in items:
        if queued >= target_missing:
            break
        artist = it.get("artist", "")
        title = it.get("title", "")
        if not artist or not title:
            continue

        # In-Library? Dann skip — der Track gehört zur "existing"-Liste, die der
        # Endpoint synchron zurückgegeben hat.
        try:
            if navidrome_service.find_track_id_by_artist_title(artist, title):
                skipped_existing += 1
                continue
        except Exception:
            pass

        # Deezer-Track auflösen, sodass wir eine ID für den Download-Worker haben.
        deezer_track = deezer_search_track(artist, title)
        if not deezer_track:
            failed += 1
            continue
        track_id = str(deezer_track.get("id", ""))
        if not track_id:
            failed += 1
            continue

        artist_obj = deezer_track.get("artist") or {}
        album_obj = deezer_track.get("album") or {}
        track_hint = {
            "id": track_id,
            "name": deezer_track.get("title", ""),
            "artist": artist_obj.get("name", ""),
            "album": album_obj.get("title", ""),
            "album_art": (
                album_obj.get("cover_xl")
                or album_obj.get("cover_big")
                or album_obj.get("cover_medium")
            ),
        }

        try:
            dup = get_duplicate_download_reason(
                track_id, provider, location, output_format,
                navidrome_library_path=navidrome_path,
            )
            if dup:
                skipped_existing += 1
                continue

            track_for_queue = _resolve_track_for_queue(track_id, provider, track_hint)
            payload_extra: Dict[str, Any] = {
                "provider": provider,
                "record_track_id": track_id,
                "location": location,
                "video_id": None,
                "output_format": output_format,
                "audio_quality": None,
                "metadata_provider": provider,
                "max_retries": 0,
                "navidrome_library_path": navidrome_path,
                "track": track_for_queue,
                # Mix-spezifische Marker — gelesen von /api/plugin/finished-tracks
                # wenn ein Mix-Build-Job die Tracks für seine Playlist sammelt.
                "plugin_mix_run_id": run_id,
                "plugin_mix_name": req.mix_name,
                "plugin_mix_navidrome_user": req.navidrome_user,
                "plugin_mix_genre": req.genre,
            }
            upsert_job(
                track_id,
                status="queued",
                message=f"Download queued (mix={req.mix_name})",
                progress=0,
                stage="queued",
                payload=payload_extra,
            )
            queued += 1
        except Exception as e:
            failed += 1
            print(f"[plugin-mix-discovery] queue fail track={track_id}: {e}")

    elapsed_ms = _now_ms() - started
    print(
        f"[plugin-mix-discovery] {req.mix_name!r} (genre={req.genre}) "
        f"done in {elapsed_ms}ms — pool={len(items)} "
        f"queued={queued} skipped_existing={skipped_existing} failed={failed}"
    )


def _existing_in_library(items: List[Dict], max_tracks: int) -> List[Dict[str, str]]:
    """Library-Lookup für eine Plugin-Trackliste ({artist, title}). Liefert die
    schon vorhandenen Tracks mit Subsonic-ID (Plugin persistiert sie im
    KVStore für die Build-Phase)."""
    existing: List[Dict[str, str]] = []
    for it in items[:max_tracks]:
        try:
            sid = navidrome_service.find_track_id_by_artist_title(
                it.get("artist", ""), it.get("title", "")
            )
            if sid:
                existing.append({
                    "subsonic_id": sid,
                    "artist": it.get("artist", ""),
                    "title": it.get("title", ""),
                })
        except Exception:
            continue
    return existing


def _check_lbweekly_tracks_in_library(
    req: "PluginLbWeeklyDiscoveryRequest",
) -> List[Dict[str, str]]:
    """Synchroner Library-Lookup für die existing-Liste eines LB-Weekly-Calls."""
    from services.discovery import lb_playlist_tracks
    items = lb_playlist_tracks(req.listenbrainz_user, req.source_patch, req.occurrence)
    return _existing_in_library(items, req.max_tracks)


def occ_tag(occurrence: int) -> str:
    return "cur" if occurrence == 0 else f"occ{occurrence}"


def _queue_plugin_sync_items(
    items: List[Dict],
    *,
    navidrome_user: str,
    playlist_name: str,
    location: str,
    max_tracks: int,
    run_id: str,
    log_tag: str,
) -> Dict[str, int]:
    """Dedupliziert eine Trackliste ({artist, title}) gegen die Library und
    queued fehlende Tracks als download_jobs mit den BESTEHENDEN sync-Markern
    (plugin_sync_playlist_name + plugin_sync_navidrome_user), sodass
    /api/plugin/finished-tracks + der Plugin-Reconcile sie unverändert der
    user-owned Subsonic-Playlist zuordnen."""
    from services.discovery import deezer_search_track

    location = location if location in ("local", "navidrome") else "navidrome"
    output_format = config.OUTPUT_FORMAT
    provider = "deezer"
    navidrome_path = resolve_navidrome_library_path_optional(None)

    queued = skipped = failed = 0
    for it in items[:max_tracks]:
        artist = (it.get("artist") or "").strip()
        title = (it.get("title") or "").strip()
        if not artist or not title:
            continue
        try:
            if navidrome_service.find_track_id_by_artist_title(artist, title):
                skipped += 1
                continue
        except Exception:
            pass
        deezer_track = deezer_search_track(artist, title)
        if not deezer_track:
            failed += 1
            continue
        track_id = str(deezer_track.get("id", ""))
        if not track_id:
            failed += 1
            continue
        artist_obj = deezer_track.get("artist") or {}
        album_obj = deezer_track.get("album") or {}
        track_hint = {
            "id": track_id, "name": deezer_track.get("title", ""),
            "artist": artist_obj.get("name", ""), "album": album_obj.get("title", ""),
            "album_art": (album_obj.get("cover_xl") or album_obj.get("cover_big")
                          or album_obj.get("cover_medium")),
        }
        try:
            if get_duplicate_download_reason(track_id, provider, location,
                                             output_format,
                                             navidrome_library_path=navidrome_path):
                skipped += 1
                continue
            track_for_queue = _resolve_track_for_queue(track_id, provider, track_hint)
            payload_extra = {
                "provider": provider, "record_track_id": track_id,
                "location": location, "video_id": None,
                "output_format": output_format, "audio_quality": None,
                "metadata_provider": provider, "max_retries": 0,
                "navidrome_library_path": navidrome_path,
                "track": track_for_queue,
                # BESTEHENDE sync-Marker — finished-tracks filtert exakt darauf.
                "plugin_sync_run_id": run_id,
                "plugin_sync_playlist_name": playlist_name,
                "plugin_sync_navidrome_user": navidrome_user,
            }
            upsert_job(track_id, status="queued",
                       message=f"Download queued ({log_tag}={playlist_name})",
                       progress=0, stage="queued", payload=payload_extra)
            queued += 1
        except Exception as e:
            failed += 1
            print(f"[plugin-{log_tag}] queue fail {track_id}: {e}")
    return {"queued": queued, "skipped": skipped, "failed": failed}


def _run_plugin_lbweekly_discovery(req: "PluginLbWeeklyDiscoveryRequest") -> None:
    """Background-Task hinter POST /api/plugin/lbweekly/discovery: zieht die
    LB-Playlist (source_patch+occurrence) und queued fehlende Tracks."""
    from services.discovery import lb_playlist_tracks

    started = _now_ms()
    items = lb_playlist_tracks(req.listenbrainz_user, req.source_patch, req.occurrence)
    if not items:
        print(f"[plugin-lbweekly] no LB tracks for {req.source_patch!r} occ={req.occurrence}")
        return

    run_id = f"plugin-lbweekly-{req.navidrome_user}-{req.source_patch}-{occ_tag(req.occurrence)}-{started}"
    c = _queue_plugin_sync_items(
        items, navidrome_user=req.navidrome_user, playlist_name=req.playlist_name,
        location=req.location, max_tracks=req.max_tracks, run_id=run_id,
        log_tag="lbweekly",
    )
    print(f"[plugin-lbweekly] {req.playlist_name!r} done in {_now_ms()-started}ms — "
          f"pool={len(items)} queued={c['queued']} skipped={c['skipped']} failed={c['failed']}")


def _lbfresh_items(req: "PluginLbFreshDiscoveryRequest") -> List[Dict]:
    from services.discovery import lb_fresh_release_tracks
    return lb_fresh_release_tracks(
        req.listenbrainz_user, days=req.days, token=req.listenbrainz_token,
        max_releases=req.max_releases, tracks_per_release=req.tracks_per_release,
    )


def _run_plugin_lbfresh_discovery(req: "PluginLbFreshDiscoveryRequest") -> None:
    """Background-Task hinter POST /api/plugin/lbfresh/discovery: löst die
    LB-Fresh-Releases zu Tracks auf und queued fehlende."""
    started = _now_ms()
    items = _lbfresh_items(req)
    if not items:
        print(f"[plugin-lbfresh] no fresh releases for {req.listenbrainz_user!r}")
        return

    run_id = f"plugin-lbfresh-{req.navidrome_user}-{started}"
    c = _queue_plugin_sync_items(
        items, navidrome_user=req.navidrome_user, playlist_name=req.playlist_name,
        location=req.location, max_tracks=req.max_tracks, run_id=run_id,
        log_tag="lbfresh",
    )
    print(f"[plugin-lbfresh] {req.playlist_name!r} done in {_now_ms()-started}ms — "
          f"pool={len(items)} queued={c['queued']} skipped={c['skipped']} failed={c['failed']}")


@router.post("/api/plugin/mix/discovery")
async def plugin_mix_discovery(
    req: PluginMixDiscoveryRequest,
    background_tasks: BackgroundTasks,
    _: None = Depends(require_token),
):
    """Plugin-Trigger für Genre-basierte Mixes (Wed-Discovery-Cron-Pfad).

    Returnt sofort mit der Liste der bereits-in-Library-vorhandenen Tracks
    (für die Plugin-Build-Phase). Fehlende Tracks werden im Hintergrund in
    die Download-Queue gelegt, mit Mix-Markern im Payload (mix_name +
    navidrome_user). Beim Build-Cron (Fr) holt das Plugin sich die
    inzwischen-fertigen Tracks via /api/plugin/finished-tracks und mischt
    sie mit den existing tracks zur finalen Playlist.

    Trotz feuer-und-vergiss: die existing-Liste muss synchron berechnet
    werden, weil das Plugin sie für die Build-Phase im KVStore speichern
    muss. Library-Lookup per Navidrome-search3 ist schnell genug
    (~50ms/Track × 25 = 1-2 s) — bleibt im 30-s-Plugin-Limit.
    """
    background_tasks.add_task(_run_plugin_mix_discovery, req)
    # Synchroner Library-Check für die existing-Liste — Plugin braucht das
    # für KVStore-Persistierung
    existing = _check_mix_tracks_in_library(req)
    return {
        "started": True,
        "message": "mix discovery + queueing missing tracks in background",
        "existing": existing,
    }


@router.post("/api/plugin/lbweekly/discovery")
async def plugin_lbweekly_discovery(
    req: PluginLbWeeklyDiscoveryRequest,
    background_tasks: BackgroundTasks,
    _: None = Depends(require_token),
):
    """Plugin-Trigger für eine LB-'createdfor'-Playlist. Queued fehlende
    Tracks im Hintergrund (mit sync-Markern) und liefert synchron die
    bereits-in-Library-Liste für die Plugin-Build-Phase.

    ``rotated_at_ms`` ist der Zeitpunkt der letzten LB-Wochen-Rotation (0 =
    unbekannt). Das Plugin fragt finished-tracks damit ab und ersetzt die
    Playlist, statt Tracks älterer LB-Versionen weiter anzuhängen."""
    from services.discovery import lb_playlist_rotated_at_ms
    background_tasks.add_task(_run_plugin_lbweekly_discovery, req)
    existing = _check_lbweekly_tracks_in_library(req)
    rotated_at_ms = lb_playlist_rotated_at_ms(req.listenbrainz_user, req.source_patch)
    return {"started": True,
            "message": "lbweekly discovery + queueing missing tracks in background",
            "existing": existing,
            "rotated_at_ms": rotated_at_ms}


@router.post("/api/plugin/lbfresh/discovery")
async def plugin_lbfresh_discovery(
    req: PluginLbFreshDiscoveryRequest,
    background_tasks: BackgroundTasks,
    _: None = Depends(require_token),
):
    """Plugin-Trigger für die LB-Fresh-Releases eines Users. Queued fehlende
    Tracks im Hintergrund (mit sync-Markern) und liefert synchron die
    bereits-in-Library-Liste für die Plugin-Build-Phase.

    Die Release→Track-Auflösung kostet Deezer-Calls pro Release, deshalb
    läuft der synchrone Teil im Threadpool; das Ergebnis ist in
    services.discovery gecached, der Background-Task rechnet nicht neu."""
    from starlette.concurrency import run_in_threadpool

    def _existing() -> List[Dict[str, str]]:
        return _existing_in_library(_lbfresh_items(req), req.max_tracks)

    existing = await run_in_threadpool(_existing)
    background_tasks.add_task(_run_plugin_lbfresh_discovery, req)
    return {"started": True,
            "message": "lbfresh discovery + queueing missing tracks in background",
            "existing": existing}


@router.get("/api/plugin/finished-tracks", dependencies=[Depends(require_token)])
async def plugin_finished_tracks(
    navidrome_user: str = Query(..., min_length=1),
    since_days: int = Query(60, ge=1, le=365),
    playlist_name: Optional[str] = Query(None),
    limit: int = Query(25, ge=1, le=200),
    since_ms: Optional[int] = Query(None, ge=0),
):
    """Liefert die heruntergeladenen Tracks eines Plugin-Sync-Runs für einen
    bestimmten Navidrome-User — wird vom Plugin im Reconcile-Task abgefragt
    um die User-eigene Subsonic-Playlist zu erstellen.

    Filter:
      - status='completed' (Worker hat den Track erfolgreich runtergeladen)
      - payload.plugin_sync_navidrome_user == ``navidrome_user``
      - optional: payload.plugin_sync_playlist_name == ``playlist_name``
      - created_at_ms innerhalb der letzten ``since_days`` und, falls
        gesetzt, >= ``since_ms`` (LB-Weekly: nur Tracks, die seit der letzten
        LB-Rotation für diese Playlist gequeued wurden)
      - max ``limit`` Tracks pro Call (Default 25), damit der Plugin-
        Reconcile-Task nicht im 30 s-Hostlimit hängt. Reconcile holt sich
        beim nächsten Cron-Trigger den Rest.

    **Subsonic-ID-Auflösung passiert hier serverseitig** mit Admin-Auth: für
    jeden Track wird ``find_track_id_by_artist_title`` einmalig aufgerufen,
    das Ergebnis im payload gecached und in folgenden Calls direkt geliefert.
    Damit muss das Plugin keine search3-Calls mehr pro Track machen, was
    sonst den 30 s-Plugin-Timeout sprengen würde.

    Read-only — kein Token erforderlich (analog /api/plugin/sync-status)."""
    import json as _json

    cutoff_ms = _now_ms() - since_days * 24 * 3600 * 1000
    if since_ms:
        cutoff_ms = max(cutoff_ms, since_ms)
    conn = _db()
    try:
        rows = conn.execute(
            """
            SELECT job_id, payload_json, updated_at_ms
              FROM download_jobs
             WHERE status = 'completed'
               AND created_at_ms >= ?
               AND payload_json LIKE '%plugin_sync_navidrome_user%'
             ORDER BY updated_at_ms DESC
            """,
            (cutoff_ms,),
        ).fetchall()
    finally:
        conn.close()

    items = []
    # Track die noch keine cached subsonic_id haben — nach dem Loop einmal
    # zurück in download_jobs.payload_json schreiben.
    payload_updates: List[tuple] = []
    for r in rows:
        if len(items) >= limit:
            break
        if not r["payload_json"]:
            continue
        try:
            payload = _json.loads(r["payload_json"])
        except Exception:
            continue
        if payload.get("plugin_sync_navidrome_user") != navidrome_user:
            continue
        if playlist_name and payload.get("plugin_sync_playlist_name") != playlist_name:
            continue
        track_obj = payload.get("track") or {}
        artist = (track_obj.get("artist") or "").strip()
        title = (track_obj.get("name") or "").strip()
        if not artist or not title:
            continue

        # Subsonic-ID aus dem Cache (= payload-Feld). Wenn nicht da, jetzt
        # auflösen und in payload speichern für den nächsten Reconcile.
        sub_id = payload.get("subsonic_track_id") or ""
        if not sub_id:
            try:
                resolved = navidrome_service.find_track_id_by_artist_title(artist, title)
                if resolved:
                    sub_id = resolved
                    payload["subsonic_track_id"] = resolved
                    payload_updates.append((_json.dumps(payload), r["job_id"]))
            except Exception as e:
                # Subsonic-Probleme sind kein Showstopper — Track kommt beim
                # nächsten Reconcile-Lauf wieder dran.
                print(f"[finished-tracks] subsonic lookup failed for {r['job_id']}: {e}")

        items.append({
            "deezer_id": r["job_id"],
            "artist": artist,
            "title": title,
            "playlist_name": payload.get("plugin_sync_playlist_name"),
            "completed_at_ms": r["updated_at_ms"],
            "subsonic_track_id": sub_id,
        })

    # Cache-Updates persistieren (idempotent, ein einziger Trip).
    if payload_updates:
        upd_conn = _db()
        try:
            upd_conn.executemany(
                "UPDATE download_jobs SET payload_json = ? WHERE job_id = ?",
                payload_updates,
            )
            upd_conn.commit()
        finally:
            upd_conn.close()

    return {
        "items": items,
        "count": len(items),
        "navidrome_user": navidrome_user,
        "since_days": since_days,
        "limit": limit,
    }
