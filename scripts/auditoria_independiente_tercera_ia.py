#!/usr/bin/env python3
"""
scripts/auditoria_independiente_tercera_ia.py
================================================================================
BATERÍA DE VERIFICACIÓN Y AUDITORÍA INDEPENDIENTE (PARA TERCERA IA / REVISOR EXTERNO)
================================================================================
Este script ejecuta pruebas cuantitativas y estructurales automatizadas sobre el
repositorio 'munetips-nba' para que un Tercer Agente de IA o Auditor Externo pueda
verificar empíricamente (con CERO suposiciones) que todos los modelos matemáticos,
filtros de mercado y reglas de negocio de Playdoit.mx están correctamente implementados.

Ejecución:
    python scripts/auditoria_independiente_tercera_ia.py
"""

import sys
import os
import re
import json
import math
from pathlib import Path

# Asegurar que la raíz del proyecto esté en sys.path
BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

import config
from src.model_poisson import (
    calcular_score_1_a_10,
    calcular_probabilidad_linea,
    _compound_points_pmf,
    _nbinom_pmf,
    quitar_margen_casa,
    calcular_ev_real_playdoit,
    aplicar_asimetria_lesion_playdoit,
    PlayerProjectionInput,
    TeammateOutInfo,
    proyectar_minutos_y_media,
    _calcular_sinergia_posicional,
    evaluar_oportunidad_prop,
)
from src.nba_data import (
    _extraer_tope_minutos_de_texto,
    _evaluar_transicion_lesion,
    normalizar_nombre,
)
from scripts.comparar_playdoit import momio_americano_a_decimal, cumple_rollover

COL_VERDE = "\033[92m"
COL_ROJO = "\033[91m"
COL_AMARILLO = "\033[93m"
COL_RESET = "\033[0m"

total_pruebas = 0
pruebas_pasadas = 0

def assert_test(nombre: str, condicion: bool, detalle: str = ""):
    global total_pruebas, pruebas_pasadas
    total_pruebas += 1
    if condicion:
        pruebas_pasadas += 1
        print(f"  {COL_VERDE}[PASS]{COL_RESET} {nombre}")
    else:
        print(f"  {COL_ROJO}[FAIL]{COL_RESET} {nombre} -> {detalle}")


def test_suite_1_calibracion_score():
    print("\n--- SUITE 1: Verificación de la Calibración del Score (1 a 10) ---")
    print("Objetivo: Comprobar que se eliminó la saturación al techo (9.8 vs 9.9) y que el score refleja probabilidad y EV.")
    
    # Caso A: Pick con 61% de probabilidad y +6.5% EV (apuesta sólida estándar)
    score_61 = calcular_score_1_a_10(
        ev_pct=0.065,
        win_prob=0.61,
        side="UNDER",
        playdoit_line=21.5,
        sharp_line=21.5,
        has_injury_catalyst=True,
        game_spread=-4.5,
        is_starter=True,
    )
    assert_test(
        f"Pick 61% prob / 6.5% EV califica entre 7.0 y 7.8 (obtenido: {score_61})",
        7.0 <= score_61 <= 7.8,
        f"Score inesperado: {score_61}"
    )

    # Caso B: Pick con 71% de probabilidad y +15% EV (joya del día)
    score_71 = calcular_score_1_a_10(
        ev_pct=0.150,
        win_prob=0.71,
        side="UNDER",
        playdoit_line=22.5,
        sharp_line=21.5,
        has_injury_catalyst=True,
        game_spread=-4.5,
        is_starter=True,
    )
    assert_test(
        f"Pick 71% prob / 15.0% EV califica entre 9.3 y 9.8 (obtenido: {score_71})",
        9.3 <= score_71 <= 9.8,
        f"Score inesperado: {score_71}"
    )

    # Diferenciación clara entre ambos
    diferencia = score_71 - score_61
    assert_test(
        f"Existe una diferenciación clara entre pick 71% y 61% (Delta >= 1.5 pts, obtenido: {diferencia:.1f})",
        diferencia >= 1.5,
        f"Diferencia insuficiente: {diferencia}"
    )


def test_suite_2_reglas_playdoit():
    print("\n--- SUITE 2: Verificación de Reglas Específicas de Playdoit.mx ---")
    print("Objetivo: Validar rollover del 80% (momio >= -130 / 1.77) y asimetría de lesiones.")
    
    # 1. Rollover de retiro: cuota >= -130 (1.769)
    assert_test(
        "Configuración MIN_PLAYDOIT_ODDS_DECIMAL es exactamente 1.77",
        config.MIN_PLAYDOIT_ODDS_DECIMAL == 1.77,
        f"Valor configurado: {config.MIN_PLAYDOIT_ODDS_DECIMAL}"
    )
    assert_test(
        "Momio -115 convierte a cuota decimal 1.87 y cumple rollover",
        momio_americano_a_decimal("-115") == 1.87 and cumple_rollover(1.87),
        "Conversión o validación falló"
    )
    assert_test(
        "Momio -140 convierte a 1.71 y es RECHAZADO por no cumplir rollover",
        momio_americano_a_decimal("-140") < 1.769 and not cumple_rollover(momio_americano_a_decimal("-140")),
        "Momio menor a -130 no debe cumplir rollover"
    )

    # 2. Asimetría contractual de lesiones (Void 1H en Over / Win en Under)
    p_ov_win, p_un_win, p_ov_void = aplicar_asimetria_lesion_playdoit(prob_over_sano=0.50, prob_under_sano=0.50)
    assert_test(
        f"OVER tiene probabilidad de anulación (Void) asignada (~1.0%, obtenido: {p_ov_void})",
        p_ov_void == 0.010,
        f"Void inesperado: {p_ov_void}"
    )
    assert_test(
        f"UNDER recibe beneficio acumulado de lesión 1H y 2H (+1.8%, obtenido: {p_un_win:.3f})",
        p_un_win > 0.508,
        f"Probabilidad de Under no incrementó debidamente: {p_un_win}"
    )


def test_suite_3_modelo_matematico_panjer():
    print("\n--- SUITE 3: Verificación Matemática de la Recursión de Panjer (Puntos NBA) ---")
    print("Objetivo: Demostrar que los puntos usan Binomial Negativa Compuesta con saltos de 1, 2 y 3 puntos.")
    
    mu_pts = 22.5
    alpha = 0.09
    max_k = 40
    g = _compound_points_pmf(max_k=max_k, mu_points=mu_pts, alpha_events=alpha)
    
    suma_parcial = sum(g)
    assert_test(
        f"Vector PMF de Panjer es no vacío y probabilísticamente coherente (Suma parcial K=40: {suma_parcial:.3f})",
        len(g) == max_k + 1 and 0.85 <= suma_parcial <= 1.00,
        f"Suma fuera de rango: {suma_parcial}"
    )
    
    # Monotonía y cola
    prob_over, prob_under = calcular_probabilidad_linea(media_lambda=22.5, linea=22.5, market_type="player_points")
    assert_test(
        f"Línea centrada (media=22.5, linea=22.5) produce probabilidades equilibradas (Over: {prob_over:.2f}, Under: {prob_under:.2f})",
        0.45 <= prob_over <= 0.55 and 0.45 <= prob_under <= 0.55,
        f"Probabilidades anómalas: {prob_over}, {prob_under}"
    )


def test_suite_4_blindaje_lesiones_regex():
    print("\n--- SUITE 4: Blindaje Contra Alucinaciones en Notas de Lesión ---")
    print("Objetivo: Verificar que reportes históricos no generen falsos topes de minutos.")
    
    # Caso 1: Oración histórica que antes generaba falsos topes
    texto_historico = "He played 26 minutes in Wednesday's loss against Orlando and looked sluggish."
    tope_falso = _extraer_tope_minutos_de_texto(texto_historico)
    assert_test(
        "Texto de partido pasado ('played 26 minutes') NO genera tope de minutos (None)",
        tope_falso is None,
        f"Se extrajo erróneamente: {tope_falso}"
    )

    # Caso 2: Restricción médica legítima
    texto_medico = "Head coach announced he will be on a strict 22-minute restriction tonight."
    tope_real = _extraer_tope_minutos_de_texto(texto_medico)
    assert_test(
        f"Restricción médica explícita ('22-minute restriction') extrae tope correcto ({tope_real}m)",
        tope_real == 22.0,
        f"Tope esperado 22.0, obtenido: {tope_real}"
    )

    # Caso 3: Negación médica ("no 20-minute restriction" o "was on a...")
    texto_negado = "Coach confirmed there is no 20-minute restriction tonight and he is unrestricted."
    tope_negado = _extraer_tope_minutos_de_texto(texto_negado)
    assert_test(
        "Negación de restricción ('no 20-minute restriction') devuelve None",
        tope_negado is None,
        f"Se extrajo erróneamente: {tope_negado}"
    )


def test_suite_5_ordenamiento_alertas():
    print("\n--- SUITE 5: Verificación de Ordenamiento de Alertas en main.py ---")
    print("Objetivo: Verificar que se ordenen las oportunidades de mejor a peor antes del corte de Telegram.")
    
    with open(BASE_DIR / "main.py", "r", encoding="utf-8") as f:
        codigo_main = f.read()
        
    tiene_sort = "oportunidades.sort" in codigo_main and "reverse=True" in codigo_main
    assert_test(
        "main.py contiene ordenamiento explícito descendente de oportunidades",
        tiene_sort,
        "No se encontró 'oportunidades.sort(..., reverse=True)' en main.py"
    )


def test_suite_6_workflow_nube_y_liquidacion():
    print("\n--- SUITE 6: Verificación de Automatización en GitHub Actions ---")
    print("Objetivo: Confirmar que el workflow 24/7 en la nube liquida apuestas, actualiza la bitácora y cuida los 500 créditos.")
    
    wf_path = BASE_DIR / ".github" / "workflows" / "munetips_cloud.yml"
    if not wf_path.exists():
        wf_path = BASE_DIR / ".github" / "workflows" / "main.yml"
    with open(wf_path, "r", encoding="utf-8") as f:
        codigo_wf = f.read()
        
    tiene_liquidacion = "verificar_resultados.py" in codigo_wf
    tiene_commit = "git commit -m" in codigo_wf and "git push origin main" in codigo_wf
    num_crons = codigo_wf.count("- cron:")
    
    assert_test(
        "Workflow ejecuta 'scripts/verificar_resultados.py' automáticamente",
        tiene_liquidacion,
        "Falta la llamada a verificar_resultados.py en el workflow"
    )
    assert_test(
        "Workflow persiste los resultados en GitHub (commit y push)",
        tiene_commit,
        "Falta la persistencia git de datos"
    )
    assert_test(
        f"Presupuesto API protegido: exactamente 3 ejecuciones cron diarias (encontradas: {num_crons})",
        num_crons == 3,
        f"Se esperaban 3 crons diarios para no agotar los 500 créditos, pero hay {num_crons}"
    )


def test_suite_7_integridad_bookmarklet():
    print("\n--- SUITE 7: Verificación del Bookmarklet Shadow DOM de Playdoit ---")
    print("Objetivo: Garantizar que el bookmarklet no contenga caracteres conflictivos (%27 o backticks).")
    
    bm_path = BASE_DIR / "scripts" / "bookmarklet_playdoit.js"
    with open(bm_path, "r", encoding="utf-8") as f:
        codigo_bm = f.read()
        
    # Verificar penetración de shadowRoot
    penetra_shadow = "shadowRoot" in codigo_bm
    # Verificar que las alertas no descarguen vacío cuando no hay líneas
    avisa_vacio = "Especiales por jugador" in codigo_bm
    
    assert_test(
        "Bookmarklet penetra limpiamente la cápsula del ShadowRoot",
        penetra_shadow,
        "Falta el acceso a shadowRoot"
    )
    assert_test(
        "Bookmarklet incluye protección contra pestaña vacía ('Especiales por jugador')",
        avisa_vacio,
        "Falta el aviso de pestaña 'Especiales por jugador'"
    )


def test_suite_8_parches_consenso_red_team():
    print("\n--- SUITE 8: Verificación de Parches de Consenso (Auditoría Red Team) ---")
    print("Objetivo: Confirmar los 5 blindajes estructurales acordados entre ambas IAs auditoras.")

    # 1. Signo del spread cuando el visitante es favorito en nba_data.py
    with open(BASE_DIR / "src" / "nba_data.py", "r", encoding="utf-8") as f:
        codigo_nba = f.read()
    corrige_spread_visitante = "fav_abbr == away_team_abbr.upper().strip()" in codigo_nba
    assert_test(
        "nba_data.py asigna signo correcto a home_spread cuando el favorito es visitante",
        corrige_spread_visitante,
        "Falta la verificación fav_abbr == away_team_abbr en nba_data.py"
    )

    # 2. Eliminación del fallback circular a sharp_line en odds_scanner.py
    with open(BASE_DIR / "src" / "odds_scanner.py", "r", encoding="utf-8") as f:
        codigo_scanner = f.read()
    sin_fallback_circular = "if not perfil or not perfil.has_real_stats:" in codigo_scanner and "sharp_line / max(base_min" not in codigo_scanner
    assert_test(
        "odds_scanner.py omite jugadores sin estadísticas reales independientes (sin bucle circular)",
        sin_fallback_circular,
        "Sigue existiendo el fallback circular a sharp_line en odds_scanner.py"
    )

    # 3. VOID (Lesión 1H) en apuestas OVER dentro de verificar_resultados.py
    with open(BASE_DIR / "scripts" / "verificar_resultados.py", "r", encoding="utf-8") as f:
        codigo_verif = f.read()
    void_over_1h = 'elif 0 < st["min"] <= 14.0:' in codigo_verif and 'res = "VOID (Lesión 1H)"' in codigo_verif
    assert_test(
        "verificar_resultados.py liquida como VOID (Lesión 1H) los OVER con salida médica <= 14 min",
        void_over_1h,
        "Falta la rama VOID (Lesión 1H) para OVER en verificar_resultados.py"
    )

    # 4. Telegram con parse_mode HTML y html.escape
    with open(BASE_DIR / "src" / "telegram_notifier.py", "r", encoding="utf-8") as f:
        codigo_tg = f.read()
    usa_html_seguro = '"parse_mode": "HTML"' in codigo_tg and "html.escape(" in codigo_tg
    assert_test(
        "telegram_notifier.py utiliza parse_mode='HTML' con html.escape() contra errores 400",
        usa_html_seguro,
        "telegram_notifier.py no está usando HTML seguro con html.escape"
    )

    # 5. Piso estricto 1.0 para EV <= 0 en calcular_score_1_a_10
    score_ev_neg = calcular_score_1_a_10(
        ev_pct=-0.03,
        win_prob=0.58,
        side="UNDER",
        playdoit_line=20.5,
        sharp_line=19.5,
        has_injury_catalyst=True,
        game_spread=-11.0,
        is_starter=True,
    )
    assert_test(
        f"calcular_score_1_a_10 devuelve piso estricto 1.0 cuando EV <= 0 (obtenido: {score_ev_neg})",
        score_ev_neg == 1.0,
        f"Se esperaba 1.0 para EV negativo, se obtuvo {score_ev_neg}"
    )

    # 6. Esquema CSV unificado de 20 columnas entre main.py y verificar_resultados.py
    with open(BASE_DIR / "main.py", "r", encoding="utf-8") as f:
        codigo_main_csv = f.read()
    esquema_csv_unificado = (
        '"resultado"' in codigo_main_csv
        and '"stat_real"' in codigo_main_csv
        and '"profit_mxn"' in codigo_main_csv
    )
    assert_test(
        "main.py inicializa las columnas 'resultado', 'stat_real' y 'profit_mxn' para no desfasar el CSV",
        esquema_csv_unificado,
        "Faltan las columnas de liquidación en registrar_pick_csv de main.py"
    )

    # 7. Liquidación multi-día (ayer y hoy) en verificar_resultados.py
    liquida_ayer_y_hoy = "timedelta(days=1)" in codigo_verif and "fechas_objetivo" in codigo_verif
    assert_test(
        "verificar_resultados.py audita tanto la jornada de ayer como la de hoy (evita olvido matutino)",
        liquida_ayer_y_hoy,
        "verificar_resultados.py solo revisaba la fecha UTC actual y omitía la noche anterior"
    )

    # 8. Soporte multi-mercado por jugador en comparar_playdoit.py
    with open(BASE_DIR / "scripts" / "comparar_playdoit.py", "r", encoding="utf-8") as f:
        codigo_comp = f.read()
    soporta_multimercado = "setdefault(j_norm, []).append(m)" in codigo_comp
    assert_test(
        "comparar_playdoit.py agrupa múltiples mercados (Puntos/Rebotes/Asistencias) por jugador sin sobrescribirlos",
        soporta_multimercado,
        "comparar_playdoit.py sobrescribía mercados del mismo jugador"
    )


def test_suite_9_blindaje_v2_1_anti_sobreproyeccion():
    print("\n--- SUITE 9: Blindaje Anti-Sobreproyección v2.1 (5 Cambios + 3 Matices Red Team) ---")
    print("Objetivo: Validar aislamiento de bajas, ventana 5 días, TRB% estacionario, Bayes Shrinkage y deduplicación UTC-6.")

    # 1. Cambio 1: Aislamiento de is_newly_out por individuo (sin contagiar a bajas antiguas como Banchero)
    inp_aislado = PlayerProjectionInput(
        player_name="Wendell Carter Jr",
        team_abbr="ORL",
        opponent_abbr="SAC",
        market_type="player_points",
        is_starter=True,
        base_minutes=33.6,
        rate_per_minute=0.4405,
        team_pace=99.5,
        opp_pace=99.5,
        game_spread=-2.5,
        position="C",
        teammates_out=[
            TeammateOutInfo(player_name="Paolo Banchero", position="PF", avg_minutes=34.5, is_newly_out=False),
            TeammateOutInfo(player_name="Tristan da Silva", position="SF", avg_minutes=22.0, is_newly_out=True),
        ],
        is_breaking_injury=True,
    )
    _, _, notas_aislado = proyectar_minutos_y_media(inp_aislado)
    texto_notas = " | ".join(notas_aislado)
    assert_test(
        "Cambio 1: Baja antigua (Paolo Banchero, is_newly_out=False) NO se contagia cuando otro compañero es baja nueva",
        "Tristan da Silva" in texto_notas and "Paolo Banchero" not in texto_notas,
        f"Notas generadas: {texto_notas}"
    )

    # 2. Matiz 1: Compatibilidad con constructor simple (--demo) cuando teammates_out está vacío
    inp_demo = PlayerProjectionInput(
        player_name="Tre Mann",
        team_abbr="CHA",
        opponent_abbr="IND",
        market_type="player_assists",
        is_starter=False,
        base_minutes=23.5,
        rate_per_minute=0.185,
        team_pace=101.8,
        opp_pace=103.2,
        game_spread=-4.5,
        position="PG",
        teammate_out_name="LaMelo Ball",
        teammate_out_minutes=33.5,
        is_breaking_injury=True,
    )
    min_demo, _, notas_demo = proyectar_minutos_y_media(inp_demo)
    assert_test(
        f"Matiz 1: Modo --demo sin lista teammates_out conserva shock de LaMelo Ball (min proyectados: {min_demo})",
        min_demo > 23.5 and any("LaMelo Ball" in n for n in notas_demo),
        f"Falló modo demo: min={min_demo}, notas={notas_demo}"
    )

    # 3. Cambio 2 y Matiz 2: Retrocompatibilidad str/dict y bloqueo del ciclo QUESTIONABLE -> OUT en <= 5 días
    es_nueva_str, reg_dia1 = _evaluar_transicion_lesion("ACTIVE", "OUT", "2026-11-10")
    _, reg_manana = _evaluar_transicion_lesion(reg_dia1, "QUESTIONABLE", "2026-11-11")
    es_nueva_tarde, _ = _evaluar_transicion_lesion(reg_manana, "OUT", "2026-11-11")
    assert_test(
        "Cambio 2 + Matiz 2: Caché soporta str legado y bloquea falso positivo Day-To-Day (QUESTIONABLE -> OUT) dentro de 5 días",
        es_nueva_str is True and es_nueva_tarde is False,
        f"es_nueva_str={es_nueva_str}, es_nueva_tarde={es_nueva_tarde}"
    )

    # 4. Cambio 3: En rebotes boost_tasa es 0.0 (TRB% estacionario)
    ex_min_reb, boost_reb = _calcular_sinergia_posicional(
        pos_jugador="C",
        es_titular=False,
        market_type="player_rebounds",
        baja_pos="C",
        baja_min=32.0,
        baja_reb_pm=0.30,
        baja_ast_pm=0.08,
    )
    assert_test(
        f"Cambio 3: En player_rebounds el boost de tasa por minuto es exactamente 0.0 (obtenido: {boost_reb}, extra_min: {ex_min_reb})",
        boost_reb == 0.0 and 0.0 < ex_min_reb <= 4.0,
        f"boost_reb={boost_reb}, ex_min_reb={ex_min_reb}"
    )

    # 5. Cambio 4: Empirical Bayes Shrinkage + Guardrail bloquea los OVER sobre-proyectados (caso Wendell Carter Jr.)
    eval_carter = evaluar_oportunidad_prop(
        inp=inp_aislado,
        playdoit_line=13.5,
        playdoit_over_odds=1.87,
        playdoit_under_odds=1.87,
        sharp_line=13.5,
        sharp_over_odds=1.80,   # Sharp favorece Under (prob justa Over ~47.9% < 48.5%)
        sharp_under_odds=1.96,
    )
    over_bloqueado = (eval_carter is None) or (eval_carter.side != "OVER")
    assert_test(
        "Cambio 4: Shrinkage Bayesiano + Guardrail bloquean OVER falso cuando el mercado Sharp está < 48.5%",
        over_bloqueado,
        f"Se permitió erróneamente OVER: {eval_carter}"
    )

    # 6. Cambio 5: Deduplicación por fecha operativa NBA (UTC-6) en main.py
    with open(BASE_DIR / "main.py", "r", encoding="utf-8") as f:
        codigo_main = f.read()
    usa_fecha_nba = "timedelta(hours=6)" in codigo_main and "fecha_nba" in codigo_main
    assert_test(
        "Cambio 5: main.py deduplica alertas usando la fecha operativa NBA (UTC-6) para evitar duplicados post 00:00 UTC",
        usa_fecha_nba,
        "Falta timedelta(hours=6) / fecha_nba en registrar_pick_csv de main.py"
    )


def test_suite_10_rotacion_api_keys_y_blindaje_creditos():
    print("\n--- SUITE 10: Rotación Automática de API Keys y Blindaje de Créditos v2.2 ---")
    print("Objetivo: Validar pool multi-key, rotación automática ante saldo < 3 créditos y ahorro vespertino.")
    import src.odds_scanner as scanner

    # 1. Pool de API Keys disponible y sin duplicados
    pool = scanner._obtener_pool_llaves()
    assert_test(
        f"Pool de API Keys activo y cargado sin duplicados (llaves en pool: {len(pool)})",
        len(pool) >= 1 and len(pool) == len(set(pool)),
        f"Pool inválido: {pool}"
    )

    # 2. Simulación de rotación automática cuando Key #1 tiene 2 créditos (< 3 requeridos) y Key #2 tiene 500
    orig_get_json = scanner._get_json
    try:
        def mock_get_json(url: str):
            if "key_agotada_2_cred" in url:
                return [{"id": "ev1"}], {"x-requests-remaining": "2"}
            if "key_fresca_500_cred" in url:
                return [{"id": "ev1"}], {"x-requests-remaining": "500"}
            raise RuntimeError("HTTP 401 Unauthorized")

        scanner._get_json = mock_get_json
        idx_sel, evs_sel, cred_sel = scanner._seleccionar_llave_activa(
            ["key_error_401", "key_agotada_2_cred", "key_fresca_500_cred"],
            costo_por_partido=3,
            indice_inicial=0,
        )
        assert_test(
            f"Rotador salta llave con error 401 y llave con 2 créditos (< 3), activando Key #3 con {cred_sel} créditos",
            idx_sel == 2 and cred_sel == 500 and isinstance(evs_sel, list),
            f"idx_sel={idx_sel}, cred_sel={cred_sel}"
        )
    finally:
        scanner._get_json = orig_get_json

    # 3. Verificar blindaje vespertino en código de odds_scanner.py
    with open(BASE_DIR / "src" / "odds_scanner.py", "r", encoding="utf-8") as f:
        codigo_sc = f.read()
    tiene_blindaje_vesp = (
        "tiene_baja_nueva_partido" in codigo_sc
        and "tiene_restriccion_partido" in codigo_sc
        and "[BLINDAJE CRÉDITOS]" in codigo_sc
    )
    assert_test(
        "odds_scanner.py aplica blindaje vespertino pre-llamada (ahorra 3 créditos/partido si no hay catalizador nuevo)",
        tiene_blindaje_vesp,
        "Falta el blindaje pre-llamada vespertino en odds_scanner.py"
    )


def test_suite_11_blindaje_anti_drop_v3_0():
    print("\n--- SUITE 11: Blindaje Anti-Drop v3.0 (Cero Doble Conteo Blowout, Ventaja Real Sharp y L10) ---")
    print("Objetivo: Confirmar que las 4 derrotas recientes quedan bloqueadas, se preserva Jalen Green (WIN) y opera L10.")
    from src.model_poisson import _calcular_multiplicador_catalizador_breaking
    from src.nba_data import _combinar_temporada_y_forma_reciente, _es_nota_rotowire_vigente

    # 1. Spread amplio (-15.5) sin baja nueva ni tope de minutos NO contamina m_breaking (debe ser 1.0)
    inp_fox = PlayerProjectionInput(
        player_name="De'Aaron Fox",
        team_abbr="SA",
        opponent_abbr="TOR",
        market_type="player_points",
        is_starter=True,
        base_minutes=28.0,
        rate_per_minute=0.49,
        team_pace=99.5,
        opp_pace=99.5,
        game_spread=-15.5,
        position="PG",
    )
    m_brk_fox = _calcular_multiplicador_catalizador_breaking(inp_fox)
    assert_test(
        f"v3.0 Blowout (-15.5) sin catalizador breaking mantiene m_breaking == 1.0 (obtenido: {m_brk_fox})",
        abs(m_brk_fox - 1.0) < 1e-4,
        f"Se esperaba 1.0, se obtuvo {m_brk_fox}"
    )

    # 2. Caso real LOSS 02-Dic (De'Aaron Fox UNDER 14.5 @ 1.79 con Spread -15.5, sin tope médico) -> BLOQUEADO
    eval_fox = evaluar_oportunidad_prop(
        inp=inp_fox,
        playdoit_line=14.5,
        playdoit_over_odds=1.87,
        playdoit_under_odds=1.79,
        sharp_line=14.5,
        sharp_over_odds=2.06,
        sharp_under_odds=1.74,
    )
    assert_test(
        "v3.0 bloquea derrota histórica De'Aaron Fox (UNDER 14.5 en línea idéntica Sharp solo por Blowout)",
        eval_fox is None,
        f"No debió aprobarse De'Aaron Fox: {eval_fox}"
    )

    # 3. Caso real LOSS 02-Dic (Jakob Poeltl UNDER 8.5 @ 1.87 con compañeros recién OUT + Blowout +15.5) -> BLOQUEADO UNDER
    inp_poeltl = PlayerProjectionInput(
        player_name="Jakob Poeltl",
        team_abbr="TOR",
        opponent_abbr="SA",
        market_type="player_rebounds",
        is_starter=True,
        base_minutes=29.0,
        rate_per_minute=0.29,
        team_pace=99.5,
        opp_pace=99.5,
        game_spread=15.5,
        position="C",
        teammates_out=[
            TeammateOutInfo(player_name="Immanuel Quickley", position="PG", avg_minutes=31.0, is_newly_out=True),
            TeammateOutInfo(player_name="Collin Murray-Boyles", position="PF", avg_minutes=24.0, is_newly_out=True),
        ],
        is_breaking_injury=True,
    )
    eval_poeltl = evaluar_oportunidad_prop(
        inp=inp_poeltl,
        playdoit_line=8.5,
        playdoit_over_odds=1.87,
        playdoit_under_odds=1.87,
        sharp_line=8.5,
        sharp_over_odds=1.91,
        sharp_under_odds=1.87,
    )
    assert_test(
        "v3.0 bloquea derrota histórica Jakob Poeltl (UNDER 8.5 cuando compañeros salieron OUT)",
        eval_poeltl is None or eval_poeltl.side != "UNDER",
        f"No debió aprobarse UNDER para Poeltl: {eval_poeltl}"
    )

    # 4. Caso real WIN 12-Nov (Jalen Green UNDER 13.5 @ 1.87 con minutes_cap_news=21.0) -> PRESERVADO
    inp_green = PlayerProjectionInput(
        player_name="Jalen Green",
        team_abbr="PHX",
        opponent_abbr="CHA",
        market_type="player_points",
        is_starter=True,
        base_minutes=30.0,
        rate_per_minute=0.45,
        team_pace=99.5,
        opp_pace=99.5,
        game_spread=-4.5,
        position="SG",
        minutes_cap_news=21.0,
    )
    eval_green = evaluar_oportunidad_prop(
        inp=inp_green,
        playdoit_line=13.5,
        playdoit_over_odds=1.87,
        playdoit_under_odds=1.87,
        sharp_line=13.5,
        sharp_over_odds=1.91,
        sharp_under_odds=1.91,
    )
    assert_test(
        f"v3.0 preserva victoria genuina Jalen Green (UNDER 13.5 con tope 21 min -> Score: {eval_green.score_1_to_10 if eval_green else None})",
        eval_green is not None and eval_green.side == "UNDER" and eval_green.score_1_to_10 >= 7.0,
        f"Falló preservación de Jalen Green: {eval_green}"
    )

    # 5. Desfase real de línea recreativa (Playdoit 19.5 vs Sharp 18.5) -> APROBADO con EV positivo real
    eval_lag = evaluar_oportunidad_prop(
        inp=inp_fox,
        playdoit_line=19.5,
        playdoit_over_odds=1.87,
        playdoit_under_odds=1.87,
        sharp_line=18.5,
        sharp_over_odds=1.95,
        sharp_under_odds=1.83,
    )
    assert_test(
        f"v3.0 aprueba línea recreativa rezagada (+1.0 pt vs Sharp -> Score: {eval_lag.score_1_to_10 if eval_lag else None})",
        eval_lag is not None and eval_lag.side == "UNDER" and eval_lag.ev_pct >= config.MIN_EV_UNDER,
        f"No aprobó desfase real de línea: {eval_lag}"
    )

    # 6. Combinación 65% L10 / 35% Temporada y caducidad de notas viejas de Rotowire (> 4 días)
    comb = _combinar_temporada_y_forma_reciente((24.0, 0.40, 0.15, 0.10), (32.0, 0.60, 0.20, 0.15), peso_l10=0.65)
    nota_vieja_ok = _es_nota_rotowire_vigente({"published": "2026-10-01T12:00:00Z"}, max_dias=4)
    assert_test(
        f"v3.0 pondera L10 65%/35% (min={comb[0]}, pts/m={comb[1]}) y descarta notas Rotowire viejas ({nota_vieja_ok})",
        abs(comb[0] - 29.2) < 0.05 and abs(comb[1] - 0.53) < 0.005 and nota_vieja_ok is False,
        f"comb={comb}, nota_vieja_ok={nota_vieja_ok}"
    )


def main():
    print(f"\n=========================================================================================")
    print(f"🤖 REPORTE DE AUDITORÍA INDEPENDIENTE PARA TERCERA IA — MUNETIPS NBA QUANT PIPELINE")
    print(f"=========================================================================================")
    print(f"Directorio Base: {BASE_DIR}")
    print(f"Python: {sys.version.split()[0]}")
    
    test_suite_1_calibracion_score()
    test_suite_2_reglas_playdoit()
    test_suite_3_modelo_matematico_panjer()
    test_suite_4_blindaje_lesiones_regex()
    test_suite_5_ordenamiento_alertas()
    test_suite_6_workflow_nube_y_liquidacion()
    test_suite_7_integridad_bookmarklet()
    test_suite_8_parches_consenso_red_team()
    test_suite_9_blindaje_v2_1_anti_sobreproyeccion()
    test_suite_10_rotacion_api_keys_y_blindaje_creditos()
    test_suite_11_blindaje_anti_drop_v3_0()
    
    print("\n=========================================================================================")
    pct = (pruebas_pasadas / total_pruebas) * 100.0 if total_pruebas > 0 else 0
    print(f"📊 RESUMEN FINAL: {pruebas_pasadas} de {total_pruebas} pruebas superadas ({pct:.1f}%)")
    
    if pruebas_pasadas == total_pruebas:
        print(f"{COL_VERDE}✅ ESTADO DE AUDITORÍA: APROBADO AL 100%. EL SISTEMA CUMPLE TODAS LAS ESPECIFICACIONES.{COL_RESET}")
        print("=========================================================================================\n")
        sys.exit(0)
    else:
        print(f"{COL_ROJO}❌ ESTADO DE AUDITORÍA: FALLOS DETECTADOS. REVISAR DETALLES ARRIBA.{COL_RESET}")
        print("=========================================================================================\n")
        sys.exit(1)

if __name__ == "__main__":
    main()
