"""
alertas.py
----------
Pestaña «Alertas»: licitaciones con ALTA probabilidad de interesar a alguna empresa. Solo añade esta pestaña; no cambia el
comportamiento de las demás ni de ninguna tabla.

REUTILIZA lo que ya existe (no calcula embeddings nuevos ni duplica procesos):
  - EMPRESAS y su embedding: el mismo índice cacheado de «Coincidencia Inteligente» (matching._base_empresas ->
    ranking_embeddings.construir_indice: «passage: » + nombre, sector, palabras clave y proyectos tipo).
  - LICITACIONES y su embedding: el que ya está guardado en Supabase (columna `embedding` de `licitaciones_internacionales`,
    generado en la ingesta con «passage: »), consultado con la RPC `buscar_licitaciones_internacionales` que usa el buscador de
    la primera pestaña. El vector de cada empresa hace de consulta, así que no se descarga ningún embedding.
  - Datos de la tabla (Título, Fuente, Lugar, Publicación, Cierre, Enlace) y reglas de vigencia: las de la primera pestaña
    (`search.COLUMNAS_LISTADO`; «Lugar» = `pais` + `paises` sin duplicados; no se muestran las «Vistas»; las licitaciones sin
    fecha de cierre se consideran vigentes y las ya cerradas no salen).

PRECISIÓN ANTES QUE VOLUMEN (cada filtro solo quita alertas, nunca añade):
  1. Umbral de similitud alto (`UMBRAL_SIMILITUD`, coseno entre embeddings, misma escala que la «puntuación embeddings ÷ 100» de
     Coincidencia Inteligente). La RPC solo devuelve lo que lo supera.
  2. Como mucho `MAX_LICITACIONES_POR_EMPRESA` licitaciones por empresa (las más parecidas).
  3. Cada licitación se asigna como mucho a sus `MAX_EMPRESAS_POR_LICITACION` empresas más parecidas (si una licitación se parece
     a muchas empresas, solo cuenta en las que mejor encajan).
  4. Se descarta el par si el país de la licitación figura EXPRESAMENTE en las «zonas y países descartados» de la empresa (la
     misma comprobación literal de reranking_groq.mencion_en_descartados; sin llamar a GPT).
Si algún umbral resulta demasiado laxo o estricto, se ajusta con las constantes (o con las variables de entorno ALERTAS_*).

El cálculo no se lanza solo al abrir la app (todas las pestañas se ejecutan en cada interacción): se pulsa «Buscar alertas»; el
resultado se cachea 30 min y, una vez calculado, el desplegable de empresa filtra al instante.
"""
import os
from datetime import date

import pandas as pd
import streamlit as st
from supabase import Client

import matching
import reranking_groq
from search import COLUMNAS_LISTADO


def _numero(clave: str, por_defecto: float, tipo=float):
    try:
        return tipo(os.getenv(clave, por_defecto))
    except (TypeError, ValueError):
        return por_defecto


UMBRAL_SIMILITUD = _numero("ALERTAS_UMBRAL_SIMILITUD", 0.86)                       # coseno mínimo (alto y conservador)
MAX_LICITACIONES_POR_EMPRESA = _numero("ALERTAS_MAX_LICITACIONES_POR_EMPRESA", 5, int)
MAX_EMPRESAS_POR_LICITACION = _numero("ALERTAS_MAX_EMPRESAS_POR_LICITACION", 3, int)
RPC_LICITACIONES = "buscar_licitaciones_internacionales"                            # la misma RPC de la primera pestaña
TODAS = "Todas"
MAX_CARACTERES_POR_CONSULTA = 3000                                                  # troceo de `in_` (como ingest/common.py)


def _lugar(fila: dict) -> str:
    """Igual que la tabla de la primera pestaña: `pais` + `paises`, sin duplicados."""
    conjunto = set()
    if isinstance(fila.get("pais"), str) and fila["pais"].strip():
        conjunto.add(fila["pais"].strip())
    if isinstance(fila.get("paises"), list):
        conjunto.update(p.strip() for p in fila["paises"] if isinstance(p, str) and p.strip())
    return ", ".join(sorted(conjunto)) if conjunto else "No especificado"


def _trozos(claves: list) -> list:
    lotes, actual, largo = [], [], 0
    for clave in claves:
        if actual and largo + len(clave) + 3 > MAX_CARACTERES_POR_CONSULTA:
            lotes.append(actual)
            actual, largo = [], 0
        actual.append(clave)
        largo += len(clave) + 3
    if actual:
        lotes.append(actual)
    return lotes


def _filas_de_licitaciones(supabase: Client, codigos: list) -> dict:
    """{codigo_unico: fila} con las mismas columnas que la primera pestaña."""
    filas = {}
    for lote in _trozos(codigos):
        respuesta = supabase.table("licitaciones_internacionales").select(COLUMNAS_LISTADO).in_("codigo_unico", lote).execute()
        for f in respuesta.data or []:
            filas[f["codigo_unico"]] = f
    return filas


@st.cache_data(ttl=1800, show_spinner=False)
def _calcular_alertas(_supabase: Client, _empresas: list, _matriz, huella: str, hoy: str) -> dict:
    """
    {'alertas': [dict por par empresa-licitación, de más a menos similar], 'errores': nº de empresas cuya consulta falló}.
    `huella` (datos de las empresas) y `hoy` solo sirven de clave de caché.
    """
    pares, errores = [], 0
    for empresa, vector in zip(_empresas, _matriz):
        try:
            respuesta = _supabase.rpc(RPC_LICITACIONES, {
                "query_embedding": [float(x) for x in vector],
                "match_threshold": UMBRAL_SIMILITUD,
                "match_count": MAX_LICITACIONES_POR_EMPRESA,
            }).execute()
        except Exception:  # noqa: BLE001 - una empresa que falla no tumba el resto
            errores += 1
            continue
        for orden, r in enumerate(respuesta.data or []):
            if r.get("codigo_unico"):
                pares.append((empresa, r["codigo_unico"], r.get("similarity"), orden))

    filas = _filas_de_licitaciones(_supabase, sorted({p[1] for p in pares})) if pares else {}

    candidatos = []
    for empresa, codigo, similitud, orden in pares:
        fila = filas.get(codigo)
        if not fila or fila.get("visto"):                                    # las «Vistas» no se muestran (como en el buscador)
            continue
        if fila.get("fecha_limite") and fila["fecha_limite"] < hoy:          # sin fecha de cierre = vigente; cerradas fuera
            continue
        lugar = _lugar(fila)
        if lugar != "No especificado" and reranking_groq.mencion_en_descartados(lugar, empresa.get("zonas_descartadas")):
            continue                                                         # país expresamente descartado por la empresa
        candidatos.append({"empresa": empresa, "fila": fila, "lugar": lugar, "similitud": similitud, "orden": orden})

    # Cada licitación solo cuenta en las empresas que mejor encajan con ella.
    por_licitacion = {}
    for c in candidatos:
        por_licitacion.setdefault(c["fila"]["codigo_unico"], []).append(c)
    alertas = []
    for lista in por_licitacion.values():
        lista.sort(key=lambda c: (-(c["similitud"] if c["similitud"] is not None else 0.0), c["orden"]))
        alertas.extend(lista[:MAX_EMPRESAS_POR_LICITACION])
    alertas.sort(key=lambda c: (-(c["similitud"] if c["similitud"] is not None else 0.0), c["empresa"]["nombre_empresa"]))
    return {"alertas": alertas, "errores": errores}


def _tabla(alertas: list) -> pd.DataFrame:
    return pd.DataFrame([{
        "Empresa": a["empresa"]["nombre_empresa"],
        "Título": a["fila"].get("titulo") or "Sin título",
        "Fuente": a["fila"].get("fuente_origen") or "No especificada",
        "Lugar": a["lugar"],
        "Publicación": a["fila"].get("fecha_publicacion") or "No especificada",
        "Cierre": a["fila"].get("fecha_limite") or "No especificada",
        "Enlace": a["fila"].get("url_oficial") or "",
    } for a in alertas], columns=["Empresa", "Título", "Fuente", "Lugar", "Publicación", "Cierre", "Enlace"])


def render_tab_alertas(supabase: Client, encoder):
    st.subheader("Alertas")
    st.caption(
        "Licitaciones vigentes con alta probabilidad de interesar a alguna empresa, según la similitud entre sus embeddings "
        f"(umbral conservador: {UMBRAL_SIMILITUD:.2f}). Pocas alertas, de alta relevancia."
    )

    try:
        empresas, indice = matching._base_empresas(supabase, encoder)
    except ValueError as error:
        st.error(str(error))
        return

    nombres = sorted({e["nombre_empresa"] for e in empresas}, key=str.casefold)
    filtro = st.selectbox("Empresa", [TODAS] + nombres, key="alertas_filtro_empresa")

    if st.button("Buscar alertas", key="alertas_buscar", use_container_width=True):
        with st.spinner("Buscando licitaciones relevantes para cada empresa..."):
            huella = "|".join(f"{e['clave_empresa']}:{e['fecha_actualizacion']}" for e in empresas)
            st.session_state["alertas_resultado"] = _calcular_alertas(
                supabase, empresas, indice["matriz"], huella, date.today().isoformat()
            )

    resultado = st.session_state.get("alertas_resultado")
    if resultado is None:
        st.info("Pulsa **Buscar alertas** para calcularlas.")
        return
    if resultado["errores"]:
        st.warning(f"No se pudo consultar a {resultado['errores']} empresa(s); sus alertas pueden faltar.")

    alertas = [a for a in resultado["alertas"] if filtro == TODAS or a["empresa"]["nombre_empresa"] == filtro]
    if not alertas:
        st.info("No hay alertas de alta relevancia" + ("." if filtro == TODAS else f" para {filtro}."))
        return

    st.success(f"{len(alertas)} alerta(s).")
    st.dataframe(
        _tabla(alertas),
        hide_index=True,
        use_container_width=True,
        column_config={"Enlace": st.column_config.LinkColumn("Enlace", display_text="Ver convocatoria")},
    )
