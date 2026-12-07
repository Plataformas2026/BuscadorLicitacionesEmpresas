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

MEJORAS DE ESTA VERSIÓN (todas reutilizan la IA y las funciones de reranking_groq.py; nada se duplica):
  - «Generar las 5 recomendaciones de hoy»: UNA petición a Groq (reranking_groq.llamar_groq) con una muestra equilibrada de las
    alertas de TODAS las empresas (los datos de empresa son los de reranking_groq.empresa_rapida, con sus observaciones). La IA elige
    las mejores parejas licitación-empresa y dice qué empresa debe recibir cada una. Python valida: solo valen parejas de la lista,
    una empresa por licitación, y una recomendación se descarta si las observaciones de la empresa la excluyen (la cita se verifica
    con reranking_groq._efecto_observaciones). Cada recomendación lleva su botón «Pedir explicación».
  - «Pedir explicación» en cada fila de la tabla y en cada recomendación: reranking_groq.ampliar_explicacion (el «informe más
    completo» de Coincidencia Inteligente). Las explicaciones se guardan por pareja licitación-empresa y se comparten.
  - Orden: de mayor a menor puntuación (= similitud coseno × 100, la misma escala que «Puntuación embeddings» de Coincidencia
    Inteligente).

AJUSTES POSTERIORES:
  - Las recomendaciones solo usan licitaciones PUBLICADAS EN LA SEMANA ACTUAL (lunes a domingo, por `fecha_publicacion`).
  - Caché DIARIA: las recomendaciones generadas se guardan en memoria del servidor (st.cache_resource, compartidas entre sesiones)
    y se reutilizan al volver a entrar. Antes de usarlas se comprueba que correspondan al día actual y a la semana actual; al día
    siguiente (o la semana siguiente) dejan de valer y pueden generarse otras nuevas. Si el servidor se reinicia, se pierden.
  - Mientras las recomendaciones válidas están visibles, el botón de generarlas no se muestra.
  - Las recomendaciones y cada explicación van en paneles desplegables (st.expander; si la versión de Streamlit no admite
    expanders anidados, las explicaciones de dentro del panel usan un <details> equivalente).

El cálculo no se lanza solo al abrir la app (todas las pestañas se ejecutan en cada interacción): se pulsa «Buscar alertas»; el
resultado se cachea 30 min y, una vez calculado, el desplegable de empresa filtra al instante.
"""
import html
import json
import os
import time
from datetime import date, timedelta

import streamlit as st
from streamlit.errors import StreamlitAPIException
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
MAX_CARACTERES_POR_CONSULTA = 3000                                                  # troceo de `in_` (como ingest/common.p)
ANCHOS_TABLA = [1.6, 3.0, 1.0, 1.3, 1.0, 1.0, 1.2, 0.9, 1.3]                        # columnas de la tabla con botones
_cliente_ia = None                                                                  # solo para pruebas (cliente HTTP falso)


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


def _puntos(alerta: dict):
    """Puntuación 0-100 (similitud coseno × 100, un decimal), o None si la RPC no devolvió la similitud."""
    sim = alerta.get("similitud")
    return round(float(sim) * 100, 1) if sim is not None else None


def _ordenar_por_puntuacion(alertas: list) -> list:
    """De mayor a menor puntuación (las que no tienen puntuación, al final; empates por empresa)."""
    return sorted(alertas, key=lambda a: (_puntos(a) is None, -(_puntos(a) or 0.0), a["empresa"]["nombre_empresa"]))


def _clave_par(alerta: dict) -> str:
    return f"{alerta['fila']['codigo_unico']}|{alerta['empresa']['numero_interno']}"


def _fmt(valor) -> str:
    return "—" if valor is None else f"{valor:.1f}".rstrip("0").rstrip(".")


def _resultado_alertas(supabase: Client, empresas: list, indice: dict) -> dict:
    """Calcula (o recupera de la caché de 30 min) las alertas de todas las empresas y las deja en la sesión."""
    huella = "|".join(f"{e['clave_empresa']}:{e['fecha_actualizacion']}" for e in empresas)
    resultado = _calcular_alertas(supabase, empresas, indice["matriz"], huella, date.today().isoformat())
    st.session_state["alertas_resultado"] = resultado
    return resultado


def _desplegable_explicacion(alerta: dict, texto: str, abierto: bool):
    """La explicación en un panel desplegable."""
    titulo = f"Por qué encaja con {alerta['empresa']['nombre_empresa']}"
    try:
        caja = st.expander(titulo, expanded=abierto)
    except StreamlitAPIException:
        caja = None
    if caja is not None:
        with caja:
            st.markdown(texto)
    else:
        st.markdown(
            f"<details{' open' if abierto else ''}><summary><b>{html.escape(titulo)}</b></summary>\n\n"
            f"{html.escape(texto, quote=False)}\n\n</details>",
            unsafe_allow_html=True,
        )


def _pedir_explicacion(alerta: dict, contexto: str, valoracion: dict = None):
    """Botón «Pedir explicación» de una pareja licitación-empresa y, debajo, la explicación (desplegable) si ya se ha pedido."""
    explicaciones = st.session_state.setdefault("alertas_explicaciones", {})
    clave = _clave_par(alerta)
    recien = False
    if st.button("Pedir explicación", key=f"alertas_exp_{contexto}_{clave}", use_container_width=True):
        with st.spinner("La IA está redactando la explicación..."):
            posicion = {"puntuacion_embeddings": _puntos(alerta), "origen": "alerta por similitud de embeddings"}
            explicaciones[clave] = reranking_groq.ampliar_explicacion(
                alerta["fila"], alerta["empresa"], posicion,
                valoracion or {"puntuacion_embeddings": _puntos(alerta)}, cliente=_cliente_ia)
        recien = True
    if clave in explicaciones:
        texto, error = explicaciones[clave]
        if error:
            st.error(f"No se pudo generar la explicación: {error}")
        else:
            _desplegable_explicacion(alerta, texto, abierto=recien)


# ------------------------------------------------------------------
# Tabla de resultados (con botón «Pedir explicación» por fila)
# ------------------------------------------------------------------
def _clave_orden(alerta: dict, campo: str):
    """Devuelve un valor estable para ordenar una alerta por la columna elegida."""
    fila = alerta["fila"]
    if campo == "Empresa":
        valor = alerta["empresa"].get("nombre_empresa")
    elif campo == "Título":
        valor = fila.get("titulo")
    elif campo == "Fuente":
        valor = fila.get("fuente_origen")
    elif campo == "Lugar":
        valor = alerta.get("lugar")
    elif campo == "Publicación":
        valor = fila.get("fecha_publicacion")
    elif campo == "Cierre":
        valor = fila.get("fecha_limite")
    elif campo == "Puntuación":
        valor = _puntos(alerta)
        return (valor is None, float(valor or 0))
    else:
        valor = ""

    texto = str(valor or "").strip()
    # Las fechas suelen venir en formato ISO (AAAA-MM-DD), que se ordena correctamente
    # como texto. Los valores vacíos quedan al final en orden ascendente.
    return (not bool(texto), texto.casefold())


def _tabla_con_botones(alertas: list):
    columnas = ["Empresa", "Título", "Fuente", "Lugar", "Publicación", "Cierre", "Enlace", "Puntuación", ""]
    campos_ordenables = {"Empresa", "Título", "Fuente", "Lugar", "Publicación", "Cierre", "Puntuación"}
    campo_actual = st.session_state.get("alertas_orden_campo", "Puntuación")
    descendente = st.session_state.get("alertas_orden_desc", True)

    # Estilo discreto aplicado solo a los botones de los encabezados de esta tabla.
    st.markdown(
        """
        <style>
        .st-key-alertas-tabla-cabecera button {
            background-color: #f0f2f4 !important;
            color: #343a40 !important;
            border: 1px solid #d9dde2 !important;
            box-shadow: none !important;
        }
        .st-key-alertas-tabla-cabecera button:hover {
            background-color: #e4e7eb !important;
            border-color: #c5cbd2 !important;
            color: #212529 !important;
        }
        .st-key-alertas-tabla-cabecera button:focus:not(:active) {
            box-shadow: 0 0 0 1px #b8bec6 !important;
        }
        </style>
        """,
        unsafe_allow_html=True,
    )
    with st.container(key="alertas-tabla-cabecera"):
        cabecera = st.columns(ANCHOS_TABLA)
        for col, texto in zip(cabecera, columnas):
            if texto in campos_ordenables:
                flecha = (" ▼" if descendente else " ▲") if texto == campo_actual else ""
                if col.button(f"{texto}{flecha}", key=f"alertas_orden_{texto}", use_container_width=True):
                    if campo_actual == texto:
                        descendente = not descendente
                    else:
                        campo_actual = texto
                        # Por defecto, fechas y puntuación muestran primero los valores más recientes/altos.
                        descendente = texto in {"Publicación", "Cierre", "Puntuación"}
                    st.session_state["alertas_orden_campo"] = campo_actual
                    st.session_state["alertas_orden_desc"] = descendente
                    campo_actual = st.session_state["alertas_orden_campo"]
                    descendente = st.session_state["alertas_orden_desc"]
            else:
                col.markdown(f"**{texto}**")

    alertas_ordenadas = sorted(
        alertas,
        key=lambda alerta: _clave_orden(alerta, campo_actual),
        reverse=descendente,
    )
    # Conservar los valores vacíos al final también cuando el orden es descendente.
    con_valor = [a for a in alertas_ordenadas if _clave_orden(a, campo_actual)[0] is False]
    sin_valor = [a for a in alertas_ordenadas if _clave_orden(a, campo_actual)[0] is True]
    alertas_ordenadas = con_valor + sin_valor

    for a in alertas_ordenadas:
        fila = a["fila"]
        celdas = st.columns(ANCHOS_TABLA)
        celdas[0].write(a["empresa"]["nombre_empresa"])
        celdas[1].write(fila.get("titulo") or "Sin título")
        celdas[2].write(fila.get("fuente_origen") or "No especificada")
        celdas[3].write(a["lugar"])
        celdas[4].write(fila.get("fecha_publicacion") or "No especificada")
        celdas[5].write(fila.get("fecha_limite") or "No especificada")
        celdas[6].markdown(f"[Ver convocatoria]({fila['url_oficial']})" if fila.get("url_oficial") else "")
        celdas[7].write(_fmt(_puntos(a)))
        with celdas[8]:
            clave = _clave_par(a)
            explicaciones = st.session_state.setdefault("alertas_explicaciones", {})
            pedir = st.button("Pedir explicación", key=f"alertas_exp_tabla_{clave}", use_container_width=True)
        recien = False
        if pedir:
            with st.spinner("La IA está redactando la explicación..."):
                explicaciones[clave] = reranking_groq.ampliar_explicacion(
                    fila, a["empresa"], {"puntuacion_embeddings": _puntos(a), "origen": "alerta por similitud de embeddings"},
                    {"puntuacion_embeddings": _puntos(a)}, cliente=_cliente_ia)
            recien = True
        if clave in explicaciones:
            texto, error = explicaciones[clave]
            if error:
                st.error(f"No se pudo generar la explicación: {error}")
            else:
                _desplegable_explicacion(a, texto, abierto=recien)


def render_tab_alertas(supabase: Client, encoder):
    st.subheader("Alertas")

    try:
        empresas, indice = matching._base_empresas(supabase, encoder)
    except ValueError as error:
        st.error(str(error))
        return

    nombres = sorted({e["nombre_empresa"] for e in empresas}, key=str.casefold)
    filtro = st.selectbox("Empresa", [TODAS] + nombres, key="alertas_filtro_empresa")

    if st.button("Buscar alertas", key="alertas_buscar", use_container_width=True):
        with st.spinner("Buscando licitaciones relevantes para cada empresa..."):
            _resultado_alertas(supabase, empresas, indice)

    resultado = st.session_state.get("alertas_resultado")
    if resultado is None:
        st.info("Pulsa **Buscar alertas** para calcularlas.")
        return

    if resultado["errores"]:
        st.warning(
            f"No se pudo consultar a {resultado['errores']} empresa(s); "
            "sus alertas pueden faltar."
        )

    alertas = _ordenar_por_puntuacion(
        [
            a for a in resultado["alertas"]
            if filtro == TODAS
            or a["empresa"]["nombre_empresa"] == filtro
        ]
    )

    if not alertas:
        st.info(
            "No hay alertas de alta relevancia"
            + (
                "."
                if filtro == TODAS
                else f" para {filtro}."
            )
        )
        return

    st.success(
        f"{len(alertas)} alerta(s), de mayor a menor puntuación."
    )
    _tabla_con_botones(alertas)