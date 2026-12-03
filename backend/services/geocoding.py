import json
import os
import math
import re
import pandas as pd
from unidecode import unidecode

MUNICIPIOS_FILE = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "municipios.json")
municipios_db = []

try:
    with open(MUNICIPIOS_FILE, "r", encoding="utf-8") as f:
        municipios_db = json.load(f)
except FileNotFoundError:
    municipios_db = []

def normalize_string(s: str) -> str:
    """Normaliza nomes para comparação: sem acentos, caixa, hífens, apóstrofos e espaços extras
    (ex.: "Olho-d'Água" e "Olho d Agua" ficam iguais)."""
    if not isinstance(s, str):
        return ""
    text = unidecode(s).lower().replace('-', ' ')
    text = re.sub(r"['`´]", ' ', text)
    return ' '.join(text.split())

def _index_by_name(municipios: list[dict]) -> dict[str, list[dict]]:
    index: dict[str, list[dict]] = {}
    for municipio in municipios:
        index.setdefault(normalize_string(municipio['nome']), []).append(municipio)
    return index


# Índice por nome normalizado: evita percorrer toda a referência a cada linha importada.
municipios_por_nome = _index_by_name(municipios_db)


def find_municipio(nome: str, uf: str = '') -> dict | None:
    nome_norm = normalize_string(nome)
    uf_norm = normalize_string(uf)
    if not nome_norm:
        return None
    matches = [municipio for municipio in municipios_por_nome.get(nome_norm, [])
               if not uf_norm or normalize_string(municipio['uf']) == uf_norm]
    return matches[0] if len(matches) == 1 else None


def valid_coordinates(latitude, longitude) -> bool:
    try:
        latitude, longitude = float(latitude), float(longitude)
        return (math.isfinite(latitude) and math.isfinite(longitude)
                and -90 <= latitude <= 90 and -180 <= longitude <= 180
                and (latitude, longitude) != (0, 0))
    except (ValueError, TypeError):
        return False

def _column(df: pd.DataFrame, name: str, default=None) -> pd.Series:
    return df[name] if name in df.columns else pd.Series(default, index=df.index, dtype=object)


def enrich_dataframe(df: pd.DataFrame) -> pd.DataFrame:
    lats = []
    lngs = []
    estados = []
    cache: dict[tuple, dict | None] = {}
    for nome, uf, source_latitude, source_longitude in zip(
        _column(df, 'municipio', ''), _column(df, 'estado', ''),
        _column(df, 'latitude'), _column(df, 'longitude'),
    ):
        key = (nome, uf)
        if key not in cache:
            cache[key] = find_municipio(nome, uf)
        municipio = cache[key]
        if valid_coordinates(source_latitude, source_longitude):
            lats.append(float(source_latitude))
            lngs.append(float(source_longitude))
        elif municipio:
            lats.append(municipio['latitude'])
            lngs.append(municipio['longitude'])
        else:
            lats.append(None)
            lngs.append(None)
        estados.append(uf or (municipio['uf'] if municipio else ''))

    df['latitude'] = lats
    df['longitude'] = lngs
    df['estado'] = estados
    return df
