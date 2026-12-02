"""
Radar Solana - Escáner de memecoins recientes (DEXScreener + RugCheck)
-----------------------------------------------------------------------
- Descubre tokens nuevos en Solana vía DEXScreener (perfiles + boosts).
- Filtra por liquidez, volumen, ratio Liq/MC, flujo comprador y antigüedad.
- Audita los candidatos con RugCheck (timeout corto, nunca bloquea la app).
- Muestra tarjetas ordenadas por un Puntaje de Oportunidad (0-100).

AVISO: herramienta informativa. Los filtros reducen ruido pero NO eliminan el
riesgo de estafas ni de pérdida total. Nada de esto es consejo financiero.
"""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from math import log10

import requests
import streamlit as st

# ----------------------------------------------------------------------------
# Configuración general
# ----------------------------------------------------------------------------
st.set_page_config(page_title="Radar Solana", page_icon="📡", layout="centered")

DEX_PROFILES_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
DEX_BOOSTS_URL = "https://api.dexscreener.com/token-boosts/latest/v1"
DEX_TOKENS_URL = "https://api.dexscreener.com/tokens/v1/solana/{addresses}"
RUGCHECK_SUMMARY_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary"
RUGCHECK_REPORT_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report"

# Cuentas que son del propio pool/AMM y NO deben contarse como "ballenas".
# (Además se excluyen dinámicamente las cuentas de liquidez del reporte.)
KNOWN_POOL_OWNERS = {
    "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",  # Raydium AMM authority
}

HTTP_TIMEOUT = 8          # segundos para DEXScreener
RUGCHECK_TIMEOUT = 3      # segundos para RugCheck (según lo pedido)
MAX_RUGCHECK_CANDIDATES = 25   # máximo de tokens a auditar por refresco
HEADERS = {"User-Agent": "radar-solana/1.0", "Accept": "application/json"}


# ----------------------------------------------------------------------------
# Utilidades de formato
# ----------------------------------------------------------------------------
def fmt_usd(value, compact=True):
    """Formatea dólares: 1.2M, 45.3K, o precio pequeño con muchos decimales."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "N/D"
    if compact:
        if v >= 1_000_000_000:
            return f"${v / 1_000_000_000:.2f}B"
        if v >= 1_000_000:
            return f"${v / 1_000_000:.2f}M"
        if v >= 1_000:
            return f"${v / 1_000:.1f}K"
        return f"${v:,.0f}"
    # Precio: memecoins tienen precios diminutos
    if v >= 1:
        return f"${v:,.4f}"
    if v >= 0.01:
        return f"${v:.5f}"
    return f"${v:.8f}".rstrip("0")


def fmt_age(minutes):
    """Convierte minutos a 'Hace 1h 25m'."""
    minutes = int(max(minutes, 0))
    h, m = divmod(minutes, 60)
    if h == 0:
        return f"Hace {m}m"
    return f"Hace {h}h {m:02d}m"


def safe_get(d, *keys, default=0):
    """Acceso anidado seguro a diccionarios (devuelve default si falta algo)."""
    cur = d
    for k in keys:
        if not isinstance(cur, dict):
            return default
        cur = cur.get(k)
        if cur is None:
            return default
    return cur


# ----------------------------------------------------------------------------
# Capa de datos: DEXScreener
# ----------------------------------------------------------------------------
def _get_json(url, timeout):
    """GET con manejo de errores. Devuelve None si algo falla."""
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        if r.status_code != 200:
            return None
        return r.json()
    except (requests.RequestException, ValueError):
        return None


@st.cache_data(ttl=45, show_spinner=False)
def discover_solana_tokens():
    """Descubre direcciones de tokens recientes de Solana (perfiles + boosts)."""
    addresses = []
    for url in (DEX_PROFILES_URL, DEX_BOOSTS_URL):
        data = _get_json(url, HTTP_TIMEOUT)
        if isinstance(data, list):
            for item in data:
                if item.get("chainId") == "solana" and item.get("tokenAddress"):
                    addresses.append(item["tokenAddress"])
    # Quitar duplicados conservando el orden
    return list(dict.fromkeys(addresses))


@st.cache_data(ttl=45, show_spinner=False)
def fetch_market_data(addresses: tuple):
    """
    Trae datos de mercado en lotes de 30 direcciones.
    Devuelve {direccion: mejor_par} eligiendo el par contra SOL con más liquidez.
    """
    best = {}
    addresses = list(addresses)
    for i in range(0, len(addresses), 30):
        chunk = addresses[i:i + 30]
        data = _get_json(DEX_TOKENS_URL.format(addresses=",".join(chunk)), HTTP_TIMEOUT)
        if not isinstance(data, list):
            continue
        for pair in data:
            if pair.get("chainId") != "solana":
                continue
            quote = safe_get(pair, "quoteToken", "symbol", default="")
            if quote.upper() not in ("SOL", "WSOL"):
                continue  # solo pares contra SOL
            ca = safe_get(pair, "baseToken", "address", default=None)
            if not ca:
                continue
            liq = safe_get(pair, "liquidity", "usd", default=0) or 0
            prev = best.get(ca)
            if prev is None or liq > (safe_get(prev, "liquidity", "usd", default=0) or 0):
                best[ca] = pair
        time.sleep(0.15)  # cortesía con el rate limit
    return best


# ----------------------------------------------------------------------------
# Capa de datos: RugCheck
# ----------------------------------------------------------------------------
def _holder_stats(report):
    """
    Calcula la concentración de holders excluyendo cuentas del pool/AMM.
    Devuelve {"top1": %, "top10": %, "insiders": n} o None si no hay datos.
    """
    holders = report.get("topHolders") or []
    if not holders:
        return None

    pool_addrs = set(KNOWN_POOL_OWNERS)
    for mk in report.get("markets") or []:
        if not isinstance(mk, dict):
            continue
        for key in ("pubkey", "liquidityA", "liquidityB"):
            val = mk.get(key)
            if val:
                pool_addrs.add(val)

    pcts, insiders = [], 0
    for h in holders:
        if not isinstance(h, dict):
            continue
        if h.get("address") in pool_addrs or h.get("owner") in pool_addrs:
            continue  # es el pool, no una ballena
        try:
            pct = float(h.get("pct") or 0)
        except (TypeError, ValueError):
            continue
        pcts.append(pct)
        if h.get("insider"):
            insiders += 1
    pcts.sort(reverse=True)
    return {
        "top1": pcts[0] if pcts else 0.0,
        "top10": sum(pcts[:10]),
        "insiders": insiders,
    }


@st.cache_data(ttl=300, show_spinner=False)
def fetch_rugcheck(mint: str):
    """
    Consulta el resumen de RugCheck. Nunca lanza excepciones.
    Devuelve dict con: verified, level (green/yellow/red/unknown), score,
    mint_active, freeze_active, danger (bool), notes (lista de alertas).
    """
    result = {
        "verified": False, "level": "unknown", "score": None,
        "mint_active": False, "freeze_active": False,
        "danger": False, "notes": [],
        "top1": None, "top10": None, "insiders": None,  # concentración
    }
    # Preferimos el reporte completo (trae holders); si falla, caemos al resumen.
    data = _get_json(RUGCHECK_REPORT_URL.format(mint=mint), RUGCHECK_TIMEOUT)
    full = isinstance(data, dict)
    if not full:
        data = _get_json(RUGCHECK_SUMMARY_URL.format(mint=mint), RUGCHECK_TIMEOUT)
        if not isinstance(data, dict):
            return result

    if full:
        # Autoridades: en el reporte completo son null si fueron revocadas
        if data.get("mintAuthority"):
            result["mint_active"] = True
        if data.get("freezeAuthority"):
            result["freeze_active"] = True
        stats = _holder_stats(data)
        if stats:
            result.update(stats)

    risks = data.get("risks") or []
    score_norm = data.get("score_normalised")
    if score_norm is None:
        score_norm = data.get("score")

    danger = False
    warn = False
    for risk in risks:
        name = str(risk.get("name", ""))
        level = str(risk.get("level", "")).lower()
        low = name.lower()
        if "mint authority" in low:
            result["mint_active"] = True
        if "freeze authority" in low:
            result["freeze_active"] = True
        if level == "danger":
            danger = True
            result["notes"].append(f"🔴 {name}")
        elif level == "warn":
            warn = True
            result["notes"].append(f"🟡 {name}")

    result["verified"] = True
    result["score"] = score_norm
    result["danger"] = danger

    if danger or result["mint_active"] or result["freeze_active"]:
        result["level"] = "red"
    elif warn or (isinstance(score_norm, (int, float)) and score_norm >= 30):
        result["level"] = "yellow"
    else:
        result["level"] = "green"
    return result


EMPTY_RC = {
    "verified": False, "level": "unknown", "score": None,
    "mint_active": False, "freeze_active": False,
    "danger": False, "notes": [],
    "top1": None, "top10": None, "insiders": None,
}


def rugcheck_many(mints):
    """Audita varios mints en paralelo (hilos) con tolerancia a fallos."""
    out = {}
    if not mints:
        return out
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = {m: pool.submit(fetch_rugcheck, m) for m in mints}
        for m, fut in futures.items():
            try:
                out[m] = fut.result(timeout=RUGCHECK_TIMEOUT + 4)
            except Exception:
                out[m] = dict(EMPTY_RC)
    return out


# ----------------------------------------------------------------------------
# Lógica de filtrado y puntaje
# ----------------------------------------------------------------------------
def pair_to_metrics(pair):
    """Extrae las métricas relevantes de un par de DEXScreener."""
    created_ms = pair.get("pairCreatedAt")
    if created_ms:
        age_min = (datetime.now(timezone.utc).timestamp() * 1000 - created_ms) / 60000
    else:
        age_min = None
    mc = pair.get("marketCap") or pair.get("fdv") or 0
    liq = safe_get(pair, "liquidity", "usd", default=0) or 0
    return {
        "ca": safe_get(pair, "baseToken", "address", default=""),
        "name": safe_get(pair, "baseToken", "name", default="?"),
        "symbol": safe_get(pair, "baseToken", "symbol", default="?"),
        "price": float(pair.get("priceUsd") or 0),
        "mc": float(mc or 0),
        "liq": float(liq),
        "liq_ratio": (float(liq) / float(mc) * 100) if mc else 0.0,
        "vol_5m": float(safe_get(pair, "volume", "m5", default=0) or 0),
        "vol_1h": float(safe_get(pair, "volume", "h1", default=0) or 0),
        "vol_24h": float(safe_get(pair, "volume", "h24", default=0) or 0),
        "buys_1h": int(safe_get(pair, "txns", "h1", "buys", default=0) or 0),
        "sells_1h": int(safe_get(pair, "txns", "h1", "sells", default=0) or 0),
        "age_min": age_min,
        "dex_url": pair.get("url") or "https://dexscreener.com/solana",
        "chg_1h": safe_get(pair, "priceChange", "h1", default=None),
    }


def passes_basic_filters(m, f):
    """Primer filtro (sin RugCheck): antigüedad, liquidez, ratio, volumen, flujo."""
    if m["age_min"] is None:
        return False
    if not (f["min_age"] <= m["age_min"] <= f["max_age"]):
        return False
    if m["liq"] < f["min_liq"]:
        return False
    if m["mc"] <= 0 or m["liq_ratio"] < f["min_ratio"]:
        return False
    if m["vol_1h"] < f["min_vol"]:
        return False
    total_tx = m["buys_1h"] + m["sells_1h"]
    if total_tx < f["min_tx"]:
        return False
    if m["buys_1h"] < m["sells_1h"] * f["min_buy_sell"]:
        return False
    return True


def opportunity_score(m, rc):
    """Puntaje 0-100: liquidez (25) + flujo comprador (25) + ratio Liq/MC (15)
    + volumen vs liquidez (15) + seguridad (20)."""
    # Liquidez en escala logarítmica: $5K -> 0, $200K+ -> 25
    liq_pts = max(0.0, min(1.0, (log10(max(m["liq"], 1)) - log10(5_000)) /
                           (log10(200_000) - log10(5_000)))) * 25

    total = m["buys_1h"] + m["sells_1h"]
    buy_share = m["buys_1h"] / total if total else 0
    # 50% compras -> 0 pts, 65%+ -> 25 pts
    flow_pts = max(0.0, min(1.0, (buy_share - 0.5) / 0.15)) * 25

    ratio_pts = max(0.0, min(1.0, m["liq_ratio"] / 30)) * 15

    turnover = m["vol_1h"] / m["liq"] if m["liq"] else 0
    # Rotación sana ~0.5x-3x la liquidez por hora
    vol_pts = max(0.0, min(1.0, turnover / 1.5)) * 15

    if not rc["verified"]:
        sec_pts = 8
    elif rc["level"] == "green":
        sec_pts = 20
    elif rc["level"] == "yellow":
        sec_pts = 10
    else:
        sec_pts = 0

    # Penalización por concentración de holders (hasta -8 puntos)
    if rc.get("top10") is not None:
        sec_pts -= min(8, max(0.0, rc["top10"] - 15) / 15 * 8)
        sec_pts = max(sec_pts, 0)

    return int(round(liq_pts + flow_pts + ratio_pts + vol_pts + sec_pts))


# ----------------------------------------------------------------------------
# Interfaz: barra lateral con filtros
# ----------------------------------------------------------------------------
st.sidebar.header("⚙️ Filtros")

max_age_min = st.sidebar.slider(
    "Antigüedad máxima del par (min)", 15, 1440, 720, step=15,
    help="15 min a 24 h. Por defecto 12 h (720 min).")
min_age_min = st.sidebar.slider(
    "Antigüedad mínima (min)", 0, 120, 15, step=5,
    help="Evita pares recién creados que aún no tienen historial.")
min_liq = st.sidebar.slider("Liquidez mínima (USD)", 1_000, 200_000, 15_000, step=1_000)
min_ratio = st.sidebar.slider("Ratio Liquidez / Market Cap mínimo (%)", 0, 50, 12)
min_vol = st.sidebar.slider("Volumen mínimo 1h (USD)", 1_000, 500_000, 20_000, step=1_000)
min_tx = st.sidebar.slider("Mínimo de transacciones en 1h", 0, 500, 30, step=5)
min_buy_sell = st.sidebar.slider(
    "Compras ≥ Ventas × …", 0.3, 1.5, 0.8, step=0.05,
    help="0.8 = las compras deben ser al menos 80% de las ventas.")

st.sidebar.subheader("🛡️ Anti-Rug")
hide_risky = st.sidebar.checkbox(
    "Ocultar 'Danger' / Mint o Freeze activos", value=True)
hide_unverified = st.sidebar.checkbox(
    "Ocultar tokens no verificados", value=False,
    help="Si RugCheck no responde, el token se muestra como 'No verificado'.")

st.sidebar.subheader("🐋 Concentración (ballenas)")
max_top10 = st.sidebar.slider(
    "Máx. % en los 10 mayores holders", 5, 80, 30,
    help="No cuenta las cuentas del pool de liquidez.")
max_top1 = st.sidebar.slider(
    "Máx. % en un solo holder", 1, 50, 10,
    help="Evita tokens donde una sola billetera domina el supply.")
max_insiders = st.sidebar.slider(
    "Máx. holders 'insider' entre los top", 0, 10, 2,
    help="RugCheck marca como insiders a billeteras conectadas entre sí.")
hide_no_holder_data = st.sidebar.checkbox(
    "Ocultar si no hay datos de holders", value=False,
    help="Si RugCheck no devolvió holders, el token se muestra con aviso.")

st.sidebar.subheader("🔄 Actualización")
auto_refresh = st.sidebar.checkbox("Auto-refresco cada 60 s", value=False)

filters = {
    "max_age": max_age_min, "min_age": min_age_min, "min_liq": min_liq,
    "min_ratio": min_ratio, "min_vol": min_vol, "min_tx": min_tx,
    "min_buy_sell": min_buy_sell,
}

# ----------------------------------------------------------------------------
# Interfaz principal
# ----------------------------------------------------------------------------
st.title("📡 Radar Solana")
st.caption("Memecoins recientes con liquidez real y filtros anti-estafa. "
           "Datos: DEXScreener + RugCheck.")

if st.button("🔄 Actualizar Radar ahora", use_container_width=True):
    st.cache_data.clear()
    st.rerun()

with st.spinner("Escaneando Solana..."):
    try:
        discovered = discover_solana_tokens()
        market = fetch_market_data(tuple(discovered)) if discovered else {}
    except Exception as e:  # red de seguridad final
        st.error(f"Error inesperado obteniendo datos: {e}")
        discovered, market = [], {}

if not discovered:
    st.warning("No se pudo obtener la lista de tokens de DEXScreener. "
               "Probá actualizar en unos segundos.")

# Primer filtro (sin RugCheck)
metrics_all = [pair_to_metrics(p) for p in market.values()]
candidates = [m for m in metrics_all if passes_basic_filters(m, filters)]
# Priorizar por volumen para auditar primero los más activos
candidates.sort(key=lambda x: x["vol_1h"], reverse=True)
candidates = candidates[:MAX_RUGCHECK_CANDIDATES]

# Auditoría RugCheck solo para los que pasaron
with st.spinner("Auditando con RugCheck..."):
    rc_results = rugcheck_many([m["ca"] for m in candidates])

results = []
for m in candidates:
    rc = rc_results.get(m["ca"], dict(EMPTY_RC))
    if hide_risky and rc["verified"] and rc["level"] == "red":
        continue
    if hide_unverified and not rc["verified"]:
        continue
    # Filtro de concentración (solo si hay datos de holders)
    if rc.get("top10") is not None:
        if rc["top10"] > max_top10 or rc["top1"] > max_top1:
            continue
        if rc["insiders"] is not None and rc["insiders"] > max_insiders:
            continue
    elif hide_no_holder_data:
        continue
    results.append((opportunity_score(m, rc), m, rc))
results.sort(key=lambda x: x[0], reverse=True)

# Resumen del embudo
c1, c2, c3 = st.columns(3)
c1.metric("Tokens detectados", len(discovered))
c2.metric("Pasan filtros", len(candidates))
c3.metric("Mostrados", len(results))
st.caption(f"Última actualización: {datetime.now().strftime('%H:%M:%S')}")

if not results:
    st.info("Ningún token cumple los filtros ahora mismo. Probá relajar "
            "liquidez, volumen o antigüedad en la barra lateral (☰ en el celular).")

# ----------------------------------------------------------------------------
# Tarjetas
# ----------------------------------------------------------------------------
for score, m, rc in results:
    with st.container(border=True):
        top_l, top_r = st.columns([3, 1])
        top_l.markdown(f"### {m['name']}  `${m['symbol']}`")
        top_l.caption(f"⏱️ {fmt_age(m['age_min'])}")
        top_r.metric("Puntaje", f"{score}/100")

        # Semáforo de seguridad
        if not rc["verified"]:
            st.markdown("⚪ **No verificado - Revisar manual**")
        elif rc["level"] == "green":
            st.markdown("🟢 **Seguro / Sin Mint**")
        elif rc["level"] == "yellow":
            st.markdown("🟡 **Precaución**")
        else:
            st.markdown("🔴 **Riesgo**")
        if rc["verified"]:
            flags = []
            flags.append("Mint ACTIVO ⚠️" if rc["mint_active"] else "Mint desactivado ✅")
            flags.append("Freeze ACTIVO ⚠️" if rc["freeze_active"] else "Freeze desactivado ✅")
            st.caption(" · ".join(flags))
            if rc["notes"]:
                st.caption(" | ".join(rc["notes"][:3]))
            if rc.get("top10") is not None:
                st.caption(f"🐋 Top 1: {rc['top1']:.1f}% · Top 10: {rc['top10']:.1f}% "
                           f"· Insiders: {rc['insiders']}")
            else:
                st.caption("🐋 Concentración de holders: sin datos - revisar manual")

        # Métricas clave
        a, b, c = st.columns(3)
        a.metric("Precio USD", fmt_usd(m["price"], compact=False))
        b.metric("Market Cap", fmt_usd(m["mc"]))
        c.metric("Liquidez", fmt_usd(m["liq"]), f"{m['liq_ratio']:.1f}% del MC",
                 delta_color="off")
        d, e = st.columns(2)
        d.metric("Volumen 1h", fmt_usd(m["vol_1h"]))
        total = m["buys_1h"] + m["sells_1h"]
        pct = (m["buys_1h"] / total * 100) if total else 0
        e.metric("Compras vs Ventas (1h)", f"{m['buys_1h']} / {m['sells_1h']}",
                 f"{pct:.0f}% compras", delta_color="off")

        # Contrato (el icono de copiar aparece al pasar/tocar el bloque)
        st.caption("Contrato (CA) - tocá el ícono para copiar:")
        st.code(m["ca"], language=None)

        l1, l2, l3 = st.columns(3)
        l1.link_button("DEXScreener", m["dex_url"], use_container_width=True)
        l2.link_button("RugCheck", f"https://rugcheck.xyz/tokens/{m['ca']}",
                       use_container_width=True)
        l3.link_button("GMGN", f"https://gmgn.ai/sol/token/{m['ca']}",
                       use_container_width=True)

st.divider()
st.caption("⚠️ Herramienta informativa. Los memecoins son extremadamente "
           "riesgosos: podés perder el 100%. Verificá siempre manualmente "
           "antes de comprar. No es consejo financiero.")

# ----------------------------------------------------------------------------
# Auto-refresco
# ----------------------------------------------------------------------------
if auto_refresh:
    time.sleep(60)
    st.rerun()
