from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, UploadFile, File, Form, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
import io
import logging
import os
import secrets
from datetime import date
from typing import Optional, List
import pandas as pd

from models import UploadResponse, ResumoAnalytics, MapaPoint, AlertaEpidemiologico
from services.data_store import data_store
from services.excel_parser import parse_excel
from services.geocoding import enrich_dataframe
from services.analytics import get_resumo, get_mapa_data, get_alertas

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
EXAMPLE_FILENAME = 'demonstracao-sintetica.xlsx'
# Quando definido (ex.: no Render), importar uma planilha exige este código. Ver o painel continua livre.
UPLOAD_CODE = os.getenv('CODIGO_UPLOAD', '').strip()


def _check_upload_code(codigo: Optional[str]) -> None:
    if UPLOAD_CODE and not secrets.compare_digest((codigo or '').strip().encode(), UPLOAD_CODE.encode()):
        raise HTTPException(status_code=403, detail='Código de acesso inválido. Peça o código à equipe responsável pelo painel.')


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # A base fica em memória: quando o serviço reinicia (por exemplo, ao "acordar" no Render),
    # carregamos a demonstração para o painel não abrir vazio. Defina CARREGAR_DEMONSTRACAO=0 para desativar.
    if os.getenv('CARREGAR_DEMONSTRACAO', '1') != '0' and not data_store.has_data():
        try:
            load_workbook(build_example_workbook(), EXAMPLE_FILENAME, demonstracao=True)
        except Exception:
            logger.exception('Falha ao carregar a demonstração na inicialização.')
    yield


app = FastAPI(title="Painel Hanseníase API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=os.getenv('CORS_ORIGINS', 'http://localhost:5173,http://127.0.0.1:5173').split(','),
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class FiltrosQuery:
    """Parâmetros de filtro compartilhados pelas rotas de consulta."""

    def __init__(
        self,
        estado: Optional[str] = None,
        municipio: Optional[str] = None,
        bairro: Optional[str] = None,
        id_unidade: Optional[str] = None,
        unidade: Optional[str] = None,
        bimestre: Optional[str] = None,
        forma_predominante: Optional[str] = None,
        tem_menor_15: Optional[str] = None,
        tem_grau_2: Optional[str] = None,
        data_inicio: Optional[date] = None,
        data_fim: Optional[date] = None,
        classificacao: Optional[str] = None,
    ):
        self.values = dict(
            estado=estado, municipio=municipio, bairro=bairro, id_unidade=id_unidade,
            unidade=unidade, bimestre=bimestre, forma_predominante=forma_predominante,
            tem_menor_15=tem_menor_15, tem_grau_2=tem_grau_2,
            data_inicio=data_inicio, data_fim=data_fim, classificacao=classificacao,
        )


def _filtered_data(filtros: FiltrosQuery) -> pd.DataFrame:
    """Validate the filters and return the matching records."""
    values = filtros.values
    if values['data_inicio'] and values['data_fim'] and values['data_inicio'] > values['data_fim']:
        raise HTTPException(status_code=422, detail='A data inicial deve ser anterior ou igual à data final.')
    if values['classificacao'] and data_store.contains('classificacao_operacional', 'AGREGADO'):
        raise HTTPException(status_code=422, detail='Esta base contém contagens PB/MB agregadas. Consulte a distribuição por classificação sem filtrar os registros.')
    return data_store.filter_data(**{k: v for k, v in values.items() if v is not None})


def _require_data():
    if not data_store.has_data():
        raise HTTPException(status_code=400, detail="Nenhum dado carregado.")


def _records(df: pd.DataFrame) -> list[dict]:
    records = df.to_dict(orient='records')
    for record in records:
        if pd.notna(record.get('data_notificacao')):
            record['data_notificacao'] = record['data_notificacao'].strftime('%Y-%m-%d')
        for key, value in record.items():
            if pd.isna(value):
                record[key] = None
    return records


def build_example_workbook() -> bytes:
    cities = [('São Luís', 'MA'), ('Imperatriz', 'MA'), ('Cidelândia', 'MA'), ('Açailândia', 'MA'), ('João Lisboa', 'MA'), ('Davinópolis', 'MA')]
    records = []
    for month in range(1, 7):
        for position, (municipality, state) in enumerate(cities):
            for classification in ['PB', 'MB']:
                cases = 2 + (month * (position + 1)) % 9 + (4 if classification == 'MB' else 0)
                records.append({'municipio': municipality, 'estado': state,
                                'data_notificacao': f'2025-{month:02d}-15',
                                'classificacao_operacional': classification,
                                'casos_novos': cases, 'casos_acompanhamento': position % 3,
                                'menores_de_15': 1 if position % 2 == 0 else 0,
                                'grau_incapacidade_2': 1 if position % 3 == 0 else 0})
    output = io.BytesIO()
    pd.DataFrame(records).to_excel(output, index=False)
    return output.getvalue()


def load_workbook(contents: bytes, filename: str, demonstracao: bool) -> UploadResponse:
    """Parse, geocode and store a workbook. CPU-bound: call it outside the event loop."""
    df, metadata = parse_excel(contents)
    df = enrich_dataframe(df)
    warnings = [f"Aba importada: {metadata['aba_importada']}. As demais abas não foram somadas."]
    aggregate = df['classificacao_operacional'].eq('AGREGADO')
    inconsistent = aggregate & ((df['pb'] + df['mb']) != df['casos_novos'])
    if inconsistent.any():
        warnings.append(f'{int(inconsistent.sum())} registros com total PB/MB diferente dos casos novos. O gráfico de classificação usa as contagens PB/MB informadas; o mapa e a evolução usam casos novos.')
    for indicator in ['menores_de_15', 'grau_incapacidade_2']:
        if (df[indicator] > df['casos_novos']).any():
            warnings.append(f'A coluna {indicator} contém contagens maiores que os casos novos. Confira a base antes de interpretar os sinais.')
    unmapped = int(df.loc[df['latitude'].isna() | df['longitude'].isna(), 'casos_novos'].sum())
    if unmapped:
        warnings.append(f'{unmapped} casos novos sem localização. Confira o nome do município e a UF (nomes repetidos em mais de um estado exigem a UF) ou informe latitude e longitude.')
    discarded = metadata['total_registros'] - metadata['registros_validos']
    if discarded:
        warnings.append(f'{discarded} registros descartados por localidade ou data inválida.')
    if df['data_notificacao'].dt.year.eq(2000).any():
        warnings.append('Há períodos sem ano explícito. O ano 2000 é usado apenas como referência interna; informe o ano para comparação temporal.')
    data_store.set_data(df, {'filename': filename, 'demonstracao': demonstracao, 'warnings': warnings})

    return UploadResponse(
        success=True,
        message="Arquivo processado com sucesso.",
        total_registros=metadata['total_registros'],
        registros_validos=metadata['registros_validos'],
        colunas_encontradas=metadata['colunas_encontradas'],
        preview=_records(df.head(5)),
        warnings=warnings,
    )


@app.post("/upload", response_model=UploadResponse)
async def upload_file(file: UploadFile = File(...), demonstracao: bool = Form(False), codigo: Optional[str] = Form(None)):
    _check_upload_code(codigo)
    if not (file.filename or '').lower().endswith(('.xls', '.xlsx')):
        raise HTTPException(status_code=400, detail="Formato de arquivo inválido. Apenas Excel é permitido.")

    contents = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(contents) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=400, detail="Arquivo muito grande. Limite é 10MB.")

    try:
        # Processamento pesado (pandas) fora do event loop, para não travar as outras requisições.
        return await run_in_threadpool(load_workbook, contents, file.filename, demonstracao)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"Erro ao processar arquivo: {e}")
    except Exception:
        logger.exception('Falha inesperada ao processar %s', file.filename)
        raise HTTPException(status_code=400, detail="Não foi possível processar a planilha. Confira o formato e as colunas e tente novamente.")


@app.get('/exemplo')
def example_file():
    return Response(build_example_workbook(), media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition': f'attachment; filename="{EXAMPLE_FILENAME}"'})


@app.get('/status')
def dataset_status():
    return {'has_data': data_store.has_data(), 'upload_protegido': bool(UPLOAD_CODE), **data_store.get_metadata()}


@app.get("/bairros")
def get_bairros(estado: Optional[str] = None, municipio: Optional[str] = None):
    if not data_store.has_data():
        return []
    df = data_store.filter_data(estado=estado, municipio=municipio)
    if 'bairro' not in df.columns:
        return []
    return sorted([b for b in df['bairro'].dropna().unique().tolist() if b])


@app.get("/unidades")
def get_unidades(estado: Optional[str] = None, municipio: Optional[str] = None):
    """Return distinct unidades de saúde, optionally filtered by estado/municipio."""
    if not data_store.has_data():
        return []
    df = data_store.filter_data(estado=estado, municipio=municipio)
    if 'unidade' not in df.columns:
        return []
    columns = [column for column in ('id_unidade', 'unidade') if column in df.columns]
    options = df[columns].dropna(subset=['unidade']).drop_duplicates()
    return options.fillna('').sort_values(columns).to_dict(orient='records')


@app.get("/casos")
def get_casos(filtros: FiltrosQuery = Depends()):
    _require_data()
    return _records(_filtered_data(filtros))


@app.get("/analytics/resumo", response_model=ResumoAnalytics)
def analytics_resumo(filtros: FiltrosQuery = Depends()):
    _require_data()
    return get_resumo(_filtered_data(filtros))


@app.get("/analytics/mapa", response_model=List[MapaPoint])
def analytics_mapa(filtros: FiltrosQuery = Depends()):
    _require_data()
    return get_mapa_data(_filtered_data(filtros))


@app.get("/analytics/alertas", response_model=List[AlertaEpidemiologico])
def analytics_alertas(filtros: FiltrosQuery = Depends()):
    if not data_store.has_data():
        return []
    return get_alertas(_filtered_data(filtros))
