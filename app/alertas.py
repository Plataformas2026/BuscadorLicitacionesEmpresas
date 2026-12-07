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
