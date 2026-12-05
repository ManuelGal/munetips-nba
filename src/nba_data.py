"""
Extractor de datos NBA, Estadísticas Reales de Temporada (ESPN Overview API),
Depth Charts reales y Monitor de Bajas / Lesiones 100% compatible con la nube.
- Consulta `/depthcharts`, `/roster` y `/athletes/{id}/overview` de ESPN API para obtener
  minutos promedio reales (`MIN`) y tasas empíricas por minuto (`PTS/min`, `REB/min`, `AST/min`)
  sin bloqueos de IP y con consumo de 0 tokens LLM.
"""
import json
import os
import re
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional
import config


HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}


@dataclass
class PlayerStatsProfile:
    player_id: str
    player_name: str
    team_abbr: str
    position: str               # "PG" | "SG" | "SF" | "PF" | "C" | "G" | "F"
    is_starter: bool
    avg_minutes: float
    pts_per_min: float
    reb_per_min: float
    ast_per_min: float
    injury_status: str          # "ACTIVE" | "OUT" | "DOUBTFUL" | "QUESTIONABLE"
    injury_detail: str = ""
    is_newly_out: bool = False  # True si acaba de pasar a OUT/DOUBTFUL en esta ventana
    minutes_cap_news: Optional[float] = None
    has_real_stats: bool = False
    is_two_way: bool = False


@dataclass
class NBAGameContext:
    game_id: str
    home_team: str
    away_team: str
    home_team_full: str
    away_team_full: str
    start_time_utc: str
    home_spread: float
    estimated_pace: float
    newly_out_starters: list[PlayerStatsProfile]
    active_players: dict[str, PlayerStatsProfile]


def _http_get_json(url: str, timeout: int = 12) -> dict:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        limpio = str(val).replace(",", "").strip()
        if not limpio or limpio == "--":
            return default
        return float(limpio)
    except Exception:
        return default


def normalizar_nombre(nombre: str) -> str:
    reemplazos = {
        ".": "",
        "'": "",
        "-": " ",
        " jr": "",
        " sr": "",
        " iii": "",
        " ii": "",
        " iv": "",
    }
    limpio = nombre.lower().strip()
    for k, v in reemplazos.items():
        limpio = limpio.replace(k, v)
    return " ".join(limpio.split())


def cargar_cache_lesiones() -> dict[str, Any]:
    if not os.path.exists(config.STATE_CACHE_FILE):
        return {}
    try:
        with open(config.STATE_CACHE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def guardar_cache_lesiones(estado: dict[str, Any]) -> None:
    os.makedirs(config.DATA_DIR, exist_ok=True)
    with open(config.STATE_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(estado, f, indent=2, ensure_ascii=False)


def _evaluar_transicion_lesion(
    prev_entry: Any,
    current_status: str,
    hoy_str: str,
) -> tuple[bool, dict[str, Any]]:
    """
    Evalúa de forma retrocompatible (soporta `str` legado o `dict` con `last_out_date`)
    si un jugador acaba de pasar genuinamente a OUT/DOUBTFUL hoy, ignorando el vaivén
    diario de ESPN (OUT -> QUESTIONABLE/Day-To-Day -> OUT) dentro de una ventana de 5 días.
    """
    if isinstance(prev_entry, dict):
        prev_status = prev_entry.get("status")
        prev_last_out = prev_entry.get("last_out_date")
    elif isinstance(prev_entry, str):
        prev_status = prev_entry
        prev_last_out = hoy_str if prev_entry in ("OUT", "DOUBTFUL") else None
    else:
        prev_status = None
        prev_last_out = None

    estuvo_out_reciente = False
    if prev_last_out:
        try:
            dt_prev = datetime.strptime(str(prev_last_out)[:10], "%Y-%m-%d").date()
            dt_hoy = datetime.strptime(hoy_str[:10], "%Y-%m-%d").date()
            if 0 <= (dt_hoy - dt_prev).days <= 5:
                estuvo_out_reciente = True
        except Exception:
            pass

    es_nueva_baja = False
    if current_status in ("OUT", "DOUBTFUL"):
        if prev_status in ("ACTIVE", "QUESTIONABLE") and not estuvo_out_reciente:
            es_nueva_baja = True
        new_last_out = hoy_str
    else:
        new_last_out = prev_last_out

    nuevo_registro = {
        "status": current_status,
        "last_out_date": new_last_out,
    }
    return es_nueva_baja, nuevo_registro


def _cargar_cache_stats() -> dict[str, dict]:
    if not os.path.exists(config.PLAYER_STATS_CACHE_FILE):
        return {}
    try:
        with open(config.PLAYER_STATS_CACHE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            # Sanitizar minutos_cap heredados de la regex antigua para evitar falsos topes
            for v in data.values():
                if isinstance(v, dict):
                    v["minutes_cap"] = None
            return data
    except Exception:
        return {}


def _guardar_cache_stats(cache: dict[str, dict]) -> None:
    os.makedirs(config.DATA_DIR, exist_ok=True)
    with open(config.PLAYER_STATS_CACHE_FILE, "w", encoding="utf-8") as f:
        json.dump(cache, f, indent=2, ensure_ascii=False)


def _extraer_tope_minutos_de_texto(texto: str) -> Optional[float]:
    if not texto:
        return None
    t_low = texto.lower()
    if "unrestricted" in t_low or "no restriction" in t_low or "no minute" in t_low or "without restriction" in t_low:
        return None
    if not any(k in t_low for k in ("restriction", "limit", "cap", "restricted")):
        return None
    # Solo buscar frases explícitas de restricción médica vigente, e.g.:
    # "on a 24-minute restriction", "minute limit of 20", "capped at 25 minutes"
    # NUNCA coincidir con oraciones pasadas ("was on a...") ni negaciones ("no 20-minute restriction")
    patrones = [
        r"(?:restriction|limit|capped|restricted)\s+(?:of|to|around|at)?\s*(\d{2})\s*(?:-\s*(\d{2}))?\s*min",
        r"(\d{2})\s*(?:-\s*(\d{2}))?\s*(?:-|\s)?\s*min(?:ute)?s?\s*(?:restriction|limit|cap|capped|restricted)",
    ]
    negaciones_previas = ("no ", "not ", "without ", "zero ", "lifted", "cleared", "was on ", "had a ")
    for pat in patrones:
        for m in re.finditer(pat, t_low):
            prefijo = t_low[max(0, m.start() - 30):m.start()]
            if any(neg in prefijo for neg in negaciones_previas):
                continue
            val = _safe_float(m.group(2) or m.group(1), 0.0)
            if 14.0 <= val <= 32.0:
                return val
    return None


def _es_nota_rotowire_vigente(rotowire: dict, max_dias: int = 4) -> bool:
    """
    Evita reutilizar notas viejas de Rotowire (ej. restricción de minutos de hace 10 días
    cuando el jugador ya superó su regreso) verificando la fecha de publicación si está presente.
    """
    if not isinstance(rotowire, dict):
        return False
    raw_dt = rotowire.get("published") or rotowire.get("lastModified") or rotowire.get("date")
    if not raw_dt:
        return True
    try:
        dt_pub = datetime.fromisoformat(str(raw_dt).replace("Z", "+00:00"))
        if dt_pub.tzinfo is None:
            dt_pub = dt_pub.replace(tzinfo=timezone.utc)
        edad_dias = (datetime.now(timezone.utc) - dt_pub).total_seconds() / 86400.0
        return edad_dias <= float(max_dias)
    except Exception:
        return True


def _extraer_forma_reciente_l10(data: dict) -> Optional[tuple[float, float, float, float]]:
    """
    Extrae el promedio real de los últimos juegos disputados (hasta L10) desde el bloque
    `gameLog` de ESPN Overview API para capturar cambios recientes de rol/minutos.
    Devuelve (l10_min, l10_pts_pm, l10_reb_pm, l10_ast_pm) o None si hay < 3 juegos válidos.
    """
    gl = data.get("gameLog", {})
    if not isinstance(gl, dict):
        return None
    gl_stats = gl.get("statistics", [])
    if not isinstance(gl_stats, list) or not gl_stats:
        return None
    bloque = gl_stats[0] if isinstance(gl_stats[0], dict) else {}
    gl_names = [str(n).upper() for n in (bloque.get("names") or gl.get("names") or [])]
    gl_labels = [str(n).upper() for n in (bloque.get("labels") or gl.get("labels") or [])]
    eventos = bloque.get("events", [])
    if not isinstance(eventos, list) or not eventos:
        return None

    claves = gl_labels if gl_labels else gl_names
    if not claves:
        return None

    mins_list: list[float] = []
    pts_list: list[float] = []
    reb_list: list[float] = []
    ast_list: list[float] = []

    for ev in eventos[:10]:
        vals = ev.get("stats", []) if isinstance(ev, dict) else []
        if not vals or len(vals) != len(claves):
            continue
        m_ev = {k: v for k, v in zip(claves, vals)}
        m_val = _safe_float(m_ev.get("MIN") or m_ev.get("AVGMINUTES"), 0.0)
        if m_val < 8.0:
            continue
        mins_list.append(m_val)
        pts_list.append(_safe_float(m_ev.get("PTS") or m_ev.get("AVGPOINTS"), 0.0))
        reb_list.append(_safe_float(m_ev.get("REB") or m_ev.get("AVGREBOUNDS"), 0.0))
        ast_list.append(_safe_float(m_ev.get("AST") or m_ev.get("AVGASSISTS"), 0.0))

    if len(mins_list) < 3:
        return None

    tot_min = sum(mins_list)
    if tot_min <= 0:
        return None
    avg_min_l10 = tot_min / len(mins_list)
    return (
        round(avg_min_l10, 2),
        round(sum(pts_list) / tot_min, 4),
        round(sum(reb_list) / tot_min, 4),
        round(sum(ast_list) / tot_min, 4),
    )


def _combinar_temporada_y_forma_reciente(
    season_tuple: tuple[float, float, float, float],
    l10_tuple: Optional[tuple[float, float, float, float]],
    peso_l10: float = 0.65,
) -> tuple[float, float, float, float]:
    """
    Combina el promedio de temporada con la forma reciente L10 (65% L10 / 35% Temporada)
    para evitar sesgos por roles antiguos de inicio de temporada.
    """
    if not l10_tuple:
        return season_tuple
    w = min(0.85, max(0.0, peso_l10))
    s_min, s_pts, s_reb, s_ast = season_tuple
    r_min, r_pts, r_reb, r_ast = l10_tuple
    return (
        round((w * r_min) + ((1.0 - w) * s_min), 2),
        round((w * r_pts) + ((1.0 - w) * s_pts), 4),
        round((w * r_reb) + ((1.0 - w) * s_reb), 4),
        round((w * r_ast) + ((1.0 - w) * s_ast), 4),
    )


def obtener_estadisticas_reales_jugador(
    player_id: str,
    pos_abbr: str,
    es_titular: bool,
    es_segunda_unidad: bool,
    cache_stats: dict[str, dict],
) -> tuple[float, float, float, float, Optional[float], bool]:
    """
    Consulta el endpoint público `athletes/{id}/overview` de ESPN para obtener los promedios
    reales de la temporada actual + forma reciente L10 (65/35) y calcular tasas empíricas por minuto.
    Usa caché en disco por día para evitar llamadas redundantes.
    """
    hoy_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    cached = cache_stats.get(player_id)
    if cached and cached.get("date") == hoy_str and cached.get("has_real_stats"):
        return (
            _safe_float(cached.get("avg_minutes"), 28.0),
            _safe_float(cached.get("pts_per_min"), 0.45),
            _safe_float(cached.get("reb_per_min"), 0.18),
            _safe_float(cached.get("ast_per_min"), 0.12),
            cached.get("minutes_cap"),
            True,
        )

    # Valores de respaldo por posición solo si el jugador es novato sin partidos o falla la red
    fallback_min = 31.5 if es_titular else (22.0 if es_segunda_unidad else 14.0)
    if pos_abbr in ("C", "PF", "F-C"):
        fb_pts, fb_reb, fb_ast = 0.46, 0.27, 0.08
    elif pos_abbr in ("PG", "G"):
        fb_pts, fb_reb, fb_ast = 0.48, 0.12, 0.21
    else:
        fb_pts, fb_reb, fb_ast = 0.45, 0.17, 0.11

    if not player_id:
        return fallback_min, fb_pts, fb_reb, fb_ast, None, False

    url = f"https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/{player_id}/overview"
    try:
        data = _http_get_json(url, timeout=8)
        stats_block = data.get("statistics", {})
        names = stats_block.get("names", [])
        splits = stats_block.get("splits", [])

        # Soportar estructura anidada `categories` si ESPN la devuelve así para ciertos perfiles
        if (not names or not splits) and isinstance(stats_block.get("categories"), list):
            cats = stats_block["categories"]
            if cats:
                names = cats[0].get("names", names)
                splits = cats[0].get("splits", splits)

        elegida = None
        for sp in splits:
            if "regular" in (sp.get("displayName") or "").lower():
                elegida = sp.get("stats", [])
                break
        if not elegida and splits:
            elegida = splits[0].get("stats", [])

        min_cap = None
        rotowire = data.get("rotowire", {})
        if isinstance(rotowire, dict) and _es_nota_rotowire_vigente(rotowire, max_dias=4):
            story = (rotowire.get("story") or "") + " " + (rotowire.get("headline") or "")
            min_cap = _extraer_tope_minutos_de_texto(story)

        if names and elegida and len(names) == len(elegida):
            mapa = {str(k).upper(): v for k, v in zip(names, elegida)}
            labels = stats_block.get("labels", [])
            if labels and len(labels) == len(elegida):
                for lk, lv in zip(labels, elegida):
                    mapa[str(lk).upper()] = lv

            gp = _safe_float(mapa.get("GP") or mapa.get("GAMESPLAYED"), 0.0)
            avg_min = _safe_float(mapa.get("MIN") or mapa.get("AVGMINUTES"), 0.0)
            avg_pts = _safe_float(mapa.get("PTS") or mapa.get("AVGPOINTS"), 0.0)
            avg_reb = _safe_float(mapa.get("REB") or mapa.get("AVGREBOUNDS"), 0.0)
            avg_ast = _safe_float(mapa.get("AST") or mapa.get("AVGASSISTS"), 0.0)

            if gp >= 1 and avg_min >= 8.0:
                season_tuple = (
                    round(avg_min, 2),
                    round(avg_pts / avg_min, 4),
                    round(avg_reb / avg_min, 4),
                    round(avg_ast / avg_min, 4),
                )
                l10_tuple = _extraer_forma_reciente_l10(data)
                final_min, pts_pm, reb_pm, ast_pm = _combinar_temporada_y_forma_reciente(
                    season_tuple, l10_tuple, peso_l10=0.65
                )
                cache_stats[player_id] = {
                    "date": hoy_str,
                    "avg_minutes": final_min,
                    "pts_per_min": pts_pm,
                    "reb_per_min": reb_pm,
                    "ast_per_min": ast_pm,
                    "minutes_cap": min_cap,
                    "has_real_stats": True,
                }
                return final_min, pts_pm, reb_pm, ast_pm, min_cap, True
    except Exception:
        pass

    return fallback_min, fb_pts, fb_reb, fb_ast, None, False


def _obtener_mapa_depth_chart(team_id: str) -> tuple[set[str], set[str]]:
    """
    Consulta el Depth Chart oficial del equipo para saber quiénes son los 5 titulares reales (rank 0)
    y quiénes son la segunda unidad directa (rank 1), evitando el orden alfabético del roster.
    """
    starters_norm: set[str] = set()
    second_unit_norm: set[str] = set()
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/depthcharts"
    try:
        data = _http_get_json(url)
        charts = data.get("depthchart", [])
        if charts:
            positions = charts[0].get("positions", {})
            for pos_obj in positions.values():
                aths = pos_obj.get("athletes", [])
                if len(aths) >= 1:
                    n0 = aths[0].get("displayName") or aths[0].get("fullName", "")
                    if n0:
                        starters_norm.add(normalizar_nombre(n0))
                if len(aths) >= 2:
                    n1 = aths[1].get("displayName") or aths[1].get("fullName", "")
                    if n1:
                        second_unit_norm.add(normalizar_nombre(n1))
    except Exception:
        pass
    return starters_norm, second_unit_norm


def obtener_roster_y_bajas_equipo(
    team_id: str,
    team_abbr: str,
    cache_stats: dict[str, dict],
) -> list[PlayerStatsProfile]:
    """
    Descarga el roster activo, cruza con el Depth Chart real y con las estadísticas reales de temporada
    de ESPN (`athletes/{id}/overview`) para los jugadores de rotación.
    """
    starters_norm, second_unit_norm = _obtener_mapa_depth_chart(team_id)
    url = f"https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/{team_id}/roster"
    try:
        data = _http_get_json(url)
    except Exception:
        return []

    perfiles: list[PlayerStatsProfile] = []
    athletes = data.get("athletes", [])

    for ath in athletes:
        nombre = ath.get("fullName") or ath.get("displayName", "")
        if not nombre:
            continue
        norm = normalizar_nombre(nombre)
        pid = str(ath.get("id", ""))

        injuries = ath.get("injuries", [])
        status = "ACTIVE"
        detail = ""
        if injuries:
            raw_status = (injuries[0].get("status") or "").upper()
            detail = injuries[0].get("shortComment") or injuries[0].get("longComment") or ""
            if "OUT" in raw_status or "IR" in raw_status:
                status = "OUT"
            elif "DOUBT" in raw_status:
                status = "DOUBTFUL"
            elif "QUEST" in raw_status or "DAY" in raw_status or "GTD" in raw_status:
                status = "QUESTIONABLE"

        contract_info = str(ath.get("contract", "")).lower()
        experience = _safe_float(ath.get("experience", {}).get("years", 1), 1.0)
        salary = _safe_float(ath.get("salary", 2000000), 2000000.0)
        is_two_way = ("two-way" in contract_info) or (experience == 0 and salary < 600000)

        es_titular = norm in starters_norm
        es_segunda_unidad = norm in second_unit_norm
        pos_abbr = (ath.get("position", {}).get("abbreviation") or "G").upper()

        # Consultar estadísticas reales de temporada para todos los jugadores que no sean two-way
        if not is_two_way:
            avg_min, pts_rate, reb_rate, ast_rate, min_cap, has_real = obtener_estadisticas_reales_jugador(
                player_id=pid,
                pos_abbr=pos_abbr,
                es_titular=es_titular,
                es_segunda_unidad=es_segunda_unidad,
                cache_stats=cache_stats,
            )
        else:
            avg_min = 12.0
            pts_rate, reb_rate, ast_rate = 0.40, 0.15, 0.10
            min_cap = None
            has_real = False

        if min_cap is None and detail:
            min_cap = _extraer_tope_minutos_de_texto(detail)

        perfiles.append(
            PlayerStatsProfile(
                player_id=pid,
                player_name=nombre,
                team_abbr=team_abbr,
                position=pos_abbr,
                is_starter=es_titular or (avg_min >= 28.0),
                avg_minutes=avg_min,
                pts_per_min=pts_rate,
                reb_per_min=reb_rate,
                ast_per_min=ast_rate,
                injury_status=status,
                injury_detail=detail,
                is_newly_out=False,
                minutes_cap_news=min_cap,
                has_real_stats=has_real,
                is_two_way=is_two_way,
            )
        )

    return perfiles


def obtener_contexto_partidos_hoy() -> list[NBAGameContext]:
    url_scoreboard = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
    try:
        sb = _http_get_json(url_scoreboard)
    except Exception as exc:
        print(f"[WARN] No se pudo consultar el scoreboard de NBA: {exc}")
        return []

    cache_previa = cargar_cache_lesiones()
    cache_stats = _cargar_cache_stats()
    primer_escaneo = len(cache_previa) == 0
    nuevo_estado_lesiones = dict(cache_previa)
    partidos_contexto: list[NBAGameContext] = []

    total_activos_reales = 0
    total_activos_fallback = 0

    for ev in sb.get("events", []):
        game_id = str(ev.get("id", ""))
        start_time = ev.get("date", datetime.now(timezone.utc).isoformat())
        comps = ev.get("competitions", [])
        if not comps:
            continue
        comp = comps[0]

        competitors = comp.get("competitors", [])
        if len(competitors) < 2:
            continue

        home_team_abbr = ""
        away_team_abbr = ""
        home_team_full = ""
        away_team_full = ""
        for team_entry in competitors:
            team_obj = team_entry.get("team", {})
            t_abbr = team_obj.get("abbreviation", "NBA")
            t_full = team_obj.get("displayName", t_abbr)
            if team_entry.get("homeAway") == "home":
                home_team_abbr = t_abbr
                home_team_full = t_full
            else:
                away_team_abbr = t_abbr
                away_team_full = t_full

        home_spread = 0.0
        odds_list = comp.get("odds", [])
        if odds_list:
            details = (odds_list[0].get("details") or "").strip()
            try:
                partes = details.split()
                if len(partes) == 2:
                    fav_abbr = partes[0].upper().strip()
                    val_spread = abs(_safe_float(partes[1], 0.0))
                    # En ESPN details viene como "BOS -11.5" (el equipo nombrado es el favorito)
                    if fav_abbr == away_team_abbr.upper().strip():
                        # Si el favorito es el visitante, el local es underdog (+val_spread)
                        home_spread = val_spread
                    else:
                        # Si el favorito es el local, el local tiene spread negativo (-val_spread)
                        home_spread = -val_spread
            except Exception:
                home_spread = 0.0

        newly_out_starters: list[PlayerStatsProfile] = []
        active_players: dict[str, PlayerStatsProfile] = {}

        hoy_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        for team_entry in competitors:
            team_obj = team_entry.get("team", {})
            t_id = str(team_obj.get("id", ""))
            t_abbr = team_obj.get("abbreviation", "NBA")

            perfiles = obtener_roster_y_bajas_equipo(t_id, t_abbr, cache_stats)
            for p in perfiles:
                clave_norm = normalizar_nombre(p.player_name)
                prev_entry = cache_previa.get(clave_norm)
                es_nueva_baja, nuevo_reg = _evaluar_transicion_lesion(
                    prev_entry, p.injury_status, hoy_str
                )
                nuevo_estado_lesiones[clave_norm] = nuevo_reg

                if p.injury_status in ("OUT", "DOUBTFUL") and p.has_real_stats and p.avg_minutes >= 20.0:
                    if es_nueva_baja:
                        p.is_newly_out = True
                        p.injury_detail = f"RECIÉN DESCARTADO ({p.injury_status}) — " + p.injury_detail
                    newly_out_starters.append(p)
                elif p.injury_status in ("ACTIVE", "QUESTIONABLE"):
                    active_players[clave_norm] = p
                    if p.has_real_stats:
                        total_activos_reales += 1
                    else:
                        total_activos_fallback += 1

        partidos_contexto.append(
            NBAGameContext(
                game_id=game_id,
                home_team=home_team_abbr,
                away_team=away_team_abbr,
                home_team_full=home_team_full,
                away_team_full=away_team_full,
                start_time_utc=start_time,
                home_spread=home_spread,
                estimated_pace=config.LEAGUE_AVG_PACE,
                newly_out_starters=newly_out_starters,
                active_players=active_players,
            )
        )

    print(
        f"[NBA DATA] Estadísticas reales ESPN cargadas para jugadores activos: "
        f"{total_activos_reales} reales / {total_activos_fallback} fallback"
    )
    guardar_cache_lesiones(nuevo_estado_lesiones)
    _guardar_cache_stats(cache_stats)
    return partidos_contexto
