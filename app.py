from flask import Flask, render_template, request, redirect, url_for, flash, send_file, jsonify, session, g
import json
import sqlite3
import re
import unicodedata
import secrets
import tempfile
from html import escape as html_escape
from pathlib import Path
from decimal import Decimal, InvalidOperation, ROUND_HALF_DOWN, ROUND_HALF_UP
from datetime import date, datetime, timedelta
import io
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from markupsafe import Markup

BASE = Path(__file__).resolve().parent
DB = BASE / "due.db"
app = Flask(__name__)
app.secret_key = "troque-esta-chave-em-producao"

CONTRACT_IMPORT_STAGE_TTL = 1800
CONTRACT_IMPORT_STAGE_PREFIX = "duecontrol_contract_import_"
INVOICE_IMPORT_STAGE_TTL = 1800
INVOICE_IMPORT_STAGE_PREFIX = "duecontrol_invoice_import_"
INVOICE_CONTRACT_SCHEMA_VERSION = 1
INVOICE_SCHEMA_VERSION = 27
INVOICE_LEGACY_SCHEMA_VERSION = 15
SAFRA_SCHEMA_VERSION = 27

SALDO_TOLERANCE = Decimal("0.005")
CONVERSION_RULE_HALF_DOWN = "HALF_DOWN"
CONVERSION_RULE_HALF_UP = "HALF_UP"
CONVERSION_RULE_DEFAULT = CONVERSION_RULE_HALF_UP
CONVERSION_RULES = (CONVERSION_RULE_HALF_DOWN, CONVERSION_RULE_HALF_UP)
STATUS_PENDENTE = "PENDENTE"
STATUS_CONCLUIDO = "CONCLUÍDO"
STATUS_PARCIAL = "PARCIAL"
STATUS_AVERBACAO_SIM = "SIM"
STATUS_AVERBACAO_NAO = "NÃO"
STATUS_AVERBACAO_OPTIONS = (STATUS_AVERBACAO_SIM, STATUS_AVERBACAO_NAO)
CATEGORIA_CAMBIO_EXPORTACAO = "Câmbio Exportação"
CATEGORIA_CAMBIO_FINANCEIRO = "Câmbio Financeiro"
CURRENCY_PALETTE = {
    "BRL": {"class": "currency--brl", "background": "#E6F4EA", "text": "#137333"},
    "USD": {"class": "currency--usd", "background": "#E8F0FE", "text": "#1A73E8"},
    "EUR": {"class": "currency--eur", "background": "#F3E8FF", "text": "#6B21A8"},
    "_fallback": {"class": "currency--neutral", "background": "#F1F3F4", "text": "#3C4043"},
}
CATEGORIAS_CAMBIO = (
    CATEGORIA_CAMBIO_EXPORTACAO,
    CATEGORIA_CAMBIO_FINANCEIRO,
)
OPERACAO_FINANCEIRA_CATEGORIAS = ("ACC", "ACE", "PPE")
FINANCIAMENTO_STATUS_ABERTA = "ABERTA"
FINANCIAMENTO_STATUS_PARCIAL = "PARCIAL"
FINANCIAMENTO_STATUS_LIQUIDADA = "LIQUIDADA"
FINANCIAMENTO_STATUS_OPTIONS = (
    FINANCIAMENTO_STATUS_ABERTA,
    FINANCIAMENTO_STATUS_PARCIAL,
    FINANCIAMENTO_STATUS_LIQUIDADA,
)
FINANCIAMENTO_ORIGEM = "FINANCIAMENTO_EXPORTACOES"
FINANCIAMENTO_ORIGEM_LEGADO = "INVOICE_LEGADO"
PREVISAO_EMBARQUE_MIN_DIAS = 1
PREVISAO_EMBARQUE_MAX_DIAS = 360
PREVISAO_EMBARQUE_LEGADO_DIAS = 120
INVOICE_STATUS_AGUARDANDO_RECEBIMENTO = "AGUARDANDO_RECEBIMENTO"
# Mantido como alias de compatibilidade com o estado calculado antigo, que
# possuía uma opção PARCIAL separada.
INVOICE_STATUS_PARCIAL = INVOICE_STATUS_AGUARDANDO_RECEBIMENTO
INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO = "RECEBIDA_AGUARDANDO_CAMBIO"
INVOICE_STATUS_AGUARDANDO_CONTRATO = "AGUARDANDO_CONTRATO"
INVOICE_STATUS_LIQUIDADA = "LIQUIDADA"
INVOICE_STATUS_LABELS = {
    INVOICE_STATUS_AGUARDANDO_RECEBIMENTO: "AGUARDANDO RECEBIMENTO",
    INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO: "RECEBIDO AGUARDANDO CAMBIO",
    INVOICE_STATUS_AGUARDANDO_CONTRATO: "AGUARDANDO CONTRATO",
    INVOICE_STATUS_LIQUIDADA: "LIQUIDADA",
}
INVOICE_STATUS_OPTIONS = tuple(INVOICE_STATUS_LABELS.values())
INVOICE_STATUS_RECEBIDOS = frozenset({
    INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO,
    INVOICE_STATUS_AGUARDANDO_CONTRATO,
})


def normalize_invoice_commercial_contract_name(value, required=False):
    """Normaliza o nome do contrato comercial usado pelas Invoices.

    O campo textual legado continua sendo preservado durante o saneamento. A
    normalização é aplicada ao cadastro mestre e a todos os novos vínculos.
    ``None`` é um marcador legado de ausência de contrato, não um nome válido.
    """
    raw = "" if value is None else str(value)
    text_value = raw.strip()
    if text_value.casefold() in {"", "none", "nan", "nat"}:
        if required:
            raise ValueError("O Contrato comercial é obrigatório.")
        return None
    if any(unicodedata.category(character) == "Cc" for character in text_value):
        raise ValueError("O Contrato comercial não pode conter caracteres de controle.")
    text_value = " ".join(text_value.split()).upper()
    if len(text_value) > 120:
        raise ValueError("O Contrato comercial deve ter no máximo 120 caracteres.")
    if not text_value:
        if required:
            raise ValueError("O Contrato comercial é obrigatório.")
        return None
    return text_value

def normalize_invoice_status(value, default=None):
    """Normaliza o status da Invoice e aceita valores das versões anteriores."""
    if value is None or str(value).strip() == "":
        return default
    text_value = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii")
    key = re.sub(r"[^A-Z0-9]+", "_", text_value.upper()).strip("_")
    aliases = {
        "AGUARDANDO_RECEBIMENTO": INVOICE_STATUS_AGUARDANDO_RECEBIMENTO,
        "AGUARDANDO_RECEBIMENTO_INVOICE": INVOICE_STATUS_AGUARDANDO_RECEBIMENTO,
        "PARCIAL": INVOICE_STATUS_AGUARDANDO_RECEBIMENTO,
        "RECEBIDO": INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO,
        "RECEBIDO_AGUARDANDO_CAMBIO": INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO,
        "RECEBIDA_AGUARDANDO_CAMBIO": INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO,
        "AGUARDANDO_CONTRATO": INVOICE_STATUS_AGUARDANDO_CONTRATO,
        "LIQUIDADA": INVOICE_STATUS_LIQUIDADA,
    }
    normalized = aliases.get(key)
    if normalized is None:
        raise ValueError(
            "Status de Invoice invalido. Use: " + ", ".join(INVOICE_STATUS_OPTIONS) + "."
        )
    return normalized


def normalize_cambio_category(value, required=True):
    """Valida a categoria do fechamento sem degradar acentuação/UTF-8."""
    category = str(value or "").strip()
    if not category:
        if required:
            raise ValueError("A Categoria Câmbio é obrigatória.")
        return CATEGORIA_CAMBIO_EXPORTACAO
    if category not in CATEGORIAS_CAMBIO:
        raise ValueError(
            "Selecione uma Categoria Câmbio válida: "
            + ", ".join(CATEGORIAS_CAMBIO)
            + "."
        )
    return category


def normalize_operacao_financeira_category(
    value, required=True, display_label="Operação Financeira"
):
    """Valida a categoria própria das Operações Financeiras."""
    category = str(value or "").strip().upper()
    if not category:
        if required:
            raise ValueError(f"A Categoria da {display_label} é obrigatória.")
        return None
    if category not in OPERACAO_FINANCEIRA_CATEGORIAS:
        raise ValueError(
            f"Selecione uma Categoria de {display_label} válida: "
            + ", ".join(OPERACAO_FINANCEIRA_CATEGORIAS)
            + "."
        )
    return category


def normalize_operacao_financeira_number(
    value, required=True, display_label="Operação Financeira"
):
    """Normaliza o número externo sem permitir dados vazios ou de controle."""
    number = str(value or "").strip()
    if not number:
        if required:
            raise ValueError(f"O Número da {display_label} é obrigatório.")
        return None
    if any(unicodedata.category(character) == "Cc" for character in number):
        raise ValueError(
            f"O Número da {display_label} não pode conter caracteres de controle."
        )
    if len(number) > 120:
        raise ValueError(
            f"O Número da {display_label} deve ter no máximo 120 caracteres."
        )
    return number


def parse_previsao_embarque_dias(value, required=False):
    """Valida a previsão de embarque como quantidade inteira de dias."""
    raw = "" if value is None else str(value).strip()
    if not raw:
        if required:
            raise ValueError("A PREVISÃO EMBARQUE é obrigatória para Câmbio Exportação.")
        return None
    if not re.fullmatch(r"[0-9]+", raw):
        raise ValueError("A PREVISÃO EMBARQUE deve ser um número inteiro entre 1 e 360 dias.")
    dias = int(raw)
    if not PREVISAO_EMBARQUE_MIN_DIAS <= dias <= PREVISAO_EMBARQUE_MAX_DIAS:
        raise ValueError("A PREVISÃO EMBARQUE deve estar entre 1 e 360 dias.")
    return dias
INVOICE_STATUS_TYPES = (
    "PROFORMA", "COMMERCIAL_INVOICE", "SERVICE_INVOICE", "DEBIT_NOTE"
)
NDF_STATUS_ATIVA = "ATIVA"
NDF_STATUS_LIQUIDADA = "LIQUIDADA"
NDF_STATUS_CANCELADA = "CANCELADA"
NDF_STATUS_VENCIDA = "VENCIDA"
NDF_STATUSES = (NDF_STATUS_ATIVA, NDF_STATUS_LIQUIDADA, NDF_STATUS_CANCELADA)
NDF_TIPOS = ("BANCO", "TRADING")
NDF_POSICOES = ("COMPRA", "VENDA")
PTAX_MOEDAS = ("USD", "EUR")
TABLE_PAGE_SIZE = 20

SAFRA_PRODUTO_PADRAO = "AÇÚCAR"
SAFRA_UNIDADE_PADRAO = "MT"
MERCADOS_COMERCIAIS = ("INTERNO", "EXTERNO", "SPOT")
STATUS_CONTRATO_COMERCIAL_ABERTO = "ABERTO"
STATUS_CONTRATO_COMERCIAL_CANCELADO = "CANCELADO"
STATUS_FIXACAO_ATIVA = "ATIVA"
STATUS_FIXACAO_CANCELADA = "CANCELADA"
INCOTERMS_COMERCIAIS = ("FCA", "FOB", "CFR", "CIF")


def build_pagination(args, total, page_param="page", endpoint=None, per_page=TABLE_PAGE_SIZE, fixed_args=None):
    """Monta o estado comum de paginação sem descartar filtros ou outras tabelas."""
    try:
        page = max(1, int(args.get(page_param, 1)))
    except (TypeError, ValueError):
        page = 1
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    base_args = {
        key: value for key, value in args.items()
        if key != page_param and value not in (None, "")
    }
    base_args.update(fixed_args or {})

    def page_args(target_page):
        return {**base_args, page_param: target_page}

    if pages <= 7:
        page_items = list(range(1, pages + 1))
    elif page <= 4:
        page_items = [1, 2, 3, 4, 5, None, pages]
    elif page >= pages - 3:
        page_items = [1, None, pages - 4, pages - 3, pages - 2, pages - 1, pages]
    else:
        page_items = [1, None, page - 1, page, page + 1, None, pages]

    return {
        "endpoint": endpoint,
        "page_param": page_param,
        "page": page,
        "pages": pages,
        "per_page": per_page,
        "offset": (page - 1) * per_page,
        "page_items": page_items,
        "page_args": {item: page_args(item) for item in page_items if item is not None},
        "first_args": page_args(1),
        "previous_args": page_args(max(1, page - 1)),
        "next_args": page_args(min(pages, page + 1)),
        "last_args": page_args(pages),
    }


def build_sorting(args, sort_fields, sort_param="sort", direction_param="direction",
                  page_param="page", default_sort=None, default_direction="DESC"):
    """Valida a ordenação de uma tabela e monta os links sem o recorte atual."""
    raw_sort = args.get(sort_param)
    sort = raw_sort if raw_sort in sort_fields else default_sort
    if sort not in sort_fields:
        sort = None
    raw_direction = (args.get(direction_param) or default_direction).lower()
    direction = "ASC" if raw_direction == "asc" else "DESC"
    base_args = {
        key: value for key, value in args.items()
        if key not in {sort_param, direction_param, page_param}
        and value not in (None, "")
    }
    sort_links = {}
    for key in sort_fields:
        next_direction = "desc" if sort == key and direction == "ASC" else "asc"
        sort_links[key] = {
            **base_args,
            sort_param: key,
            direction_param: next_direction,
        }
    return sort, direction, sort_links


def sort_sql_term(expression, direction, kind="text"):
    """Ordena valores vazios por último e mantém a direção escolhida."""
    empty = f"({expression} IS NULL OR TRIM(CAST({expression} AS TEXT))='')"
    return f"CASE WHEN {empty} THEN 1 ELSE 0 END ASC, {expression} {direction}"
PTAX_API_URL = "https://olinda.bcb.gov.br/olinda/servico/PTAX/versao/v1/odata/CotacaoMoedaPeriodo"
PTAX_API_TIMEOUT = 20
CLIENTE_PAISES = (
    ("AD", "Andorra"), ("AE", "Emirados Árabes Unidos"), ("AF", "Afeganistão"),
    ("AG", "Antígua e Barbuda"), ("AI", "Anguilla"), ("AL", "Albânia"),
    ("AM", "Armênia"), ("AO", "Angola"), ("AQ", "Antártida"), ("AR", "Argentina"),
    ("AS", "Samoa Americana"), ("AT", "Áustria"), ("AU", "Austrália"), ("AW", "Aruba"),
    ("AX", "Ilhas Åland"), ("AZ", "Azerbaijão"), ("BA", "Bósnia e Herzegovina"),
    ("BB", "Barbados"), ("BD", "Bangladesh"), ("BE", "Bélgica"), ("BF", "Burkina Faso"),
    ("BG", "Bulgária"), ("BH", "Bahrein"), ("BI", "Burundi"), ("BJ", "Benim"),
    ("BL", "São Bartolomeu"), ("BM", "Bermudas"), ("BN", "Brunei"), ("BO", "Bolívia"),
    ("BQ", "Bonaire, Santo Eustáquio e Saba"), ("BR", "Brasil"), ("BS", "Bahamas"),
    ("BT", "Butão"), ("BV", "Ilha Bouvet"), ("BW", "Botsuana"), ("BY", "Belarus"),
    ("BZ", "Belize"), ("CA", "Canadá"), ("CC", "Ilhas Cocos"),
    ("CD", "República Democrática do Congo"), ("CF", "República Centro-Africana"),
    ("CG", "República do Congo"), ("CH", "Suíça"), ("CI", "Costa do Marfim"),
    ("CK", "Ilhas Cook"), ("CL", "Chile"), ("CM", "Camarões"), ("CN", "China"),
    ("CO", "Colômbia"), ("CR", "Costa Rica"), ("CU", "Cuba"), ("CV", "Cabo Verde"),
    ("CW", "Curaçau"), ("CX", "Ilha Christmas"), ("CY", "Chipre"), ("CZ", "Tchéquia"),
    ("DE", "Alemanha"), ("DJ", "Djibuti"), ("DK", "Dinamarca"), ("DM", "Dominica"),
    ("DO", "República Dominicana"), ("DZ", "Argélia"), ("EC", "Equador"), ("EE", "Estônia"),
    ("EG", "Egito"), ("EH", "Saara Ocidental"), ("ER", "Eritreia"), ("ES", "Espanha"),
    ("ET", "Etiópia"), ("FI", "Finlândia"), ("FJ", "Fiji"), ("FK", "Ilhas Malvinas"),
    ("FM", "Micronésia"), ("FO", "Ilhas Faroé"), ("FR", "França"), ("GA", "Gabão"),
    ("GB", "Reino Unido"), ("GD", "Granada"), ("GE", "Geórgia"), ("GF", "Guiana Francesa"),
    ("GG", "Guernsey"), ("GH", "Gana"), ("GI", "Gibraltar"), ("GL", "Groenlândia"),
    ("GM", "Gâmbia"), ("GN", "Guiné"), ("GP", "Guadalupe"), ("GQ", "Guiné Equatorial"),
    ("GR", "Grécia"), ("GS", "Geórgia do Sul e Ilhas Sandwich do Sul"), ("GT", "Guatemala"),
    ("GU", "Guam"), ("GW", "Guiné-Bissau"), ("GY", "Guiana"), ("HK", "Hong Kong"),
    ("HM", "Ilhas Heard e McDonald"), ("HN", "Honduras"), ("HR", "Croácia"), ("HT", "Haiti"),
    ("HU", "Hungria"), ("ID", "Indonésia"), ("IE", "Irlanda"), ("IL", "Israel"),
    ("IM", "Ilha de Man"), ("IN", "Índia"), ("IO", "Território Britânico do Oceano Índico"),
    ("IQ", "Iraque"), ("IR", "Irã"), ("IS", "Islândia"), ("IT", "Itália"),
    ("JE", "Jersey"), ("JM", "Jamaica"), ("JO", "Jordânia"), ("JP", "Japão"),
    ("KE", "Quênia"), ("KG", "Quirguistão"), ("KH", "Camboja"), ("KI", "Kiribati"),
    ("KM", "Comores"), ("KN", "São Cristóvão e Névis"), ("KP", "Coreia do Norte"),
    ("KR", "Coreia do Sul"), ("KW", "Kuwait"), ("KY", "Ilhas Cayman"), ("KZ", "Cazaquistão"),
    ("LA", "Laos"), ("LB", "Líbano"), ("LC", "Santa Lúcia"), ("LI", "Liechtenstein"),
    ("LK", "Sri Lanka"), ("LR", "Libéria"), ("LS", "Lesoto"), ("LT", "Lituânia"),
    ("LU", "Luxemburgo"), ("LV", "Letônia"), ("LY", "Líbia"), ("MA", "Marrocos"),
    ("MC", "Mônaco"), ("MD", "Moldávia"), ("ME", "Montenegro"), ("MF", "São Martinho"),
    ("MG", "Madagascar"), ("MH", "Ilhas Marshall"), ("MK", "Macedônia do Norte"),
    ("ML", "Mali"), ("MM", "Mianmar"), ("MN", "Mongólia"), ("MO", "Macau"),
    ("MP", "Ilhas Marianas do Norte"), ("MQ", "Martinica"), ("MR", "Mauritânia"),
    ("MS", "Montserrat"), ("MT", "Malta"), ("MU", "Maurício"), ("MV", "Maldivas"),
    ("MW", "Malaui"), ("MX", "México"), ("MY", "Malásia"), ("MZ", "Moçambique"),
    ("NA", "Namíbia"), ("NC", "Nova Caledônia"), ("NE", "Níger"), ("NF", "Ilha Norfolk"),
    ("NG", "Nigéria"), ("NI", "Nicarágua"), ("NL", "Países Baixos"), ("NO", "Noruega"),
    ("NP", "Nepal"), ("NR", "Nauru"), ("NU", "Niue"), ("NZ", "Nova Zelândia"),
    ("OM", "Omã"), ("PA", "Panamá"), ("PE", "Peru"), ("PF", "Polinésia Francesa"),
    ("PG", "Papua-Nova Guiné"), ("PH", "Filipinas"), ("PK", "Paquistão"), ("PL", "Polônia"),
    ("PM", "São Pedro e Miquelão"), ("PN", "Pitcairn"), ("PR", "Porto Rico"),
    ("PS", "Palestina"), ("PT", "Portugal"), ("PW", "Palau"), ("PY", "Paraguai"),
    ("QA", "Catar"), ("RE", "Reunião"), ("RO", "Romênia"), ("RS", "Sérvia"),
    ("RU", "Rússia"), ("RW", "Ruanda"), ("SA", "Arábia Saudita"), ("SB", "Ilhas Salomão"),
    ("SC", "Seicheles"), ("SD", "Sudão"), ("SE", "Suécia"), ("SG", "Singapura"),
    ("SH", "Santa Helena, Ascensão e Tristão da Cunha"), ("SI", "Eslovênia"),
    ("SJ", "Svalbard e Jan Mayen"), ("SK", "Eslováquia"), ("SL", "Serra Leoa"),
    ("SM", "San Marino"), ("SN", "Senegal"), ("SO", "Somália"), ("SR", "Suriname"),
    ("SS", "Sudão do Sul"), ("ST", "São Tomé e Príncipe"), ("SV", "El Salvador"),
    ("SX", "Sint Maarten"), ("SY", "Síria"), ("SZ", "Essuatíni"), ("TC", "Ilhas Turks e Caicos"),
    ("TD", "Chade"), ("TF", "Terras Austrais e Antárticas Francesas"), ("TG", "Togo"),
    ("TH", "Tailândia"), ("TJ", "Tajiquistão"), ("TK", "Tokelau"), ("TL", "Timor-Leste"),
    ("TM", "Turcomenistão"), ("TN", "Tunísia"), ("TO", "Tonga"), ("TR", "Turquia"),
    ("TT", "Trinidad e Tobago"), ("TV", "Tuvalu"), ("TW", "Taiwan"), ("TZ", "Tanzânia"),
    ("UA", "Ucrânia"), ("UG", "Uganda"), ("UM", "Ilhas Menores Distantes dos Estados Unidos"),
    ("US", "Estados Unidos"), ("UY", "Uruguai"), ("UZ", "Uzbequistão"), ("VA", "Santa Sé"),
    ("VC", "São Vicente e Granadinas"), ("VE", "Venezuela"), ("VG", "Ilhas Virgens Britânicas"),
    ("VI", "Ilhas Virgens Americanas"), ("VN", "Vietnã"), ("VU", "Vanuatu"),
    ("WF", "Wallis e Futuna"), ("WS", "Samoa"), ("YE", "Iêmen"), ("YT", "Mayotte"),
    ("ZA", "África do Sul"), ("ZM", "Zâmbia"), ("ZW", "Zimbábue"),
)
CLIENTE_PAISES_MAP = dict(CLIENTE_PAISES)

def pais_sort_key(item):
    nome = unicodedata.normalize("NFKD", item[1])
    nome = "".join(caractere for caractere in nome if not unicodedata.combining(caractere))
    return nome.casefold()

CLIENTE_PAISES_ORDENADOS = tuple(sorted(CLIENTE_PAISES, key=pais_sort_key))

def db():
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def invoice_mother_id_sql(invoice_alias="i", lineage_alias="d"):
    """Retorna a expressão SQL que identifica a Invoice mãe da linhagem."""
    return f"COALESCE({lineage_alias}.invoice_raiz_id, {invoice_alias}.id)"


def invoice_mother_count(conn, where_clause="", params=()):
    """Conta Invoices mães sem ocultar os registros operacionais das parcelas."""
    return conn.execute(f"""
        SELECT COUNT(DISTINCT {invoice_mother_id_sql()})
        FROM invoices i
        LEFT JOIN invoice_desdobramentos d ON d.invoice_id=i.id
        {where_clause}
    """, params).fetchone()[0]


def migrate_invoice_status_constraint(conn):
    """Rebuilds the Invoice table when its status CHECK predates new states."""
    table = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='invoices'"
    ).fetchone()
    if not table or INVOICE_STATUS_AGUARDANDO_CONTRATO in (table[0] or ""):
        return False

    index_sql = [row[0] for row in conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='invoices' AND sql IS NOT NULL"
    ).fetchall()]
    # SQLite cannot alter a CHECK constraint in place. The table is rebuilt
    # with the same columns and foreign keys while all dependent rows remain
    # untouched. Existing indexes are recreated after the rename.
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("DROP TABLE IF EXISTS invoices_status_migration")
        conn.execute("""
            CREATE TABLE invoices_status_migration (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                empresa_id INTEGER NOT NULL,
                numero_invoice TEXT NOT NULL,
                tipo_documento TEXT NOT NULL CHECK(tipo_documento IN
                    ('PROFORMA','COMMERCIAL_INVOICE','SERVICE_INVOICE','DEBIT_NOTE')),
                competencia_id INTEGER,
                cliente_id INTEGER,
                banco_referenciado_id INTEGER,
                data_emissao TEXT,
                data_credito TEXT,
                moeda TEXT NOT NULL DEFAULT 'USD',
                valor_moeda REAL NOT NULL DEFAULT 0 CHECK(valor_moeda >= 0),
                status TEXT NOT NULL DEFAULT 'AGUARDANDO_RECEBIMENTO' CHECK(status IN
                    ('AGUARDANDO_RECEBIMENTO','RECEBIDA_AGUARDANDO_CAMBIO',
                     'AGUARDANDO_CONTRATO','LIQUIDADA')),
                status_manual INTEGER NOT NULL DEFAULT 0,
                desdobramento_habilitado INTEGER NOT NULL DEFAULT 0,
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                contrato_comercial TEXT,
                contrato_comercial_id INTEGER,
                FOREIGN KEY (empresa_id) REFERENCES empresas(id) ON DELETE RESTRICT,
                FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE SET NULL,
                FOREIGN KEY (banco_referenciado_id) REFERENCES contrapartes(id) ON DELETE SET NULL,
                FOREIGN KEY (contrato_comercial_id) REFERENCES invoice_contratos_comerciais(id) ON DELETE RESTRICT,
                UNIQUE(empresa_id, numero_invoice, tipo_documento)
            )
        """)
        old_columns = {row[1] for row in conn.execute("PRAGMA table_info(invoices)")}
        desdobramento_column = (
            "desdobramento_habilitado" if "desdobramento_habilitado" in old_columns
            else "0 AS desdobramento_habilitado"
        )
        contrato_comercial_id_column = (
            "contrato_comercial_id" if "contrato_comercial_id" in old_columns
            else "NULL AS contrato_comercial_id"
        )
        columns = (
            "id,empresa_id,numero_invoice,tipo_documento,competencia_id,cliente_id,"
            "banco_referenciado_id,data_emissao,data_credito,moeda,valor_moeda,status,"
            "status_manual,desdobramento_habilitado,observacao,created_at,"
            "contrato_comercial,contrato_comercial_id"
        )
        conn.execute(
            f"INSERT INTO invoices_status_migration ({columns}) "
            "SELECT id,empresa_id,numero_invoice,tipo_documento,competencia_id,cliente_id,"
            "banco_referenciado_id,data_emissao,data_credito,moeda,valor_moeda,status,"
            f"status_manual,{desdobramento_column},observacao,COALESCE(created_at,CURRENT_TIMESTAMP),"
            f"contrato_comercial,{contrato_comercial_id_column} "
            "FROM invoices"
        )
        conn.execute("DROP TABLE invoices")
        conn.execute("ALTER TABLE invoices_status_migration RENAME TO invoices")
        for sql in index_sql:
            conn.execute(sql)
        conn.commit()
        conn.execute("PRAGMA foreign_keys = ON")
        return True
    except Exception:
        conn.rollback()
        conn.execute("PRAGMA foreign_keys = ON")
        raise


def migrate_operacoes_financeiras_number_schema(conn):
    """Remove a unicidade do número sem recriar operações ou seus vínculos."""
    unique_number_index = None
    for index in conn.execute("PRAGMA index_list('operacoes_financeiras')").fetchall():
        if not index[2]:
            continue
        index_name = index[1]
        escaped_index_name = index_name.replace('"', '""')
        columns = [row[2] for row in conn.execute(
            f'PRAGMA index_info("{escaped_index_name}")'
        ).fetchall()]
        if columns == ["numero_operacao"]:
            unique_number_index = index_name
            break
    if not unique_number_index:
        return False

    index_sql = [row[0] for row in conn.execute(
        "SELECT sql FROM sqlite_master "
        "WHERE type='index' AND tbl_name='operacoes_financeiras' AND sql IS NOT NULL"
    ).fetchall()]
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("DROP TABLE IF EXISTS operacoes_financeiras_number_migration")
        conn.execute("""
            CREATE TABLE operacoes_financeiras_number_migration (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                numero_operacao TEXT NOT NULL COLLATE NOCASE,
                cliente_id INTEGER NOT NULL,
                banco_credito_id INTEGER NOT NULL,
                moeda TEXT NOT NULL,
                categoria_operacao TEXT NOT NULL CHECK(categoria_operacao IN ('ACC','ACE','PPE')),
                data_fechamento TEXT NOT NULL,
                data_liquidacao TEXT NOT NULL,
                banco_liquidacao_id INTEGER NOT NULL,
                taxa_cambio REAL NOT NULL,
                valor_brl REAL NOT NULL,
                despesas_banco_intermediario_usd REAL NOT NULL DEFAULT 0
                    CHECK(despesas_banco_intermediario_usd >= 0),
                despesas_banco_intermediario_brl REAL NOT NULL DEFAULT 0
                    CHECK(despesas_banco_intermediario_brl >= 0),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE RESTRICT,
                FOREIGN KEY (banco_credito_id) REFERENCES contrapartes(id) ON DELETE RESTRICT,
                FOREIGN KEY (banco_liquidacao_id) REFERENCES contrapartes(id) ON DELETE RESTRICT
            )
        """)
        columns = (
            "id,numero_operacao,cliente_id,banco_credito_id,moeda,categoria_operacao,"
            "data_fechamento,data_liquidacao,banco_liquidacao_id,taxa_cambio,valor_brl,"
            "despesas_banco_intermediario_usd,despesas_banco_intermediario_brl,"
            "created_at,updated_at"
        )
        conn.execute(
            f"INSERT INTO operacoes_financeiras_number_migration ({columns}) "
            f"SELECT {columns} FROM operacoes_financeiras"
        )
        max_id = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM operacoes_financeiras_number_migration"
        ).fetchone()[0]
        conn.execute("DROP TABLE operacoes_financeiras")
        conn.execute(
            "ALTER TABLE operacoes_financeiras_number_migration "
            "RENAME TO operacoes_financeiras"
        )
        for sql in index_sql:
            conn.execute(sql)
        sequence = conn.execute(
            "SELECT 1 FROM sqlite_sequence WHERE name='operacoes_financeiras'"
        ).fetchone()
        if sequence:
            conn.execute(
                "UPDATE sqlite_sequence SET seq=? WHERE name='operacoes_financeiras'",
                (max_id,),
            )
        else:
            conn.execute(
                "INSERT INTO sqlite_sequence(name, seq) VALUES ('operacoes_financeiras', ?)",
                (max_id,),
            )
        conn.commit()
        conn.execute("PRAGMA foreign_keys = ON")
        return True
    except Exception:
        conn.rollback()
        conn.execute("PRAGMA foreign_keys = ON")
        raise


def migrate_operacoes_financeiras_export_schema(conn):
    """Prepara as operações financeiras para o cadastro independente de exportação."""
    columns = {
        row[1] for row in conn.execute("PRAGMA table_info(operacoes_financeiras)")
    }
    if "empresa_id" not in columns or "data_contratacao" not in columns:
        index_sql = [row[0] for row in conn.execute(
            "SELECT sql FROM sqlite_master "
            "WHERE type='index' AND tbl_name='operacoes_financeiras' AND sql IS NOT NULL"
        ).fetchall()]
        conn.commit()
        conn.execute("PRAGMA foreign_keys = OFF")
        try:
            conn.execute("DROP TABLE IF EXISTS operacoes_financeiras_export_migration")
            conn.execute("""
                CREATE TABLE operacoes_financeiras_export_migration (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    numero_operacao TEXT COLLATE NOCASE,
                    cliente_id INTEGER,
                    empresa_id INTEGER,
                    banco_credito_id INTEGER NOT NULL,
                    moeda TEXT NOT NULL,
                    categoria_operacao TEXT NOT NULL CHECK(categoria_operacao IN ('ACC','ACE','PPE')),
                    moeda_liberacao_recurso TEXT,
                    numero_contrato_cambio TEXT,
                    data_contratacao TEXT,
                    data_limite_liquidacao TEXT,
                    valor_contratado_moeda REAL NOT NULL DEFAULT 0 CHECK(valor_contratado_moeda >= 0),
                    taxa_contratada REAL,
                    valor_contratado_brl REAL NOT NULL DEFAULT 0 CHECK(valor_contratado_brl >= 0),
                    data_fechamento TEXT,
                    data_liquidacao TEXT,
                    banco_liquidacao_id INTEGER,
                    taxa_cambio REAL,
                    valor_brl REAL,
                    despesas_banco_intermediario_usd REAL NOT NULL DEFAULT 0 CHECK(despesas_banco_intermediario_usd >= 0),
                    despesas_banco_intermediario_brl REAL NOT NULL DEFAULT 0 CHECK(despesas_banco_intermediario_brl >= 0),
                    status TEXT NOT NULL DEFAULT 'ABERTA' CHECK(status IN ('ABERTA','PARCIAL','LIQUIDADA')),
                    observacao TEXT,
                    origem TEXT NOT NULL DEFAULT 'INVOICE_LEGADO',
                    financiamento_exportacao_id INTEGER,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE RESTRICT,
                    FOREIGN KEY (empresa_id) REFERENCES empresas(id) ON DELETE RESTRICT,
                    FOREIGN KEY (banco_credito_id) REFERENCES contrapartes(id) ON DELETE RESTRICT,
                    FOREIGN KEY (banco_liquidacao_id) REFERENCES contrapartes(id) ON DELETE RESTRICT,
                    FOREIGN KEY (financiamento_exportacao_id)
                        REFERENCES operacoes_financeiras(id) ON DELETE RESTRICT
                )
            """)
            conn.execute("""
                INSERT INTO operacoes_financeiras_export_migration
                    (id,numero_operacao,cliente_id,empresa_id,banco_credito_id,moeda,
                     categoria_operacao,numero_contrato_cambio,data_contratacao,
                     data_limite_liquidacao,
                     valor_contratado_moeda,taxa_contratada,valor_contratado_brl,
                     data_fechamento,data_liquidacao,banco_liquidacao_id,taxa_cambio,
                     valor_brl,despesas_banco_intermediario_usd,
                     despesas_banco_intermediario_brl,status,observacao,origem,
                     financiamento_exportacao_id,
                     created_at,updated_at)
                SELECT o.id, o.numero_operacao, o.cliente_id,
                       (SELECT CASE WHEN COUNT(DISTINCT i.empresa_id)=1 THEN MIN(i.empresa_id) END
                          FROM operacoes_financeiras_invoices oi_company
                          JOIN invoices i ON i.id=oi_company.invoice_id
                         WHERE oi_company.operacao_financeira_id=o.id),
                       o.banco_credito_id, o.moeda, o.categoria_operacao, NULL,
                       o.data_fechamento, NULL,
                       COALESCE((SELECT SUM(oi.valor_moeda)
                                   FROM operacoes_financeiras_invoices oi
                                  WHERE oi.operacao_financeira_id=o.id), 0),
                       o.taxa_cambio, COALESCE(o.valor_brl, 0), o.data_fechamento,
                       o.data_liquidacao, o.banco_liquidacao_id, o.taxa_cambio,
                       o.valor_brl, COALESCE(o.despesas_banco_intermediario_usd, 0),
                       COALESCE(o.despesas_banco_intermediario_brl, 0),
                       CASE WHEN o.data_liquidacao IS NOT NULL
                                  AND COALESCE((SELECT SUM(oi_status.valor_moeda)
                                                 FROM operacoes_financeiras_invoices oi_status
                                                WHERE oi_status.operacao_financeira_id=o.id), 0) > 0
                            THEN 'LIQUIDADA' ELSE 'ABERTA' END,
                       NULL, 'INVOICE_LEGADO', NULL, o.created_at, o.updated_at
                  FROM operacoes_financeiras o
            """)
            max_id = conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM operacoes_financeiras_export_migration"
            ).fetchone()[0]
            conn.execute("DROP TABLE operacoes_financeiras")
            conn.execute(
                "ALTER TABLE operacoes_financeiras_export_migration RENAME TO operacoes_financeiras"
            )
            for sql in index_sql:
                conn.execute(sql)
            sequence = conn.execute(
                "SELECT 1 FROM sqlite_sequence WHERE name='operacoes_financeiras'"
            ).fetchone()
            if sequence:
                conn.execute(
                    "UPDATE sqlite_sequence SET seq=? WHERE name='operacoes_financeiras'",
                    (max_id,),
                )
            else:
                conn.execute(
                    "INSERT INTO sqlite_sequence(name, seq) VALUES ('operacoes_financeiras', ?)",
                    (max_id,),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.execute("PRAGMA foreign_keys = ON")

    operation_columns = {
        row[1] for row in conn.execute(
            "PRAGMA table_info(operacoes_financeiras)"
        )
    }
    if "moeda_liberacao_recurso" not in operation_columns:
        conn.execute(
            "ALTER TABLE operacoes_financeiras ADD COLUMN moeda_liberacao_recurso TEXT"
        )
        operation_columns.add("moeda_liberacao_recurso")
    conn.execute(
        """
        UPDATE operacoes_financeiras
           SET moeda_liberacao_recurso='BRL'
         WHERE categoria_operacao='PPE'
           AND (moeda_liberacao_recurso IS NULL OR TRIM(moeda_liberacao_recurso)='')
        """
    )
    if "data_limite_liquidacao" not in operation_columns:
        conn.execute(
            "ALTER TABLE operacoes_financeiras ADD COLUMN data_limite_liquidacao TEXT"
        )
    if "financiamento_exportacao_id" not in operation_columns:
        conn.execute(
            "ALTER TABLE operacoes_financeiras ADD COLUMN "
            "financiamento_exportacao_id INTEGER "
            "REFERENCES operacoes_financeiras(id) ON DELETE RESTRICT"
        )

    invoice_link_columns = {
        row[1] for row in conn.execute(
            "PRAGMA table_info(operacoes_financeiras_invoices)"
        )
    }
    if "observacao" not in invoice_link_columns:
        conn.execute(
            "ALTER TABLE operacoes_financeiras_invoices ADD COLUMN observacao TEXT"
        )
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS operacoes_financeiras_liquidacoes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operacao_financeira_id INTEGER NOT NULL,
            data_liquidacao TEXT NOT NULL,
            taxa_liquidacao REAL NOT NULL CHECK(taxa_liquidacao > 0),
            valor_liquidado_moeda REAL NOT NULL CHECK(valor_liquidado_moeda > 0),
            valor_liquidado_brl REAL NOT NULL CHECK(valor_liquidado_brl >= 0),
            observacao TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (operacao_financeira_id) REFERENCES operacoes_financeiras(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS operacoes_financeiras_dues (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operacao_financeira_id INTEGER NOT NULL,
            due_id INTEGER NOT NULL,
            moeda TEXT NOT NULL,
            valor_vinculado REAL NOT NULL CHECK(valor_vinculado > 0),
            observacao TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(operacao_financeira_id, due_id),
            FOREIGN KEY (operacao_financeira_id) REFERENCES operacoes_financeiras(id) ON DELETE CASCADE,
            FOREIGN KEY (due_id) REFERENCES dues(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS operacoes_financeiras_contratos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            operacao_financeira_id INTEGER NOT NULL,
            contrato_id INTEGER NOT NULL,
            moeda TEXT NOT NULL,
            valor_vinculado REAL NOT NULL CHECK(valor_vinculado > 0),
            observacao TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(operacao_financeira_id, contrato_id),
            FOREIGN KEY (operacao_financeira_id) REFERENCES operacoes_financeiras(id) ON DELETE CASCADE,
            FOREIGN KEY (contrato_id) REFERENCES contratos(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_empresa ON operacoes_financeiras(empresa_id);
        CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_financiamento
            ON operacoes_financeiras(financiamento_exportacao_id);
        CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_status ON operacoes_financeiras(status);
        CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_contrato ON operacoes_financeiras(numero_contrato_cambio);
        CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_liquidacoes_operacao ON operacoes_financeiras_liquidacoes(operacao_financeira_id);
        CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_dues_operacao ON operacoes_financeiras_dues(operacao_financeira_id);
        CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_dues_due ON operacoes_financeiras_dues(due_id);
        CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_contratos_operacao ON operacoes_financeiras_contratos(operacao_financeira_id);
        CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_contratos_contrato ON operacoes_financeiras_contratos(contrato_id);
    """)
    conn.execute("""
        INSERT INTO operacoes_financeiras_liquidacoes
            (operacao_financeira_id,data_liquidacao,taxa_liquidacao,
             valor_liquidado_moeda,valor_liquidado_brl,observacao)
        SELECT o.id, o.data_liquidacao, COALESCE(o.taxa_cambio, o.taxa_contratada),
               o.valor_contratado_moeda, COALESCE(o.valor_brl, o.valor_contratado_brl),
               'Liquidação histórica migrada do fluxo de Invoice.'
          FROM operacoes_financeiras o
         WHERE o.origem=? AND o.data_liquidacao IS NOT NULL
           AND COALESCE(o.taxa_cambio, o.taxa_contratada, 0) > 0
           AND o.valor_contratado_moeda > 0
           AND NOT EXISTS (
               SELECT 1 FROM operacoes_financeiras_liquidacoes l
                WHERE l.operacao_financeira_id=o.id
           )
    """, (FINANCIAMENTO_ORIGEM_LEGADO,))
    conn.execute("""
        UPDATE operacoes_financeiras
           SET status=CASE WHEN EXISTS (
               SELECT 1 FROM operacoes_financeiras_liquidacoes l
                WHERE l.operacao_financeira_id=operacoes_financeiras.id
           ) THEN 'LIQUIDADA' ELSE 'ABERTA' END
         WHERE origem=?
    """, (FINANCIAMENTO_ORIGEM_LEGADO,))


def migrate_operacoes_financeiras_counterparty_schema(conn):
    """Permite PPE sem banco quando a contraparte é um Cliente / Trading."""
    columns = conn.execute("PRAGMA table_info(operacoes_financeiras)").fetchall()
    banco_column = next(
        (row for row in columns if row[1] == "banco_credito_id"), None
    )
    if not banco_column or not banco_column[3]:
        return False

    index_sql = [row[0] for row in conn.execute(
        "SELECT sql FROM sqlite_master "
        "WHERE type='index' AND tbl_name='operacoes_financeiras' AND sql IS NOT NULL"
    ).fetchall()]
    column_names = [row[1] for row in columns]
    columns_sql = ",".join(column_names)
    conn.commit()
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        conn.execute("DROP TABLE IF EXISTS operacoes_financeiras_counterparty_migration")
        conn.execute("""
            CREATE TABLE operacoes_financeiras_counterparty_migration (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                numero_operacao TEXT COLLATE NOCASE,
                cliente_id INTEGER,
                empresa_id INTEGER,
                banco_credito_id INTEGER,
                moeda TEXT NOT NULL,
                categoria_operacao TEXT NOT NULL CHECK(categoria_operacao IN ('ACC','ACE','PPE')),
                moeda_liberacao_recurso TEXT,
                numero_contrato_cambio TEXT,
                data_contratacao TEXT,
                data_limite_liquidacao TEXT,
                valor_contratado_moeda REAL NOT NULL DEFAULT 0 CHECK(valor_contratado_moeda >= 0),
                taxa_contratada REAL,
                valor_contratado_brl REAL NOT NULL DEFAULT 0 CHECK(valor_contratado_brl >= 0),
                data_fechamento TEXT,
                data_liquidacao TEXT,
                banco_liquidacao_id INTEGER,
                taxa_cambio REAL,
                valor_brl REAL,
                despesas_banco_intermediario_usd REAL NOT NULL DEFAULT 0 CHECK(despesas_banco_intermediario_usd >= 0),
                despesas_banco_intermediario_brl REAL NOT NULL DEFAULT 0 CHECK(despesas_banco_intermediario_brl >= 0),
                status TEXT NOT NULL DEFAULT 'ABERTA' CHECK(status IN ('ABERTA','PARCIAL','LIQUIDADA')),
                observacao TEXT,
                origem TEXT NOT NULL DEFAULT 'FINANCIAMENTO_EXPORTACOES',
                financiamento_exportacao_id INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE RESTRICT,
                FOREIGN KEY (empresa_id) REFERENCES empresas(id) ON DELETE RESTRICT,
                FOREIGN KEY (banco_credito_id) REFERENCES contrapartes(id) ON DELETE RESTRICT,
                FOREIGN KEY (banco_liquidacao_id) REFERENCES contrapartes(id) ON DELETE RESTRICT,
                FOREIGN KEY (financiamento_exportacao_id)
                    REFERENCES operacoes_financeiras_counterparty_migration(id) ON DELETE RESTRICT
            )
        """)
        conn.execute(
            "INSERT INTO operacoes_financeiras_counterparty_migration "
            f"({columns_sql}) SELECT {columns_sql} FROM operacoes_financeiras"
        )
        max_id = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM operacoes_financeiras_counterparty_migration"
        ).fetchone()[0]
        conn.execute("DROP TABLE operacoes_financeiras")
        conn.execute(
            "ALTER TABLE operacoes_financeiras_counterparty_migration "
            "RENAME TO operacoes_financeiras"
        )
        for sql in index_sql:
            conn.execute(sql)
        sequence = conn.execute(
            "SELECT 1 FROM sqlite_sequence WHERE name='operacoes_financeiras'"
        ).fetchone()
        if sequence:
            conn.execute(
                "UPDATE sqlite_sequence SET seq=? WHERE name='operacoes_financeiras'",
                (max_id,),
            )
        else:
            conn.execute(
                "INSERT INTO sqlite_sequence(name, seq) VALUES ('operacoes_financeiras', ?)",
                (max_id,),
            )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.execute("PRAGMA foreign_keys = ON")


def migrate_produtos_schema(conn):
    """Cria o cadastro mestre de produtos e prepara a FK da produção.

    A coluna textual ``producoes.produto`` é preservada para leitura de
    registros legados. Novos registros usam ``produto_id`` e validam o
    produto cadastrado e ativo da empresa selecionada.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS produtos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            empresa_id INTEGER NOT NULL,
            nome TEXT NOT NULL,
            ativo INTEGER NOT NULL DEFAULT 1 CHECK(ativo IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (empresa_id) REFERENCES empresas(id) ON DELETE RESTRICT,
            UNIQUE(empresa_id, nome)
        )
    """)
    producao_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(producoes)")
    }
    if "produto_id" not in producao_columns:
        conn.execute(
            "ALTER TABLE producoes ADD COLUMN produto_id INTEGER "
            "REFERENCES produtos(id) ON DELETE RESTRICT"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_produtos_empresa_ativo "
        "ON produtos(empresa_id, ativo, nome)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_producoes_produto "
        "ON producoes(produto_id)"
    )


def migrate_unidades_schema(conn):
    """Cria o cadastro mestre global de unidades e prepara suas FKs."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS unidades (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            nome TEXT NOT NULL,
            ativo INTEGER NOT NULL DEFAULT 1 CHECK(ativo IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(nome)
        )
    """)
    for table_name in ("producoes", "contrato_comercial_itens"):
        columns = {
            row[1] for row in conn.execute(f"PRAGMA table_info({table_name})")
        }
        if "unidade_id" not in columns:
            conn.execute(
                f"ALTER TABLE {table_name} ADD COLUMN unidade_id INTEGER "
                "REFERENCES unidades(id) ON DELETE RESTRICT"
            )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_unidades_ativo_nome "
        "ON unidades(ativo, nome)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_producoes_unidade "
        "ON producoes(unidade_id)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_contrato_comercial_itens_unidade "
        "ON contrato_comercial_itens(unidade_id)"
    )


def migrate_invoice_commercial_contracts_schema(conn):
    """Creates the Invoice commercial-contract master and safe legacy links."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS invoice_contratos_comerciais (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            cliente_id INTEGER NOT NULL,
            nome TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE RESTRICT,
            UNIQUE(cliente_id, nome)
        )
    """)
    invoice_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(invoices)")
    }
    if "contrato_comercial_id" not in invoice_columns:
        conn.execute(
            "ALTER TABLE invoices ADD COLUMN contrato_comercial_id INTEGER "
            "REFERENCES invoice_contratos_comerciais(id) ON DELETE RESTRICT"
        )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_invoice_commercial_contracts_cliente "
        "ON invoice_contratos_comerciais(cliente_id, nome)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_invoice_commercial_contracts_cliente_nome "
        "ON invoice_contratos_comerciais(cliente_id, nome COLLATE NOCASE)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_invoices_contrato_comercial_id "
        "ON invoices(contrato_comercial_id)"
    )

    # Backfill only the relational link. The original text is intentionally
    # left untouched so historical exports and audit trails remain intact.
    rows = conn.execute("""
        SELECT id, cliente_id, contrato_comercial
        FROM invoices
        WHERE contrato_comercial_id IS NULL
          AND cliente_id IS NOT NULL
          AND contrato_comercial IS NOT NULL
          AND TRIM(contrato_comercial) <> ''
        ORDER BY id
    """).fetchall()
    for invoice in rows:
        nome = normalize_invoice_commercial_contract_name(invoice["contrato_comercial"])
        if not nome:
            continue
        master = conn.execute("""
            SELECT id
            FROM invoice_contratos_comerciais
            WHERE cliente_id=? AND nome=?
        """, (invoice["cliente_id"], nome)).fetchone()
        if not master:
            try:
                cursor = conn.execute("""
                    INSERT INTO invoice_contratos_comerciais (cliente_id, nome)
                    VALUES (?, ?)
                """, (invoice["cliente_id"], nome))
                master_id = cursor.lastrowid
            except sqlite3.IntegrityError:
                master_id = conn.execute("""
                    SELECT id
                    FROM invoice_contratos_comerciais
                    WHERE cliente_id=? AND nome=?
                """, (invoice["cliente_id"], nome)).fetchone()["id"]
        else:
            master_id = master["id"]
        conn.execute(
            "UPDATE invoices SET contrato_comercial_id=? WHERE id=?",
            (master_id, invoice["id"]),
        )


def migrate_legacy_invoice_contracts_to_safra(conn):
    """Loads legacy Invoice contract references into the Safra contract table.

    Invoice contract masters are scoped only by client, so the same master
    can legitimately be used by more than one company. Safra contracts are
    scoped by company and number; group by that complete business identity
    and keep the first Invoice's date and competence for each group.
    """
    rows = conn.execute("""
        SELECT i.id, i.empresa_id, i.cliente_id, i.competencia_id,
               i.data_emissao, i.contrato_comercial,
               cc.id AS invoice_contract_id,
               cc.cliente_id AS invoice_contract_cliente_id,
               cc.nome AS invoice_contract_name,
               e.id AS empresa_exists,
               cl.id AS cliente_exists,
               comp.empresa_id AS competencia_empresa_id
        FROM invoices i
        LEFT JOIN invoice_contratos_comerciais cc
               ON cc.id=i.contrato_comercial_id
        LEFT JOIN empresas e ON e.id=i.empresa_id
        LEFT JOIN clientes cl ON cl.id=i.cliente_id
        LEFT JOIN competencias comp ON comp.id=i.competencia_id
        WHERE i.contrato_comercial_id IS NOT NULL
           OR (i.contrato_comercial IS NOT NULL
               AND TRIM(i.contrato_comercial) <> '')
        ORDER BY i.empresa_id, i.cliente_id,
                 COALESCE(cc.nome, i.contrato_comercial),
                 CASE WHEN i.data_emissao IS NULL OR TRIM(i.data_emissao)='' THEN 1 ELSE 0 END,
                 i.data_emissao, i.id
    """).fetchall()

    groups = {}
    ignored = 0

    def invoice_order(row):
        data_emissao = str(row["data_emissao"] or "").strip()
        return (not data_emissao, data_emissao, row["id"])

    for row in rows:
        try:
            identifier = normalize_invoice_commercial_contract_name(
                row["invoice_contract_name"] or row["contrato_comercial"]
            )
        except ValueError:
            ignored += 1
            continue
        if not identifier:
            ignored += 1
            continue
        key = (row["empresa_id"], row["cliente_id"], identifier)
        if key not in groups or invoice_order(row) < invoice_order(groups[key]):
            groups[key] = row

    inserted = 0
    skipped_existing = 0
    for (empresa_id, cliente_id, identifier), row in groups.items():
        data_contrato = str(row["data_emissao"] or "").strip()
        valid_competencia = (
            row["competencia_id"] is not None
            and row["competencia_empresa_id"] == empresa_id
        )
        valid_relationships = (
            row["empresa_exists"] is not None
            and row["cliente_exists"] is not None
            and (
                row["invoice_contract_id"] is None
                or row["invoice_contract_cliente_id"] == cliente_id
            )
        )
        if not data_contrato or not valid_competencia or not valid_relationships:
            ignored += 1
            continue

        cursor = conn.execute("""
            INSERT INTO contratos_comerciais
                (numero_contrato, empresa_id, competencia_id, cliente_id,
                 mercado, data_contrato, status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(empresa_id, numero_contrato) DO NOTHING
        """, (
            identifier,
            empresa_id,
            row["competencia_id"],
            cliente_id,
            "EXTERNO",
            data_contrato,
            STATUS_CONTRATO_COMERCIAL_ABERTO,
        ))
        if cursor.rowcount:
            inserted += 1
        else:
            skipped_existing += 1

    return {
        "scanned": len(rows),
        "eligible": len(groups),
        "inserted": inserted,
        "skipped_existing": skipped_existing,
        "ignored": ignored,
    }


def init_db():
    conn = db()
    try:
        schema_version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.executescript("""
    CREATE TABLE IF NOT EXISTS empresas (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        razao_social TEXT NOT NULL,
        cnpj TEXT NOT NULL UNIQUE,
        apelido TEXT,
        prioridade INTEGER,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS competencias (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        empresa_id INTEGER NOT NULL,
        descricao TEXT NOT NULL,
        data_inicial TEXT NOT NULL,
        data_final TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ABERTA',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (empresa_id) REFERENCES empresas(id) ON DELETE CASCADE,
        UNIQUE(empresa_id, descricao)
    );

    CREATE TABLE IF NOT EXISTS clientes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nome TEXT NOT NULL COLLATE NOCASE,
        pais TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(nome, pais)
    );

    CREATE TABLE IF NOT EXISTS invoice_contratos_comerciais (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cliente_id INTEGER NOT NULL,
        nome TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE RESTRICT,
        UNIQUE(cliente_id, nome)
    );

    CREATE TABLE IF NOT EXISTS contrapartes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nome TEXT NOT NULL COLLATE NOCASE UNIQUE,
        regra_conversao_brl TEXT NOT NULL DEFAULT 'HALF_UP',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    );

    CREATE TABLE IF NOT EXISTS configuracoes_padrao (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        empresa_id INTEGER NOT NULL UNIQUE,
        banco_credito_id INTEGER,
        banco_referenciado_id INTEGER,
        banco_liquidacao_id INTEGER,
        previsao_embarque_dias INTEGER,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (empresa_id) REFERENCES empresas(id) ON DELETE CASCADE,
        FOREIGN KEY (banco_credito_id) REFERENCES contrapartes(id) ON DELETE SET NULL,
        FOREIGN KEY (banco_referenciado_id) REFERENCES contrapartes(id) ON DELETE SET NULL,
        FOREIGN KEY (banco_liquidacao_id) REFERENCES contrapartes(id) ON DELETE SET NULL
    );

    CREATE INDEX IF NOT EXISTS idx_configuracoes_padrao_empresa
        ON configuracoes_padrao(empresa_id);

    CREATE TABLE IF NOT EXISTS dues (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        numero_due TEXT NOT NULL UNIQUE,
        chave_acesso TEXT,
        data_due TEXT,
        cnpj TEXT,
        cliente TEXT,
        cliente_id INTEGER,
        moeda TEXT NOT NULL DEFAULT 'USD',
        valor_original REAL NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'PENDENTE',
        status_averbacao TEXT NOT NULL DEFAULT 'SIM'
            CHECK(status_averbacao IN ('SIM', 'NÃO')),
        observacao TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        ,competencia_id INTEGER
    );

    CREATE TABLE IF NOT EXISTS contratos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        numero_contrato TEXT NOT NULL UNIQUE,
        banco TEXT,
        banco_credito TEXT,
        banco_liquidacao TEXT,
        data_contrato TEXT,
        data_recebimento TEXT,
        data_liquidacao TEXT,
        cnpj TEXT,
        cliente TEXT,
        moeda TEXT NOT NULL DEFAULT 'USD',
        valor_moeda REAL NOT NULL DEFAULT 0,
        taxa_cambio REAL,
        valor_reais REAL,
        status TEXT NOT NULL DEFAULT 'PENDENTE',
        saldo_zerado_manual INTEGER NOT NULL DEFAULT 0,
        previsao_embarque_dias INTEGER,
        observacao TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        ,competencia_id INTEGER
    );

    CREATE TABLE IF NOT EXISTS ndfs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        numero_operacao TEXT NOT NULL UNIQUE,
        cnpj TEXT NOT NULL,
        contraparte TEXT NOT NULL,
        tipo TEXT NOT NULL,
        moeda TEXT NOT NULL DEFAULT 'USD',
        valor_contratado REAL NOT NULL DEFAULT 0,
        taxa_contratada REAL NOT NULL,
        data_contratacao TEXT NOT NULL,
        data_vencimento TEXT NOT NULL,
        posicao TEXT NOT NULL,
        finalidade TEXT,
        observacao TEXT,
        status TEXT NOT NULL DEFAULT 'ATIVA',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        ,competencia_id INTEGER
    );

    CREATE TABLE IF NOT EXISTS ptax_cotacoes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        data_cotacao TEXT NOT NULL,
        moeda TEXT NOT NULL,
        ptax_compra REAL NOT NULL,
        ptax_venda REAL NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(moeda, data_cotacao)
    );

    CREATE TABLE IF NOT EXISTS due_movimentacoes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        due_id INTEGER NOT NULL,
        contrato_id INTEGER,
        due_contrato_id INTEGER,
        data_movimentacao TEXT NOT NULL,
        tipo TEXT NOT NULL DEFAULT 'UTILIZACAO',
        documento TEXT,
        valor REAL NOT NULL DEFAULT 0,
        observacao TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (due_id) REFERENCES dues(id) ON DELETE CASCADE
    );

    CREATE TABLE IF NOT EXISTS due_contratos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        due_id INTEGER NOT NULL,
        contrato_id INTEGER NOT NULL,
        valor_vinculado REAL NOT NULL DEFAULT 0,
        observacao TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        UNIQUE(due_id, contrato_id),
        FOREIGN KEY (due_id) REFERENCES dues(id) ON DELETE CASCADE,
        FOREIGN KEY (contrato_id) REFERENCES contratos(id) ON DELETE CASCADE
    );
        """)
        if schema_version < INVOICE_CONTRACT_SCHEMA_VERSION:
            contrato_count = conn.execute("SELECT COUNT(*) FROM contratos").fetchone()[0]
            if contrato_count:
                raise RuntimeError(
                    "A atualização do fluxo de Invoices exige uma base de contratos vazia."
                )
            conn.execute("DROP TABLE IF EXISTS due_contratos")
            conn.execute("DROP TABLE contratos")
            conn.execute("""
                CREATE TABLE contratos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    numero_contrato TEXT NOT NULL UNIQUE,
                    banco_liquidacao_id INTEGER,
                    banco_liquidacao TEXT,
                    data_fechamento TEXT,
                    data_liquidacao TEXT,
                    moeda TEXT NOT NULL DEFAULT 'USD',
                    taxa_cambio REAL,
                    status TEXT NOT NULL DEFAULT 'PENDENTE',
                    observacao TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    valor_moeda REAL NOT NULL DEFAULT 0,
                    valor_reais REAL,
                    banco TEXT,
                    banco_id INTEGER,
                    banco_credito TEXT,
                    data_contrato TEXT,
                    data_recebimento TEXT,
                    cnpj TEXT,
                    cliente TEXT,
                    cliente_id INTEGER,
                    competencia_id INTEGER,
                    categoria_cambio TEXT NOT NULL DEFAULT 'Câmbio Exportação',
                    saldo_zerado_manual INTEGER NOT NULL DEFAULT 0,
                    previsao_embarque_dias INTEGER,
                    FOREIGN KEY (banco_liquidacao_id) REFERENCES contrapartes(id) ON DELETE SET NULL
                )
            """)
            conn.execute("""
                CREATE TABLE due_contratos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    due_id INTEGER NOT NULL,
                    contrato_id INTEGER NOT NULL,
                    valor_vinculado REAL NOT NULL DEFAULT 0,
                    observacao TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(due_id, contrato_id),
                    FOREIGN KEY (due_id) REFERENCES dues(id) ON DELETE CASCADE,
                    FOREIGN KEY (contrato_id) REFERENCES contratos(id) ON DELETE CASCADE
                )
            """)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS fechamentos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                cliente_id INTEGER NOT NULL,
                banco_credito_id INTEGER NOT NULL,
                moeda TEXT NOT NULL,
                categoria_cambio TEXT NOT NULL DEFAULT 'Câmbio Exportação',
                data_fechamento TEXT NOT NULL,
                data_liquidacao TEXT NOT NULL,
                banco_liquidacao_id INTEGER NOT NULL,
                taxa_cambio REAL,
                valor_brl REAL,
                previsao_embarque_dias INTEGER,
                contrato_id INTEGER UNIQUE,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE RESTRICT,
                FOREIGN KEY (banco_credito_id) REFERENCES contrapartes(id) ON DELETE RESTRICT,
                FOREIGN KEY (banco_liquidacao_id) REFERENCES contrapartes(id) ON DELETE RESTRICT,
                FOREIGN KEY (contrato_id) REFERENCES contratos(id) ON DELETE RESTRICT
            );

            CREATE TABLE IF NOT EXISTS invoices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                empresa_id INTEGER NOT NULL,
                numero_invoice TEXT NOT NULL,
                tipo_documento TEXT NOT NULL CHECK(tipo_documento IN
                    ('PROFORMA','COMMERCIAL_INVOICE','SERVICE_INVOICE','DEBIT_NOTE')),
                competencia_id INTEGER,
                cliente_id INTEGER,
                banco_referenciado_id INTEGER,
                data_emissao TEXT,
                data_credito TEXT,
                moeda TEXT NOT NULL DEFAULT 'USD',
                valor_moeda REAL NOT NULL DEFAULT 0 CHECK(valor_moeda >= 0),
                status TEXT NOT NULL DEFAULT 'AGUARDANDO_RECEBIMENTO' CHECK(status IN
                    ('AGUARDANDO_RECEBIMENTO','RECEBIDA_AGUARDANDO_CAMBIO',
                     'AGUARDANDO_CONTRATO','LIQUIDADA')),
                status_manual INTEGER NOT NULL DEFAULT 0,
                desdobramento_habilitado INTEGER NOT NULL DEFAULT 0,
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (empresa_id) REFERENCES empresas(id) ON DELETE RESTRICT,
                FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE SET NULL,
                FOREIGN KEY (banco_referenciado_id) REFERENCES contrapartes(id) ON DELETE SET NULL,
                UNIQUE(empresa_id, numero_invoice, tipo_documento)
            );

            CREATE TABLE IF NOT EXISTS recebimentos_invoice (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id INTEGER NOT NULL,
                banco_credito_id INTEGER,
                data_credito TEXT NOT NULL,
                moeda TEXT NOT NULL,
                valor_moeda REAL NOT NULL CHECK(valor_moeda > 0),
                documento TEXT,
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (invoice_id) REFERENCES invoices(id) ON DELETE CASCADE,
                FOREIGN KEY (banco_credito_id) REFERENCES contrapartes(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS invoice_baixas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id INTEGER NOT NULL,
                moeda TEXT NOT NULL,
                valor_moeda REAL NOT NULL CHECK(valor_moeda > 0),
                justificativa_baixa TEXT NOT NULL CHECK(TRIM(justificativa_baixa) <> ''),
                data_baixa TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (invoice_id) REFERENCES invoices(id) ON DELETE RESTRICT
            );

            CREATE TABLE IF NOT EXISTS invoice_desdobramentos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id INTEGER NOT NULL UNIQUE,
                invoice_raiz_id INTEGER NOT NULL,
                invoice_anterior_id INTEGER,
                numero_base TEXT NOT NULL,
                numero_parcela INTEGER NOT NULL CHECK(numero_parcela > 0),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (invoice_id) REFERENCES invoices(id) ON DELETE CASCADE,
                FOREIGN KEY (invoice_raiz_id) REFERENCES invoices(id) ON DELETE CASCADE,
                FOREIGN KEY (invoice_anterior_id) REFERENCES invoices(id) ON DELETE SET NULL,
                UNIQUE(invoice_raiz_id, numero_parcela)
            );

            CREATE TABLE IF NOT EXISTS invoice_recebimento_alocacoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id INTEGER NOT NULL,
                recebimento_id INTEGER NOT NULL,
                valor_moeda REAL NOT NULL CHECK(valor_moeda > 0),
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (invoice_id) REFERENCES invoices(id) ON DELETE CASCADE,
                FOREIGN KEY (recebimento_id) REFERENCES recebimentos_invoice(id) ON DELETE CASCADE,
                UNIQUE(invoice_id, recebimento_id)
            );

            CREATE TABLE IF NOT EXISTS invoice_contrato_cambio (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id INTEGER NOT NULL,
                contrato_id INTEGER NOT NULL,
                valor_alocado REAL NOT NULL CHECK(valor_alocado > 0),
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(invoice_id, contrato_id),
                FOREIGN KEY (invoice_id) REFERENCES invoices(id) ON DELETE CASCADE,
                FOREIGN KEY (contrato_id) REFERENCES contratos(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS fechamentos_cambio (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                invoice_id INTEGER NOT NULL,
                contrato_id INTEGER,
                moeda TEXT NOT NULL,
                valor_moeda REAL NOT NULL CHECK(valor_moeda > 0),
                data_fechamento TEXT NOT NULL,
                observacao TEXT,
                previsao_embarque_dias INTEGER,
                fechamento_id INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (invoice_id) REFERENCES invoices(id) ON DELETE CASCADE,
                FOREIGN KEY (contrato_id) REFERENCES contratos(id) ON DELETE SET NULL,
                FOREIGN KEY (fechamento_id) REFERENCES fechamentos(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS operacoes_financeiras (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                numero_operacao TEXT COLLATE NOCASE,
                cliente_id INTEGER,
                empresa_id INTEGER,
                banco_credito_id INTEGER,
                moeda TEXT NOT NULL,
                categoria_operacao TEXT NOT NULL CHECK(categoria_operacao IN ('ACC','ACE','PPE')),
                moeda_liberacao_recurso TEXT,
                numero_contrato_cambio TEXT,
                data_contratacao TEXT,
                data_limite_liquidacao TEXT,
                valor_contratado_moeda REAL NOT NULL DEFAULT 0 CHECK(valor_contratado_moeda >= 0),
                taxa_contratada REAL,
                valor_contratado_brl REAL NOT NULL DEFAULT 0 CHECK(valor_contratado_brl >= 0),
                data_fechamento TEXT,
                data_liquidacao TEXT,
                banco_liquidacao_id INTEGER,
                taxa_cambio REAL,
                valor_brl REAL,
                despesas_banco_intermediario_usd REAL NOT NULL DEFAULT 0
                    CHECK(despesas_banco_intermediario_usd >= 0),
                despesas_banco_intermediario_brl REAL NOT NULL DEFAULT 0
                    CHECK(despesas_banco_intermediario_brl >= 0),
                status TEXT NOT NULL DEFAULT 'ABERTA'
                    CHECK(status IN ('ABERTA','PARCIAL','LIQUIDADA')),
                observacao TEXT,
                origem TEXT NOT NULL DEFAULT 'FINANCIAMENTO_EXPORTACOES',
                financiamento_exportacao_id INTEGER,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE RESTRICT,
                FOREIGN KEY (empresa_id) REFERENCES empresas(id) ON DELETE RESTRICT,
                FOREIGN KEY (banco_credito_id) REFERENCES contrapartes(id) ON DELETE RESTRICT,
                FOREIGN KEY (banco_liquidacao_id) REFERENCES contrapartes(id) ON DELETE RESTRICT,
                FOREIGN KEY (financiamento_exportacao_id)
                    REFERENCES operacoes_financeiras(id) ON DELETE RESTRICT
            );

            CREATE TABLE IF NOT EXISTS operacoes_financeiras_invoices (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operacao_financeira_id INTEGER NOT NULL,
                invoice_id INTEGER NOT NULL,
                moeda TEXT NOT NULL,
                valor_moeda REAL NOT NULL CHECK(valor_moeda > 0),
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(operacao_financeira_id, invoice_id),
                FOREIGN KEY (operacao_financeira_id)
                    REFERENCES operacoes_financeiras(id) ON DELETE CASCADE,
                FOREIGN KEY (invoice_id) REFERENCES invoices(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS operacoes_financeiras_liquidacoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operacao_financeira_id INTEGER NOT NULL,
                data_liquidacao TEXT NOT NULL,
                taxa_liquidacao REAL NOT NULL CHECK(taxa_liquidacao > 0),
                valor_liquidado_moeda REAL NOT NULL CHECK(valor_liquidado_moeda > 0),
                valor_liquidado_brl REAL NOT NULL CHECK(valor_liquidado_brl >= 0),
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (operacao_financeira_id)
                    REFERENCES operacoes_financeiras(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS operacoes_financeiras_dues (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operacao_financeira_id INTEGER NOT NULL,
                due_id INTEGER NOT NULL,
                moeda TEXT NOT NULL,
                valor_vinculado REAL NOT NULL CHECK(valor_vinculado > 0),
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(operacao_financeira_id, due_id),
                FOREIGN KEY (operacao_financeira_id)
                    REFERENCES operacoes_financeiras(id) ON DELETE CASCADE,
                FOREIGN KEY (due_id) REFERENCES dues(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS operacoes_financeiras_contratos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                operacao_financeira_id INTEGER NOT NULL,
                contrato_id INTEGER NOT NULL,
                moeda TEXT NOT NULL,
                valor_vinculado REAL NOT NULL CHECK(valor_vinculado > 0),
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(operacao_financeira_id, contrato_id),
                FOREIGN KEY (operacao_financeira_id)
                    REFERENCES operacoes_financeiras(id) ON DELETE CASCADE,
                FOREIGN KEY (contrato_id) REFERENCES contratos(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS due_invoice (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                due_id INTEGER NOT NULL,
                invoice_id INTEGER NOT NULL,
                valor_vinculado REAL NOT NULL CHECK(valor_vinculado > 0),
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE(due_id, invoice_id),
                FOREIGN KEY (due_id) REFERENCES dues(id) ON DELETE CASCADE,
                FOREIGN KEY (invoice_id) REFERENCES invoices(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS transferencias_empresas (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                data_transferencia TEXT NOT NULL,
                empresa_origem_id INTEGER NOT NULL,
                empresa_destino_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'ATIVA'
                    CHECK(status IN ('ATIVA','ESTORNADA')),
                observacao TEXT,
                estornada_em TEXT,
                motivo_estorno TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (empresa_origem_id) REFERENCES empresas(id) ON DELETE RESTRICT,
                FOREIGN KEY (empresa_destino_id) REFERENCES empresas(id) ON DELETE RESTRICT,
                CHECK(empresa_origem_id <> empresa_destino_id)
            );

            CREATE TABLE IF NOT EXISTS transferencias_empresas_itens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                transferencia_id INTEGER NOT NULL,
                invoice_origem_id INTEGER,
                invoice_destino_id INTEGER,
                origem_empresa_id INTEGER NOT NULL,
                destino_empresa_id INTEGER NOT NULL,
                competencia_origem_id INTEGER,
                competencia_destino_id INTEGER NOT NULL,
                numero_invoice TEXT NOT NULL,
                tipo_documento TEXT NOT NULL,
                moeda TEXT NOT NULL,
                valor_moeda REAL NOT NULL CHECK(valor_moeda > 0),
                tipo_transferencia TEXT NOT NULL CHECK(tipo_transferencia IN ('TOTAL','PARCIAL')),
                valor_invoice_origem_antes REAL NOT NULL,
                valor_invoice_destino REAL NOT NULL,
                origem_empresa_nome TEXT NOT NULL,
                origem_empresa_cnpj TEXT,
                destino_empresa_nome TEXT NOT NULL,
                destino_empresa_cnpj TEXT,
                competencia_origem_descricao TEXT,
                competencia_destino_descricao TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (transferencia_id) REFERENCES transferencias_empresas(id) ON DELETE RESTRICT,
                FOREIGN KEY (invoice_origem_id) REFERENCES invoices(id) ON DELETE SET NULL,
                FOREIGN KEY (invoice_destino_id) REFERENCES invoices(id) ON DELETE SET NULL,
                FOREIGN KEY (origem_empresa_id) REFERENCES empresas(id) ON DELETE RESTRICT,
                FOREIGN KEY (destino_empresa_id) REFERENCES empresas(id) ON DELETE RESTRICT,
                FOREIGN KEY (competencia_origem_id) REFERENCES competencias(id) ON DELETE SET NULL,
                FOREIGN KEY (competencia_destino_id) REFERENCES competencias(id) ON DELETE RESTRICT
            );

            CREATE INDEX IF NOT EXISTS idx_invoices_empresa ON invoices(empresa_id);
            CREATE INDEX IF NOT EXISTS idx_invoices_status ON invoices(status);
            CREATE INDEX IF NOT EXISTS idx_invoices_emissao ON invoices(data_emissao);
            CREATE INDEX IF NOT EXISTS idx_recebimentos_invoice ON recebimentos_invoice(invoice_id);
            CREATE INDEX IF NOT EXISTS idx_recebimentos_banco ON recebimentos_invoice(banco_credito_id);
            CREATE INDEX IF NOT EXISTS idx_invoice_baixas_invoice ON invoice_baixas(invoice_id);
            CREATE INDEX IF NOT EXISTS idx_invoice_desdobramentos_raiz ON invoice_desdobramentos(invoice_raiz_id);
            CREATE INDEX IF NOT EXISTS idx_invoice_desdobramentos_anterior ON invoice_desdobramentos(invoice_anterior_id);
            CREATE INDEX IF NOT EXISTS idx_invoice_recebimento_alocacoes_invoice ON invoice_recebimento_alocacoes(invoice_id);
            CREATE INDEX IF NOT EXISTS idx_invoice_recebimento_alocacoes_recebimento ON invoice_recebimento_alocacoes(recebimento_id);
            CREATE INDEX IF NOT EXISTS idx_invoice_contrato_invoice ON invoice_contrato_cambio(invoice_id);
            CREATE INDEX IF NOT EXISTS idx_invoice_contrato_contrato ON invoice_contrato_cambio(contrato_id);
            CREATE INDEX IF NOT EXISTS idx_fechamentos_cambio_invoice ON fechamentos_cambio(invoice_id);
            CREATE INDEX IF NOT EXISTS idx_fechamentos_cambio_contrato ON fechamentos_cambio(contrato_id);
            CREATE INDEX IF NOT EXISTS idx_fechamentos_cambio_data ON fechamentos_cambio(data_fechamento);
            CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_cliente
                ON operacoes_financeiras(cliente_id);
            CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_data
                ON operacoes_financeiras(data_fechamento);
            CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_categoria
                ON operacoes_financeiras(categoria_operacao);
            CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_invoices_operacao
                ON operacoes_financeiras_invoices(operacao_financeira_id);
            CREATE INDEX IF NOT EXISTS idx_operacoes_financeiras_invoices_invoice
                ON operacoes_financeiras_invoices(invoice_id);
            CREATE INDEX IF NOT EXISTS idx_due_invoice_due ON due_invoice(due_id);
            CREATE INDEX IF NOT EXISTS idx_due_invoice_invoice ON due_invoice(invoice_id);
            CREATE INDEX IF NOT EXISTS idx_transferencias_empresas_status
                ON transferencias_empresas(status, data_transferencia);
            CREATE INDEX IF NOT EXISTS idx_transferencias_empresas_origem
                ON transferencias_empresas(empresa_origem_id, status);
            CREATE INDEX IF NOT EXISTS idx_transferencias_empresas_destino
                ON transferencias_empresas(empresa_destino_id, status);
            CREATE INDEX IF NOT EXISTS idx_transferencias_empresas_itens_origem
                ON transferencias_empresas_itens(invoice_origem_id, transferencia_id);
            CREATE INDEX IF NOT EXISTS idx_transferencias_empresas_itens_destino
                ON transferencias_empresas_itens(invoice_destino_id, transferencia_id);
            CREATE INDEX IF NOT EXISTS idx_contratos_fechamento ON contratos(data_fechamento);
            CREATE INDEX IF NOT EXISTS idx_fechamentos_cliente ON fechamentos(cliente_id);
            CREATE INDEX IF NOT EXISTS idx_fechamentos_banco_credito ON fechamentos(banco_credito_id);
            CREATE INDEX IF NOT EXISTS idx_fechamentos_contrato ON fechamentos(contrato_id);
            CREATE INDEX IF NOT EXISTS idx_fechamentos_data ON fechamentos(data_fechamento);
        """)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS producoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                empresa_id INTEGER NOT NULL,
                competencia_id INTEGER NOT NULL,
                produto TEXT NOT NULL DEFAULT 'AÇÚCAR',
                mes_referencia TEXT NOT NULL,
                tranche TEXT NOT NULL DEFAULT '',
                unidade TEXT NOT NULL DEFAULT 'MT',
                quantidade_estimada REAL NOT NULL DEFAULT 0 CHECK(quantidade_estimada >= 0),
                quantidade_realizada REAL CHECK(quantidade_realizada IS NULL OR quantidade_realizada >= 0),
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (empresa_id) REFERENCES empresas(id) ON DELETE RESTRICT,
                FOREIGN KEY (competencia_id) REFERENCES competencias(id) ON DELETE RESTRICT,
                UNIQUE(empresa_id, competencia_id, produto, mes_referencia, tranche, unidade)
            );

            CREATE TABLE IF NOT EXISTS contratos_comerciais (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                numero_contrato TEXT NOT NULL,
                empresa_id INTEGER NOT NULL,
                competencia_id INTEGER NOT NULL,
                cliente_id INTEGER NOT NULL,
                mercado TEXT NOT NULL CHECK(mercado IN ('INTERNO','EXTERNO','SPOT')),
                data_contrato TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'ABERTO' CHECK(status IN ('ABERTO','CANCELADO')),
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (empresa_id) REFERENCES empresas(id) ON DELETE RESTRICT,
                FOREIGN KEY (competencia_id) REFERENCES competencias(id) ON DELETE RESTRICT,
                FOREIGN KEY (cliente_id) REFERENCES clientes(id) ON DELETE RESTRICT,
                UNIQUE(empresa_id, numero_contrato)
            );

            CREATE TABLE IF NOT EXISTS contrato_comercial_itens (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contrato_id INTEGER NOT NULL,
                mes_referencia TEXT NOT NULL,
                tranche TEXT NOT NULL DEFAULT '',
                produto TEXT NOT NULL DEFAULT 'AÇÚCAR',
                unidade TEXT NOT NULL DEFAULT 'MT',
                volume_contratado REAL NOT NULL CHECK(volume_contratado >= 0),
                qualidade TEXT,
                moeda TEXT NOT NULL DEFAULT 'USD',
                incoterm TEXT,
                preco_contratado REAL,
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (contrato_id) REFERENCES contratos_comerciais(id) ON DELETE CASCADE,
                UNIQUE(contrato_id, mes_referencia, tranche, produto, unidade)
            );

            CREATE TABLE IF NOT EXISTS fixacoes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                contrato_item_id INTEGER NOT NULL,
                data_fixacao TEXT NOT NULL,
                volume_fixado REAL NOT NULL CHECK(volume_fixado > 0),
                quantidade_lotes REAL,
                tela TEXT,
                data_referencia_ny TEXT,
                ny_cents REAL,
                premio REAL,
                ajuste_preco REAL,
                preco_unitario REAL,
                moeda TEXT NOT NULL DEFAULT 'USD',
                status TEXT NOT NULL DEFAULT 'ATIVA' CHECK(status IN ('ATIVA','CANCELADA')),
                observacao TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (contrato_item_id) REFERENCES contrato_comercial_itens(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS auditoria_eventos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entidade TEXT NOT NULL,
                entidade_id INTEGER NOT NULL,
                acao TEXT NOT NULL,
                dados_anteriores TEXT,
                dados_novos TEXT,
                usuario TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_producoes_empresa_competencia
                ON producoes(empresa_id, competencia_id);
            CREATE INDEX IF NOT EXISTS idx_producoes_mes
                ON producoes(competencia_id, mes_referencia);
            CREATE INDEX IF NOT EXISTS idx_contratos_comerciais_empresa_competencia
                ON contratos_comerciais(empresa_id, competencia_id);
            CREATE INDEX IF NOT EXISTS idx_contratos_comerciais_cliente
                ON contratos_comerciais(cliente_id);
            CREATE INDEX IF NOT EXISTS idx_contrato_comercial_itens_contrato
                ON contrato_comercial_itens(contrato_id);
            CREATE INDEX IF NOT EXISTS idx_contrato_comercial_itens_mes
                ON contrato_comercial_itens(mes_referencia);
            CREATE INDEX IF NOT EXISTS idx_fixacoes_item_status
                ON fixacoes(contrato_item_id, status);
            CREATE INDEX IF NOT EXISTS idx_fixacoes_data
                ON fixacoes(data_fixacao);
            CREATE INDEX IF NOT EXISTS idx_auditoria_entidade
                ON auditoria_eventos(entidade, entidade_id, created_at);
        """)
        # Migrações v17/v18: Produtos e Unidades mestres.
        migrate_produtos_schema(conn)
        migrate_unidades_schema(conn)
        contraparte_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(contrapartes)")
        }
        if "regra_conversao_brl" not in contraparte_columns:
            conn.execute(
                "ALTER TABLE contrapartes ADD COLUMN regra_conversao_brl TEXT "
                "NOT NULL DEFAULT 'HALF_UP'"
            )
        configuracoes_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(configuracoes_padrao)")
        }
        if "previsao_embarque_dias" not in configuracoes_columns:
            conn.execute(
                "ALTER TABLE configuracoes_padrao ADD COLUMN previsao_embarque_dias INTEGER"
            )
        fechamento_columns = {row[1] for row in conn.execute("PRAGMA table_info(fechamentos_cambio)")}
        if "fechamento_id" not in fechamento_columns:
            conn.execute(
                "ALTER TABLE fechamentos_cambio ADD COLUMN fechamento_id INTEGER "
                "REFERENCES fechamentos(id) ON DELETE CASCADE"
            )
        if "previsao_embarque_dias" not in fechamento_columns:
            conn.execute(
                "ALTER TABLE fechamentos_cambio ADD COLUMN previsao_embarque_dias INTEGER"
            )
        operacao_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(operacoes_financeiras)")
        }
        if "updated_at" not in operacao_columns:
            conn.execute(
                "ALTER TABLE operacoes_financeiras ADD COLUMN updated_at TEXT "
                "NOT NULL DEFAULT CURRENT_TIMESTAMP"
            )
        if "despesas_banco_intermediario_usd" not in operacao_columns:
            conn.execute(
                "ALTER TABLE operacoes_financeiras ADD COLUMN "
                "despesas_banco_intermediario_usd REAL NOT NULL DEFAULT 0 "
                "CHECK(despesas_banco_intermediario_usd >= 0)"
            )
        if "despesas_banco_intermediario_brl" not in operacao_columns:
            conn.execute(
                "ALTER TABLE operacoes_financeiras ADD COLUMN "
                "despesas_banco_intermediario_brl REAL NOT NULL DEFAULT 0 "
                "CHECK(despesas_banco_intermediario_brl >= 0)"
            )
        migrate_operacoes_financeiras_number_schema(conn)
        migrate_operacoes_financeiras_export_schema(conn)
        migrate_operacoes_financeiras_counterparty_schema(conn)
        header_columns = {row[1] for row in conn.execute("PRAGMA table_info(fechamentos)")}
        if "taxa_cambio" not in header_columns:
            conn.execute("ALTER TABLE fechamentos ADD COLUMN taxa_cambio REAL")
        if "valor_brl" not in header_columns:
            conn.execute("ALTER TABLE fechamentos ADD COLUMN valor_brl REAL")
        if "categoria_cambio" not in header_columns:
            conn.execute(
                "ALTER TABLE fechamentos ADD COLUMN categoria_cambio TEXT "
                "NOT NULL DEFAULT 'Câmbio Exportação'"
            )
        if "previsao_embarque_dias" not in header_columns:
            conn.execute(
                "ALTER TABLE fechamentos ADD COLUMN previsao_embarque_dias INTEGER"
            )
        conn.execute(
            "UPDATE fechamentos SET categoria_cambio=? "
            "WHERE categoria_cambio IS NULL OR TRIM(categoria_cambio)=''",
            (CATEGORIA_CAMBIO_EXPORTACAO,),
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_fechamentos_cambio_fechamento ON fechamentos_cambio(fechamento_id)")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_fechamentos_cambio_grupo_invoice
                       ON fechamentos_cambio(fechamento_id, invoice_id)
                       WHERE fechamento_id IS NOT NULL""")
        if schema_version < INVOICE_LEGACY_SCHEMA_VERSION:
            invoice_columns = {row[1] for row in conn.execute("PRAGMA table_info(invoices)")}
            if "contrato_comercial" not in invoice_columns:
                conn.execute("ALTER TABLE invoices ADD COLUMN contrato_comercial TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_invoices_contrato_comercial ON invoices(contrato_comercial)")
            if schema_version < 3 and "competencia_id" not in invoice_columns:
                conn.execute("ALTER TABLE invoices ADD COLUMN competencia_id INTEGER")
        invoice_columns = {row[1] for row in conn.execute("PRAGMA table_info(invoices)")}
        if "contrato_comercial" not in invoice_columns:
            conn.execute("ALTER TABLE invoices ADD COLUMN contrato_comercial TEXT")
            invoice_columns.add("contrato_comercial")
        if "competencia_id" not in invoice_columns:
            conn.execute("ALTER TABLE invoices ADD COLUMN competencia_id INTEGER")
        if "status_manual" not in invoice_columns:
            conn.execute("ALTER TABLE invoices ADD COLUMN status_manual INTEGER NOT NULL DEFAULT 0")
        if "data_credito" not in invoice_columns:
            conn.execute("ALTER TABLE invoices ADD COLUMN data_credito TEXT")
        if "banco_referenciado_id" not in invoice_columns:
            conn.execute("ALTER TABLE invoices ADD COLUMN banco_referenciado_id INTEGER REFERENCES contrapartes(id) ON DELETE SET NULL")
            invoice_columns.add("banco_referenciado_id")
        if "desdobramento_habilitado" not in invoice_columns:
            conn.execute("ALTER TABLE invoices ADD COLUMN desdobramento_habilitado INTEGER NOT NULL DEFAULT 0")
            invoice_columns.add("desdobramento_habilitado")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_invoices_contrato_comercial ON invoices(contrato_comercial)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_invoices_competencia ON invoices(competencia_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_invoices_banco_referenciado ON invoices(banco_referenciado_id)")
        status_schema_migrated = migrate_invoice_status_constraint(conn)
        migrate_invoice_commercial_contracts_schema(conn)
        if schema_version < SAFRA_SCHEMA_VERSION:
            migrate_legacy_invoice_contracts_to_safra(conn)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_invoices_empresa ON invoices(empresa_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_invoices_status ON invoices(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_invoices_emissao ON invoices(data_emissao)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_invoices_contrato_comercial ON invoices(contrato_comercial)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_invoices_competencia ON invoices(competencia_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_invoices_banco_referenciado ON invoices(banco_referenciado_id)")
        empresa_columns = {row[1] for row in conn.execute("PRAGMA table_info(empresas)")}
        if "prioridade" not in empresa_columns:
            conn.execute("ALTER TABLE empresas ADD COLUMN prioridade INTEGER")
        # Registros antigos recebem uma ordem estável, sem exigir recadastro.
        conn.execute("UPDATE empresas SET prioridade=id WHERE prioridade IS NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_empresas_prioridade ON empresas(prioridade, id)")
        for invoice in conn.execute("SELECT id, status FROM invoices").fetchall():
            try:
                normalized_status = normalize_invoice_status(
                    invoice["status"], default=INVOICE_STATUS_AGUARDANDO_RECEBIMENTO
                )
            except ValueError:
                normalized_status = INVOICE_STATUS_AGUARDANDO_RECEBIMENTO
            if normalized_status != invoice["status"]:
                conn.execute("UPDATE invoices SET status=? WHERE id=?", (normalized_status, invoice["id"]))
        if schema_version < INVOICE_LEGACY_SCHEMA_VERSION or status_schema_migrated:
            conn.execute("""
                UPDATE invoices
                SET status=?, status_manual=0
                WHERE status=?
                  AND EXISTS (
                      SELECT 1
                      FROM fechamentos_cambio f
                      LEFT JOIN fechamentos h ON h.id=f.fechamento_id
                      WHERE f.invoice_id=invoices.id
                        AND COALESCE(h.contrato_id, f.contrato_id) IS NULL
                  )
            """, (INVOICE_STATUS_AGUARDANDO_CONTRATO,
                  INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO))
        conn.execute("""
            UPDATE invoices
            SET data_credito=(SELECT MIN(r.data_credito)
                              FROM recebimentos_invoice r WHERE r.invoice_id=invoices.id)
            WHERE data_credito IS NULL AND status IN (?, ?, ?)
        """, (INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO,
               INVOICE_STATUS_AGUARDANDO_CONTRATO, INVOICE_STATUS_LIQUIDADA))
        conn.execute("""
            UPDATE invoices
            SET banco_referenciado_id=(
                SELECT r.banco_credito_id
                FROM recebimentos_invoice r
                WHERE r.invoice_id=invoices.id
                  AND r.banco_credito_id IS NOT NULL
                ORDER BY r.data_credito ASC, r.id ASC
                LIMIT 1
            )
            WHERE banco_referenciado_id IS NULL
              AND EXISTS (
                SELECT 1
                FROM recebimentos_invoice r
                WHERE r.invoice_id=invoices.id
                  AND r.banco_credito_id IS NOT NULL
              )
        """)
        conn.execute(f"PRAGMA user_version = {SAFRA_SCHEMA_VERSION}")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(dues)")}
        if "chave_acesso" not in columns:
            conn.execute("ALTER TABLE dues ADD COLUMN chave_acesso TEXT")
        if "created_at" not in columns:
            conn.execute("ALTER TABLE dues ADD COLUMN created_at TEXT")
            conn.execute("UPDATE dues SET created_at=COALESCE(data_due, CURRENT_TIMESTAMP) WHERE created_at IS NULL")
        contrato_columns = {row[1] for row in conn.execute("PRAGMA table_info(contratos)")}
        if "banco" not in contrato_columns:
            conn.execute("ALTER TABLE contratos ADD COLUMN banco TEXT")
        if "banco_id" not in contrato_columns:
            conn.execute("ALTER TABLE contratos ADD COLUMN banco_id INTEGER")
        if "banco_credito" not in contrato_columns:
            conn.execute("ALTER TABLE contratos ADD COLUMN banco_credito TEXT")
        if "banco_liquidacao" not in contrato_columns:
            conn.execute("ALTER TABLE contratos ADD COLUMN banco_liquidacao TEXT")
        if "data_recebimento" not in contrato_columns:
            conn.execute("ALTER TABLE contratos ADD COLUMN data_recebimento TEXT")
        if "data_liquidacao" not in contrato_columns:
            conn.execute("ALTER TABLE contratos ADD COLUMN data_liquidacao TEXT")
        conn.execute("UPDATE contratos SET banco_credito=COALESCE(NULLIF(banco_credito,''),banco), banco_liquidacao=COALESCE(NULLIF(banco_liquidacao,''),banco_credito,banco)")
        if "cliente_id" not in contrato_columns:
            conn.execute("ALTER TABLE contratos ADD COLUMN cliente_id INTEGER")
        if "saldo_zerado_manual" not in contrato_columns:
            conn.execute("ALTER TABLE contratos ADD COLUMN saldo_zerado_manual INTEGER NOT NULL DEFAULT 0")
        if "previsao_embarque_dias" not in contrato_columns:
            conn.execute("ALTER TABLE contratos ADD COLUMN previsao_embarque_dias INTEGER")
        if "categoria_cambio" not in contrato_columns:
            conn.execute(
                "ALTER TABLE contratos ADD COLUMN categoria_cambio TEXT "
                "NOT NULL DEFAULT 'Câmbio Exportação'"
            )
        conn.execute(
            "UPDATE contratos SET categoria_cambio=? "
            "WHERE categoria_cambio IS NULL OR TRIM(categoria_cambio)=''",
            (CATEGORIA_CAMBIO_EXPORTACAO,),
        )
        if schema_version < INVOICE_LEGACY_SCHEMA_VERSION:
            conn.execute(
                """
                UPDATE fechamentos
                SET previsao_embarque_dias=?
                WHERE previsao_embarque_dias IS NULL
                  AND COALESCE(NULLIF(TRIM(categoria_cambio), ''), ?) = ?
                """,
                (
                    PREVISAO_EMBARQUE_LEGADO_DIAS,
                    CATEGORIA_CAMBIO_EXPORTACAO,
                    CATEGORIA_CAMBIO_EXPORTACAO,
                ),
            )
            conn.execute(
                """
                UPDATE contratos
                SET previsao_embarque_dias=?
                WHERE previsao_embarque_dias IS NULL
                  AND COALESCE(NULLIF(TRIM(categoria_cambio), ''), ?) = ?
                  AND NOT EXISTS (
                      SELECT 1 FROM fechamentos h WHERE h.contrato_id=contratos.id
                  )
                """,
                (
                    PREVISAO_EMBARQUE_LEGADO_DIAS,
                    CATEGORIA_CAMBIO_EXPORTACAO,
                    CATEGORIA_CAMBIO_EXPORTACAO,
                ),
            )
            conn.execute(
                """
                UPDATE fechamentos_cambio
                SET previsao_embarque_dias=?
                WHERE previsao_embarque_dias IS NULL
                  AND (
                      EXISTS (
                          SELECT 1 FROM fechamentos h
                          WHERE h.id=fechamentos_cambio.fechamento_id
                            AND h.categoria_cambio=?
                      )
                      OR EXISTS (
                          SELECT 1 FROM contratos c
                          WHERE c.id=fechamentos_cambio.contrato_id
                            AND c.categoria_cambio=?
                      )
                  )
                """,
                (
                    PREVISAO_EMBARQUE_LEGADO_DIAS,
                    CATEGORIA_CAMBIO_EXPORTACAO,
                    CATEGORIA_CAMBIO_EXPORTACAO,
                ),
            )
        conn.execute(
            """
            UPDATE contratos
            SET categoria_cambio=(
                SELECT h.categoria_cambio
                FROM fechamentos h
                WHERE h.contrato_id=contratos.id
                  AND h.categoria_cambio IN (?, ?)
                ORDER BY h.id DESC
                LIMIT 1
            )
            WHERE EXISTS (
                SELECT 1
                FROM fechamentos h
                WHERE h.contrato_id=contratos.id
                  AND h.categoria_cambio IN (?, ?)
            )
            """,
            (CATEGORIA_CAMBIO_EXPORTACAO, CATEGORIA_CAMBIO_FINANCEIRO,
             CATEGORIA_CAMBIO_EXPORTACAO, CATEGORIA_CAMBIO_FINANCEIRO),
        )
        if "competencia_id" not in contrato_columns:
            conn.execute("ALTER TABLE contratos ADD COLUMN competencia_id INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_contratos_data_contrato ON contratos(data_contrato)")
        due_columns = {row[1] for row in conn.execute("PRAGMA table_info(dues)")}
        if "competencia_id" not in due_columns:
            conn.execute("ALTER TABLE dues ADD COLUMN competencia_id INTEGER")
        if "cliente_id" not in due_columns:
            conn.execute("ALTER TABLE dues ADD COLUMN cliente_id INTEGER")
        if "status_averbacao" not in due_columns:
            conn.execute(
                "ALTER TABLE dues ADD COLUMN status_averbacao TEXT NOT NULL "
                "DEFAULT 'SIM' CHECK(status_averbacao IN ('SIM', 'NÃO'))"
            )
        conn.execute(
            "UPDATE dues SET status_averbacao='SIM' "
            "WHERE status_averbacao IS NULL OR TRIM(status_averbacao) NOT IN ('SIM', 'NÃO')"
        )
        normalizar_clientes_dues(conn)
        normalizar_competencias_dues(conn)
        ndf_columns = {row[1] for row in conn.execute("PRAGMA table_info(ndfs)")}
        if "cliente_id" not in ndf_columns:
            conn.execute("ALTER TABLE ndfs ADD COLUMN cliente_id INTEGER")
        if "contraparte_id" not in ndf_columns:
            conn.execute("ALTER TABLE ndfs ADD COLUMN contraparte_id INTEGER")
        if "competencia_id" not in ndf_columns:
            conn.execute("ALTER TABLE ndfs ADD COLUMN competencia_id INTEGER")
        conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_dues_chave_acesso
                       ON dues(chave_acesso)
                       WHERE chave_acesso IS NOT NULL AND chave_acesso <> ''""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_invoices_cliente ON invoices(cliente_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_contratos_cliente ON contratos(cliente_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ndfs_cliente ON ndfs(cliente_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dues_cliente ON dues(cliente_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dues_competencia ON dues(competencia_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dues_status_averbacao ON dues(status_averbacao)")
        movimentacao_columns = {row[1] for row in conn.execute("PRAGMA table_info(due_movimentacoes)")}
        if "contrato_id" not in movimentacao_columns:
            conn.execute("ALTER TABLE due_movimentacoes ADD COLUMN contrato_id INTEGER")
        if "due_contrato_id" not in movimentacao_columns:
            conn.execute("ALTER TABLE due_movimentacoes ADD COLUMN due_contrato_id INTEGER")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mov_due_tipo ON due_movimentacoes(due_id, tipo)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mov_contrato_tipo ON due_movimentacoes(contrato_id, tipo)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mov_due_contrato ON due_movimentacoes(due_contrato_id)")
        for link in conn.execute("""
            SELECT v.id, v.due_id, v.contrato_id, v.valor_vinculado
            FROM due_contratos v
            LEFT JOIN due_movimentacoes m
              ON m.due_contrato_id=v.id
              OR (m.due_id=v.due_id AND m.contrato_id=v.contrato_id AND m.tipo='VINCULACAO')
            WHERE m.id IS NULL
        """).fetchall():
            conn.execute("""INSERT INTO due_movimentacoes
                (due_id,contrato_id,due_contrato_id,data_movimentacao,tipo,documento,valor,observacao)
                VALUES (?,?,?,?,?,?,?,?)""",
                (link["due_id"], link["contrato_id"], link["id"], date.today().isoformat(),
                 "VINCULACAO", f"VINCULO:{link['id']}", link["valor_vinculado"],
                 "Movimentação criada na migração do vínculo existente."))
        if schema_version < INVOICE_LEGACY_SCHEMA_VERSION:
            migrar_vinculos_due_contrato_empresas(conn)
        recalculate_statuses(conn)
        conn.commit()
    finally:
        conn.close()

@app.template_filter("money")
def money(v):
    try:
        return f"{float(v or 0):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except Exception:
        return "0,00"

def normalized_currency_code(value):
    return str(value or "").strip().upper()

@app.template_filter("currency_class")
def currency_class(value):
    return CURRENCY_PALETTE.get(normalized_currency_code(value), CURRENCY_PALETTE["_fallback"])["class"]

@app.template_filter("currency_amount")
def currency_amount(value, currency):
    code = normalized_currency_code(currency)
    palette_key = code if code in CURRENCY_PALETTE else "_fallback"
    palette = CURRENCY_PALETTE[palette_key]
    return Markup(
        f'<span class="currency-badge currency-amount {palette["class"]}">'
        f'<span class="currency-amount__value">{html_escape(money(value))}</span>'
        "</span>"
    )

@app.template_filter("percent")
def percent(v):
    try:
        return f"{float(v or 0):,.0f}%".replace(",", "X").replace(".", ",").replace("X", ".")
    except Exception:
        return "0%"

@app.template_filter("rate")
def rate(v):
    try:
        text = str(v).strip().replace(" ", "")
        if "," in text:
            text = text.replace(".", "").replace(",", ".")
        return f"{float(Decimal(text)):,.4f}".replace(",", "X").replace(".", ",").replace("X", ".")
    except Exception:
        return "0,0000"

@app.template_filter("date_br")
def date_br(v):
    normalized = normalize_date(v)
    if not normalized:
        return ""
    return normalized[8:10] + "/" + normalized[5:7] + "/" + normalized[0:4]

def normalize_date(value):
    if value is None or str(value).strip() in {"", "NaT", "nan"}:
        return None
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return (datetime(1899, 12, 30) + timedelta(days=float(value))).strftime("%Y-%m-%d")
        except (OverflowError, ValueError):
            return str(value)
    text = str(value).strip()
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    try:
        return (datetime(1899, 12, 30) + timedelta(days=float(text))).strftime("%Y-%m-%d")
    except (OverflowError, ValueError):
        return text

def parse_date(value):
    normalized = normalize_date(value)
    if not normalized:
        return None
    try:
        datetime.strptime(normalized, "%Y-%m-%d")
        return normalized
    except ValueError:
        raise ValueError("Data inválida. Use o formato dd/mm/aaaa.")

def normalize_contract_import_columns(columns):
    """Normaliza cabeçalhos do Excel para os nomes canônicos dos contratos."""
    aliases = {
        "numero_contrato": "numero_contrato",
        "numero_do_contrato": "numero_contrato",
        "numero_de_contrato": "numero_contrato",
        "banco": "banco",
        "banco_credito": "banco_credito",
        "banco_de_credito": "banco_credito",
        "banco_liquidacao": "banco_liquidacao",
        "banco_de_liquidacao": "banco_liquidacao",
        "data_contrato": "data_contrato",
        "data_do_contrato": "data_contrato",
        "data_de_contrato": "data_contrato",
        "data_recebimento": "data_recebimento",
        "data_de_recebimento": "data_recebimento",
        "data_liquidacao": "data_liquidacao",
        "data_de_liquidacao": "data_liquidacao",
        "cnpj": "cnpj",
        "cliente": "cliente",
        "moeda": "moeda",
        "valor_moeda": "valor_moeda",
        "valor_na_moeda": "valor_moeda",
        "taxa_cambio": "taxa_cambio",
        "taxa_de_cambio": "taxa_cambio",
        "valor_reais": "valor_reais",
        "valor_em_reais": "valor_reais",
    }
    normalized = []
    for column in columns:
        text = unicodedata.normalize("NFKD", str(column)).encode("ascii", "ignore").decode("ascii")
        key = re.sub(r"[^a-zA-Z0-9]+", "_", text.strip().lower()).strip("_")
        normalized.append(aliases.get(key, key))
    duplicates = sorted({column for column in normalized if normalized.count(column) > 1})
    if duplicates:
        raise ValueError("O Excel contém colunas duplicadas após a normalização: " + ", ".join(duplicates) + ".")
    return normalized

def launch_timestamp():
    """Gera no backend a data e hora do lançamento de uma nova DU-E."""
    return datetime.now().replace(microsecond=0).isoformat(sep=" ")

def parse_number(value):
    if value is None or str(value).strip() == "":
        return 0.0
    text = str(value).strip().replace(" ", "")
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    try:
        return float(Decimal(text))
    except (InvalidOperation, ValueError):
        raise ValueError("Valor inválido. Use o formato 1.234,56.")


def parse_decimal_number(value):
    if value is None or str(value).strip() == "":
        return Decimal("0")
    text = str(value).strip().replace(" ", "")
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    try:
        return Decimal(text)
    except (InvalidOperation, ValueError):
        raise ValueError("Valor inválido. Use o formato 1.234,56.")


def parse_money_decimal(value, label="Valor"):
    """Parse a monetary value without silently rounding fractional cents."""
    amount = parse_decimal_number(value)
    if not amount.is_finite():
        raise ValueError(f"{label} inv\u00e1lido.")
    if amount.as_tuple().exponent < -2:
        raise ValueError(f"{label} deve ter no m\u00e1ximo duas casas decimais.")
    return amount.quantize(Decimal("0.01"))


def parse_exchange_rate(value):
    """Converte e valida a taxa sem fazer os cálculos monetários em float."""
    if value is None or str(value).strip() == "":
        raise ValueError("A Taxa é obrigatória no Fechamento.")
    text = str(value).strip().replace(" ", "")
    if "," in text:
        text = text.replace(".", "").replace(",", ".")
    try:
        rate = Decimal(text)
    except (InvalidOperation, ValueError):
        raise ValueError("A Taxa é inválida. Informe um número com até 4 casas decimais.")
    if not rate.is_finite() or rate <= 0:
        raise ValueError("A Taxa deve ser maior que zero.")
    if rate.as_tuple().exponent < -4:
        raise ValueError("A Taxa deve ter no máximo 4 casas decimais.")
    return rate.quantize(Decimal("0.0001"))


def closing_brl_unrounded_value(valor_moeda, taxa_cambio):
    """Calcula o BRL bruto, sem arredondar cada Invoice individualmente."""
    return decimal_value(valor_moeda) * decimal_value(taxa_cambio)


def normalize_conversion_rule(value, default=CONVERSION_RULE_DEFAULT):
    if value is None or str(value).strip() == "":
        return default
    normalized = str(value).strip().upper().replace("-", "_")
    aliases = {
        "HALFDOWN": CONVERSION_RULE_HALF_DOWN,
        "HALF_DOWN": CONVERSION_RULE_HALF_DOWN,
        "HALFUP": CONVERSION_RULE_HALF_UP,
        "HALF_UP": CONVERSION_RULE_HALF_UP,
    }
    rule = aliases.get(normalized)
    if rule is None:
        raise ValueError("A regra de conversão deve ser Half-Down ou Half-Up.")
    return rule


def get_bank_conversion_rule(conn, banco_id):
    if banco_id in (None, ""):
        return CONVERSION_RULE_DEFAULT
    try:
        banco_id = int(banco_id)
    except (TypeError, ValueError):
        return CONVERSION_RULE_DEFAULT
    row = conn.execute(
        "SELECT regra_conversao_brl FROM contrapartes WHERE id=?", (banco_id,)
    ).fetchone()
    return normalize_conversion_rule(row["regra_conversao_brl"] if row else None)


def closing_brl_value(valor_moeda, taxa_cambio, regra=CONVERSION_RULE_DEFAULT):
    """Calcula o BRL e arredonda apenas na precisão monetária final."""
    value = closing_brl_unrounded_value(valor_moeda, taxa_cambio)
    rounding = (
        ROUND_HALF_DOWN
        if normalize_conversion_rule(regra) == CONVERSION_RULE_HALF_DOWN
        else ROUND_HALF_UP
    )
    return value.quantize(Decimal("0.01"), rounding=rounding)


def financial_operation_principal_brl(total_moeda, despesas_usd, taxa_cambio,
                                      regra=CONVERSION_RULE_DEFAULT):
    """Arredonda a amortização principal de forma independente das despesas."""
    principal_moeda = decimal_value(total_moeda) - decimal_value(despesas_usd)
    return closing_brl_value(principal_moeda, taxa_cambio, regra)


def financial_operation_principal_moeda(total_moeda, despesas_usd=0, moeda="USD"):
    """Retorna a parcela da liquidaÃ§Ã£o que amortiza o principal."""
    total = decimal_value(total_moeda)
    expense = decimal_value(despesas_usd)
    if str(moeda or "").upper() == "USD":
        return total - expense
    return total


def selected_record_ids(form, operation="excluir"):
    """Validate and deduplicate IDs sent by a batch form."""
    raw_ids = form.getlist("selected_ids")
    if not raw_ids:
        raise ValueError(f"Selecione pelo menos um registro para {operation}.")
    ids = []
    for raw_id in raw_ids:
        value = str(raw_id or "").strip()
        if not re.fullmatch(r"[1-9]\d*", value):
            raise ValueError("A seleção contém um identificador inválido.")
        record_id = int(value)
        if record_id not in ids:
            ids.append(record_id)
    return ids

def ensure_existing_record_ids(conn, table, ids, label):
    """Prevent partial deletion when one of the selected IDs no longer exists."""
    placeholders = ",".join("?" for _ in ids)
    found = {
        row[0] for row in conn.execute(
            f"SELECT id FROM {table} WHERE id IN ({placeholders})", ids
        ).fetchall()
    }
    if len(found) != len(ids):
        raise ValueError(f"Um ou mais {label} selecionados não foram encontrados.")

def redirect_batch_result(endpoint, excluded_keys=None):
    """Preserve filters, ordering and pagination sent as hidden form fields."""
    excluded = {"selected_ids"}
    excluded.update(excluded_keys or ())
    args = {
        key: value for key, value in request.form.items()
        if key not in excluded and value not in (None, "")
    }
    return redirect(url_for(endpoint, **args))

def parse_chave_acesso(value):
    chave = (value or "").strip().upper()
    if not chave:
        raise ValueError("A Chave de Acesso é obrigatória.")
    if not re.fullmatch(r"[A-Z0-9]{14}", chave):
        raise ValueError("A Chave de Acesso deve conter exatamente 14 caracteres alfanuméricos.")
    return chave

def normalize_numero_due(value, allow_partial=False):
    """Normaliza o número da DU-E para 13 caracteres, hífen e dígito verificador."""
    raw = "" if value is None else str(value).strip().upper()
    if not raw:
        if allow_partial:
            return ""
        raise ValueError("O número da DU-E é obrigatório.")
    if not re.fullmatch(r"[A-Z0-9-]+", raw):
        raise ValueError("O número da DU-E deve conter apenas letras, números e hífen.")

    compact = raw.replace("-", "")
    if not compact:
        raise ValueError("O número da DU-E deve conter caracteres alfanuméricos.")
    if len(compact) > 14:
        raise ValueError("O número da DU-E deve conter exatamente 14 caracteres alfanuméricos.")
    if len(compact) < 14:
        if allow_partial:
            return compact
        raise ValueError("O número da DU-E deve conter exatamente 14 caracteres alfanuméricos.")
    return f"{compact[:13]}-{compact[13]}"

def normalize_status_averbacao(value, required=True):
    """Valida o status de averbação, aceitando somente SIM ou NÃO."""
    status = "" if value is None else str(value).strip().upper()
    if not status:
        if required:
            raise ValueError("O STATUS AVERBAÇÃO é obrigatório.")
        return None
    if status not in STATUS_AVERBACAO_OPTIONS:
        raise ValueError("O STATUS AVERBAÇÃO deve ser SIM ou NÃO.")
    return status

def normalize_cnpj(value):
    """Valida e armazena o CNPJ somente com seus 14 dígitos."""
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) != 14 or len(set(digits)) == 1:
        raise ValueError("Informe um CNPJ válido no formato 00.000.000/0000-00.")
    first_weights = (5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)
    second_weights = (6, 5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2)
    first = sum(int(digit) * weight for digit, weight in zip(digits[:12], first_weights))
    first_check = 0 if first % 11 < 2 else 11 - first % 11
    second = sum(int(digit) * weight for digit, weight in zip(digits[:12] + str(first_check), second_weights))
    second_check = 0 if second % 11 < 2 else 11 - second % 11
    if digits[-2:] != f"{first_check}{second_check}":
        raise ValueError("Informe um CNPJ válido no formato 00.000.000/0000-00.")
    return digits

def normalize_import_cnpj(value):
    """Normaliza CNPJs vindos do Excel, inclusive números sem zeros à esquerda."""
    if value is None:
        return None
    text_value = str(value).strip()
    if not text_value:
        return None
    # O Excel costuma converter CNPJs para número e o pandas pode expor o
    # valor como ``1234567890123.0``. Remova apenas a parte decimal nula.
    if re.fullmatch(r"\d+\.0+", text_value):
        text_value = text_value.split(".", 1)[0]
    if not re.fullmatch(r"[\d\s./-]+", text_value):
        return None
    digits = re.sub(r"\D", "", text_value)
    if len(digits) < 14:
        # CNPJs iniciados por zero perdem esse(s) zero(s) quando a célula é
        # numérica. O preenchimento só é aceito se o CNPJ passar a validação.
        digits = digits.zfill(14)
    return normalize_cnpj(digits)

def format_cnpj(value):
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) != 14:
        return str(value or "")
    return f"{digits[:2]}.{digits[2:5]}.{digits[5:8]}/{digits[8:12]}-{digits[12:]}"

@app.template_filter("cnpj")
def cnpj_filter(value):
    return format_cnpj(value)

def empresa_order_sql(alias=None):
    """Retorna a ordenação única usada para exibir empresas.

    Prioridades nulas ficam depois das configuradas e, em qualquer empate,
    o ID mantém a ordem determinística sem recorrer ao nome.
    """
    prefix = f"{alias}." if alias else ""
    return (
        f"CASE WHEN {prefix}prioridade IS NULL THEN 1 ELSE 0 END, "
        f"{prefix}prioridade ASC, {prefix}id ASC"
    )

def parse_empresa_prioridade(value):
    text_value = "" if value is None else str(value).strip()
    if not text_value:
        return None
    if not re.fullmatch(r"[1-9]\d*", text_value):
        raise ValueError("A prioridade deve ser um número inteiro maior que zero.")
    prioridade = int(text_value)
    if prioridade > 2147483647:
        raise ValueError("A prioridade informada é muito grande.")
    return prioridade

def proxima_prioridade_empresa(conn, exclude_id=None):
    query = "SELECT COALESCE(MAX(prioridade), 0) + 1 FROM empresas"
    params = []
    if exclude_id is not None:
        query = "SELECT COALESCE(MAX(prioridade), 0) + 1 FROM empresas WHERE id<>?"
        params.append(exclude_id)
    return conn.execute(query, params).fetchone()[0]

def empresa_form_data(form, conn, current=None):
    razao_social = (form.get("razao_social") or "").strip()
    if not razao_social:
        raise ValueError("A Razao Social e obrigatoria.")
    cnpj = normalize_cnpj(form.get("cnpj"))
    apelido = (form.get("apelido") or "").strip() or None
    prioridade = parse_empresa_prioridade(form.get("prioridade"))
    if prioridade is None:
        prioridade = proxima_prioridade_empresa(conn, current["id"] if current else None)
    return {"razao_social": razao_social, "cnpj": cnpj,
            "apelido": apelido, "prioridade": prioridade}

def empresas_for_form(conn, current_cnpj=None, selected_id=None):
    empresas = conn.execute("""
        SELECT id, razao_social, cnpj, apelido, prioridade
        FROM empresas
        ORDER BY """ + empresa_order_sql() + """
    """).fetchall()
    selected = None
    if selected_id not in (None, ""):
        try:
            selected = int(selected_id)
        except (TypeError, ValueError):
            selected = None
    if selected is None and current_cnpj:
        current_digits = re.sub(r"\D", "", str(current_cnpj))
        selected = next((empresa["id"] for empresa in empresas
                         if empresa["cnpj"] == current_digits), None)
    return empresas, selected

def cnpj_da_empresa(conn, empresa_id, current_cnpj=None):
    if empresa_id not in (None, ""):
        try:
            empresa_id = int(empresa_id)
        except (TypeError, ValueError):
            raise ValueError("Selecione uma empresa cadastrada.")
        empresa = conn.execute("SELECT cnpj FROM empresas WHERE id=?", (empresa_id,)).fetchone()
        if not empresa:
            raise ValueError("A empresa selecionada não foi encontrada.")
        return normalize_cnpj(empresa["cnpj"])
    if current_cnpj:
        return normalize_cnpj(current_cnpj)
    raise ValueError("Selecione uma empresa em Configurações > Cadastrar minhas empresas.")

COMPETENCIA_STATUS_ABERTA = "ABERTA"
COMPETENCIA_STATUS_ENCERRADA = "ENCERRADA"
COMPETENCIA_STATUSES = (COMPETENCIA_STATUS_ABERTA, COMPETENCIA_STATUS_ENCERRADA)

def competencia_data(form, conn, current=None):
    descricao = (form.get("descricao") or "").strip()
    if not descricao:
        raise ValueError("A descrição da competência é obrigatória.")
    try:
        empresa_id = int(form.get("empresa_id"))
    except (TypeError, ValueError):
        empresa_id = current["empresa_id"] if current else None
    if not empresa_id or not conn.execute("SELECT id FROM empresas WHERE id=?", (empresa_id,)).fetchone():
        raise ValueError("Selecione uma empresa cadastrada.")
    data_inicial = parse_date(form.get("data_inicial"))
    data_final = parse_date(form.get("data_final"))
    if not data_inicial or not data_final:
        raise ValueError("As datas inicial e final são obrigatórias.")
    if data_inicial > data_final:
        raise ValueError("A data inicial não pode ser posterior à data final.")
    status = (form.get("status") or COMPETENCIA_STATUS_ABERTA).strip().upper()
    if status not in COMPETENCIA_STATUSES:
        raise ValueError("Selecione um status válido para a competência.")
    return {"empresa_id": empresa_id, "descricao": descricao, "data_inicial": data_inicial, "data_final": data_final, "status": status}

def salvar_competencia(conn, data, competencia_id=None):
    """Persiste uma competência em transação própria e confirma a linha gravada."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        values = (
            data["empresa_id"], data["descricao"], data["data_inicial"],
            data["data_final"], data["status"],
        )
        if competencia_id:
            cursor = conn.execute("""UPDATE competencias
                SET empresa_id=?, descricao=?, data_inicial=?, data_final=?, status=?
                WHERE id=?""", values + (competencia_id,))
            if cursor.rowcount != 1:
                raise ValueError("A competência selecionada não foi encontrada.")
            saved_id = competencia_id
        else:
            cursor = conn.execute("""INSERT INTO competencias
                (empresa_id, descricao, data_inicial, data_final, status)
                VALUES (?,?,?,?,?)""", values)
            saved_id = cursor.lastrowid
        saved = conn.execute("""SELECT id, empresa_id, descricao, data_inicial, data_final, status
            FROM competencias WHERE id=?""", (saved_id,)).fetchone()
        if not saved:
            raise sqlite3.DatabaseError("A competência não foi encontrada após a gravação.")
        conn.commit()
        return saved
    except Exception:
        conn.rollback()
        raise

def sugerir_competencia(conn, empresa_id, data_recebimento):
    """Busca uma competência aberta que contenha a data de recebimento.

    Contratos ainda não possuem data_recebimento nem competencia_id; a função
    fica pronta para a integração futura sem alterar a regra atual.
    """
    data = parse_date(data_recebimento)
    if not data or not empresa_id:
        return None
    return conn.execute("""SELECT id, empresa_id, descricao, data_inicial, data_final, status
        FROM competencias WHERE empresa_id=? AND status=? AND data_inicial <= ? AND data_final >= ?
        ORDER BY data_inicial DESC, id DESC LIMIT 1""",
        (empresa_id, COMPETENCIA_STATUS_ABERTA, data, data)).fetchone()

def empresa_id_por_cnpj(conn, cnpj):
    if not cnpj:
        return None
    row = conn.execute("SELECT id FROM empresas WHERE cnpj=?", (re.sub(r"\D", "", str(cnpj)),)).fetchone()
    return row["id"] if row else None


def migrar_vinculos_due_contrato_empresas(conn):
    """Remove vínculos legados que conectam DUEs e contratos de empresas distintas."""
    invalid_links = []
    for link in conn.execute("""
        SELECT v.id, v.due_id, v.contrato_id, d.cnpj AS due_cnpj,
               c.cnpj AS contrato_cnpj
        FROM due_contratos v
        JOIN dues d ON d.id=v.due_id
        JOIN contratos c ON c.id=v.contrato_id
    """).fetchall():
        due_empresa_id = empresa_id_por_cnpj(conn, link["due_cnpj"])
        contrato_empresa_id = empresa_id_por_cnpj(conn, link["contrato_cnpj"])
        if due_empresa_id and contrato_empresa_id and due_empresa_id != contrato_empresa_id:
            invalid_links.append(link)

    affected_due_ids = {link["due_id"] for link in invalid_links}
    affected_contrato_ids = {link["contrato_id"] for link in invalid_links}
    for link in invalid_links:
        conn.execute("""
            DELETE FROM due_movimentacoes
            WHERE tipo='VINCULACAO'
              AND (
                  due_contrato_id=?
                  OR (due_id=? AND contrato_id=?)
              )
        """, (link["id"], link["due_id"], link["contrato_id"]))
        conn.execute("DELETE FROM due_contratos WHERE id=?", (link["id"],))
    return affected_due_ids, affected_contrato_ids

def competencia_da_operacao(conn, raw_id, empresa_id, data_referencia, current_id=None):
    """Valida a competência da operação e sugere uma aberta pela data."""
    competencia_id = form_record_id(raw_id, current_id)
    if not competencia_id:
        sugerida = sugerir_competencia(conn, empresa_id, data_referencia)
        competencia_id = sugerida["id"] if sugerida else None
    if not competencia_id:
        raise ValueError("Selecione uma competência para a operação.")
    competencia = conn.execute("SELECT id FROM competencias WHERE id=? AND empresa_id=?", (competencia_id, empresa_id)).fetchone()
    if not competencia:
        raise ValueError("A competência selecionada não pertence à empresa da operação.")
    return competencia_id

def competencias_for_empresa(conn, empresa_id):
    if empresa_id:
        return conn.execute("""SELECT c.id, c.empresa_id, c.descricao, c.data_inicial, c.data_final, c.status,
            e.razao_social, e.apelido AS empresa_apelido, e.prioridade AS empresa_prioridade
            FROM competencias c JOIN empresas e ON e.id=c.empresa_id
            WHERE c.empresa_id=? ORDER BY c.data_inicial DESC, c.descricao, c.id""", (empresa_id,)).fetchall()
    return conn.execute("""SELECT c.id, c.empresa_id, c.descricao, c.data_inicial, c.data_final, c.status,
        e.razao_social, e.apelido AS empresa_apelido, e.prioridade AS empresa_prioridade
        FROM competencias c JOIN empresas e ON e.id=c.empresa_id
        ORDER BY """ + empresa_order_sql("e") + """, c.data_inicial DESC, c.descricao, c.id""" ).fetchall()

COMPETENCIA_IMPORT_PROXIMIDADE_DIAS = 31
COMPETENCIA_MESES = {
    "janeiro": 1, "fevereiro": 2, "marco": 3, "abril": 4,
    "maio": 5, "junho": 6, "julho": 7, "agosto": 8,
    "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12,
}

def normalize_competencia_import(value):
    text_value = " ".join(str(value or "").split()).strip()
    if any(unicodedata.category(character) == "Cc" for character in text_value):
        raise ValueError("A competência não pode conter caracteres de controle.")
    if len(text_value) > 120:
        raise ValueError("A competência deve ter no máximo 120 caracteres.")
    return text_value or None

def competencia_import_key(value):
    text_value = normalize_competencia_import(value) or ""
    text_value = unicodedata.normalize("NFKD", text_value)
    text_value = "".join(character for character in text_value if not unicodedata.combining(character))
    text_value = re.sub(r"[^a-zA-Z0-9]+", " ", text_value.casefold())
    return " ".join(text_value.split())

def competencia_import_period(value):
    """Interpreta competências mensais comuns para comparar períodos."""
    key = competencia_import_key(value)
    if not key:
        return None
    month = year = None
    match = re.search(r"\b(20\d{2})[\s._/-]+(0?[1-9]|1[0-2])\b", key)
    if match:
        year, month = int(match.group(1)), int(match.group(2))
    else:
        match = re.search(r"\b(0?[1-9]|1[0-2])[\s._/-]+(20\d{2})\b", key)
        if match:
            month, year = int(match.group(1)), int(match.group(2))
    if month is None:
        for name, number in COMPETENCIA_MESES.items():
            if re.search(rf"\b{name}\b", key):
                month = number
                break
        match = re.search(r"\b(20\d{2})\b", key)
        if month is not None and match:
            year = int(match.group(1))
    if not month or not year:
        return None
    start = date(year, month, 1)
    next_month = date(year + (month == 12), 1 if month == 12 else month + 1, 1)
    return start.isoformat(), (next_month - timedelta(days=1)).isoformat()

def competencia_import_distance(reference_date, competencia):
    if not reference_date:
        return None
    reference = date.fromisoformat(reference_date)
    start = date.fromisoformat(competencia["data_inicial"])
    end = date.fromisoformat(competencia["data_final"])
    if start <= reference <= end:
        return 0
    return (start - reference).days if reference < start else (reference - end).days

def resolve_import_competencia(conn, empresa_id, descricao, data_emissao=None):
    """Retorna uma competência segura, inclusive quando a descrição varia."""
    competencias = conn.execute("""SELECT id, empresa_id, descricao, data_inicial, data_final, status
        FROM competencias WHERE empresa_id=? ORDER BY data_inicial DESC, id DESC""", (empresa_id,)).fetchall()
    key = competencia_import_key(descricao)
    exact = [item for item in competencias if competencia_import_key(item["descricao"]) == key]
    if exact:
        return exact[0]
    requested_period = competencia_import_period(descricao)
    relevant = []
    for item in competencias:
        distance = competencia_import_distance(data_emissao, item) if data_emissao else None
        period_match = bool(requested_period and not (
            requested_period[1] < item["data_inicial"] or requested_period[0] > item["data_final"]
        ))
        if period_match or distance == 0:
            relevant.append((0, 0 if item["status"] == COMPETENCIA_STATUS_ABERTA else 1, item))
            continue
        if distance is not None and distance <= COMPETENCIA_IMPORT_PROXIMIDADE_DIAS:
            relevant.append((distance, 0 if item["status"] == COMPETENCIA_STATUS_ABERTA else 1, item))
    return min(relevant, key=lambda value: (value[0], value[1], -value[2]["id"]))[2] if relevant else None

def default_import_competencia_period(rows):
    dates = sorted(row.get("data_emissao") for row in rows if row.get("data_emissao"))
    raw_period = competencia_import_period(rows[0].get("competencia")) if rows else None
    if raw_period:
        return raw_period
    if dates:
        first = date.fromisoformat(dates[0])
        last = date.fromisoformat(dates[-1])
        return first.isoformat(), last.isoformat()
    today = date.today()
    next_month = date(today.year + (today.month == 12), 1 if today.month == 12 else today.month + 1, 1)
    return today.replace(day=1).isoformat(), (next_month - timedelta(days=1)).isoformat()

def resolve_invoice_import_competencies(conn, rows):
    """Vincula competências existentes e prepara sugestões por empresa."""
    groups = {}
    for row in rows:
        empresa = conn.execute("SELECT id, razao_social, apelido, cnpj FROM empresas WHERE cnpj=?",
                               (row["cnpj"],)).fetchone()
        if not empresa:
            raise ValueError(f"A empresa com CNPJ {row['cnpj']} não está cadastrada.")
        row["empresa_id"] = empresa["id"]
        row["competencia"] = normalize_competencia_import(row.get("competencia"))
        key = f"{empresa['id']}|{competencia_import_key(row['competencia'])}"
        row["competencia_import_key"] = key
        groups.setdefault(key, []).append(row)
    suggestions = []
    for key, group in groups.items():
        first = group[0]
        competencia = resolve_import_competencia(
            conn, first["empresa_id"], first["competencia"], first.get("data_emissao")
        )
        if competencia:
            for row in group:
                row["competencia_id"] = competencia["id"]
            continue
        data_inicial, data_final = default_import_competencia_period(group)
        suggestions.append({
            "suggestion_id": f"p{len(suggestions) + 1}", "key": key,
            "empresa_id": first["empresa_id"], "empresa_nome": first.get("empresa_nome") or "",
            "empresa_apelido": first.get("empresa_apelido") or "", "cnpj": first["cnpj"],
            "descricao": first["competencia"], "data_inicial": data_inicial,
            "data_final": data_final, "linhas": [row["source_row"] for row in group],
        })
    for suggestion in suggestions:
        empresa = conn.execute("SELECT razao_social, apelido FROM empresas WHERE id=?",
                               (suggestion["empresa_id"],)).fetchone()
        suggestion["empresa_nome"] = empresa["razao_social"] if empresa else ""
        suggestion["empresa_apelido"] = empresa["apelido"] if empresa else ""
    return suggestions

def ensure_invoice_import_competencies(conn, rows, new_competency_overrides=None):
    """Usa competências resolvidas na prévia ou cadastra as aprovadas pelo usuário."""
    overrides = new_competency_overrides or {}
    grouped = {}
    for row in rows:
        grouped.setdefault(row.get("competencia_import_key"), []).append(row)
    for key, group in grouped.items():
        first = group[0]
        competencia_id = first.get("competencia_id")
        if competencia_id:
            valid = conn.execute("SELECT id FROM competencias WHERE id=? AND empresa_id=?",
                                 (competencia_id, first["empresa_id"])).fetchone()
            if not valid:
                raise ValueError("Uma competência selecionada não pertence mais à empresa da Invoice.")
            for row in group:
                row["competencia_id"] = competencia_id
            continue
        override = overrides.get(key)
        if not override:
            raise ValueError(
                f"A competência {first['competencia']} não está cadastrada para a empresa. "
                "Confirme o cadastro sugerido na prévia."
            )
        descricao = normalize_competencia_import(override.get("descricao"))
        data_inicial = parse_date(override.get("data_inicial"))
        data_final = parse_date(override.get("data_final"))
        if not descricao or not data_inicial or not data_final:
            raise ValueError(f"Preencha descrição e período da nova competência {first['competencia']}.")
        if data_inicial > data_final:
            raise ValueError("A data inicial da competência não pode ser posterior à data final.")
        existing = conn.execute("""SELECT id FROM competencias WHERE empresa_id=? AND descricao=? COLLATE NOCASE""",
                                (first["empresa_id"], descricao)).fetchone()
        if existing:
            competencia_id = existing["id"]
        else:
            try:
                competencia_id = conn.execute("""INSERT INTO competencias
                    (empresa_id, descricao, data_inicial, data_final, status)
                    VALUES (?,?,?,?,?)""", (first["empresa_id"], descricao, data_inicial, data_final,
                                             COMPETENCIA_STATUS_ABERTA)).lastrowid
            except sqlite3.IntegrityError:
                existing = conn.execute("""SELECT id FROM competencias
                    WHERE empresa_id=? AND descricao=? COLLATE NOCASE""", (first["empresa_id"], descricao)).fetchone()
                if not existing:
                    raise
                competencia_id = existing["id"]
        for row in group:
            row["competencia_id"] = competencia_id
    return grouped

def resolve_invoice_import_companies(conn, rows):
    """Converte a coluna Empresa (CNPJ, razão social ou apelido) para CNPJ."""
    companies = conn.execute("SELECT id, razao_social, apelido, cnpj, prioridade FROM empresas ORDER BY " + empresa_order_sql()).fetchall()
    for row in rows:
        if row.get("cnpj"):
            company = next((item for item in companies if item["cnpj"] == row["cnpj"]), None)
            if not company:
                raise ValueError(f"A empresa com CNPJ {row['cnpj']} não está cadastrada.")
            row["empresa_id"] = company["id"]
            continue
        company_text = normalize_client_name_display(row.get("empresa"))
        company_key = normalize_client_name_key(company_text)
        candidates = [item for item in companies if company_key in {
            normalize_client_name_key(item["razao_social"]),
            normalize_client_name_key(item["apelido"]),
        }]
        if not candidates:
            raise ValueError(
                f"A empresa {company_text or '-'} não está cadastrada. "
                "Informe o CNPJ ou o nome/apelido exatamente como cadastrado."
            )
        if len(candidates) > 1:
            raise ValueError(f"A empresa {company_text} corresponde a mais de uma empresa cadastrada.")
        company = candidates[0]
        row["cnpj"] = company["cnpj"]
        row["empresa_id"] = company["id"]
    return rows

@app.template_filter("pais_nome")
def pais_nome(value):
    codigo = str(value or "").strip().upper()
    return CLIENTE_PAISES_MAP.get(codigo, value or "-")

def normalize_pais(value):
    pais = (value or "").strip().upper()
    if pais not in CLIENTE_PAISES_MAP:
        raise ValueError("Selecione um país válido.")
    return pais

def normalize_client_name_display(value):
    """Normaliza apenas a apresentação do nome, preservando sua grafia."""
    return " ".join(str(value or "").split()).strip() or None

def normalize_client_name_key(value):
    """Gera uma chave tolerante a acentos, caixa, pontuação e espaços."""
    text_value = normalize_client_name_display(value) or ""
    text_value = unicodedata.normalize("NFKD", text_value)
    text_value = "".join(character for character in text_value if not unicodedata.combining(character))
    text_value = "".join(character if character.isalnum() else " "
                           for character in text_value.casefold())
    return " ".join(text_value.split())

def normalize_import_client_country(value):
    """Aceita código ISO ou nome do país na coluna opcional da planilha."""
    text_value = normalize_client_name_display(value)
    if not text_value:
        return None
    code = text_value.upper()
    if code in CLIENTE_PAISES_MAP:
        return code
    country_key = normalize_client_name_key(text_value)
    for country_code, country_name in CLIENTE_PAISES:
        if normalize_client_name_key(country_name) == country_key:
            return country_code
    raise ValueError(f"País do cliente inválido: {text_value}.")

def import_client_key(name, country=None):
    name_key = normalize_client_name_key(name)
    if not name_key:
        return None
    return f"{name_key}|{(country or '').upper()}"

def import_client_candidates(conn, name):
    name_key = normalize_client_name_key(name)
    if not name_key:
        return []
    clients = conn.execute("SELECT id, nome, pais FROM clientes ORDER BY id").fetchall()
    exact = [client for client in clients if normalize_client_name_key(client["nome"]) == name_key]
    if exact:
        return exact
    name_parts = name_key.split()
    if len(name_parts) < 2:
        return []
    prefix = " ".join(name_parts[:2])
    return [client for client in clients
            if " ".join(normalize_client_name_key(client["nome"]).split()[:2]) == prefix]

def resolve_import_client(conn, name, country=None):
    """Retorna um cliente somente quando a correspondência é segura."""
    candidates = import_client_candidates(conn, name)
    if country:
        candidates = [client for client in candidates if client["pais"] == country]
    if not candidates:
        return None, []
    countries = {client["pais"] for client in candidates}
    if len(countries) == 1:
        return min(candidates, key=lambda client: client["id"]), candidates
    return None, candidates

def resolve_invoice_import_clients(conn, rows):
    """Anexa IDs encontrados e devolve sugestões para nomes não reconhecidos."""
    groups = {}
    for row in rows:
        name = normalize_client_name_display(row.get("cliente"))
        country = row.get("cliente_pais")
        row["cliente"] = name
        row["cliente_import_key"] = import_client_key(name, country)
        if name:
            groups.setdefault(row["cliente_import_key"], []).append(row)
    suggestions = []
    for key, group in groups.items():
        first = group[0]
        client, candidates = resolve_import_client(conn, first["cliente"], first.get("cliente_pais"))
        if client:
            for row in group:
                row["cliente_id"] = client["id"]
            continue
        suggestions.append({
            "suggestion_id": f"c{len(suggestions) + 1}",
            "key": key,
            "nome": first["cliente"],
            "pais": first.get("cliente_pais"),
            "linhas": [row["source_row"] for row in group],
            "candidatos": [{"nome": candidate["nome"], "pais": candidate["pais"]}
                           for candidate in candidates],
        })
    return suggestions

def ensure_invoice_import_clients(conn, rows, country_overrides=None, client_overrides=None):
    """Resolve clientes, usando a seleção da prévia ou criando os novos confirmados."""
    country_overrides = country_overrides or {}
    client_overrides = client_overrides or {}
    groups = {}
    for row in rows:
        if row.get("cliente"):
            groups.setdefault(row.get("cliente_import_key") or import_client_key(
                row["cliente"], row.get("cliente_pais")), []).append(row)
    for key, group in groups.items():
        first = group[0]
        selected_client_id = client_overrides.get(key)
        if selected_client_id not in (None, ""):
            try:
                selected_client_id = int(selected_client_id)
            except (TypeError, ValueError):
                raise ValueError("O cliente selecionado na prévia é inválido.")
            client = conn.execute("SELECT id, nome, pais FROM clientes WHERE id=?",
                                  (selected_client_id,)).fetchone()
            if not client:
                raise ValueError("O cliente selecionado na prévia não foi encontrado.")
            for row in group:
                row["cliente_id"] = client["id"]
                row["cliente"] = client["nome"]
            continue
        country = country_overrides.get(key) or first.get("cliente_pais")
        client, _ = resolve_import_client(conn, first["cliente"], country)
        if not client:
            if not country:
                raise ValueError(
                    f"O cliente {first['cliente']} não foi identificado. "
                    "Informe o País na prévia para sugerir seu cadastro."
                )
            try:
                conn.execute("INSERT INTO clientes (nome, pais) VALUES (?, ?)", (first["cliente"], country))
            except sqlite3.IntegrityError:
                pass
            client, _ = resolve_import_client(conn, first["cliente"], country)
            if not client:
                raise ValueError(f"Não foi possível associar ou cadastrar o cliente {first['cliente']}.")
        for row in group:
            row["cliente_id"] = client["id"]
            row["cliente"] = client["nome"]
    return groups

def normalizar_clientes_dues(conn):
    """Vincula DU-Es aos clientes cadastrados e grava o nome canonico.

    A coluna ``cliente`` permanece por compatibilidade com registros legados,
    mas ``cliente_id`` e a fonte oficial do relacionamento. Quando o ID ja
    existe, ele prevalece; quando falta, usamos a mesma resolucao tolerante
    adotada pela importacao de Invoices. Nomes sem correspondencia segura sao
    preservados para analise manual, sem criar clientes automaticamente.
    """
    rows = conn.execute("""
        SELECT id, cliente, cliente_id
        FROM dues
        WHERE cliente_id IS NOT NULL
           OR (cliente IS NOT NULL AND TRIM(cliente) <> '')
        ORDER BY id
    """).fetchall()
    updated = 0
    for row in rows:
        client = None
        if row["cliente_id"] is not None:
            client = conn.execute(
                "SELECT id, nome FROM clientes WHERE id=?", (row["cliente_id"],)
            ).fetchone()
        if client is None and row["cliente"]:
            client, _ = resolve_import_client(conn, row["cliente"])
        if client is None:
            continue
        if row["cliente_id"] != client["id"] or row["cliente"] != client["nome"]:
            conn.execute(
                "UPDATE dues SET cliente=?, cliente_id=? WHERE id=?",
                (client["nome"], client["id"], row["id"]),
            )
            updated += 1
    return updated

def normalizar_competencias_dues(conn, data_referencia=None):
    """Atribui a competencia aberta correspondente as DU-Es sem vinculo."""
    data_atual = data_referencia or date.today().isoformat()
    rows = conn.execute("""
        SELECT id, cnpj, data_due, created_at
        FROM dues
        WHERE competencia_id IS NULL
        ORDER BY id
    """).fetchall()
    updated = 0
    for row in rows:
        empresa_id = empresa_id_por_cnpj(conn, row["cnpj"])
        if not empresa_id:
            continue
        data_operacao = row["data_due"] or (row["created_at"] or "")[:10] or data_atual
        try:
            competencia = sugerir_competencia(conn, empresa_id, data_operacao)
        except ValueError:
            competencia = None
        if not competencia and data_operacao != data_atual:
            competencia = sugerir_competencia(conn, empresa_id, data_atual)
        if competencia:
            conn.execute(
                "UPDATE dues SET competencia_id=? WHERE id=?",
                (competencia["id"], row["id"]),
            )
            updated += 1
    return updated

def clientes_for_form(conn):
    return conn.execute("""
        SELECT id, nome, pais
        FROM clientes
        ORDER BY nome, pais, id
    """).fetchall()


def invoice_commercial_contracts_for_form(conn, cliente_id=None):
    """Returns the Invoice contract masters, optionally scoped to a client."""
    if cliente_id is not None:
        return conn.execute("""
            SELECT cc.id, cc.cliente_id, cc.nome, cl.nome AS cliente_nome, cl.pais AS cliente_pais
            FROM invoice_contratos_comerciais cc
            JOIN clientes cl ON cl.id=cc.cliente_id
            WHERE cc.cliente_id=?
            ORDER BY cc.nome, cc.id
        """, (cliente_id,)).fetchall()
    return conn.execute("""
        SELECT cc.id, cc.cliente_id, cc.nome, cl.nome AS cliente_nome, cl.pais AS cliente_pais
        FROM invoice_contratos_comerciais cc
        JOIN clientes cl ON cl.id=cc.cliente_id
        ORDER BY cl.nome, cl.pais, cc.nome, cc.id
    """).fetchall()


def invoice_commercial_contract_form_data(form, conn, current=None):
    cliente_id = form_record_id(
        form.get("cliente_id"), current["cliente_id"] if current else None
    )
    if not cliente_id or not conn.execute(
        "SELECT id FROM clientes WHERE id=?", (cliente_id,)
    ).fetchone():
        raise ValueError("Selecione um Cliente / Contraparte cadastrado.")
    nome = normalize_invoice_commercial_contract_name(
        form.get("nome"), required=True
    )
    current_id = current["id"] if current else None
    duplicate = conn.execute("""
        SELECT id
        FROM invoice_contratos_comerciais
        WHERE cliente_id=? AND nome=? AND id<>COALESCE(?, 0)
    """, (cliente_id, nome, current_id)).fetchone()
    if duplicate:
        raise ValueError("Já existe esse Contrato comercial para o Cliente selecionado.")
    return {"cliente_id": cliente_id, "nome": nome}

def cliente_id_for_due_form(conn, due=None, selected_id=None):
    """Seleciona o cliente centralizado usado pelo formulário de DU-E."""
    if selected_id not in (None, ""):
        return form_record_id(selected_id)
    if due and "cliente_id" in due.keys() and due["cliente_id"]:
        return due["cliente_id"]
    if due and due["cliente"]:
        cliente = conn.execute(
            "SELECT id FROM clientes WHERE nome=? ORDER BY id LIMIT 1",
            (due["cliente"],),
        ).fetchone()
        return cliente["id"] if cliente else None
    return None

def cliente_form_data(form, conn, current_id=None):
    nome = normalize_client_name_display(form.get("nome"))
    if not nome:
        raise ValueError("O nome do cliente é obrigatório.")
    pais = normalize_pais(form.get("pais"))
    query = "SELECT id, nome FROM clientes WHERE pais=?"
    params = [pais]
    if current_id is not None:
        query += " AND id<>?"
        params.append(current_id)
    existing_clients = conn.execute(query, params).fetchall()
    if any(normalize_client_name_key(client["nome"]) == normalize_client_name_key(nome)
           for client in existing_clients):
        raise ValueError("Já existe um cliente equivalente cadastrado para este país.")
    return {"nome": nome, "pais": pais}

def cliente_vinculos(conn, cliente_id):
    invoices = conn.execute("""
        SELECT id, numero_invoice, tipo_documento
        FROM invoices
        WHERE cliente_id=?
        ORDER BY numero_invoice, id
    """, (cliente_id,)).fetchall()
    contratos_comerciais = conn.execute("""
        SELECT id, nome
        FROM invoice_contratos_comerciais
        WHERE cliente_id=?
        ORDER BY nome, id
    """, (cliente_id,)).fetchall()
    contratos = conn.execute("""
        SELECT DISTINCT c.id, c.numero_contrato
        FROM contratos c
        LEFT JOIN invoice_contrato_cambio v ON v.contrato_id=c.id
        LEFT JOIN invoices i ON i.id=v.invoice_id
        LEFT JOIN fechamentos_cambio f ON f.contrato_id=c.id
        LEFT JOIN invoices fi ON fi.id=f.invoice_id
        LEFT JOIN fechamentos h ON h.contrato_id=c.id
        LEFT JOIN fechamentos_cambio hf ON hf.fechamento_id=h.id
        LEFT JOIN invoices hi ON hi.id=hf.invoice_id
        WHERE c.cliente_id=? OR i.cliente_id=? OR fi.cliente_id=?
           OR h.cliente_id=? OR hi.cliente_id=?
        ORDER BY c.numero_contrato, c.id
    """, (cliente_id, cliente_id, cliente_id, cliente_id, cliente_id)).fetchall()
    ndfs = conn.execute("""
        SELECT id, numero_operacao
        FROM ndfs
        WHERE cliente_id=?
        ORDER BY numero_operacao, id
    """, (cliente_id,)).fetchall()
    dues = conn.execute("""
        SELECT id, numero_due
        FROM dues
        WHERE cliente_id=?
        ORDER BY numero_due, id
    """, (cliente_id,)).fetchall()
    return {
        "invoices": invoices,
        "contratos_comerciais": contratos_comerciais,
        "contratos": contratos,
        "ndfs": ndfs,
        "dues": dues,
    }

def clientes_com_vinculos(conn, pagination=None):
    query = """
        SELECT id, nome, pais
        FROM clientes
        ORDER BY nome, pais, id
    """
    params = []
    if pagination:
        query += " LIMIT ? OFFSET ?"
        params.extend([pagination["per_page"], pagination["offset"]])
    clientes = conn.execute(query, params).fetchall()
    result = []
    for cliente in clientes:
        item = dict(cliente)
        item["vinculos"] = cliente_vinculos(conn, cliente["id"])
        item["invoice_mothers_count"] = invoice_mother_count(
            conn, "WHERE i.cliente_id=?", (cliente["id"],)
        )
        item["total_vinculos"] = sum(len(registros) for registros in item["vinculos"].values())
        result.append(item)
    return result

def contraparte_vinculos(conn, contraparte_id):
    """Retorna os vínculos que impedem a exclusão de uma contraparte.

    Algumas tabelas guardam a contraparte por chave estrangeira e contratos/NDFs
    antigos também podem conservar o nome do banco como texto. Ambos os formatos
    são considerados para que a exclusão nunca deixe referências órfãs na aplicação.
    """
    contraparte = conn.execute(
        "SELECT id, nome FROM contrapartes WHERE id=?", (contraparte_id,)
    ).fetchone()
    if not contraparte:
        return {}

    def fetch(sql, params=()):
        return [dict(row) for row in conn.execute(sql, params).fetchall()]

    vinculos = {
        "configuracoes": fetch(
            """
            SELECT cp.id,
                   COALESCE(NULLIF(e.apelido, ''), e.razao_social) AS descricao
            FROM configuracoes_padrao cp
            LEFT JOIN empresas e ON e.id=cp.empresa_id
            WHERE cp.banco_credito_id=?
               OR cp.banco_referenciado_id=?
               OR cp.banco_liquidacao_id=?
            ORDER BY cp.id
            """,
            (contraparte_id, contraparte_id, contraparte_id),
        ),
        "fechamentos": fetch(
            """
            SELECT id, 'Fechamento ' || id AS descricao
            FROM fechamentos
            WHERE banco_credito_id=? OR banco_liquidacao_id=?
            ORDER BY id
            """,
            (contraparte_id, contraparte_id),
        ),
        "invoices": fetch(
            """
            SELECT id, numero_invoice AS descricao
            FROM invoices
            WHERE banco_referenciado_id=?
            ORDER BY numero_invoice, id
            """,
            (contraparte_id,),
        ),
        "recebimentos": fetch(
            """
            SELECT id, 'Recebimento ' || id AS descricao
            FROM recebimentos_invoice
            WHERE banco_credito_id=?
            ORDER BY id
            """,
            (contraparte_id,),
        ),
        "ndfs": fetch(
            """
            SELECT id, numero_operacao AS descricao
            FROM ndfs
            WHERE contraparte_id=? OR contraparte=? COLLATE NOCASE
            ORDER BY numero_operacao, id
            """,
            (contraparte_id, contraparte["nome"]),
        ),
    }

    contratos = fetch(
        """
        SELECT id, numero_contrato, banco, banco_credito, banco_liquidacao
        FROM contratos
        WHERE banco_liquidacao_id=? OR banco_id=?
        ORDER BY numero_contrato, id
        """,
        (contraparte_id, contraparte_id),
    )
    contratos = [
        {"id": row["id"], "descricao": row["numero_contrato"]}
        for row in contratos
    ]
    contrato_ids = {row["id"] for row in contratos}
    nome_chave = contraparte["nome"].strip().casefold()
    for row in conn.execute(
        """
        SELECT id, numero_contrato, banco, banco_credito, banco_liquidacao
        FROM contratos
        WHERE banco IS NOT NULL OR banco_credito IS NOT NULL OR banco_liquidacao IS NOT NULL
        ORDER BY numero_contrato, id
        """
    ).fetchall():
        campos = (row["banco"], row["banco_credito"], row["banco_liquidacao"])
        tokens = {
            parte.strip().casefold()
            for campo in campos if campo
            for parte in str(campo).split(",")
            if parte.strip()
        }
        if row["id"] not in contrato_ids and nome_chave in tokens:
            contrato_ids.add(row["id"])
            contratos.append({"id": row["id"], "descricao": row["numero_contrato"]})
    contratos.sort(key=lambda row: (str(row["descricao"] or "").casefold(), row["id"]))
    vinculos["contratos"] = contratos
    return vinculos


def contrapartes_com_vinculos(conn, pagination=None):
    query = """
        SELECT id, nome, regra_conversao_brl
        FROM contrapartes
        ORDER BY nome, id
    """
    params = []
    if pagination:
        query += " LIMIT ? OFFSET ?"
        params.extend([pagination["per_page"], pagination["offset"]])
    contrapartes = conn.execute(query, params).fetchall()
    result = []
    for contraparte in contrapartes:
        item = dict(contraparte)
        item["vinculos"] = contraparte_vinculos(conn, contraparte["id"])
        item["invoice_mothers_count"] = invoice_mother_count(
            conn, "WHERE i.banco_referenciado_id=?", (contraparte["id"],)
        )
        item["total_vinculos"] = sum(
            len(registros) for registros in item["vinculos"].values()
        )
        result.append(item)
    return result


def contrapartes_for_form(conn):
    return conn.execute("""
        SELECT id, nome, regra_conversao_brl
        FROM contrapartes
        ORDER BY nome, id
    """).fetchall()

def configuracoes_padrao_for_empresa(conn, empresa_id):
    """Retorna os bancos padrão da empresa, sem aplicar qualquer fallback."""
    if empresa_id in (None, ""):
        return None
    try:
        empresa_id = int(empresa_id)
    except (TypeError, ValueError):
        return None
    return conn.execute("""
        SELECT empresa_id, banco_credito_id, banco_referenciado_id, banco_liquidacao_id,
               previsao_embarque_dias
        FROM configuracoes_padrao
        WHERE empresa_id=?
    """, (empresa_id,)).fetchone()

def configuracoes_padrao_por_empresa(conn):
    """Monta o mapa usado para preencher defaults ao trocar a empresa da Invoice."""
    rows = conn.execute("""
        SELECT empresa_id, banco_credito_id, banco_referenciado_id, banco_liquidacao_id,
               previsao_embarque_dias
        FROM configuracoes_padrao
    """).fetchall()
    return {row["empresa_id"]: row for row in rows}

def configuracoes_padrao_form_data(form, conn):
    try:
        empresa_id = int(form.get("empresa_id"))
    except (TypeError, ValueError):
        raise ValueError("Selecione uma empresa cadastrada.")
    if not conn.execute("SELECT id FROM empresas WHERE id=?", (empresa_id,)).fetchone():
        raise ValueError("A empresa selecionada não foi encontrada.")

    bancos = {}
    for field in ("banco_credito_id", "banco_referenciado_id", "banco_liquidacao_id"):
        banco = contraparte_da_selecao(conn, form.get(field))
        bancos[field] = banco["id"] if banco else None
    return {
        "empresa_id": empresa_id,
        **bancos,
        "previsao_embarque_dias": parse_previsao_embarque_dias(
            form.get("previsao_embarque_dias")
        ),
    }

def form_record_id(value, fallback=None):
    if value in (None, ""):
        return fallback
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize_produto_nome(value):
    """Normaliza o nome do produto sem perder acentos ou caracteres UTF-8."""
    nome = unicodedata.normalize("NFC", str(value or "").strip()).upper()
    nome = unicodedata.normalize("NFC", nome)
    if not nome:
        raise ValueError("O nome do produto é obrigatório.")
    return nome


def produto_form_data(form, conn, current=None):
    empresa_id = form_record_id(
        form.get("empresa_id"), current["empresa_id"] if current else None
    )
    if not empresa_id or not conn.execute(
        "SELECT id FROM empresas WHERE id=?", (empresa_id,)
    ).fetchone():
        raise ValueError("Selecione uma empresa cadastrada.")
    nome = normalize_produto_nome(form.get("nome"))
    if current and empresa_id != current["empresa_id"]:
        referencias = conn.execute(
            "SELECT COUNT(*) FROM producoes WHERE produto_id=?", (current["id"],)
        ).fetchone()[0]
        if referencias:
            raise ValueError(
                "Não é possível trocar a empresa de um produto já usado em produção."
            )
    return {"empresa_id": empresa_id, "nome": nome}


def produto_ativo_da_selecao(conn, raw_id, empresa_id):
    produto_id = form_record_id(raw_id)
    if not produto_id:
        raise ValueError("Selecione um produto cadastrado e ativo.")
    produto = conn.execute(
        """
        SELECT id, empresa_id, nome
        FROM produtos
        WHERE id=? AND empresa_id=? AND ativo=1
        """,
        (produto_id, empresa_id),
    ).fetchone()
    if not produto:
        raise ValueError(
            "O produto selecionado não foi encontrado ou está inativo para a empresa."
        )
    return produto


def produtos_ativos_for_form(conn):
    return conn.execute(
        """
        SELECT p.id, p.empresa_id, p.nome, e.razao_social, e.apelido
        FROM produtos p
        JOIN empresas e ON e.id=p.empresa_id
        WHERE p.ativo=1
        ORDER BY """ + empresa_order_sql("e") + ", p.nome, p.id"
    ).fetchall()


def normalize_unidade_nome(value):
    """Normaliza o nome da unidade sem perder acentos ou caracteres UTF-8."""
    nome = unicodedata.normalize("NFC", str(value or "").strip()).upper()
    nome = unicodedata.normalize("NFC", nome)
    if not nome:
        raise ValueError("O nome da unidade é obrigatório.")
    return nome


def unidade_form_data(form):
    return {"nome": normalize_unidade_nome(form.get("nome"))}


def unidade_ativa_da_selecao(conn, raw_id):
    unidade_id = form_record_id(raw_id)
    if not unidade_id:
        raise ValueError("Selecione uma unidade cadastrada e ativa.")
    unidade = conn.execute(
        "SELECT id, nome FROM unidades WHERE id=? AND ativo=1", (unidade_id,)
    ).fetchone()
    if not unidade:
        raise ValueError("A unidade selecionada não foi encontrada ou está inativa.")
    return unidade


def unidades_ativas_for_form(conn):
    return conn.execute(
        "SELECT id, nome FROM unidades WHERE ativo=1 ORDER BY nome, id"
    ).fetchall()

def cliente_da_selecao(conn, raw_id, current_id=None, required=False):
    if raw_id in (None, ""):
        if current_id:
            cliente = conn.execute("SELECT id, nome, pais FROM clientes WHERE id=?", (current_id,)).fetchone()
            if cliente:
                return cliente
        if required:
            raise ValueError("Selecione um cliente cadastrado em Configurações.")
        return None
    try:
        cliente_id = int(raw_id)
    except (TypeError, ValueError):
        raise ValueError("Selecione um cliente cadastrado.")
    cliente = conn.execute("SELECT id, nome, pais FROM clientes WHERE id=?", (cliente_id,)).fetchone()
    if not cliente:
        raise ValueError("O cliente selecionado não foi encontrado.")
    return cliente

def contraparte_da_selecao(conn, raw_id, current_id=None, required=False):
    if raw_id in (None, ""):
        if current_id:
            contraparte = conn.execute(
                "SELECT id, nome, regra_conversao_brl FROM contrapartes WHERE id=?",
                (current_id,),
            ).fetchone()
            if contraparte:
                return contraparte
        if required:
            raise ValueError("Selecione um Banco / Contraparte cadastrado em Configurações.")
        return None
    try:
        contraparte_id = int(raw_id)
    except (TypeError, ValueError):
        raise ValueError("Selecione um Banco / Contraparte cadastrado.")
    contraparte = conn.execute(
        "SELECT id, nome, regra_conversao_brl FROM contrapartes WHERE id=?",
        (contraparte_id,),
    ).fetchone()
    if not contraparte:
        raise ValueError("O Banco / Contraparte selecionado não foi encontrado.")
    return contraparte

def banco_do_contrato(conn, raw_id, current=None):
    current_id = current["banco_id"] if current and "banco_id" in current.keys() else None
    contraparte = contraparte_da_selecao(conn, raw_id, current_id=current_id)
    if contraparte:
        return contraparte["id"], contraparte["nome"]
    return current_id, (current["banco"] if current else None)

def banco_id_for_form(conn, contrato=None, selected_id=None):
    if selected_id not in (None, ""):
        return form_record_id(selected_id)
    if not contrato:
        return None
    if "banco_id" in contrato.keys() and contrato["banco_id"]:
        return contrato["banco_id"]
    if contrato["banco"]:
        registro = conn.execute(
            "SELECT id FROM contrapartes WHERE nome=? COLLATE NOCASE",
            (contrato["banco"],),
        ).fetchone()
        return registro["id"] if registro else None
    return None

def banco_ids_for_contrato_form(conn, contrato=None, credito_id=None, liquidacao_id=None):
    """Resolve os dois bancos para o formulário, mantendo contratos legados."""
    credito_id = banco_id_for_form(conn, contrato, credito_id)
    credito_nome = ((contrato["banco_credito"] if "banco_credito" in contrato.keys() else None) if contrato else None) or ((contrato["banco"] if contrato and "banco" in contrato.keys() else None) if contrato else None)
    liquidacao_nome = ((contrato["banco_liquidacao"] if "banco_liquidacao" in contrato.keys() else None) if contrato else None) or credito_nome
    if liquidacao_id in (None, "") and liquidacao_nome:
        row = conn.execute("SELECT id FROM contrapartes WHERE nome=? COLLATE NOCASE", (liquidacao_nome,)).fetchone()
        liquidacao_id = row["id"] if row else None
    return credito_id, liquidacao_id

def bancos_do_contrato(conn, form, current=None):
    """Obtém crédito/liquidação sem perder o banco legado nem uma escolha manual."""
    credito_raw = form.get("banco_credito_id")
    if credito_raw in (None, ""):
        credito_raw = form.get("banco_id")
    credito_id, credito = banco_do_contrato(conn, credito_raw, current=current)
    anterior_credito = ((current["banco_credito"] if "banco_credito" in current.keys() else None) or
                        (current["banco"] if current else None)) if current else None
    anterior_liquidacao = ((current["banco_liquidacao"] if "banco_liquidacao" in current.keys() else None) or
                           anterior_credito) if current else None
    liquidacao_raw = form.get("banco_liquidacao_id")
    if liquidacao_raw in (None, ""):
        liquidacao_id, liquidacao = credito_id, credito
    else:
        liquidacao_id, liquidacao = banco_do_contrato(conn, liquidacao_raw)
        if current and anterior_liquidacao == anterior_credito and liquidacao == anterior_credito and credito != anterior_credito:
            liquidacao_id, liquidacao = credito_id, credito
    return credito_id, credito, liquidacao_id, liquidacao

def cliente_do_contrato(conn, raw_id, current=None, legacy_name=None):
    current_id = current["cliente_id"] if current and "cliente_id" in current.keys() else None
    cliente = cliente_da_selecao(conn, raw_id, current_id=current_id)
    if cliente:
        return cliente["id"], cliente["nome"]
    if legacy_name is not None:
        return current_id, (legacy_name or "").strip() or None
    return current_id, (current["cliente"] if current else None)

def cliente_id_for_form(contrato=None, selected_id=None):
    if selected_id not in (None, ""):
        return form_record_id(selected_id)
    if contrato and "cliente_id" in contrato.keys() and contrato["cliente_id"]:
        return contrato["cliente_id"]
    return None

def decimal_value(value):
    """Converte valores monetários para Decimal sem perder a regra de tolerância."""
    if value is None or str(value).strip() in {"", "nan", "NaT"}:
        return Decimal("0")
    return Decimal(str(value))

def monetary_float(value):
    """Serializa valores monetarios com duas casas, sem expor ruido de float."""
    return float(decimal_value(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))

def normalize_balance(balance):
    balance = decimal_value(balance)
    return Decimal("0") if abs(balance) <= SALDO_TOLERANCE else balance

def invoice_receipt_balance(valor_invoice, total_recebido, total_baixado=0):
    """Retorna o saldo de recebimento, abatendo baixas manuais sem torná-las recebimento."""
    return normalize_balance(
        decimal_value(valor_invoice)
        - decimal_value(total_recebido)
        - decimal_value(total_baixado)
    )

def status_from_balance(balance, amortized=0):
    """Calcula o status pelo saldo restante e pelo valor já amortizado/vinculado."""
    saldo = normalize_balance(balance)
    if saldo <= 0:
        return STATUS_CONCLUIDO
    return STATUS_PARCIAL if normalize_balance(amortized) > 0 else STATUS_PENDENTE

@app.template_filter("status_class")
def status_class(status):
    if status == STATUS_PARCIAL:
        return "status-parcial"
    return "status-pendente" if status == STATUS_PENDENTE else "status-concluido"

def movement_effect_sql(alias="m"):
    return f"CASE WHEN {alias}.tipo IN ('UTILIZACAO','VINCULACAO') THEN {alias}.valor ELSE -{alias}.valor END"

def due_effect(conn, due_id):
    return conn.execute(f"""SELECT COALESCE(SUM({movement_effect_sql()}),0)
                            FROM due_movimentacoes m WHERE m.due_id=?""", (due_id,)).fetchone()[0]


def due_deletion_blockers(conn, due_id):
    """Retorna os relacionamentos que impedem a exclusao segura de uma DUE."""
    blockers = []

    movements = conn.execute(
        """
        SELECT COUNT(*) AS total,
               GROUP_CONCAT(DISTINCT tipo) AS tipos
        FROM due_movimentacoes
        WHERE due_id=?
        """,
        (due_id,),
    ).fetchone()
    if movements["total"]:
        types = movements["tipos"] or "movimentacoes"
        blockers.append(
            f"{movements['total']} movimentacao(oes) registrada(s) ({types})"
        )

    contracts = conn.execute(
        """
        SELECT COUNT(*) AS total,
               GROUP_CONCAT(DISTINCT c.numero_contrato) AS numeros
        FROM due_contratos v
        LEFT JOIN contratos c ON c.id=v.contrato_id
        WHERE v.due_id=?
        """,
        (due_id,),
    ).fetchone()
    if contracts["total"]:
        numbers = contracts["numeros"] or ""
        suffix = f": {numbers}" if numbers else ""
        blockers.append(
            f"{contracts['total']} vinculo(s) com Contrato(s) Cambio{suffix}"
        )

    invoices = conn.execute(
        """
        SELECT COUNT(*) AS total,
               GROUP_CONCAT(DISTINCT i.numero_invoice) AS numeros
        FROM due_invoice di
        LEFT JOIN invoices i ON i.id=di.invoice_id
        WHERE di.due_id=?
        """,
        (due_id,),
    ).fetchone()
    if invoices["total"]:
        numbers = invoices["numeros"] or ""
        suffix = f": {numbers}" if numbers else ""
        blockers.append(
            f"{invoices['total']} vinculo(s) com Invoice(s){suffix}"
        )

    financing = conn.execute(
        """
        SELECT COUNT(*) AS total,
               GROUP_CONCAT(DISTINCT o.numero_operacao) AS numeros
        FROM operacoes_financeiras_dues od
        LEFT JOIN operacoes_financeiras o
          ON o.id=od.operacao_financeira_id
        WHERE od.due_id=?
        """,
        (due_id,),
    ).fetchone()
    if financing["total"]:
        numbers = financing["numeros"] or ""
        suffix = f": {numbers}" if numbers else ""
        blockers.append(
            f"{financing['total']} vinculo(s) com Operacao(oes) Financeira(s){suffix}"
        )

    return blockers


def due_deletion_label(due):
    return f"DU-E {due['numero_due']}"


def delete_due_if_unlinked(conn, due_id):
    """Exclui uma DUE somente quando ela nao possui relacionamentos."""
    due = conn.execute(
        "SELECT id, numero_due FROM dues WHERE id=?",
        (due_id,),
    ).fetchone()
    if not due:
        raise ValueError("DU-E nao encontrada.")

    blockers = due_deletion_blockers(conn, due_id)
    if blockers:
        return {"deleted": False, "due": due, "blockers": blockers}

    cursor = conn.execute("DELETE FROM dues WHERE id=?", (due_id,))
    if cursor.rowcount != 1:
        raise sqlite3.DatabaseError("A DU-E nao foi excluida.")
    return {"deleted": True, "due": due, "blockers": []}


def due_deletion_blocked_message(result):
    return (
        f"{due_deletion_label(result['due'])} nao excluida: "
        f"{'; '.join(result['blockers'])}. Remova os relacionamentos antes de tentar excluir."
    )


def due_balance(valor_original, utilizado):
    return normalize_balance(decimal_value(valor_original) - decimal_value(utilizado))

def contract_balance(valor_moeda, vinculado):
    return normalize_balance(decimal_value(valor_moeda) - decimal_value(vinculado))

def contract_financing_link_sql(alias="c"):
    """Retorna a soma dos vínculos do contrato com Operações Financeiras."""
    return f"""
        COALESCE((
            SELECT SUM(ofc.valor_vinculado)
              FROM operacoes_financeiras_contratos ofc
             WHERE ofc.contrato_id={alias}.id
        ), 0)
    """

def contract_due_link_sql(alias="c"):
    """Retorna somente o consumo físico do contrato por vínculos de DUE."""
    return f"""
        COALESCE((
            SELECT SUM(mv.valor)
              FROM due_movimentacoes mv
             WHERE mv.contrato_id={alias}.id
               AND mv.tipo='VINCULACAO'
        ), 0)
    """

def contract_total_sql(alias="c"):
    """Retorna o valor consolidado de alocações legadas e fechamentos vinculados."""
    return f"""
        CASE WHEN EXISTS (
            SELECT 1 FROM invoice_contrato_cambio v WHERE v.contrato_id={alias}.id
            UNION ALL
            SELECT 1 FROM fechamentos_cambio f
            WHERE f.contrato_id={alias}.id AND f.fechamento_id IS NULL
            UNION ALL
            SELECT 1 FROM fechamentos f WHERE f.contrato_id={alias}.id
        ) THEN
            COALESCE((SELECT SUM(v.valor_alocado) FROM invoice_contrato_cambio v
                      WHERE v.contrato_id={alias}.id), 0)
            + COALESCE((SELECT SUM(f.valor_moeda) FROM fechamentos_cambio f
                        WHERE f.contrato_id={alias}.id AND f.fechamento_id IS NULL), 0)
            + COALESCE((SELECT SUM(i.valor_moeda)
                        FROM fechamentos_cambio i
                        JOIN fechamentos h ON h.id=i.fechamento_id
                        WHERE h.contrato_id={alias}.id), 0)
        ELSE {alias}.valor_moeda END
    """

def ensure_non_negative_balance(balance, message):
    if decimal_value(balance) < -SALDO_TOLERANCE:
        raise ValueError(message)

def update_due_status(conn, due_id):
    row = conn.execute(f"""
        SELECT d.valor_original,
               COALESCE(SUM({movement_effect_sql()}), 0) AS utilizado
        FROM dues d
        LEFT JOIN due_movimentacoes m ON m.due_id=d.id
        WHERE d.id=?
        GROUP BY d.id
    """, (due_id,)).fetchone()
    if not row:
        return None
    saldo = due_balance(row["valor_original"], row["utilizado"])
    status = status_from_balance(saldo, row["utilizado"])
    conn.execute("UPDATE dues SET status=? WHERE id=?", (status, due_id))
    return status

def update_contract_status(conn, contrato_id):
    row = conn.execute(f"""
        SELECT c.valor_moeda, c.saldo_zerado_manual,
               COALESCE(NULLIF(TRIM(c.categoria_cambio), ''),
                        (SELECT h.categoria_cambio FROM fechamentos h
                         WHERE h.contrato_id=c.id ORDER BY h.id DESC LIMIT 1),
                        'Câmbio Exportação') AS categoria_cambio,
               {contract_total_sql("c")} AS valor_moeda_consolidado,
               {contract_due_link_sql("c")} AS vinculado_due,
               COALESCE(SUM(CASE WHEN m.tipo='VINCULACAO' THEN m.valor ELSE 0 END), 0)
               + {contract_financing_link_sql("c")} AS vinculado
        FROM contratos c
        LEFT JOIN due_movimentacoes m ON m.contrato_id=c.id
        WHERE c.id=?
        GROUP BY c.id
    """, (contrato_id,)).fetchone()
    if not row:
        return None
    total = decimal_value(row["valor_moeda_consolidado"])
    vinculado_due = decimal_value(row["vinculado_due"])
    categoria = normalize_cambio_category(row["categoria_cambio"], required=False)
    financeiro = categoria == CATEGORIA_CAMBIO_FINANCEIRO
    saldo = (
        Decimal("0")
        if row["saldo_zerado_manual"] or financeiro
        else contract_balance(total, vinculado_due)
    )
    status = (
        STATUS_CONCLUIDO
        if row["saldo_zerado_manual"] or financeiro
        else status_from_balance(saldo, vinculado_due)
    )
    conn.execute("UPDATE contratos SET status=? WHERE id=?", (status, contrato_id))
    return status

def recalculate_statuses(conn, due_ids=None, contrato_ids=None):
    if due_ids is None:
        due_ids = [row[0] for row in conn.execute("SELECT id FROM dues")]
    if contrato_ids is None:
        contrato_ids = [row[0] for row in conn.execute("SELECT id FROM contratos")]
    for due_id in set(due_ids):
        update_due_status(conn, due_id)
    for contrato_id in set(contrato_ids):
        update_contract_status(conn, contrato_id)

def decorate_due(row):
    data = dict(row)
    data["valor_original"] = decimal_value(data.get("valor_original"))
    data["utilizado"] = decimal_value(data.get("utilizado"))
    data["saldo"] = due_balance(data.get("valor_original"), data["utilizado"])
    data["status"] = status_from_balance(data["saldo"], data["utilizado"])
    return data

def decorate_contract(row):
    data = dict(row)
    status_vinculado = decimal_value(
        data.pop("vinculado_due", data.get("vinculado"))
    )
    if data.get("valor_moeda_consolidado") is not None:
        data["valor_moeda"] = data["valor_moeda_consolidado"]
    data["valor_moeda"] = decimal_value(data.get("valor_moeda"))
    data["vinculado"] = decimal_value(data.get("vinculado"))
    data["saldo_zerado_manual"] = bool(data.get("saldo_zerado_manual"))
    data["categoria_cambio"] = normalize_cambio_category(
        data.get("categoria_cambio"), required=False
    )
    financeiro = data["categoria_cambio"] == CATEGORIA_CAMBIO_FINANCEIRO
    data["saldo"] = (
        Decimal("0")
        if data["saldo_zerado_manual"] or financeiro
        else contract_balance(data.get("valor_moeda"), status_vinculado)
    )
    data["status"] = (
        STATUS_CONCLUIDO
        if data["saldo_zerado_manual"] or financeiro
        else status_from_balance(
            contract_balance(data.get("valor_moeda"), status_vinculado),
            status_vinculado,
        )
    )
    return data

@app.template_filter("ndf_status_class")
def ndf_status_class(status):
    return {
        NDF_STATUS_ATIVA: "status-ndf-ativa",
        NDF_STATUS_VENCIDA: "status-ndf-vencida",
        NDF_STATUS_LIQUIDADA: "status-ndf-liquidada",
        NDF_STATUS_CANCELADA: "status-ndf-cancelada",
    }.get(status, "status-ndf-cancelada")

def ndf_display_status(status, data_vencimento):
    if status == NDF_STATUS_ATIVA and data_vencimento and data_vencimento < date.today().isoformat():
        return NDF_STATUS_VENCIDA
    return status

def decorate_ndf(row):
    data = dict(row)
    data["valor_contratado"] = decimal_value(data.get("valor_contratado"))
    data["taxa_contratada"] = decimal_value(data.get("taxa_contratada"))
    data["status_exibicao"] = ndf_display_status(data.get("status"), data.get("data_vencimento"))
    return data

def parse_ndf_form(form, conn, current=None):
    numero_operacao = (form.get("numero_operacao") or "").strip()
    if not numero_operacao:
        raise ValueError("O número/ID da operação é obrigatório.")

    cnpj = cnpj_da_empresa(conn, form.get("empresa_id"), current["cnpj"] if current else None)
    empresa_id = form_record_id(form.get("empresa_id"), empresa_id_por_cnpj(conn, cnpj))
    current_cliente_id = current["cliente_id"] if current and "cliente_id" in current.keys() else None
    current_contraparte_id = current["contraparte_id"] if current and "contraparte_id" in current.keys() else None
    cliente = cliente_da_selecao(
        conn, form.get("cliente_id"), current_id=current_cliente_id, required=current is None
    )
    contraparte_registro = contraparte_da_selecao(
        conn, form.get("contraparte_id"), current_id=current_contraparte_id, required=current is None
    )
    contraparte = contraparte_registro["nome"] if contraparte_registro else (current["contraparte"] if current else "")
    if not contraparte:
        raise ValueError("A contraparte é obrigatória.")

    tipo = (form.get("tipo") or "").strip().upper()
    if tipo not in NDF_TIPOS:
        raise ValueError("Selecione um tipo válido: Banco ou Trading.")

    moeda = (form.get("moeda") or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", moeda):
        raise ValueError("A moeda deve conter exatamente 3 letras.")

    valor_bruto = form.get("valor_contratado")
    if not str(valor_bruto or "").strip():
        raise ValueError("O valor contratado é obrigatório.")
    valor_contratado = parse_number(valor_bruto)
    ensure_non_negative_balance(valor_contratado, "O valor contratado não pode ser negativo.")

    taxa_bruta = form.get("taxa_contratada")
    if not str(taxa_bruta or "").strip():
        raise ValueError("A taxa contratada é obrigatória.")
    taxa_contratada = parse_number(taxa_bruta)
    ensure_non_negative_balance(taxa_contratada, "A taxa contratada não pode ser negativa.")

    data_contratacao = parse_date(form.get("data_contratacao"))
    data_vencimento = parse_date(form.get("data_vencimento"))
    if not data_contratacao or not data_vencimento:
        raise ValueError("As datas de contratação e vencimento são obrigatórias.")
    if data_vencimento < data_contratacao:
        raise ValueError("A data de vencimento não pode ser anterior à data de contratação.")
    competencia_id = competencia_da_operacao(
        conn, form.get("competencia_id"), empresa_id, data_contratacao,
        current["competencia_id"] if current and "competencia_id" in current.keys() else None,
    )

    posicao = (form.get("posicao") or "").strip().upper()
    if posicao not in NDF_POSICOES:
        raise ValueError("Selecione uma posição válida: Compra ou Venda.")

    status = (form.get("status") or "").strip().upper()
    if status not in NDF_STATUSES:
        raise ValueError("Selecione um status válido.")

    return {
        "numero_operacao": numero_operacao,
        "cnpj": cnpj,
        "competencia_id": competencia_id,
        "cliente_id": cliente["id"] if cliente else None,
        "contraparte_id": contraparte_registro["id"] if contraparte_registro else None,
        "contraparte": contraparte,
        "tipo": tipo,
        "moeda": moeda,
        "valor_contratado": valor_contratado,
        "taxa_contratada": taxa_contratada,
        "data_contratacao": data_contratacao,
        "data_vencimento": data_vencimento,
        "posicao": posicao,
        "finalidade": (form.get("finalidade") or "").strip() or None,
        "observacao": (form.get("observacao") or "").strip() or None,
        "status": status,
    }

def parse_ptax_period(form):
    moeda = (form.get("moeda") or "").strip().upper()
    if moeda not in PTAX_MOEDAS:
        raise ValueError("Selecione uma moeda válida: USD ou EUR.")

    data_inicial = parse_date(form.get("data_inicial"))
    data_final = parse_date(form.get("data_final"))
    if not data_inicial or not data_final:
        raise ValueError("As datas inicial e final são obrigatórias.")
    if data_inicial > data_final:
        raise ValueError("A data inicial não pode ser posterior à data final.")
    return moeda, data_inicial, data_final

def ptax_api_url(moeda, data_inicial, data_final):
    parametros = urlencode({
        "@moeda": f"'{moeda}'",
        "@dataInicial": f"'{datetime.strptime(data_inicial, '%Y-%m-%d').strftime('%m-%d-%Y')}'",
        "@dataFinalCotacao": f"'{datetime.strptime(data_final, '%Y-%m-%d').strftime('%m-%d-%Y')}'",
        "$format": "json",
    })
    return (
        f"{PTAX_API_URL}(moeda=@moeda,dataInicial=@dataInicial,"
        f"dataFinalCotacao=@dataFinalCotacao)?{parametros}"
    )

def ptax_rate_value(value):
    if value is None or str(value).strip() in {"", "nan", "NaT", "None"}:
        return None
    try:
        rate_value = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not rate_value.is_finite() or rate_value <= 0:
        return None
    return float(rate_value)

def parse_ptax_rate(value, label):
    if not str(value or "").strip():
        raise ValueError(f"A {label} é obrigatória.")
    rate_value = ptax_rate_value(parse_number(value))
    if rate_value is None:
        raise ValueError(f"A {label} retornada é inválida.")
    return rate_value

def consultar_ptax_api(moeda, data_inicial, data_final):
    url = ptax_api_url(moeda, data_inicial, data_final)
    requisicao = Request(url, headers={
        "Accept": "application/json",
        "User-Agent": "DUE-Control PTAX",
    })
    try:
        with urlopen(requisicao, timeout=PTAX_API_TIMEOUT) as resposta:
            payload = json.loads(resposta.read().decode("utf-8"))
    except HTTPError as exc:
        raise ValueError(f"O Banco Central respondeu com erro HTTP {exc.code}.")
    except (URLError, TimeoutError, OSError):
        raise ValueError("Não foi possível acessar a API PTAX do Banco Central.")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise ValueError("A API PTAX retornou uma resposta inválida.")

    registros_api = payload.get("value") if isinstance(payload, dict) else None
    if not isinstance(registros_api, list):
        raise ValueError("A API PTAX retornou um formato de dados inválido.")

    fechamentos = {}
    for registro in registros_api:
        if not isinstance(registro, dict):
            continue
        tipo_boletim = str(registro.get("tipoBoletim") or "").strip().casefold()
        if tipo_boletim != "fechamento":
            continue
        data_hora = str(registro.get("dataHoraCotacao") or "").strip()
        if not data_hora:
            continue
        data_cotacao = data_hora[:10]
        try:
            data_cotacao = parse_date(data_cotacao)
        except ValueError:
            continue
        ptax_compra = ptax_rate_value(registro.get("cotacaoCompra"))
        ptax_venda = ptax_rate_value(registro.get("cotacaoVenda"))
        if ptax_compra is None or ptax_venda is None:
            continue
        candidato = {
            "data_cotacao": data_cotacao,
            "moeda": moeda,
            "ptax_compra": ptax_compra,
            "ptax_venda": ptax_venda,
            "_data_hora": data_hora,
        }
        anterior = fechamentos.get(data_cotacao)
        if anterior is None or candidato["_data_hora"] > anterior["_data_hora"]:
            fechamentos[data_cotacao] = candidato

    resultado = []
    for registro in sorted(fechamentos.values(), key=lambda item: item["data_cotacao"], reverse=True):
        registro.pop("_data_hora", None)
        resultado.append(registro)
    return resultado

def parse_ptax_importacao(form):
    datas = form.getlist("cotacao_data")
    moedas = form.getlist("cotacao_moeda")
    compras = form.getlist("cotacao_compra")
    vendas = form.getlist("cotacao_venda")
    tamanhos = {len(datas), len(moedas), len(compras), len(vendas)}
    if len(tamanhos) != 1 or not datas:
        raise ValueError("A prévia de PTAX está incompleta e não pode ser importada.")

    registros = []
    for data, moeda, compra, venda in zip(datas, moedas, compras, vendas):
        moeda = (moeda or "").strip().upper()
        if moeda not in PTAX_MOEDAS:
            raise ValueError("A prévia contém uma moeda inválida.")
        data = parse_date(data)
        if not data:
            raise ValueError("A prévia contém uma data inválida.")
        registros.append({
            "data_cotacao": data,
            "moeda": moeda,
            "ptax_compra": parse_ptax_rate(compra, "PTAX Compra"),
            "ptax_venda": parse_ptax_rate(venda, "PTAX Venda"),
        })
    return registros

def render_ptax_page(previsao=None, consulta=None):
    consulta = consulta or {}
    form_values = {
        "moeda": consulta.get("moeda") or "USD",
        "data_inicial": consulta.get("data_inicial") or "",
        "data_final": consulta.get("data_final") or "",
    }
    conn = db()
    sort_fields = {
        "data_cotacao": ("data_cotacao", "date"),
        "moeda": ("moeda", "text"),
        "ptax_compra": ("ptax_compra", "number"),
        "ptax_venda": ("ptax_venda", "number"),
    }
    sort, direction, sort_links = build_sorting(
        request.args, sort_fields,
        sort_param="historico_sort", direction_param="historico_direction",
        page_param="page", default_sort=None, default_direction="DESC",
    )
    historico_total = conn.execute("SELECT COUNT(*) FROM ptax_cotacoes").fetchone()[0]
    historico_pagination = build_pagination(request.args, historico_total, endpoint="ptax")
    order_sql = (
        f"{sort_sql_term(sort_fields[sort][0], direction, sort_fields[sort][1])}, id {direction}"
        if sort else "data_cotacao DESC, moeda ASC, id DESC"
    )
    historico = conn.execute("""
        SELECT id, data_cotacao, moeda, ptax_compra, ptax_venda
        FROM ptax_cotacoes
        ORDER BY """ + order_sql + """
        LIMIT ? OFFSET ?
    """, (historico_pagination["per_page"], historico_pagination["offset"])).fetchall()
    conn.close()
    return render_template("ptax.html", moedas=PTAX_MOEDAS, consulta=form_values,
                           previsao=previsao, historico=historico,
                           historico_pagination=historico_pagination,
                           historico_sort=sort, historico_direction=direction,
                           historico_sort_links=sort_links)

def contract_summary(conn, contrato_id):
    row = conn.execute(f"""
        SELECT c.id, c.numero_contrato, c.cnpj, c.moeda, c.valor_moeda, c.status,
               COALESCE(NULLIF(TRIM(c.categoria_cambio), ''),
                        (SELECT h.categoria_cambio FROM fechamentos h
                         WHERE h.contrato_id=c.id ORDER BY h.id DESC LIMIT 1),
                        'Câmbio Exportação') AS categoria_cambio,
               {contract_total_sql("c")} AS valor_moeda_consolidado,
               {contract_due_link_sql("c")} AS vinculado_due,
               c.saldo_zerado_manual,
               COALESCE(SUM(CASE WHEN m.tipo='VINCULACAO' THEN m.valor ELSE 0 END),0)
               + {contract_financing_link_sql("c")} AS vinculado
        FROM contratos c
        LEFT JOIN due_movimentacoes m ON m.contrato_id=c.id
        WHERE c.id=?
        GROUP BY c.id
    """, (contrato_id,)).fetchone()
    if not row:
        return None
    data = decorate_contract(row)
    return data

init_db()


GLOBAL_CONTEXT_ENDPOINTS = frozenset({
    "index",
    "lista_invoices",
    "gestao_fechamentos_invoices",
    "lista_contratos",
    "analise_saldos_contratos",
    "analise_vinculos_contratos",
    "consulta_dues",
    "lista_producoes",
    "novo_producao",
    "editar_producao",
    "lista_contratos_comerciais",
    "novo_contrato_comercial",
    "editar_contrato_comercial",
    "detalhe_contrato_comercial",
    "novo_item_contrato_comercial",
    "editar_item_contrato_comercial",
    "lista_fixacoes",
    "nova_fixacao",
    "editar_fixacao",
})
GLOBAL_CONTEXT_EMPRESA_KEY = "global_context_empresa_id"
GLOBAL_CONTEXT_COMPETENCIA_KEY = "global_context_competencia"
GLOBAL_CONTEXT_PARTY_KEY = "global_context_cliente_contraparte"


def _global_normalized_cnpj_sql(expression):
    return (
        "REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(" + expression
        + ",'') ,'.',''),'/',''),'-',''),' ','')"
    )


def global_context_period_key(data_inicial, data_final):
    return f"{data_inicial}|{data_final}"


def global_context_options(conn):
    empresas = conn.execute(
        "SELECT id, razao_social, apelido, cnpj, prioridade FROM empresas ORDER BY "
        + empresa_order_sql()
    ).fetchall()
    periodos = {}
    for row in conn.execute("""
        SELECT data_inicial, data_final, descricao
        FROM competencias
        ORDER BY data_inicial DESC, data_final DESC, descricao, id
    """).fetchall():
        key = global_context_period_key(row["data_inicial"], row["data_final"])
        item = periodos.setdefault(key, {
            "key": key,
            "data_inicial": row["data_inicial"],
            "data_final": row["data_final"],
            "descricoes": [],
        })
        descricao = (row["descricao"] or "").strip()
        if descricao and descricao not in item["descricoes"]:
            item["descricoes"].append(descricao)

    competencia_options = []
    for item in periodos.values():
        descricao = " / ".join(item["descricoes"]) or "Período sem descrição"
        item["descricao"] = descricao
        item["label"] = (
            f"{descricao} ({date_br(item['data_inicial'])} a "
            f"{date_br(item['data_final'])})"
        )
        competencia_options.append(item)

    return empresas, competencia_options


def global_context_party_options(conn):
    """Retorna somente clientes/contrapartes cadastrados e com vínculos válidos."""
    options = []
    for cliente in conn.execute(
        "SELECT id, nome, pais FROM clientes ORDER BY nome, pais, id"
    ).fetchall():
        vinculos = cliente_vinculos(conn, cliente["id"])
        if not any(vinculos.values()):
            continue
        options.append({
            "key": f"cliente:{cliente['id']}",
            "tipo": "cliente",
            "id": cliente["id"],
            "label": f"Cliente — {cliente['nome']} ({cliente['pais']})",
        })

    for contraparte in conn.execute(
        "SELECT id, nome FROM contrapartes ORDER BY nome, id"
    ).fetchall():
        vinculos = contraparte_vinculos(conn, contraparte["id"])
        if not any(vinculos.values()):
            continue
        options.append({
            "key": f"contraparte:{contraparte['id']}",
            "tipo": "contraparte",
            "id": contraparte["id"],
            "label": f"Contraparte — {contraparte['nome']}",
        })

    return sorted(options, key=lambda item: (item["label"].casefold(), item["key"]))


def _global_context_party_selection(raw_value, options):
    """Resolve a seleção somente entre as opções carregadas da base oficial."""
    selected = next((item for item in options if item["key"] == raw_value), None)
    if not selected:
        return None
    return selected


def _global_context_from_session(conn=None):
    owns_connection = conn is None
    conn = conn or db()
    try:
        empresas, competencias = global_context_options(conn)
        partes = global_context_party_options(conn)
        empresa_ids = {int(row["id"]) for row in empresas}
        empresa_id = session.get(GLOBAL_CONTEXT_EMPRESA_KEY)
        try:
            empresa_id = int(empresa_id) if empresa_id not in (None, "") else None
        except (TypeError, ValueError):
            empresa_id = None
        if empresa_id not in empresa_ids:
            empresa_id = None
            session.pop(GLOBAL_CONTEXT_EMPRESA_KEY, None)

        competencia_key = session.get(GLOBAL_CONTEXT_COMPETENCIA_KEY)
        competencia = next(
            (item for item in competencias if item["key"] == competencia_key),
            None,
        )
        if competencia is None:
            competencia_key = None
            session.pop(GLOBAL_CONTEXT_COMPETENCIA_KEY, None)

        party_key = session.get(GLOBAL_CONTEXT_PARTY_KEY)
        party = _global_context_party_selection(party_key, partes)
        if party is None:
            party_key = None
            session.pop(GLOBAL_CONTEXT_PARTY_KEY, None)

        return {
            "empresa_id": empresa_id,
            "competencia_key": competencia_key,
            "competencia": competencia,
            "party_key": party_key,
            "party_type": party["tipo"] if party else None,
            "party_id": party["id"] if party else None,
            "competencia_data_inicial": competencia["data_inicial"] if competencia else None,
            "competencia_data_final": competencia["data_final"] if competencia else None,
            "empresas": empresas,
            "competencias": competencias,
            "partes": partes,
        }
    finally:
        if owns_connection:
            conn.close()


@app.before_request
def carregar_contexto_global():
    g.global_context = _global_context_from_session()
    g.global_context_enabled = request.endpoint in GLOBAL_CONTEXT_ENDPOINTS


@app.context_processor
def injetar_contexto_global():
    contexto = getattr(g, "global_context", None) or {
        "empresa_id": None, "competencia_key": None,
        "competencia": None, "empresas": [], "competencias": [], "partes": [],
    }
    return {
        "global_context": contexto,
        "global_context_enabled": getattr(g, "global_context_enabled", False),
        "global_context_empresas": contexto.get("empresas", []),
        "global_context_competencias": contexto.get("competencias", []),
        "global_context_partes": contexto.get("partes", []),
    }


def _global_context_contract_link_invoice_sql(contract_alias, invoice_alias):
    return f"""
        (
            EXISTS (
                SELECT 1 FROM invoice_contrato_cambio gl_ic
                WHERE gl_ic.contrato_id={contract_alias}.id
                  AND gl_ic.invoice_id={invoice_alias}.id
            )
            OR EXISTS (
                SELECT 1 FROM fechamentos_cambio gl_fc
                WHERE gl_fc.contrato_id={contract_alias}.id
                  AND gl_fc.invoice_id={invoice_alias}.id
            )
            OR EXISTS (
                SELECT 1
                FROM fechamentos_cambio gl_fh_fc
                JOIN fechamentos gl_fh ON gl_fh.id=gl_fh_fc.fechamento_id
                WHERE gl_fh.contrato_id={contract_alias}.id
                  AND gl_fh_fc.invoice_id={invoice_alias}.id
            )
        )
    """


def _global_context_contract_link_due_sql(contract_alias, due_alias):
    return f"""
        (
            EXISTS (
                SELECT 1 FROM due_contratos gl_dc
                WHERE gl_dc.contrato_id={contract_alias}.id
                  AND gl_dc.due_id={due_alias}.id
            )
            OR EXISTS (
                SELECT 1 FROM due_movimentacoes gl_dm
                WHERE gl_dm.contrato_id={contract_alias}.id
                  AND gl_dm.due_id={due_alias}.id
            )
        )
    """


def _global_context_contract_company_sql(context, alias="c"):
    empresa_id = context.get("empresa_id") if context else None
    if not empresa_id:
        return None, []
    direct = (
        "EXISTS (SELECT 1 FROM empresas gl_e "
        f"WHERE gl_e.id=? AND {_global_normalized_cnpj_sql(alias + '.cnpj')}="
        f"{_global_normalized_cnpj_sql('gl_e.cnpj')})"
    )
    linked_invoice = (
        "EXISTS (SELECT 1 FROM invoices gl_i "
        f"WHERE gl_i.empresa_id=? AND {_global_context_contract_link_invoice_sql(alias, 'gl_i')})"
    )
    linked_due = (
        "EXISTS (SELECT 1 FROM dues gl_d "
        f"WHERE {_global_context_contract_link_due_sql(alias, 'gl_d')} "
        "AND EXISTS (SELECT 1 FROM empresas gl_de WHERE gl_de.id=? "
        f"AND {_global_normalized_cnpj_sql('gl_d.cnpj')}="
        f"{_global_normalized_cnpj_sql('gl_de.cnpj')}))"
    )
    return f"({direct} OR {linked_invoice} OR {linked_due})", [empresa_id, empresa_id, empresa_id]


def _global_context_contract_period_sql(context, alias="c"):
    inicio = context.get("competencia_data_inicial") if context else None
    fim = context.get("competencia_data_final") if context else None
    if not inicio or not fim:
        return None, []
    direct = (
        "EXISTS (SELECT 1 FROM competencias gl_c "
        f"WHERE gl_c.id={alias}.competencia_id AND gl_c.data_inicial=? "
        "AND gl_c.data_final=?)"
    )
    linked_invoice = (
        "EXISTS (SELECT 1 FROM invoices gl_i "
        "JOIN competencias gl_ic ON gl_ic.id=gl_i.competencia_id "
        f"WHERE gl_ic.data_inicial=? AND gl_ic.data_final=? AND "
        f"{_global_context_contract_link_invoice_sql(alias, 'gl_i')})"
    )
    linked_due = (
        "EXISTS (SELECT 1 FROM dues gl_d "
        "JOIN competencias gl_dc ON gl_dc.id=gl_d.competencia_id "
        f"WHERE gl_dc.data_inicial=? AND gl_dc.data_final=? AND "
        f"{_global_context_contract_link_due_sql(alias, 'gl_d')})"
    )
    return f"({direct} OR {linked_invoice} OR {linked_due})", [inicio, fim, inicio, fim, inicio, fim]


def _global_context_counterparty_record_sql(alias, counterpart_alias="gl_cp"):
    """Relaciona um contrato legado ou atual à contraparte oficial selecionada."""
    text_fields = " OR ".join(
        "(',' || REPLACE(LOWER(COALESCE(" + f"{alias}.{field}" + ",'')), ' ', '') || ',') "
        "LIKE '%,' || REPLACE(LOWER(" + counterpart_alias + ".nome), ' ', '') || ',%'"
        for field in ("banco", "banco_credito", "banco_liquidacao")
    )
    return f"({alias}.banco_id={counterpart_alias}.id " \
           f"OR {alias}.banco_liquidacao_id={counterpart_alias}.id " \
           f"OR {text_fields})"


def _global_context_invoice_counterparty_sql(alias="i", counterpart_alias="gl_cp"):
    """Relaciona uma Invoice e seus vínculos à contraparte oficial."""
    contract_relation = _global_context_counterparty_record_sql("gl_contract", counterpart_alias)
    closing_relation = (
        f"gl_closing.banco_credito_id={counterpart_alias}.id "
        f"OR gl_closing.banco_liquidacao_id={counterpart_alias}.id"
    )
    return f"""(
        {alias}.banco_referenciado_id={counterpart_alias}.id
        OR EXISTS (
            SELECT 1 FROM recebimentos_invoice gl_receipt
            WHERE gl_receipt.invoice_id={alias}.id
              AND gl_receipt.banco_credito_id={counterpart_alias}.id
        )
        OR EXISTS (
            SELECT 1
            FROM invoice_contrato_cambio gl_invoice_contract
            JOIN contratos gl_contract ON gl_contract.id=gl_invoice_contract.contrato_id
            WHERE gl_invoice_contract.invoice_id={alias}.id
              AND {contract_relation}
        )
        OR EXISTS (
            SELECT 1
            FROM fechamentos_cambio gl_closing_invoice
            LEFT JOIN fechamentos gl_closing
              ON gl_closing.id=gl_closing_invoice.fechamento_id
            LEFT JOIN contratos gl_contract
              ON gl_contract.id=gl_closing_invoice.contrato_id
            WHERE gl_closing_invoice.invoice_id={alias}.id
              AND (
                  ({closing_relation})
                  OR gl_contract.id IS NOT NULL AND {contract_relation}
              )
        )
    )"""


def _global_context_contract_client_sql(alias="c"):
    """Relaciona um contrato à cliente por vínculo direto ou operacional."""
    return f"""EXISTS (
        SELECT 1 FROM clientes gl_client
        WHERE gl_client.id=?
          AND (
              {alias}.cliente_id=gl_client.id
              OR EXISTS (
                  SELECT 1
                  FROM invoice_contrato_cambio gl_invoice_contract
                  JOIN invoices gl_invoice ON gl_invoice.id=gl_invoice_contract.invoice_id
                  WHERE gl_invoice_contract.contrato_id={alias}.id
                    AND gl_invoice.cliente_id=gl_client.id
              )
              OR EXISTS (
                  SELECT 1
                  FROM due_contratos gl_due_contract
                  JOIN dues gl_due ON gl_due.id=gl_due_contract.due_id
                  WHERE gl_due_contract.contrato_id={alias}.id
                    AND gl_due.cliente_id=gl_client.id
              )
              OR EXISTS (
                  SELECT 1
                  FROM due_movimentacoes gl_due_movement
                  JOIN dues gl_due ON gl_due.id=gl_due_movement.due_id
                  WHERE gl_due_movement.contrato_id={alias}.id
                    AND gl_due.cliente_id=gl_client.id
              )
              OR EXISTS (
                  SELECT 1 FROM fechamentos gl_closing
                  WHERE gl_closing.contrato_id={alias}.id
                    AND gl_closing.cliente_id=gl_client.id
              )
              OR EXISTS (
                  SELECT 1
                  FROM fechamentos_cambio gl_closing_invoice
                  JOIN invoices gl_invoice ON gl_invoice.id=gl_closing_invoice.invoice_id
                  WHERE gl_invoice.cliente_id=gl_client.id
                    AND (
                        gl_closing_invoice.contrato_id={alias}.id
                        OR EXISTS (
                            SELECT 1 FROM fechamentos gl_closing
                            WHERE gl_closing.id=gl_closing_invoice.fechamento_id
                              AND gl_closing.contrato_id={alias}.id
                        )
                    )
              )
          )
    )"""


def _global_context_contract_counterparty_sql(alias="c"):
    """Relaciona um contrato e seus vínculos à contraparte oficial."""
    direct_relation = _global_context_counterparty_record_sql(alias)
    invoice_relation = _global_context_invoice_counterparty_sql("gl_invoice")
    return f"""EXISTS (
        SELECT 1 FROM contrapartes gl_cp
        WHERE gl_cp.id=?
          AND (
              {direct_relation}
              OR EXISTS (
                  SELECT 1
                  FROM invoice_contrato_cambio gl_invoice_contract
                  JOIN invoices gl_invoice ON gl_invoice.id=gl_invoice_contract.invoice_id
                  WHERE gl_invoice_contract.contrato_id={alias}.id
                    AND {invoice_relation}
              )
              OR EXISTS (
                  SELECT 1 FROM fechamentos gl_closing
                  WHERE gl_closing.contrato_id={alias}.id
                    AND (
                        gl_closing.banco_credito_id=gl_cp.id
                        OR gl_closing.banco_liquidacao_id=gl_cp.id
                    )
              )
          )
    )"""


def _global_context_due_counterparty_sql(alias="d"):
    """Relaciona uma DU-E a contrapartes por Invoice ou Contrato vinculado."""
    invoice_relation = _global_context_invoice_counterparty_sql("gl_invoice")
    contract_relation = _global_context_counterparty_record_sql("gl_contract")
    return f"""EXISTS (
        SELECT 1 FROM contrapartes gl_cp
        WHERE gl_cp.id=?
          AND (
              EXISTS (
                  SELECT 1
                  FROM due_invoice gl_due_invoice
                  JOIN invoices gl_invoice ON gl_invoice.id=gl_due_invoice.invoice_id
                  WHERE gl_due_invoice.due_id={alias}.id
                    AND {invoice_relation}
              )
              OR EXISTS (
                  SELECT 1
                  FROM due_contratos gl_due_contract
                  JOIN contratos gl_contract ON gl_contract.id=gl_due_contract.contrato_id
                  WHERE gl_due_contract.due_id={alias}.id
                    AND {contract_relation}
              )
              OR EXISTS (
                  SELECT 1
                  FROM due_movimentacoes gl_due_movement
                  JOIN contratos gl_contract ON gl_contract.id=gl_due_movement.contrato_id
                  WHERE gl_due_movement.due_id={alias}.id
                    AND {contract_relation}
              )
          )
    )"""


def _global_context_party_sql(scope, context, alias):
    party_type = context.get("party_type") if context else None
    party_id = context.get("party_id") if context else None
    if party_type not in {"cliente", "contraparte"} or not party_id:
        return None, []

    if party_type == "cliente":
        if scope in {"invoice", "due", "commercial", "closing"}:
            return f"{alias}.cliente_id=?", [party_id]
        if scope == "contract":
            return _global_context_contract_client_sql(alias), [party_id]
        # Produções não têm relacionamento com Cliente/Contraparte.
        return "1=0", []

    if scope == "invoice":
        return (
            f"EXISTS (SELECT 1 FROM contrapartes gl_cp WHERE gl_cp.id=? "
            f"AND {_global_context_invoice_counterparty_sql(alias)})",
            [party_id],
        )
    if scope == "due":
        return _global_context_due_counterparty_sql(alias), [party_id]
    if scope == "contract":
        return _global_context_contract_counterparty_sql(alias), [party_id]
    if scope == "closing":
        return (
            f"EXISTS (SELECT 1 FROM contrapartes gl_cp WHERE gl_cp.id=? AND "
            f"({alias}.banco_credito_id=gl_cp.id OR {alias}.banco_liquidacao_id=gl_cp.id))",
            [party_id],
        )
    # Produções e contratos comerciais não têm relacionamento com contraparte.
    return "1=0", []


def global_context_sql(scope, context=None, alias=None):
    """Retorna predicados globais e parâmetros sem alterar filtros locais."""
    context = context or {}
    empresa_id = context.get("empresa_id")
    inicio = context.get("competencia_data_inicial")
    fim = context.get("competencia_data_final")
    clauses, params = [], []

    if scope == "invoice":
        alias = alias or "i"
        if empresa_id:
            clauses.append(f"{alias}.empresa_id=?")
            params.append(empresa_id)
        if inicio and fim:
            clauses.append(
                f"EXISTS (SELECT 1 FROM competencias gl_c WHERE gl_c.id={alias}.competencia_id "
                "AND gl_c.data_inicial=? AND gl_c.data_final=?)"
            )
            params.extend([inicio, fim])
    elif scope == "due":
        alias = alias or "d"
        if empresa_id:
            clauses.append(
                "EXISTS (SELECT 1 FROM empresas gl_e WHERE gl_e.id=? AND "
                f"{_global_normalized_cnpj_sql(alias + '.cnpj')}="
                f"{_global_normalized_cnpj_sql('gl_e.cnpj')})"
            )
            params.append(empresa_id)
        if inicio and fim:
            clauses.append(
                f"EXISTS (SELECT 1 FROM competencias gl_c WHERE gl_c.id={alias}.competencia_id "
                "AND gl_c.data_inicial=? AND gl_c.data_final=?)"
            )
            params.extend([inicio, fim])
    elif scope == "contract":
        alias = alias or "c"
        company_sql, company_params = _global_context_contract_company_sql(context, alias)
        period_sql, period_params = _global_context_contract_period_sql(context, alias)
        if company_sql:
            clauses.append(company_sql)
            params.extend(company_params)
        if period_sql:
            clauses.append(period_sql)
            params.extend(period_params)
    elif scope == "closing":
        alias = alias or "h"
        if empresa_id:
            invoice_company = (
                f"EXISTS (SELECT 1 FROM fechamentos_cambio gl_f "
                f"JOIN invoices gl_i ON gl_i.id=gl_f.invoice_id "
                f"WHERE gl_f.fechamento_id={alias}.id AND gl_i.empresa_id=?)"
            )
            contract_company, contract_params = _global_context_contract_company_sql(context, "gl_contract")
            contract_company = (
                f"EXISTS (SELECT 1 FROM contratos gl_contract WHERE gl_contract.id={alias}.contrato_id "
                f"AND {contract_company})"
            )
            clauses.append(f"({invoice_company} OR {contract_company})")
            params.extend([empresa_id, *contract_params])
        if inicio and fim:
            invoice_period = (
                f"EXISTS (SELECT 1 FROM fechamentos_cambio gl_f "
                f"JOIN invoices gl_i ON gl_i.id=gl_f.invoice_id "
                f"JOIN competencias gl_c ON gl_c.id=gl_i.competencia_id "
                f"WHERE gl_f.fechamento_id={alias}.id AND gl_c.data_inicial=? "
                "AND gl_c.data_final=?)"
            )
            contract_period, contract_params = _global_context_contract_period_sql(context, "gl_contract")
            contract_period = (
                f"EXISTS (SELECT 1 FROM contratos gl_contract WHERE gl_contract.id={alias}.contrato_id "
                f"AND {contract_period})"
            )
            clauses.append(f"({invoice_period} OR {contract_period})")
            params.extend([inicio, fim, *contract_params])
    elif scope in {"production", "commercial"}:
        alias = alias or ("p" if scope == "production" else "cc")
        if empresa_id:
            clauses.append(f"{alias}.empresa_id=?")
            params.append(empresa_id)
        if inicio and fim:
            clauses.append(
                f"EXISTS (SELECT 1 FROM competencias gl_c WHERE gl_c.id={alias}.competencia_id "
                "AND gl_c.data_inicial=? AND gl_c.data_final=?)"
            )
            params.extend([inicio, fim])
    else:
        raise ValueError(f"Escopo de contexto global desconhecido: {scope}")

    party_sql, party_params = _global_context_party_sql(scope, context, alias)
    if party_sql:
        clauses.append(party_sql)
        params.extend(party_params)

    return (" AND ".join(clauses) if clauses else ""), params


def safra_month(value):
    """Normaliza o mês da Safra para o formato canônico YYYY-MM."""
    raw = "" if value is None else str(value).strip()
    if re.fullmatch(r"\d{4}-\d{2}", raw):
        try:
            datetime.strptime(raw, "%Y-%m")
            return raw
        except ValueError:
            pass
    raise ValueError("O mês/tranche deve estar no formato AAAA-MM e ser válido.")


def safra_month_in_competencia(month, competencia):
    """Valida o mês mensal contra o intervalo da Competência selecionada."""
    month = safra_month(month)
    month_start = f"{month}-01"
    next_month = (datetime.strptime(month_start, "%Y-%m-%d") + timedelta(days=32)).replace(day=1)
    month_end = (next_month - timedelta(days=1)).strftime("%Y-%m-%d")
    if month_start < competencia["data_inicial"] or month_end > competencia["data_final"]:
        raise ValueError(
            f"O mês {month} está fora do período da Competência "
            f"({competencia['data_inicial']} a {competencia['data_final']})."
        )
    return month


def safra_competencia_empresa(conn, empresa_id, competencia_id):
    empresa_id = form_record_id(empresa_id)
    competencia_id = form_record_id(competencia_id)
    if not empresa_id or not competencia_id:
        raise ValueError("Empresa e Competência são obrigatórias.")
    competencia = conn.execute("""
        SELECT c.*, e.razao_social, e.apelido
        FROM competencias c
        JOIN empresas e ON e.id=c.empresa_id
        WHERE c.id=? AND c.empresa_id=?
    """, (competencia_id, empresa_id)).fetchone()
    if not competencia:
        raise ValueError("A Competência selecionada não pertence à empresa informada.")
    return competencia


def safra_date_in_competencia(value, competencia, required=True, label="Data"):
    parsed = parse_date(value)
    if not parsed:
        if required:
            raise ValueError(f"{label} é obrigatória.")
        return None
    if parsed < competencia["data_inicial"] or parsed > competencia["data_final"]:
        raise ValueError(
            f"{label} deve estar dentro da Competência "
            f"({competencia['data_inicial']} a {competencia['data_final']})."
        )
    return parsed


def safra_non_negative(value, label, allow_blank=False):
    if allow_blank and (value is None or str(value).strip() == ""):
        return None
    number = parse_number(value)
    if number < 0:
        raise ValueError(f"{label} não pode ser negativo.")
    return number


def safra_positive(value, label):
    number = safra_non_negative(value, label)
    if number <= 0:
        raise ValueError(f"{label} deve ser maior que zero.")
    return number


def safra_optional_number(value, label):
    if value is None or str(value).strip() == "":
        return None
    try:
        return parse_number(value)
    except ValueError as exc:
        raise ValueError(f"{label}: {exc}")


def comercial_market(value):
    market = (value or "").strip().upper()
    if market not in MERCADOS_COMERCIAIS:
        raise ValueError("Selecione um mercado válido: interno, externo ou spot.")
    return market


def comercial_currency(value, default="USD"):
    currency = (value or default).strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("A moeda deve conter exatamente três letras.")
    return currency


def comercial_incoterm(value, required=False):
    raw = (value or "").strip().upper()
    normalized = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii")
    if not normalized:
        if required:
            raise ValueError("O Incoterm é obrigatório.")
        return None
    if normalized == "FOBIZACAO" or normalized not in INCOTERMS_COMERCIAIS:
        raise ValueError("Use um Incoterm válido (FCA, FOB, CFR ou CIF). FOBIZAÇÃO não é Incoterm.")
    return normalized


def safra_auditoria(conn, entidade, entidade_id, acao, anteriores=None, novos=None):
    conn.execute("""
        INSERT INTO auditoria_eventos
            (entidade, entidade_id, acao, dados_anteriores, dados_novos, usuario)
        VALUES (?,?,?,?,?,?)
    """, (
        entidade,
        entidade_id,
        acao,
        json.dumps(anteriores, ensure_ascii=False, default=str) if anteriores is not None else None,
        json.dumps(novos, ensure_ascii=False, default=str) if novos is not None else None,
        session.get("usuario") or session.get("user") or session.get("username"),
    ))


def safra_row_dict(row):
    return dict(row) if row else None


def safra_contract_item_totals(conn, item_id):
    row = conn.execute("""
        SELECT i.volume_contratado,
               COALESCE(SUM(CASE WHEN f.status=? THEN f.volume_fixado ELSE 0 END), 0) AS volume_fixado
        FROM contrato_comercial_itens i
        LEFT JOIN fixacoes f ON f.contrato_item_id=i.id
        WHERE i.id=?
        GROUP BY i.id
    """, (STATUS_FIXACAO_ATIVA, item_id)).fetchone()
    if not row:
        return None
    contratado = float(row["volume_contratado"] or 0)
    fixado = float(row["volume_fixado"] or 0)
    return {
        "volume_contratado": contratado,
        "volume_fixado": fixado,
        "volume_a_fixar": max(0.0, contratado - fixado),
    }


def safra_contract_status(contract, volume_contratado, volume_fixado):
    if contract["status"] == STATUS_CONTRATO_COMERCIAL_CANCELADO:
        return STATUS_CONTRATO_COMERCIAL_CANCELADO
    if volume_contratado > 0 and volume_fixado >= volume_contratado - float(SALDO_TOLERANCE):
        return "FIXADO"
    if volume_fixado > float(SALDO_TOLERANCE):
        return "PARCIAL"
    return STATUS_CONTRATO_COMERCIAL_ABERTO


def safra_contract_summary(conn, contract_id):
    row = conn.execute("""
        SELECT cc.*, e.razao_social, e.apelido,
               c.descricao AS competencia_descricao,
               c.data_inicial AS competencia_data_inicial,
               c.data_final AS competencia_data_final,
               cl.nome AS cliente_nome, cl.pais AS cliente_pais,
               COALESCE((SELECT SUM(i2.volume_contratado)
                         FROM contrato_comercial_itens i2 WHERE i2.contrato_id=cc.id), 0) AS volume_contratado,
               COALESCE((SELECT SUM(f2.volume_fixado)
                         FROM fixacoes f2
                         JOIN contrato_comercial_itens i3 ON i3.id=f2.contrato_item_id
                         WHERE i3.contrato_id=cc.id AND f2.status=?), 0) AS volume_fixado
        FROM contratos_comerciais cc
        JOIN empresas e ON e.id=cc.empresa_id
        JOIN competencias c ON c.id=cc.competencia_id
        JOIN clientes cl ON cl.id=cc.cliente_id
        WHERE cc.id=?
    """, (STATUS_FIXACAO_ATIVA, contract_id)).fetchone()
    if not row:
        return None
    data = dict(row)
    data["volume_a_fixar"] = max(0.0, float(data["volume_contratado"] or 0) - float(data["volume_fixado"] or 0))
    data["status_exibicao"] = safra_contract_status(
        row, float(data["volume_contratado"] or 0), float(data["volume_fixado"] or 0)
    )
    return data


def safra_context_matches(row, context, empresa_key="empresa_id", competencia_initial_key="competencia_data_inicial", competencia_final_key="competencia_data_final"):
    if not row:
        return False
    if context.get("empresa_id") and int(row[empresa_key]) != int(context["empresa_id"]):
        return False
    if context.get(competencia_initial_key):
        if row["data_inicial"] != context[competencia_initial_key] or row["data_final"] != context[competencia_final_key]:
            return False
    return True


def safra_empresas_competencias(conn):
    empresas = conn.execute(
        "SELECT id, razao_social, apelido, cnpj, prioridade FROM empresas ORDER BY "
        + empresa_order_sql()
    ).fetchall()
    competencias = conn.execute("""
        SELECT c.id, c.empresa_id, c.descricao, c.data_inicial, c.data_final, c.status,
               e.razao_social, e.apelido
        FROM competencias c JOIN empresas e ON e.id=c.empresa_id
        ORDER BY e.prioridade, e.id, c.data_inicial DESC, c.descricao, c.id
    """).fetchall()
    return empresas, competencias


def safra_mercado_label(value):
    return {"INTERNO": "Interno", "EXTERNO": "Externo", "SPOT": "Spot"}.get(value, value or "")


@app.template_filter("month_br")
def month_br(value):
    if not value:
        return ""
    try:
        return datetime.strptime(str(value), "%Y-%m").strftime("%m/%Y")
    except ValueError:
        return str(value)


@app.template_filter("market_label")
def market_label(value):
    return safra_mercado_label(value)


@app.route("/safra/producao", methods=["GET", "POST"])
def lista_producoes():
    conn = db()
    producao = None
    form = request.form if request.method == "POST" else {}
    if request.method == "POST":
        try:
            empresa_id = form_record_id(form.get("empresa_id"))
            competencia = safra_competencia_empresa(conn, empresa_id, form.get("competencia_id"))
            mes = safra_month_in_competencia(form.get("mes_referencia"), competencia)
            produto = produto_ativo_da_selecao(conn, form.get("produto_id"), empresa_id)
            unidade = unidade_ativa_da_selecao(conn, form.get("unidade_id"))
            estimada = safra_non_negative(form.get("quantidade_estimada"), "A produção estimada")
            realizada = safra_non_negative(
                form.get("quantidade_realizada"), "A produção realizada", allow_blank=True
            )
            tranche = (form.get("tranche") or "").strip()
            cursor = conn.execute("""
                INSERT INTO producoes
                    (empresa_id, competencia_id, produto_id, produto, mes_referencia, tranche,
                     unidade_id, unidade,
                     quantidade_estimada, quantidade_realizada, observacao)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """, (
                empresa_id, competencia["id"], produto["id"], produto["nome"], mes, tranche,
                unidade["id"], unidade["nome"],
                estimada, realizada, (form.get("observacao") or "").strip() or None,
            ))
            producao_id = cursor.lastrowid
            safra_auditoria(conn, "PRODUCAO", producao_id, "CRIADO", novos={
                "empresa_id": empresa_id, "competencia_id": competencia["id"],
                "produto_id": produto["id"], "produto": produto["nome"],
                "mes_referencia": mes, "tranche": tranche,
                "unidade_id": unidade["id"], "unidade": unidade["nome"],
                "quantidade_estimada": estimada,
                "quantidade_realizada": realizada,
            })
            conn.commit()
            conn.close()
            flash("Produção cadastrada com sucesso.", "success")
            return redirect(url_for("lista_producoes"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe uma produção para essa combinação de Competência, mês, tranche, produto e unidade.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
        producao = dict(form)

    filters = {
        "empresa_id": form_record_id(request.args.get("empresa_id")),
        "competencia_id": form_record_id(request.args.get("competencia_id")),
        "mes_referencia": (request.args.get("mes_referencia") or "").strip(),
        "tranche": (request.args.get("tranche") or "").strip(),
    }
    where = []
    params = []
    if filters["empresa_id"]:
        where.append("p.empresa_id=?")
        params.append(filters["empresa_id"])
    if filters["competencia_id"]:
        where.append("p.competencia_id=?")
        params.append(filters["competencia_id"])
    if filters["mes_referencia"]:
        try:
            filters["mes_referencia"] = safra_month(filters["mes_referencia"])
            where.append("p.mes_referencia=?")
            params.append(filters["mes_referencia"])
        except ValueError:
            flash("Filtro de mês inválido.", "danger")
    if filters["tranche"]:
        where.append("p.tranche LIKE ?")
        params.append(f"%{filters['tranche']}%")
    global_clause, global_params = global_context_sql("production", g.global_context, "p")
    if global_clause:
        where.append(global_clause)
        params.extend(global_params)
    where_sql = " WHERE " + " AND ".join(where) if where else ""
    sort_fields = {
        "empresa": "COALESCE(NULLIF(TRIM(e.apelido), ''), e.razao_social)",
        "competencia": "c.data_inicial",
        "mes_referencia": "p.mes_referencia",
        "tranche": "p.tranche",
        "quantidade_estimada": "p.quantidade_estimada",
        "quantidade_realizada": "p.quantidade_realizada",
    }
    sort, direction, sort_links = build_sorting(
        request.args, sort_fields, default_sort="mes_referencia", default_direction="DESC"
    )
    total = conn.execute(
        "SELECT COUNT(*) FROM producoes p JOIN empresas e ON e.id=p.empresa_id "
        "JOIN competencias c ON c.id=p.competencia_id" + where_sql, params
    ).fetchone()[0]
    pagination = build_pagination(request.args, total, endpoint="lista_producoes")
    order_sql = f"{sort_sql_term(sort_fields[sort], direction)}, p.id DESC" if sort else "p.mes_referencia DESC, p.id DESC"
    producoes = conn.execute("""
        SELECT p.*, e.razao_social, e.apelido, c.descricao AS competencia_descricao,
               c.data_inicial, c.data_final, pr.nome AS produto_nome,
               un.nome AS unidade_nome
        FROM producoes p
        JOIN empresas e ON e.id=p.empresa_id
        JOIN competencias c ON c.id=p.competencia_id
        LEFT JOIN produtos pr ON pr.id=p.produto_id
        LEFT JOIN unidades un ON un.id=p.unidade_id
    """ + where_sql + " ORDER BY " + order_sql + " LIMIT ? OFFSET ?", params + [pagination["per_page"], pagination["offset"]]).fetchall()
    empresas, competencias = safra_empresas_competencias(conn)
    produtos = produtos_ativos_for_form(conn)
    unidades = unidades_ativas_for_form(conn)
    selected_empresa_id = form_record_id(form.get("empresa_id")) if request.method == "POST" else filters["empresa_id"]
    selected_competencia_id = form_record_id(form.get("competencia_id")) if request.method == "POST" else filters["competencia_id"]
    if not selected_empresa_id and g.global_context.get("empresa_id"):
        selected_empresa_id = g.global_context["empresa_id"]
    conn.close()
    return render_template(
        "safra_producoes.html", producao=producao, producoes=producoes,
        empresas=empresas, competencias=competencias, produtos=produtos,
        unidades=unidades,
        empresa_id=selected_empresa_id, competencia_id=selected_competencia_id,
        filters=filters, pagination=pagination, sort=sort, direction=direction,
        sort_links=sort_links,
    )


@app.route("/safra/producao/novo", methods=["GET", "POST"])
def novo_producao():
    if request.method == "GET":
        return lista_producoes()
    return lista_producoes()


@app.route("/safra/producao/<int:producao_id>/editar", methods=["GET", "POST"])
def editar_producao(producao_id):
    conn = db()
    current = conn.execute("SELECT * FROM producoes WHERE id=?", (producao_id,)).fetchone()
    if not current:
        conn.close()
        return "Produção não encontrada", 404
    if request.method == "POST":
        try:
            empresa_id = form_record_id(request.form.get("empresa_id"))
            competencia = safra_competencia_empresa(conn, empresa_id, request.form.get("competencia_id"))
            mes = safra_month_in_competencia(request.form.get("mes_referencia"), competencia)
            produto = produto_ativo_da_selecao(
                conn, request.form.get("produto_id"), empresa_id
            )
            unidade = unidade_ativa_da_selecao(conn, request.form.get("unidade_id"))
            estimada = safra_non_negative(request.form.get("quantidade_estimada"), "A produção estimada")
            realizada = safra_non_negative(request.form.get("quantidade_realizada"), "A produção realizada", allow_blank=True)
            tranche = (request.form.get("tranche") or "").strip()
            novos = {
                "empresa_id": empresa_id, "competencia_id": competencia["id"],
                "produto_id": produto["id"], "produto": produto["nome"],
                "mes_referencia": mes, "tranche": tranche,
                "unidade_id": unidade["id"], "unidade": unidade["nome"],
                "quantidade_estimada": estimada, "quantidade_realizada": realizada,
                "observacao": (request.form.get("observacao") or "").strip() or None,
            }
            conn.execute("""
                UPDATE producoes SET empresa_id=?, competencia_id=?, produto_id=?, produto=?, mes_referencia=?,
                    tranche=?, unidade_id=?, unidade=?, quantidade_estimada=?, quantidade_realizada=?,
                    observacao=?, updated_at=CURRENT_TIMESTAMP WHERE id=?
            """, (*novos.values(), producao_id))
            safra_auditoria(conn, "PRODUCAO", producao_id, "ALTERADO", safra_row_dict(current), novos)
            conn.commit()
            conn.close()
            flash("Produção atualizada com sucesso.", "success")
            return redirect(url_for("lista_producoes"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe uma produção para essa combinação de Competência, mês, tranche, produto e unidade.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
    empresas, competencias = safra_empresas_competencias(conn)
    produtos = produtos_ativos_for_form(conn)
    unidades = unidades_ativas_for_form(conn)
    conn.close()
    return render_template(
        "safra_producoes.html", producao=current if request.method == "GET" else dict(request.form),
        producoes=[], empresas=empresas, competencias=competencias, produtos=produtos,
        unidades=unidades,
        empresa_id=form_record_id(request.form.get("empresa_id")) if request.method == "POST" else current["empresa_id"],
        competencia_id=form_record_id(request.form.get("competencia_id")) if request.method == "POST" else current["competencia_id"],
        filters={}, pagination=build_pagination({}, 0, endpoint="lista_producoes"),
        sort=None, direction="DESC", sort_links={}, edit_mode=True,
    )


def safra_contract_context_ok(contract):
    context = g.global_context
    if context.get("empresa_id") and int(contract["empresa_id"]) != int(context["empresa_id"]):
        return False
    if context.get("competencia_data_inicial"):
        if (contract["competencia_data_inicial"] != context["competencia_data_inicial"] or
                contract["competencia_data_final"] != context["competencia_data_final"]):
            return False
    return True


def safra_load_contract(conn, contract_id):
    contract = safra_contract_summary(conn, contract_id)
    if not contract or not safra_contract_context_ok(contract):
        return None
    return contract


@app.route("/safra/contratos")
def lista_contratos_comerciais():
    conn = db()
    filters = {
        "numero_contrato": (request.args.get("numero_contrato") or "").strip(),
        "empresa_id": form_record_id(request.args.get("empresa_id")),
        "competencia_id": form_record_id(request.args.get("competencia_id")),
        "cliente_id": form_record_id(request.args.get("cliente_id")),
        "mercado": (request.args.get("mercado") or "").strip().upper(),
        "status": (request.args.get("status") or "").strip().upper(),
    }
    where, params = [], []
    if filters["numero_contrato"]:
        where.append("cc.numero_contrato LIKE ?")
        params.append(f"%{filters['numero_contrato']}%")
    if filters["empresa_id"]:
        where.append("cc.empresa_id=?")
        params.append(filters["empresa_id"])
    if filters["competencia_id"]:
        where.append("cc.competencia_id=?")
        params.append(filters["competencia_id"])
    if filters["cliente_id"]:
        where.append("cc.cliente_id=?")
        params.append(filters["cliente_id"])
    if filters["mercado"]:
        if filters["mercado"] not in MERCADOS_COMERCIAIS:
            flash("Mercado inválido.", "danger")
            filters["mercado"] = ""
        else:
            where.append("cc.mercado=?")
            params.append(filters["mercado"])
    if filters["status"]:
        if filters["status"] not in (STATUS_CONTRATO_COMERCIAL_ABERTO, STATUS_CONTRATO_COMERCIAL_CANCELADO, "PARCIAL", "FIXADO"):
            flash("Status de contrato comercial inválido.", "danger")
            filters["status"] = ""
        elif filters["status"] in (STATUS_CONTRATO_COMERCIAL_ABERTO, STATUS_CONTRATO_COMERCIAL_CANCELADO):
            where.append("cc.status=?")
            params.append(filters["status"])
    global_clause, global_params = global_context_sql("commercial", g.global_context, "cc")
    if global_clause:
        where.append(global_clause)
        params.extend(global_params)
    if filters["status"] in ("PARCIAL", "FIXADO"):
        expected_status = filters["status"]
        where.append("""(
            CASE
                WHEN cc.status='CANCELADO' THEN 'CANCELADO'
                WHEN COALESCE((SELECT SUM(i2.volume_contratado) FROM contrato_comercial_itens i2 WHERE i2.contrato_id=cc.id),0)>0
                 AND COALESCE((SELECT SUM(f2.volume_fixado) FROM fixacoes f2
                               JOIN contrato_comercial_itens i3 ON i3.id=f2.contrato_item_id
                               WHERE i3.contrato_id=cc.id AND f2.status='ATIVA'),0)
                     >= COALESCE((SELECT SUM(i4.volume_contratado) FROM contrato_comercial_itens i4 WHERE i4.contrato_id=cc.id),0)-?
                    THEN 'FIXADO'
                WHEN COALESCE((SELECT SUM(f3.volume_fixado) FROM fixacoes f3
                               JOIN contrato_comercial_itens i5 ON i5.id=f3.contrato_item_id
                               WHERE i5.contrato_id=cc.id AND f3.status='ATIVA'),0)>?
                    THEN 'PARCIAL'
                ELSE 'ABERTO'
            END
        )=?""")
        params.extend([float(SALDO_TOLERANCE), float(SALDO_TOLERANCE), expected_status])
    where_sql = " WHERE " + " AND ".join(where) if where else ""
    sort_fields = {
        "numero_contrato": "cc.numero_contrato",
        "empresa": "COALESCE(NULLIF(TRIM(e.apelido), ''), e.razao_social)",
        "competencia": "c.data_inicial",
        "cliente": "cl.nome",
        "mercado": "cc.mercado",
        "data_contrato": "cc.data_contrato",
        "volume_contratado": "volume_contratado",
        "volume_fixado": "volume_fixado",
        "volume_a_fixar": "volume_a_fixar",
        "status": "status_exibicao",
    }
    sort, direction, sort_links = build_sorting(
        request.args, sort_fields, default_sort="data_contrato", default_direction="DESC"
    )
    base_query = """
        FROM contratos_comerciais cc
        JOIN empresas e ON e.id=cc.empresa_id
        JOIN competencias c ON c.id=cc.competencia_id
        JOIN clientes cl ON cl.id=cc.cliente_id
        LEFT JOIN (
            SELECT i.contrato_id,
                   SUM(i.volume_contratado) AS volume_contratado
            FROM contrato_comercial_itens i
            GROUP BY i.contrato_id
        ) contracted ON contracted.contrato_id=cc.id
        LEFT JOIN (
            SELECT i.contrato_id, SUM(f.volume_fixado) AS volume_fixado
            FROM contrato_comercial_itens i
            JOIN fixacoes f ON f.contrato_item_id=i.id AND f.status='ATIVA'
            GROUP BY i.contrato_id
        ) fixed ON fixed.contrato_id=cc.id
    """
    total = conn.execute("SELECT COUNT(*) " + base_query + where_sql, params).fetchone()[0]
    pagination = build_pagination(request.args, total, endpoint="lista_contratos_comerciais")
    order_sql = f"{sort_sql_term(sort_fields[sort], direction)}, cc.id DESC" if sort else "cc.data_contrato DESC, cc.id DESC"
    rows = conn.execute("""
        SELECT cc.*, e.razao_social, e.apelido, c.descricao AS competencia_descricao,
               c.data_inicial AS competencia_data_inicial, c.data_final AS competencia_data_final,
               cl.nome AS cliente_nome, cl.pais AS cliente_pais,
               COALESCE(contracted.volume_contratado,0) AS volume_contratado,
               COALESCE(fixed.volume_fixado,0) AS volume_fixado,
               MAX(0, COALESCE(contracted.volume_contratado,0)-COALESCE(fixed.volume_fixado,0)) AS volume_a_fixar
        """ + base_query + where_sql + " ORDER BY " + order_sql + " LIMIT ? OFFSET ?",
        params + [pagination["per_page"], pagination["offset"]],
    ).fetchall()
    contratos = []
    for row in rows:
        item = dict(row)
        item["status_exibicao"] = safra_contract_status(
            row, float(item["volume_contratado"] or 0), float(item["volume_fixado"] or 0)
        )
        contratos.append(item)
    empresas, competencias = safra_empresas_competencias(conn)
    clientes = conn.execute("SELECT id, nome, pais FROM clientes ORDER BY nome, pais").fetchall()
    conn.close()
    return render_template(
        "safra_contratos.html", contratos=contratos, empresas=empresas,
        competencias=competencias, clientes=clientes, filters=filters,
        mercados=MERCADOS_COMERCIAIS,
        status_options=(STATUS_CONTRATO_COMERCIAL_ABERTO, "PARCIAL", "FIXADO", STATUS_CONTRATO_COMERCIAL_CANCELADO),
        pagination=pagination, sort=sort, direction=direction, sort_links=sort_links,
    )


def safra_contract_form_data(conn, source, current=None):
    empresa_id = form_record_id(source.get("empresa_id"))
    competencia_id = form_record_id(source.get("competencia_id"))
    competencia = safra_competencia_empresa(conn, empresa_id, competencia_id)
    numero = (source.get("numero_contrato") or "").strip()
    if not numero:
        raise ValueError("O número do contrato é obrigatório.")
    cliente_id = form_record_id(source.get("cliente_id"))
    if not cliente_id or not conn.execute("SELECT id FROM clientes WHERE id=?", (cliente_id,)).fetchone():
        raise ValueError("Selecione um comprador cadastrado.")
    data_contrato = safra_date_in_competencia(source.get("data_contrato"), competencia, label="A data do contrato")
    return {
        "numero_contrato": numero,
        "empresa_id": empresa_id,
        "competencia_id": competencia_id,
        "cliente_id": cliente_id,
        "mercado": comercial_market(source.get("mercado")),
        "data_contrato": data_contrato,
        "status": current["status"] if current else STATUS_CONTRATO_COMERCIAL_ABERTO,
        "observacao": (source.get("observacao") or "").strip() or None,
    }


@app.route("/safra/contratos/novo", methods=["GET", "POST"])
def novo_contrato_comercial():
    conn = db()
    data = None
    if request.method == "POST":
        try:
            data = safra_contract_form_data(conn, request.form)
            cursor = conn.execute("""
                INSERT INTO contratos_comerciais
                    (numero_contrato, empresa_id, competencia_id, cliente_id, mercado, data_contrato, status, observacao)
                VALUES (?,?,?,?,?,?,?,?)
            """, tuple(data.values()))
            contract_id = cursor.lastrowid
            safra_auditoria(conn, "CONTRATO_COMERCIAL", contract_id, "CRIADO", novos=data)
            conn.commit()
            conn.close()
            flash("Contrato comercial cadastrado com sucesso. Inclua os itens por mês/tranche.", "success")
            return redirect(url_for("detalhe_contrato_comercial", contrato_id=contract_id))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe um contrato comercial com esse número para a empresa.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
    empresas, competencias = safra_empresas_competencias(conn)
    clientes = conn.execute("SELECT id, nome, pais FROM clientes ORDER BY nome, pais").fetchall()
    conn.close()
    selected_empresa_id = form_record_id(request.form.get("empresa_id")) if request.method == "POST" else g.global_context.get("empresa_id")
    return render_template(
        "safra_contrato_form.html", contrato=data or {}, empresas=empresas,
        competencias=competencias, clientes=clientes, mercados=MERCADOS_COMERCIAIS,
        empresa_id=selected_empresa_id,
    )


@app.route("/safra/contratos/<int:contrato_id>/editar", methods=["GET", "POST"])
def editar_contrato_comercial(contrato_id):
    conn = db()
    current = safra_contract_summary(conn, contrato_id)
    if not current or not safra_contract_context_ok(current):
        conn.close()
        return "Contrato comercial não encontrado", 404
    if request.method == "POST":
        try:
            data = safra_contract_form_data(conn, request.form, current=current)
            duplicate = conn.execute(
                "SELECT 1 FROM contratos_comerciais WHERE empresa_id=? AND numero_contrato=? AND id<>?",
                (data["empresa_id"], data["numero_contrato"], contrato_id),
            ).fetchone()
            if duplicate:
                raise ValueError("Já existe um contrato comercial com esse número para a empresa.")
            conn.execute("""
                UPDATE contratos_comerciais SET numero_contrato=?, empresa_id=?, competencia_id=?,
                    cliente_id=?, mercado=?, data_contrato=?, observacao=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=?
            """, (
                data["numero_contrato"], data["empresa_id"], data["competencia_id"], data["cliente_id"],
                data["mercado"], data["data_contrato"], data["observacao"], contrato_id,
            ))
            safra_auditoria(conn, "CONTRATO_COMERCIAL", contrato_id, "ALTERADO", current, data)
            conn.commit()
            conn.close()
            flash("Contrato comercial atualizado com sucesso.", "success")
            return redirect(url_for("detalhe_contrato_comercial", contrato_id=contrato_id))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Não foi possível atualizar o contrato comercial.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
        current = dict(request.form)
        current["id"] = contrato_id
    empresas, competencias = safra_empresas_competencias(conn)
    clientes = conn.execute("SELECT id, nome, pais FROM clientes ORDER BY nome, pais").fetchall()
    conn.close()
    return render_template(
        "safra_contrato_form.html", contrato=current, empresas=empresas,
        competencias=competencias, clientes=clientes, mercados=MERCADOS_COMERCIAIS,
        empresa_id=form_record_id(current.get("empresa_id")), edit_mode=True,
    )


@app.route("/safra/contratos/<int:contrato_id>/cancelar", methods=["POST"])
def cancelar_contrato_comercial(contrato_id):
    conn = db()
    current = safra_contract_summary(conn, contrato_id)
    if not current or not safra_contract_context_ok(current):
        conn.close()
        return "Contrato comercial não encontrado", 404
    try:
        active_fixations = conn.execute("""
            SELECT COUNT(*) FROM fixacoes f
            JOIN contrato_comercial_itens i ON i.id=f.contrato_item_id
            WHERE i.contrato_id=? AND f.status=?
        """, (contrato_id, STATUS_FIXACAO_ATIVA)).fetchone()[0]
        if active_fixations:
            raise ValueError("Cancele as Fixações ativas antes de cancelar o contrato comercial.")
        before = dict(current)
        conn.execute(
            "UPDATE contratos_comerciais SET status=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (STATUS_CONTRATO_COMERCIAL_CANCELADO, contrato_id),
        )
        safra_auditoria(conn, "CONTRATO_COMERCIAL", contrato_id, "CANCELADO", before, {"status": STATUS_CONTRATO_COMERCIAL_CANCELADO})
        conn.commit()
        flash("Contrato comercial cancelado com sucesso.", "success")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_contrato_comercial", contrato_id=contrato_id))


@app.route("/safra/contratos/<int:contrato_id>")
def detalhe_contrato_comercial(contrato_id):
    conn = db()
    contrato = safra_load_contract(conn, contrato_id)
    if not contrato:
        conn.close()
        return "Contrato comercial não encontrado", 404
    itens = conn.execute("""
        SELECT i.*, u.nome AS unidade_nome,
               COALESCE(SUM(CASE WHEN f.status=? THEN f.volume_fixado ELSE 0 END),0) AS volume_fixado
        FROM contrato_comercial_itens i
        LEFT JOIN fixacoes f ON f.contrato_item_id=i.id
        LEFT JOIN unidades u ON u.id=i.unidade_id
        WHERE i.contrato_id=?
        GROUP BY i.id
        ORDER BY i.mes_referencia, i.tranche, i.id
    """, (STATUS_FIXACAO_ATIVA, contrato_id)).fetchall()
    itens = [dict(row, volume_a_fixar=max(0.0, float(row["volume_contratado"] or 0) - float(row["volume_fixado"] or 0))) for row in itens]
    conn.close()
    return render_template("safra_contrato_detalhe.html", contrato=contrato, itens=itens)


def safra_item_form_data(conn, contrato, source):
    mes = safra_month_in_competencia(source.get("mes_referencia"), {
        "data_inicial": contrato["competencia_data_inicial"],
        "data_final": contrato["competencia_data_final"],
    })
    produto = (source.get("produto") or SAFRA_PRODUTO_PADRAO).strip() or SAFRA_PRODUTO_PADRAO
    unidade = unidade_ativa_da_selecao(conn, source.get("unidade_id"))
    return {
        "contrato_id": contrato["id"],
        "mes_referencia": mes,
        "tranche": (source.get("tranche") or "").strip(),
        "produto": produto,
        "unidade_id": unidade["id"],
        "unidade": unidade["nome"],
        "volume_contratado": safra_non_negative(source.get("volume_contratado"), "O volume contratado"),
        "qualidade": (source.get("qualidade") or "").strip() or None,
        "moeda": comercial_currency(source.get("moeda"), default="USD"),
        "incoterm": comercial_incoterm(source.get("incoterm")),
        "preco_contratado": safra_optional_number(source.get("preco_contratado"), "Preço contratado"),
        "observacao": (source.get("observacao") or "").strip() or None,
    }


@app.route("/safra/contratos/<int:contrato_id>/itens/novo", methods=["GET", "POST"])
def novo_item_contrato_comercial(contrato_id):
    conn = db()
    contrato = safra_load_contract(conn, contrato_id)
    if not contrato:
        conn.close()
        return "Contrato comercial não encontrado", 404
    if request.method == "POST":
        try:
            if contrato["status"] == STATUS_CONTRATO_COMERCIAL_CANCELADO:
                raise ValueError("Não é possível incluir item em contrato cancelado.")
            data = safra_item_form_data(conn, contrato, request.form)
            cursor = conn.execute("""
                INSERT INTO contrato_comercial_itens
                    (contrato_id, mes_referencia, tranche, produto, unidade_id, unidade,
                     volume_contratado,
                     qualidade, moeda, incoterm, preco_contratado, observacao)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """, tuple(data.values()))
            item_id = cursor.lastrowid
            safra_auditoria(conn, "CONTRATO_COMERCIAL_ITEM", item_id, "CRIADO", novos=data)
            conn.commit()
            conn.close()
            flash("Item comercial cadastrado com sucesso.", "success")
            return redirect(url_for("detalhe_contrato_comercial", contrato_id=contrato_id))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe um item para esse mês, tranche, produto e unidade neste contrato.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
    unidades = unidades_ativas_for_form(conn)
    conn.close()
    return render_template(
        "safra_item_form.html", contrato=contrato, item=dict(request.form),
        unidades=unidades, edit_mode=False,
    )


@app.route("/safra/contratos/<int:contrato_id>/itens/<int:item_id>/editar", methods=["GET", "POST"])
def editar_item_contrato_comercial(contrato_id, item_id):
    conn = db()
    contrato = safra_load_contract(conn, contrato_id)
    item = conn.execute("SELECT * FROM contrato_comercial_itens WHERE id=? AND contrato_id=?", (item_id, contrato_id)).fetchone()
    if not contrato or not item:
        conn.close()
        return "Item comercial não encontrado", 404
    if request.method == "POST":
        try:
            if contrato["status"] == STATUS_CONTRATO_COMERCIAL_CANCELADO:
                raise ValueError("Não é possível editar item de contrato cancelado.")
            data = safra_item_form_data(conn, contrato, request.form)
            totals = safra_contract_item_totals(conn, item_id)
            if totals and data["volume_contratado"] + float(SALDO_TOLERANCE) < totals["volume_fixado"]:
                raise ValueError("O volume contratado não pode ser menor que o volume já fixado.")
            conn.execute("""
                UPDATE contrato_comercial_itens SET mes_referencia=?, tranche=?, produto=?,
                    unidade_id=?, unidade=?,
                    volume_contratado=?, qualidade=?, moeda=?, incoterm=?, preco_contratado=?,
                    observacao=?, updated_at=CURRENT_TIMESTAMP WHERE id=?
            """, (
                data["mes_referencia"], data["tranche"], data["produto"],
                data["unidade_id"], data["unidade"],
                data["volume_contratado"], data["qualidade"], data["moeda"], data["incoterm"],
                data["preco_contratado"], data["observacao"], item_id,
            ))
            safra_auditoria(conn, "CONTRATO_COMERCIAL_ITEM", item_id, "ALTERADO", safra_row_dict(item), data)
            conn.commit()
            conn.close()
            flash("Item comercial atualizado com sucesso.", "success")
            return redirect(url_for("detalhe_contrato_comercial", contrato_id=contrato_id))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe um item para esse mês, tranche, produto e unidade neste contrato.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
        item = dict(request.form)
        item["id"] = item_id
    unidades = unidades_ativas_for_form(conn)
    conn.close()
    return render_template(
        "safra_item_form.html", contrato=contrato, item=item,
        unidades=unidades, edit_mode=True,
    )


def safra_load_item(conn, contrato_id, item_id):
    contrato = safra_load_contract(conn, contrato_id)
    item = conn.execute("""
        SELECT i.*, cc.status AS contrato_status,
               c.data_inicial AS competencia_data_inicial, c.data_final AS competencia_data_final
        FROM contrato_comercial_itens i
        JOIN contratos_comerciais cc ON cc.id=i.contrato_id
        JOIN competencias c ON c.id=cc.competencia_id
        WHERE i.id=? AND i.contrato_id=?
    """, (item_id, contrato_id)).fetchone()
    if not contrato or not item:
        return None, None
    return contrato, item


def safra_fixation_form_data(source, item):
    competencia_periodo = {
        "data_inicial": item["competencia_data_inicial"],
        "data_final": item["competencia_data_final"],
    }
    data_fixacao = safra_date_in_competencia(
        source.get("data_fixacao"), competencia_periodo, label="A data da Fixação"
    )
    data_referencia = safra_date_in_competencia(
        source.get("data_referencia_ny"), competencia_periodo, required=False, label="A data de referência NY"
    )
    moeda = comercial_currency(source.get("moeda"), default=item["moeda"] or "USD")
    return {
        "contrato_item_id": item["id"],
        "data_fixacao": data_fixacao,
        "volume_fixado": safra_positive(source.get("volume_fixado"), "O volume fixado"),
        "quantidade_lotes": safra_non_negative(source.get("quantidade_lotes"), "A quantidade de lotes", allow_blank=True),
        "tela": (source.get("tela") or "").strip() or None,
        "data_referencia_ny": data_referencia,
        "ny_cents": safra_optional_number(source.get("ny_cents"), "NY cents"),
        "premio": safra_optional_number(source.get("premio"), "Prêmio"),
        "ajuste_preco": safra_optional_number(source.get("ajuste_preco"), "Ajuste de preço"),
        "preco_unitario": safra_optional_number(source.get("preco_unitario"), "Preço unitário"),
        "moeda": moeda,
        "observacao": (source.get("observacao") or "").strip() or None,
    }


@app.route("/safra/contratos/<int:contrato_id>/itens/<int:item_id>/fixacoes")
def lista_fixacoes(contrato_id, item_id):
    conn = db()
    contrato, item = safra_load_item(conn, contrato_id, item_id)
    if not contrato or not item:
        conn.close()
        return "Item comercial não encontrado", 404
    totals = safra_contract_item_totals(conn, item_id)
    fixacoes_total = conn.execute("SELECT COUNT(*) FROM fixacoes WHERE contrato_item_id=?", (item_id,)).fetchone()[0]
    pagination = build_pagination(
        request.args, fixacoes_total, endpoint="lista_fixacoes",
        fixed_args={"contrato_id": contrato_id, "item_id": item_id},
    )
    fixacoes = conn.execute("""
        SELECT * FROM fixacoes WHERE contrato_item_id=? ORDER BY data_fixacao DESC, id DESC
        LIMIT ? OFFSET ?
    """, (item_id, pagination["per_page"], pagination["offset"])).fetchall()
    conn.close()
    return render_template(
        "safra_fixacoes.html", contrato=contrato, item=item, totals=totals,
        fixacoes=fixacoes, fixacao=None, pagination=pagination,
    )


@app.route("/safra/contratos/<int:contrato_id>/itens/<int:item_id>/fixacoes/nova", methods=["GET", "POST"])
def nova_fixacao(contrato_id, item_id):
    conn = db()
    contrato, item = safra_load_item(conn, contrato_id, item_id)
    if not contrato or not item:
        conn.close()
        return "Item comercial não encontrado", 404
    if request.method == "POST":
        try:
            if contrato["status"] == STATUS_CONTRATO_COMERCIAL_CANCELADO:
                raise ValueError("Não é possível fixar item de contrato cancelado.")
            data = safra_fixation_form_data(request.form, item)
            totals = safra_contract_item_totals(conn, item_id)
            if data["volume_fixado"] > totals["volume_a_fixar"] + float(SALDO_TOLERANCE):
                raise ValueError(
                    f"A Fixação excede o volume a fixar ({totals['volume_a_fixar']:.3f})."
                )
            cursor = conn.execute("""
                INSERT INTO fixacoes
                    (contrato_item_id, data_fixacao, volume_fixado, quantidade_lotes, tela,
                     data_referencia_ny, ny_cents, premio, ajuste_preco, preco_unitario, moeda, observacao)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """, tuple(data.values()))
            fixation_id = cursor.lastrowid
            safra_auditoria(conn, "FIXACAO", fixation_id, "CRIADO", novos=data)
            conn.commit()
            conn.close()
            flash("Fixação cadastrada com sucesso.", "success")
            return redirect(url_for("lista_fixacoes", contrato_id=contrato_id, item_id=item_id))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Não foi possível cadastrar a Fixação.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
    totals = safra_contract_item_totals(conn, item_id)
    fixacoes_total = conn.execute("SELECT COUNT(*) FROM fixacoes WHERE contrato_item_id=?", (item_id,)).fetchone()[0]
    pagination = build_pagination(
        request.args, fixacoes_total, endpoint="lista_fixacoes",
        fixed_args={"contrato_id": contrato_id, "item_id": item_id},
    )
    fixacoes = conn.execute(
        "SELECT * FROM fixacoes WHERE contrato_item_id=? ORDER BY data_fixacao DESC, id DESC LIMIT ? OFFSET ?",
        (item_id, pagination["per_page"], pagination["offset"]),
    ).fetchall()
    conn.close()
    return render_template(
        "safra_fixacoes.html", contrato=contrato, item=item, totals=totals,
        fixacoes=fixacoes, fixacao=None, pagination=pagination,
    )


@app.route("/safra/contratos/<int:contrato_id>/itens/<int:item_id>/fixacoes/<int:fixacao_id>/editar", methods=["GET", "POST"])
def editar_fixacao(contrato_id, item_id, fixacao_id):
    conn = db()
    contrato, item = safra_load_item(conn, contrato_id, item_id)
    current = conn.execute("SELECT * FROM fixacoes WHERE id=? AND contrato_item_id=?", (fixacao_id, item_id)).fetchone()
    if not contrato or not item or not current:
        conn.close()
        return "Fixação não encontrada", 404
    if request.method == "POST":
        try:
            if current["status"] == STATUS_FIXACAO_CANCELADA:
                raise ValueError("Não é possível editar uma Fixação cancelada.")
            data = safra_fixation_form_data(request.form, item)
            totals = safra_contract_item_totals(conn, item_id)
            volume_disponivel = totals["volume_a_fixar"] + float(current["volume_fixado"] or 0)
            if data["volume_fixado"] > volume_disponivel + float(SALDO_TOLERANCE):
                raise ValueError(f"A Fixação excede o volume a fixar ({volume_disponivel:.3f}).")
            conn.execute("""
                UPDATE fixacoes SET data_fixacao=?, volume_fixado=?, quantidade_lotes=?, tela=?,
                    data_referencia_ny=?, ny_cents=?, premio=?, ajuste_preco=?, preco_unitario=?,
                    moeda=?, observacao=?, updated_at=CURRENT_TIMESTAMP WHERE id=?
            """, (
                data["data_fixacao"], data["volume_fixado"], data["quantidade_lotes"], data["tela"],
                data["data_referencia_ny"], data["ny_cents"], data["premio"], data["ajuste_preco"],
                data["preco_unitario"], data["moeda"], data["observacao"], fixacao_id,
            ))
            safra_auditoria(conn, "FIXACAO", fixacao_id, "ALTERADO", safra_row_dict(current), data)
            conn.commit()
            conn.close()
            flash("Fixação atualizada com sucesso.", "success")
            return redirect(url_for("lista_fixacoes", contrato_id=contrato_id, item_id=item_id))
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
        current = dict(request.form)
        current["id"] = fixacao_id
    totals = safra_contract_item_totals(conn, item_id)
    fixacoes_total = conn.execute("SELECT COUNT(*) FROM fixacoes WHERE contrato_item_id=?", (item_id,)).fetchone()[0]
    pagination = build_pagination(
        request.args, fixacoes_total, endpoint="lista_fixacoes",
        fixed_args={"contrato_id": contrato_id, "item_id": item_id},
    )
    fixacoes = conn.execute(
        "SELECT * FROM fixacoes WHERE contrato_item_id=? ORDER BY data_fixacao DESC, id DESC LIMIT ? OFFSET ?",
        (item_id, pagination["per_page"], pagination["offset"]),
    ).fetchall()
    conn.close()
    return render_template(
        "safra_fixacoes.html", contrato=contrato, item=item, totals=totals,
        fixacoes=fixacoes, fixacao=current, pagination=pagination,
    )


@app.route("/safra/contratos/<int:contrato_id>/itens/<int:item_id>/fixacoes/<int:fixacao_id>/cancelar", methods=["POST"])
def cancelar_fixacao(contrato_id, item_id, fixacao_id):
    conn = db()
    contrato, item = safra_load_item(conn, contrato_id, item_id)
    current = conn.execute("SELECT * FROM fixacoes WHERE id=? AND contrato_item_id=?", (fixacao_id, item_id)).fetchone()
    if not contrato or not item or not current:
        conn.close()
        return "Fixação não encontrada", 404
    try:
        if current["status"] == STATUS_FIXACAO_CANCELADA:
            raise ValueError("A Fixação já está cancelada.")
        conn.execute(
            "UPDATE fixacoes SET status=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
            (STATUS_FIXACAO_CANCELADA, fixacao_id),
        )
        safra_auditoria(conn, "FIXACAO", fixacao_id, "CANCELADO", safra_row_dict(current), {"status": STATUS_FIXACAO_CANCELADA})
        conn.commit()
        flash("Fixação cancelada com sucesso.", "success")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    finally:
        conn.close()
    return redirect(url_for("lista_fixacoes", contrato_id=contrato_id, item_id=item_id))


@app.route("/contexto-global", methods=["POST"])
def atualizar_contexto_global():
    conn = db()
    try:
        empresas, competencias = global_context_options(conn)
        partes = global_context_party_options(conn)
        empresa_raw = (request.form.get("global_empresa_id") or "").strip()
        periodo_raw = (request.form.get("global_competencia") or "").strip()
        party_raw = (request.form.get("global_cliente_contraparte") or "").strip()
        if empresa_raw:
            empresa_id = form_record_id(empresa_raw)
            if not empresa_id or empresa_id not in {row["id"] for row in empresas}:
                raise ValueError("A empresa selecionada para o contexto não é válida.")
            session[GLOBAL_CONTEXT_EMPRESA_KEY] = empresa_id
        else:
            session.pop(GLOBAL_CONTEXT_EMPRESA_KEY, None)
        if periodo_raw:
            if not any(item["key"] == periodo_raw for item in competencias):
                raise ValueError("A competência selecionada para o contexto não é válida.")
            session[GLOBAL_CONTEXT_COMPETENCIA_KEY] = periodo_raw
        else:
            session.pop(GLOBAL_CONTEXT_COMPETENCIA_KEY, None)
        if party_raw:
            party = _global_context_party_selection(party_raw, partes)
            if not party:
                raise ValueError("O Cliente/Contraparte selecionado não é válido ou não possui vínculos válidos.")
            session[GLOBAL_CONTEXT_PARTY_KEY] = party["key"]
        else:
            session.pop(GLOBAL_CONTEXT_PARTY_KEY, None)
        session.modified = True
    except ValueError as exc:
        flash(str(exc), "danger")
    finally:
        conn.close()
    target = (request.form.get("next") or "").strip()
    if not target.startswith("/") or target.startswith("//"):
        target = url_for("index")
    return redirect(target)


def dashboard_due_sorting(args):
    fields = {
        "numero_due": ("d.numero_due", "text"),
        "empresa": ("e.apelido", "text"),
        "chave_acesso": ("d.chave_acesso", "text"),
        "data_due": ("d.created_at", "date"),
        "cliente": ("d.cliente", "text"),
        "moeda": ("d.moeda", "text"),
        "valor_original": ("d.valor_original", "number"),
        "utilizado": (
            "COALESCE(SUM(CASE WHEN m.tipo IN ('UTILIZACAO','VINCULACAO') "
            "THEN m.valor ELSE -m.valor END),0)",
            "number",
        ),
        "saldo": (
            "d.valor_original - COALESCE(SUM(CASE WHEN m.tipo IN "
            "('UTILIZACAO','VINCULACAO') THEN m.valor ELSE -m.valor END),0)",
            "number",
        ),
        "status": ("d.status", "text"),
        "status_averbacao": ("d.status_averbacao", "text"),
    }
    return fields, *build_sorting(
        args, fields,
        sort_param="dues_sort", direction_param="dues_direction",
        page_param="dues_page", default_sort=None, default_direction="DESC",
    )


def dashboard_contract_sorting(args):
    fields = {
        "numero_contrato": ("c.numero_contrato", "text"),
        "categoria_cambio": ("c.categoria_cambio", "text"),
        "empresa": ("e.apelido", "text"),
        "banco": ("COALESCE(c.banco, c.banco_credito)", "text"),
        "data_contrato": ("c.data_contrato", "date"),
        "data_liquidacao": ("c.data_liquidacao", "date"),
        "cliente": ("c.cliente", "text"),
        "moeda": ("c.moeda", "text"),
        "valor_moeda": ("valor_moeda_consolidado", "number"),
        "vinculado": ("vinculado", "number"),
        "saldo": (
            f"CASE WHEN c.saldo_zerado_manual=1 OR c.categoria_cambio='{CATEGORIA_CAMBIO_FINANCEIRO}' "
            f"THEN 0 ELSE {contract_total_sql('c')} "
            f"- COALESCE(SUM(CASE WHEN m.tipo='VINCULACAO' THEN m.valor ELSE 0 END),0) "
            f"- {contract_financing_link_sql('c')} END",
            "number",
        ),
        "status": ("c.status", "text"),
    }
    return fields, *build_sorting(
        args, fields,
        sort_param="contratos_sort", direction_param="contratos_direction",
        page_param="contratos_page", default_sort=None, default_direction="DESC",
    )


def dashboard_currency_totals(rows, value_key="valor", count_key="quantidade"):
    """Consolida quantidades e valores por moeda para os indicadores do dashboard."""
    grouped = {}
    for row in rows:
        moeda = str(row["moeda"] or "-").strip().upper() or "-"
        item = grouped.setdefault(moeda, {
            "moeda": moeda,
            "quantidade": 0,
            "valor": Decimal("0"),
        })
        item["quantidade"] += int(row[count_key]) if count_key else 1
        item["valor"] += decimal_value(row[value_key])
    return [grouped[moeda] for moeda in sorted(grouped)]


def dashboard_contract_currency_totals(rows):
    """Consolida contratos pelo valor já calculado e pelo equivalente em BRL."""
    grouped = {}
    brl_total = Decimal("0")
    for row in rows:
        moeda = str(row["moeda"] or "-").strip().upper() or "-"
        item = grouped.setdefault(moeda, {
            "moeda": moeda,
            "quantidade": 0,
            "valor": Decimal("0"),
            "brl": Decimal("0"),
        })
        valor = decimal_value(row["valor_moeda"])
        item["quantidade"] += 1
        item["valor"] += valor
        valor_brl = report_brl_value({
            "valor_moeda": valor,
            "valor_reais": row["valor_reais"],
            "taxa_cambio": row["taxa_cambio"],
            "regra_conversao_brl": row["regra_conversao_brl"],
        })
        if valor_brl is not None:
            valor_brl = decimal_value(valor_brl)
            item["brl"] += valor_brl
            brl_total += valor_brl
    return [grouped[moeda] for moeda in sorted(grouped)], brl_total


@app.route("/")
def index():
    conn = db()
    due_global, due_global_params = global_context_sql("due", g.global_context)
    contract_global, contract_global_params = global_context_sql("contract", g.global_context)
    invoice_global, invoice_global_params = global_context_sql("invoice", g.global_context)
    invoice_mother_key = invoice_mother_id_sql("i", "d")
    due_scope_where = f"WHERE {due_global}" if due_global else ""
    contract_scope_where = f"WHERE {contract_global}" if contract_global else ""
    dues_total = conn.execute(
        "SELECT COUNT(*) FROM dues d " + due_scope_where,
        due_global_params,
    ).fetchone()[0]
    contratos_total = conn.execute(
        "SELECT COUNT(*) FROM contratos c " + contract_scope_where,
        contract_global_params,
    ).fetchone()[0]
    dues_sort_fields, dues_sort, dues_direction, dues_sort_links = dashboard_due_sorting(request.args)
    contratos_sort_fields, contratos_sort, contratos_direction, contratos_sort_links = dashboard_contract_sorting(request.args)
    dues_pagination = build_pagination(request.args, dues_total, page_param="dues_page", endpoint="index")
    contratos_pagination = build_pagination(request.args, contratos_total, page_param="contratos_page", endpoint="index")
    dues_order = (
        f"{sort_sql_term(dues_sort_fields[dues_sort][0], dues_direction, dues_sort_fields[dues_sort][1])}, "
        f"{empresa_order_sql('e')}, d.id {dues_direction}"
        if dues_sort else f"{empresa_order_sql('e')}, d.id DESC"
    )
    dues_params = list(due_global_params)
    dues = [decorate_due(row) for row in conn.execute(f"""
        SELECT d.*, e.apelido AS empresa_apelido,
               COALESCE(SUM(CASE WHEN m.tipo IN ('UTILIZACAO','VINCULACAO') THEN m.valor ELSE -m.valor END),0) AS utilizado
        FROM dues d
        LEFT JOIN due_movimentacoes m ON m.due_id=d.id
        LEFT JOIN empresas e ON e.cnpj=d.cnpj
        {due_scope_where}
        GROUP BY d.id ORDER BY {dues_order}
        LIMIT ? OFFSET ?
    """, dues_params + [dues_pagination["per_page"], dues_pagination["offset"]]).fetchall()]
    contratos_order = (
        f"{sort_sql_term(contratos_sort_fields[contratos_sort][0], contratos_direction, contratos_sort_fields[contratos_sort][1])}, "
        f"{empresa_order_sql('e')}, c.id {contratos_direction}"
        if contratos_sort else f"{empresa_order_sql('e')}, c.id DESC"
    )
    contratos_params = list(contract_global_params)
    contratos = [decorate_contract(row) for row in conn.execute(f"""
        SELECT c.*, e.apelido AS empresa_apelido,
               {contract_total_sql("c")} AS valor_moeda_consolidado,
               {contract_due_link_sql("c")} AS vinculado_due,
               COALESCE(SUM(CASE WHEN m.tipo='VINCULACAO' THEN m.valor ELSE 0 END),0)
               + {contract_financing_link_sql("c")} AS vinculado
        FROM contratos c
        LEFT JOIN due_movimentacoes m ON m.contrato_id=c.id
        LEFT JOIN empresas e ON e.cnpj=c.cnpj
        {contract_scope_where}
        GROUP BY c.id ORDER BY {contratos_order}
        LIMIT ? OFFSET ?
    """, contratos_params + [contratos_pagination["per_page"], contratos_pagination["offset"]]).fetchall()]
    due_unlinked_where = (
        f"WHERE {due_global} AND " if due_global else "WHERE "
    ) + "NOT EXISTS (SELECT 1 FROM due_contratos v WHERE v.due_id=d.id)"
    contract_unlinked_where = (
        f"{contract_global} AND " if contract_global else ""
    ) + "NOT EXISTS (SELECT 1 FROM due_contratos v WHERE v.contrato_id=c.id)"
    invoice_currency_rows = conn.execute(f"""
        SELECT i.moeda, COUNT(DISTINCT {invoice_mother_key}) AS quantidade,
               COALESCE(SUM(i.valor_moeda), 0) AS valor
        FROM invoices i
        LEFT JOIN invoice_desdobramentos d ON d.invoice_id=i.id
        """ + (f"WHERE {invoice_global}" if invoice_global else "") + """
        GROUP BY i.moeda
        ORDER BY i.moeda
    """, invoice_global_params).fetchall()
    due_currency_rows = conn.execute("""
        SELECT d.moeda, COUNT(*) AS quantidade,
               COALESCE(SUM(d.valor_original), 0) AS valor
        FROM dues d
        """ + due_scope_where + """
        GROUP BY d.moeda
        ORDER BY d.moeda
    """, due_global_params).fetchall()
    due_unlinked_currency_rows = conn.execute("""
        SELECT d.moeda, COUNT(*) AS quantidade,
               COALESCE(SUM(d.valor_original), 0) AS valor
        FROM dues d
        """ + due_unlinked_where + """
        GROUP BY d.moeda
        ORDER BY d.moeda
    """, due_global_params).fetchall()
    dues_valor_total = sum(
        (decimal_value(row["valor"]) for row in due_currency_rows),
        Decimal("0"),
    )
    dues_sem_vinculo_valor_total = sum(
        (decimal_value(row["valor"]) for row in due_unlinked_currency_rows),
        Decimal("0"),
    )
    contract_currency_rows = conn.execute(f"""
        SELECT c.moeda, {contract_total_sql("c")} AS valor_moeda,
               c.taxa_cambio, c.valor_reais, bl.regra_conversao_brl
        FROM contratos c
        LEFT JOIN contrapartes bl ON bl.id=c.banco_liquidacao_id
        {contract_scope_where}
    """, contract_global_params).fetchall()
    contract_unlinked_currency_rows = conn.execute(f"""
        SELECT c.moeda, {contract_total_sql("c")} AS valor_moeda,
               c.taxa_cambio, c.valor_reais, bl.regra_conversao_brl
        FROM contratos c
        LEFT JOIN contrapartes bl ON bl.id=c.banco_liquidacao_id
        WHERE {contract_unlinked_where}
          AND COALESCE(NULLIF(TRIM(c.categoria_cambio), ''), ?)<>?
    """, contract_global_params + [CATEGORIA_CAMBIO_EXPORTACAO, CATEGORIA_CAMBIO_FINANCEIRO]).fetchall()
    contratos_valores, contratos_brl = dashboard_contract_currency_totals(contract_currency_rows)
    contratos_sem_vinculo_valores, contratos_sem_vinculo_brl = dashboard_contract_currency_totals(
        contract_unlinked_currency_rows
    )
    dues_sem_vinculo_total = conn.execute(
        "SELECT COUNT(*) FROM dues d " + due_unlinked_where,
        due_global_params,
    ).fetchone()[0]
    contratos_sem_vinculo_total = conn.execute(f"""
        SELECT COUNT(*) FROM contratos c
        WHERE {contract_unlinked_where}
          AND COALESCE(NULLIF(TRIM(c.categoria_cambio), ''), ?)<>?
    """, contract_global_params + [CATEGORIA_CAMBIO_EXPORTACAO, CATEGORIA_CAMBIO_FINANCEIRO]).fetchone()[0]
    resumo = {
        "invoices": invoice_mother_count(
            conn,
            f"WHERE {invoice_global}" if invoice_global else "",
            invoice_global_params,
        ),
        "dues": dues_total,
        "contratos": contratos_total,
        "dues_sem_vinculo": dues_sem_vinculo_total,
        "contratos_sem_vinculo": contratos_sem_vinculo_total,
        "dues_sem_vinculo_percent": round(
            dues_sem_vinculo_valor_total * 100 / dues_valor_total, 1
        ) if dues_valor_total else 0,
        "contratos_sem_vinculo_percent": round(
            contratos_sem_vinculo_brl * 100 / contratos_brl, 1
        ) if contratos_brl else 0,
        "invoices_valores": dashboard_currency_totals(invoice_currency_rows),
        "dues_valores": dashboard_currency_totals(due_currency_rows),
        "contratos_valores": contratos_valores,
        "dues_sem_vinculo_valores": dashboard_currency_totals(due_unlinked_currency_rows),
        "contratos_sem_vinculo_valores": contratos_sem_vinculo_valores,
        "contratos_brl": contratos_brl,
        "contratos_sem_vinculo_brl": contratos_sem_vinculo_brl,
    }
    producao_global, producao_global_params = global_context_sql("production", g.global_context, "p")
    comercial_global, comercial_global_params = global_context_sql("commercial", g.global_context, "cc")
    producao_where = f"WHERE {producao_global}" if producao_global else ""
    comercial_where = f"WHERE {comercial_global} AND cc.status<>?" if comercial_global else "WHERE cc.status<>?"
    resumo_producao = conn.execute("""
        SELECT COALESCE(SUM(p.quantidade_estimada),0) AS estimada,
               COALESCE(SUM(p.quantidade_realizada),0) AS realizada,
               COUNT(*) AS registros
        FROM producoes p
    """ + producao_where, producao_global_params).fetchone()
    resumo_comercial = conn.execute("""
        WITH selecionados AS (
            SELECT cc.id
            FROM contratos_comerciais cc
            """ + comercial_where + """
        ), contratados AS (
            SELECT COALESCE(SUM(i.volume_contratado),0) AS contratado
            FROM contrato_comercial_itens i JOIN selecionados s ON s.id=i.contrato_id
        ), fixados AS (
            SELECT COALESCE(SUM(f.volume_fixado),0) AS fixado
            FROM fixacoes f
            JOIN contrato_comercial_itens i ON i.id=f.contrato_item_id
            JOIN selecionados s ON s.id=i.contrato_id
            WHERE f.status='ATIVA'
        )
        SELECT (SELECT contratado FROM contratados) AS contratado,
               (SELECT fixado FROM fixados) AS fixado,
               (SELECT COUNT(*) FROM selecionados) AS contratos
    """, comercial_global_params + [STATUS_CONTRATO_COMERCIAL_CANCELADO]).fetchone()
    resumo["producao_estimada"] = resumo_producao["estimada"]
    resumo["producao_realizada"] = resumo_producao["realizada"]
    resumo["producoes"] = resumo_producao["registros"]
    resumo["contratos_comerciais"] = resumo_comercial["contratos"]
    resumo["volume_contratado"] = resumo_comercial["contratado"]
    resumo["volume_fixado"] = resumo_comercial["fixado"]
    resumo["volume_a_fixar"] = max(0, float(resumo_comercial["contratado"] or 0) - float(resumo_comercial["fixado"] or 0))
    conn.close()
    return render_template("index.html", dues=dues, contratos=contratos, resumo=resumo,
                           dues_pagination=dues_pagination,
                           contratos_pagination=contratos_pagination,
                           dues_sort=dues_sort, dues_direction=dues_direction,
                           dues_sort_links=dues_sort_links,
                           contratos_sort=contratos_sort,
                           contratos_direction=contratos_direction,
                           contratos_sort_links=contratos_sort_links)

def contratos_filtros_valores(args):
    """Retorna os valores brutos dos filtros exibidos na lista de contratos."""
    return {
        "numero_contrato": (args.get("numero_contrato") or "").strip(),
        "empresa_id": form_record_id(args.get("empresa_id")),
        "cliente_id": form_record_id(args.get("cliente_id")),
        "categoria_cambio": (args.get("categoria_cambio") or "").strip(),
        "data_contrato_de": (args.get("data_contrato_de") or "").strip(),
        "data_contrato_ate": (args.get("data_contrato_ate") or "").strip(),
        "data_liquidacao_de": (args.get("data_liquidacao_de") or "").strip(),
        "data_liquidacao_ate": (args.get("data_liquidacao_ate") or "").strip(),
        "status": (args.get("status") or "").strip(),
    }


def contratos_filtros(args):
    filtros = contratos_filtros_valores(args)
    where, params = [], []
    if filtros["numero_contrato"]:
        where.append("c.numero_contrato LIKE ?")
        params.append(f"%{filtros['numero_contrato']}%")
    if filtros["empresa_id"]:
        where.append("e.id=?")
        params.append(filtros["empresa_id"])
    if filtros["cliente_id"]:
        where.append("c.cliente_id=?")
        params.append(filtros["cliente_id"])
    if filtros["categoria_cambio"]:
        if filtros["categoria_cambio"] not in CATEGORIAS_CAMBIO:
            raise ValueError(
                "Selecione uma Categoria Câmbio válida: "
                + ", ".join(CATEGORIAS_CAMBIO)
                + "."
            )
        where.append("COALESCE(NULLIF(TRIM(c.categoria_cambio), ''), ?) = ?")
        params.extend([CATEGORIA_CAMBIO_EXPORTACAO, filtros["categoria_cambio"]])
    if filtros["status"]:
        status_options = (STATUS_PENDENTE, STATUS_PARCIAL, STATUS_CONCLUIDO)
        if filtros["status"] not in status_options:
            raise ValueError(
                "Selecione um status válido: " + ", ".join(status_options) + "."
            )
        where.append("c.status=?")
        params.append(filtros["status"])

    datas = {
        "data_contrato_de": "c.data_contrato >= ?",
        "data_contrato_ate": "c.data_contrato <= ?",
        "data_liquidacao_de": "c.data_liquidacao >= ?",
        "data_liquidacao_ate": "c.data_liquidacao <= ?",
    }
    datas_parseadas = {}
    for campo, expressao in datas.items():
        valor = filtros[campo]
        if valor:
            datas_parseadas[campo] = parse_date(valor)
            where.append(expressao)
            params.append(datas_parseadas[campo])

    for inicio, fim, descricao in (
        ("data_contrato_de", "data_contrato_ate", "Data do contrato"),
        ("data_liquidacao_de", "data_liquidacao_ate", "Data de liquidação"),
    ):
        if (
            inicio in datas_parseadas
            and fim in datas_parseadas
            and datas_parseadas[inicio] > datas_parseadas[fim]
        ):
            raise ValueError(
                f"O período de {descricao} não pode ter a data inicial posterior à data final."
            )

    clause = " WHERE " + " AND ".join(where) if where else ""
    return filtros, clause, params


def contratos_sorting(args):
    sort_fields = {
        "numero_contrato": ("c.numero_contrato", "text"),
        "categoria_cambio": ("c.categoria_cambio", "text"),
        "previsao_embarque": ("previsao_embarque_dias_exibicao", "number"),
        "banco_credito": ("COALESCE(c.banco_credito, c.banco)", "text"),
        "banco_liquidacao": (
            "COALESCE(c.banco_liquidacao, c.banco_credito, c.banco)",
            "text",
        ),
        "data_contrato": ("c.data_contrato", "date"),
        "data_liquidacao": ("c.data_liquidacao", "date"),
        "cliente": ("c.cliente", "text"),
        "moeda": ("c.moeda", "text"),
        "valor_moeda": ("valor_moeda_consolidado", "number"),
        "taxa_cambio": ("c.taxa_cambio", "number"),
        "vinculado": ("vinculado", "number"),
        "saldo": (
            f"CASE WHEN c.saldo_zerado_manual=1 OR c.categoria_cambio='{CATEGORIA_CAMBIO_FINANCEIRO}' "
            f"THEN 0 ELSE {contract_total_sql('c')} "
            f"- COALESCE(SUM(CASE WHEN m.tipo='VINCULACAO' THEN m.valor ELSE 0 END),0) "
            f"- {contract_financing_link_sql('c')} END",
            "number",
        ),
        "status": ("c.status", "text"),
    }
    sort, direction, sort_links = build_sorting(
        args, sort_fields, default_sort=None, default_direction="DESC"
    )
    return sort_fields, sort, direction, sort_links


def contratos_order_sql(sort_fields, sort, direction):
    if not sort:
        return f"{empresa_order_sql('e')}, c.id DESC"
    expression, kind = sort_fields[sort]
    term = sort_sql_term(expression, direction, kind)
    return f"{term}, {empresa_order_sql('e')}, c.id {direction}"

def consulta_contratos(conn, args, paginate=False):
    filtros, clause, params = contratos_filtros(args)
    global_clause, global_params = global_context_sql("contract", g.global_context)
    if global_clause:
        clause = f"{clause} AND {global_clause}" if clause else f" WHERE {global_clause}"
        params = list(params) + global_params
    sort_fields, sort, direction, _ = contratos_sorting(args)
    pagination = None
    query_params = list(params)
    limit_clause = ""
    if paginate:
        total = conn.execute(f"""
            SELECT COUNT(DISTINCT c.id)
            FROM contratos c
            LEFT JOIN empresas e ON REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.cnpj,''),'.',''),'/',''),'-',''),' ','')=e.cnpj
            {clause}
        """, params).fetchone()[0]
        pagination = build_pagination(args, total, endpoint="lista_contratos")
        limit_clause = " LIMIT ? OFFSET ?"
        query_params.extend([pagination["per_page"], pagination["offset"]])
    query = f"""
        SELECT c.*, e.id AS empresa_id_filtro, e.razao_social AS empresa_razao_social,
               e.apelido AS empresa_apelido, comp.descricao AS competencia_descricao,
               COALESCE(
                   (SELECT h.previsao_embarque_dias
                    FROM fechamentos h
                    WHERE h.contrato_id=c.id
                    ORDER BY h.id DESC LIMIT 1),
                   c.previsao_embarque_dias
               ) AS previsao_embarque_dias_exibicao,
               {contract_total_sql("c")} AS valor_moeda_consolidado,
                {contract_due_link_sql("c")} AS vinculado_due,
               COALESCE(SUM(CASE WHEN m.tipo='VINCULACAO' THEN m.valor ELSE 0 END),0)
               + {contract_financing_link_sql("c")} AS vinculado
        FROM contratos c
        LEFT JOIN empresas e ON REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.cnpj,''),'.',''),'/',''),'-',''),' ','')=e.cnpj
        LEFT JOIN competencias comp ON comp.id=c.competencia_id
        LEFT JOIN due_movimentacoes m ON m.contrato_id=c.id
        {clause}
        GROUP BY c.id ORDER BY {contratos_order_sql(sort_fields, sort, direction)}{limit_clause}
    """
    rows = conn.execute(query, query_params).fetchall()
    return (rows, filtros, pagination) if paginate else (rows, filtros)

@app.route("/contratos")
def lista_contratos():
    conn = db()
    filtros = contratos_filtros_valores(request.args)
    sort_fields, sort, direction, sort_links = contratos_sorting(request.args)
    try:
        rows, filtros, pagination = consulta_contratos(conn, request.args, paginate=True)
    except ValueError as exc:
        flash(str(exc), "danger")
        rows = []
        pagination = build_pagination(request.args, 0, endpoint="lista_contratos")
    contratos = [decorate_contract(row) for row in rows]
    empresas = conn.execute("SELECT id, razao_social, apelido, cnpj, prioridade FROM empresas ORDER BY " + empresa_order_sql()).fetchall()
    clientes = clientes_for_form(conn)
    conn.close()
    return render_template(
        "contratos.html",
        contratos=contratos,
        empresas=empresas,
        clientes=clientes,
        categorias_cambio=CATEGORIAS_CAMBIO,
        status_options=(STATUS_PENDENTE, STATUS_PARCIAL, STATUS_CONCLUIDO),
        pagination=pagination,
        sort=sort,
        direction=direction,
        sort_links=sort_links,
        **filtros,
    )


def _analise_saldos_publica(item):
    return {
        key: value for key, value in item.items()
        if not key.startswith("_")
    }


def _analise_saldos_sort_value(item, sort):
    if sort == "empresa":
        prioridade = item.get("_empresa_prioridade")
        try:
            prioridade = int(prioridade) if prioridade is not None else None
        except (TypeError, ValueError):
            prioridade = None
        return prioridade, item.get("_empresa_id") or 0
    if sort == "cliente":
        return normalize_client_name_key(item.get("cliente"))
    if sort == "moeda":
        return str(item.get("moeda") or "").strip().upper()
    if sort == "saldo_due":
        return decimal_value(item.get("saldo_due"))
    if sort == "saldo_contrato":
        return decimal_value(item.get("saldo_contrato"))
    return decimal_value(item.get("saldo_compativel"))


def _ordenar_analise_saldos(items, sort, direction):
    items = list(items)
    reverse = direction == "DESC"
    if sort == "empresa":
        configured = [item for item in items if item.get("_empresa_prioridade") is not None]
        unconfigured = [item for item in items if item.get("_empresa_prioridade") is None]
        configured.sort(key=lambda item: _analise_saldos_sort_value(item, sort), reverse=reverse)
        unconfigured.sort(key=lambda item: item.get("_empresa_id") or 0, reverse=reverse)
        return configured + unconfigured

    populated = [item for item in items if _analise_saldos_sort_value(item, sort) not in (None, "")]
    empty = [item for item in items if _analise_saldos_sort_value(item, sort) in (None, "")]
    populated.sort(key=lambda item: _analise_saldos_sort_value(item, sort), reverse=reverse)
    return populated + empty


def analise_saldos_sorting(args):
    fields = {
        "empresa": ("empresa", "text"),
        "cliente": ("cliente", "text"),
        "moeda": ("moeda", "text"),
        "saldo_due": ("saldo_due", "number"),
        "saldo_contrato": ("saldo_contrato", "number"),
        "saldo_compativel": ("saldo_compativel", "number"),
    }
    return fields, *build_sorting(
        args,
        fields,
        default_sort="empresa",
        default_direction="ASC",
    )


def _analise_vinculos_sort_value(item, sort):
    if sort == "empresa":
        prioridade = item.get("_empresa_prioridade")
        try:
            prioridade = int(prioridade) if prioridade is not None else None
        except (TypeError, ValueError):
            prioridade = None
        return prioridade, item.get("_empresa_id") or 0
    if sort == "moeda":
        return str(item.get("moeda") or "").strip().upper()
    return decimal_value(item.get(sort))


def _ordenar_analise_vinculos(items, sort, direction):
    items = list(items)
    reverse = direction == "DESC"
    if sort == "empresa":
        configured = [item for item in items if item.get("_empresa_prioridade") is not None]
        unconfigured = [item for item in items if item.get("_empresa_prioridade") is None]
        configured.sort(key=lambda item: _analise_vinculos_sort_value(item, sort), reverse=reverse)
        unconfigured.sort(key=lambda item: item.get("_empresa_id") or 0, reverse=reverse)
        return configured + unconfigured

    items.sort(key=lambda item: _analise_vinculos_sort_value(item, sort), reverse=reverse)
    return items


def analise_vinculos_sorting(args):
    fields = {
        "empresa": ("empresa", "text"),
        "moeda": ("moeda", "text"),
        "total_due": ("total_due", "number"),
        "total_contrato": ("total_contrato", "number"),
        "total_due_vinculado": ("total_due_vinculado", "number"),
        "saldo_due": ("saldo_due", "number"),
        "saldo_contrato": ("saldo_contrato", "number"),
    }
    return fields, *build_sorting(
        args,
        fields,
        default_sort="empresa",
        default_direction="ASC",
    )


def _montar_analise_vinculos(conn):
    """Monta a consolidação de vínculos sem persistir ou alterar registros."""
    context = getattr(g, "global_context", {}) or {}
    selected_party = next(
        (
            item for item in context.get("partes", [])
            if item.get("key") == context.get("party_key")
        ),
        None,
    )
    result = {
        "linhas": [],
        "totais_gerais": [],
        "sem_selecao": selected_party is None,
        "parte_selecionada": selected_party,
    }
    if selected_party is None:
        return result

    due_global, due_global_params = global_context_sql("due", context)
    contract_global, contract_global_params = global_context_sql("contract", context)
    due_filters = ["d.status_averbacao = ?"]
    due_params = [STATUS_AVERBACAO_SIM]
    if due_global:
        due_filters.append(due_global)
        due_params.extend(due_global_params)
    due_clause = " WHERE " + " AND ".join(due_filters)
    contract_clause = f" WHERE {contract_global}" if contract_global else ""
    normalized_due_cnpj = _global_normalized_cnpj_sql("d.cnpj")
    normalized_contract_cnpj = _global_normalized_cnpj_sql("c.cnpj")
    normalized_company_cnpj = _global_normalized_cnpj_sql("e.cnpj")
    valid_contract_link = (
        "CASE WHEN m.tipo='VINCULACAO' AND "
        "(m.due_id IS NULL OR linked_due.status_averbacao=?) "
        "THEN m.valor ELSE 0 END"
    )

    due_rows = conn.execute(f"""
        SELECT d.*, e.id AS analise_empresa_id,
               e.razao_social AS analise_empresa_razao_social,
               e.apelido AS analise_empresa_apelido,
               e.prioridade AS analise_empresa_prioridade,
               cl.nome AS analise_cliente_nome,
               COALESCE(SUM({movement_effect_sql('m')}), 0) AS utilizado,
               COALESCE(SUM(CASE WHEN m.tipo='VINCULACAO' THEN m.valor ELSE 0 END), 0)
                   AS total_vinculado
        FROM dues d
        JOIN empresas e ON {normalized_due_cnpj}={normalized_company_cnpj}
        LEFT JOIN clientes cl ON cl.id=d.cliente_id
        LEFT JOIN due_movimentacoes m ON m.due_id=d.id
        {due_clause}
        GROUP BY d.id
    """, due_params).fetchall()
    dues = [decorate_due(row) for row in due_rows]
    for due, row in zip(dues, due_rows):
        due["total_vinculado"] = decimal_value(row["total_vinculado"])

    contract_rows = conn.execute(f"""
        SELECT c.*, e.id AS analise_empresa_id,
               e.razao_social AS analise_empresa_razao_social,
               e.apelido AS analise_empresa_apelido,
               e.prioridade AS analise_empresa_prioridade,
               cl.nome AS analise_cliente_nome,
               comp.descricao AS competencia_descricao,
               {contract_total_sql("c")} AS valor_moeda_consolidado,
               COALESCE(SUM({valid_contract_link}), 0) AS vinculado_due,
               COALESCE(SUM({valid_contract_link}), 0)
               + {contract_financing_link_sql("c")} AS vinculado
        FROM contratos c
        JOIN empresas e ON {normalized_contract_cnpj}={normalized_company_cnpj}
        LEFT JOIN clientes cl ON cl.id=c.cliente_id
        LEFT JOIN competencias comp ON comp.id=c.competencia_id
        LEFT JOIN due_movimentacoes m ON m.contrato_id=c.id
        LEFT JOIN dues linked_due ON linked_due.id=m.due_id
        {contract_clause}
        GROUP BY c.id
    """, [STATUS_AVERBACAO_SIM, STATUS_AVERBACAO_SIM, *contract_global_params]).fetchall()
    contratos = [decorate_contract(row) for row in contract_rows]
    contratos = [
        contrato for contrato in contratos
        if contrato["categoria_cambio"] != CATEGORIA_CAMBIO_FINANCEIRO
        and not contrato["saldo_zerado_manual"]
    ]

    groups = {}

    def group_for(record):
        key = (
            record.get("analise_empresa_id"),
            str(record.get("moeda") or "").strip().upper(),
        )
        return groups.setdefault(key, {
            "empresa": (
                record.get("analise_empresa_apelido")
                or record.get("analise_empresa_razao_social")
            ),
            "moeda": key[1],
            "total_due": Decimal("0"),
            "total_contrato": Decimal("0"),
            "total_due_vinculado": Decimal("0"),
            "saldo_due": Decimal("0"),
            "saldo_contrato": Decimal("0"),
            "_empresa_id": key[0],
            "_empresa_prioridade": record.get("analise_empresa_prioridade"),
        })

    for due in dues:
        group = group_for(due)
        group["total_due"] += decimal_value(due.get("valor_original"))
        group["total_due_vinculado"] += decimal_value(due.get("total_vinculado"))
        group["saldo_due"] += decimal_value(due.get("saldo"))

    for contrato in contratos:
        group = group_for(contrato)
        group["total_contrato"] += decimal_value(contrato.get("valor_moeda"))
        group["saldo_contrato"] += decimal_value(contrato.get("saldo"))

    linhas = [
        group for group in groups.values()
        if group["saldo_due"] > SALDO_TOLERANCE
        or group["saldo_contrato"] > SALDO_TOLERANCE
    ]
    result["linhas"] = linhas

    if not context.get("empresa_id"):
        totals_by_currency = {}
        for group in linhas:
            total = totals_by_currency.setdefault(group["moeda"], {
                "empresa": "TOTAL GERAL",
                "moeda": group["moeda"],
                "total_due": Decimal("0"),
                "total_contrato": Decimal("0"),
                "total_due_vinculado": Decimal("0"),
                "saldo_due": Decimal("0"),
                "saldo_contrato": Decimal("0"),
            })
            for key in (
                "total_due", "total_contrato", "total_due_vinculado",
                "saldo_due", "saldo_contrato",
            ):
                total[key] += group[key]
        result["totais_gerais"] = [
            totals_by_currency[currency]
            for currency in sorted(totals_by_currency)
        ]
    return result


def _montar_analise_saldos(conn):
    """Monta a análise sem persistir ou alterar vínculos."""
    due_global, due_global_params = global_context_sql("due", g.global_context)
    contract_global, contract_global_params = global_context_sql("contract", g.global_context)
    due_filters = ["d.status_averbacao = ?"]
    due_params = [STATUS_AVERBACAO_SIM]
    if due_global:
        due_filters.append(due_global)
        due_params.extend(due_global_params)
    due_clause = " WHERE " + " AND ".join(due_filters)
    contract_clause = f" WHERE {contract_global}" if contract_global else ""
    normalized_due_cnpj = _global_normalized_cnpj_sql("d.cnpj")
    normalized_contract_cnpj = _global_normalized_cnpj_sql("c.cnpj")
    normalized_company_cnpj = _global_normalized_cnpj_sql("e.cnpj")

    due_rows = conn.execute(f"""
        SELECT d.*, e.id AS analise_empresa_id,
               e.razao_social AS analise_empresa_razao_social,
               e.apelido AS analise_empresa_apelido,
               e.prioridade AS analise_empresa_prioridade,
               cl.nome AS analise_cliente_nome,
               COALESCE(SUM({movement_effect_sql('m')}), 0) AS utilizado
        FROM dues d
        JOIN empresas e ON {normalized_due_cnpj}={normalized_company_cnpj}
        LEFT JOIN clientes cl ON cl.id=d.cliente_id
        LEFT JOIN due_movimentacoes m ON m.due_id=d.id
        {due_clause}
        GROUP BY d.id
    """, due_params).fetchall()
    dues = [decorate_due(row) for row in due_rows]
    dues = [due for due in dues if due["saldo"] > SALDO_TOLERANCE]

    contract_rows = conn.execute(f"""
        SELECT c.*, e.id AS analise_empresa_id,
               e.razao_social AS analise_empresa_razao_social,
               e.apelido AS analise_empresa_apelido,
               e.prioridade AS analise_empresa_prioridade,
               cl.nome AS analise_cliente_nome,
               comp.descricao AS competencia_descricao,
               {contract_total_sql("c")} AS valor_moeda_consolidado,
                {contract_due_link_sql("c")} AS vinculado_due,
               COALESCE(SUM(CASE WHEN m.tipo='VINCULACAO' THEN m.valor ELSE 0 END), 0)
               + {contract_financing_link_sql("c")} AS vinculado
        FROM contratos c
        JOIN empresas e ON {normalized_contract_cnpj}={normalized_company_cnpj}
        LEFT JOIN clientes cl ON cl.id=c.cliente_id
        LEFT JOIN competencias comp ON comp.id=c.competencia_id
        LEFT JOIN due_movimentacoes m ON m.contrato_id=c.id
        {contract_clause}
        GROUP BY c.id
    """, contract_global_params).fetchall()
    contratos = [decorate_contract(row) for row in contract_rows]
    contratos = [contrato for contrato in contratos if contrato["saldo"] > SALDO_TOLERANCE]
    saldo_due_aberto = sum((due["saldo"] for due in dues), Decimal("0"))
    saldo_contratos_aberto = sum(
        (contrato["saldo"] for contrato in contratos), Decimal("0")
    )

    existing_links = {
        (row["due_id"], row["contrato_id"])
        for row in conn.execute("""
            SELECT due_id, contrato_id FROM due_contratos
            UNION
            SELECT due_id, contrato_id
            FROM due_movimentacoes
            WHERE tipo='VINCULACAO' AND contrato_id IS NOT NULL
        """).fetchall()
    }

    def compatibility_key(record):
        company_id = record.get("analise_empresa_id")
        currency = str(record.get("moeda") or "").strip().upper()
        client_id = record.get("cliente_id")
        if client_id is not None:
            client_key = ("id", client_id)
        else:
            client_name = normalize_client_name_key(record.get("cliente"))
            if not client_name:
                return None
            client_key = ("nome", client_name)
        return (company_id, currency, *client_key)

    groups = {}
    due_group_by_id = {}
    contract_group_by_id = {}

    def group_for(key):
        return groups.setdefault(key, {
            "empresa_id": key[0],
            "cliente_key": key[2:],
            "empresa": None,
            "empresa_prioridade": None,
            "cliente": None,
            "moeda": key[1],
            "saldo_due": Decimal("0"),
            "saldo_contrato": Decimal("0"),
            "due_ids": set(),
            "contrato_ids": set(),
            "dues": [],
            "contratos": [],
            "_data_contrato": None,
        })

    for due in dues:
        key = compatibility_key(due)
        if key is None:
            continue
        group = group_for(key)
        group["saldo_due"] += due["saldo"]
        group["due_ids"].add(due["id"])
        group["dues"].append(due)
        due_group_by_id[due["id"]] = key
        group["empresa"] = (
            group["empresa"] or due.get("analise_empresa_apelido") or
            due.get("analise_empresa_razao_social")
        )
        group["cliente"] = (
            group["cliente"] or due.get("analise_cliente_nome") or due.get("cliente")
        )
        if group["empresa_prioridade"] is None:
            group["empresa_prioridade"] = due.get("analise_empresa_prioridade")

    for contrato in contratos:
        key = compatibility_key(contrato)
        if key is None:
            continue
        group = group_for(key)
        group["saldo_contrato"] += contrato["saldo"]
        group["contrato_ids"].add(contrato["id"])
        group["contratos"].append(contrato)
        contract_group_by_id[contrato["id"]] = key
        group["empresa"] = (
            group["empresa"] or contrato.get("analise_empresa_apelido") or
            contrato.get("analise_empresa_razao_social")
        )
        group["cliente"] = (
            group["cliente"] or contrato.get("analise_cliente_nome") or contrato.get("cliente")
        )
        if group["empresa_prioridade"] is None:
            group["empresa_prioridade"] = contrato.get("analise_empresa_prioridade")
        data_contrato = normalize_date(contrato.get("data_contrato"))
        if data_contrato is not None and (
            group["_data_contrato"] is None or data_contrato < group["_data_contrato"]
        ):
            group["_data_contrato"] = data_contrato

    linked_counts = {}
    for due_id, contrato_id in existing_links:
        due_key = due_group_by_id.get(due_id)
        if due_key is not None and contract_group_by_id.get(contrato_id) == due_key:
            linked_counts[due_key] = linked_counts.get(due_key, 0) + 1

    suggestions = []
    for key, group in groups.items():
        if (
            group["saldo_due"] <= SALDO_TOLERANCE or
            group["saldo_contrato"] <= SALDO_TOLERANCE
        ):
            continue
        possible_pairs = len(group["due_ids"]) * len(group["contrato_ids"])
        if linked_counts.get(key, 0) >= possible_pairs:
            continue
        suggestions.append({
            "empresa": group["empresa"],
            "cliente": group["cliente"],
            "moeda": group["moeda"],
            "saldo_due": group["saldo_due"],
            "saldo_contrato": group["saldo_contrato"],
            "saldo_compativel": min(group["saldo_due"], group["saldo_contrato"]),
            "_empresa_id": group["empresa_id"],
            "_empresa_prioridade": group["empresa_prioridade"],
            "_cliente_key": group["cliente_key"],
            "_group_key": key,
            "_data_contrato": group["_data_contrato"],
        })

    suggestions.sort(key=lambda item: (
        -item["saldo_compativel"],
        item["_data_contrato"] is None,
        item["_data_contrato"] or "",
        normalize_client_name_key(item["empresa"]),
        normalize_client_name_key(item["cliente"]),
        item["moeda"],
    ))
    for item in suggestions:
        item.pop("_data_contrato", None)
    resumo = {
        "saldo_due_aberto": saldo_due_aberto,
        "saldo_contratos_aberto": saldo_contratos_aberto,
        "saldo_due_compativel": sum(
            (item["saldo_due"] for item in suggestions), Decimal("0")
        ),
        "saldo_contratos_compativel": sum(
            (item["saldo_contrato"] for item in suggestions), Decimal("0")
        ),
        "saldo_a_vincular": sum(
            (item["saldo_compativel"] for item in suggestions), Decimal("0")
        ),
    }
    resumo["saldo_contratos_fora_tabela"] = (
        resumo["saldo_contratos_aberto"] - resumo["saldo_contratos_compativel"]
    )

    def aggregate_rows(key_getter, label_key):
        aggregated = {}
        for item in suggestions:
            key = key_getter(item)
            summary = aggregated.setdefault(key, {
                "empresa": item["empresa"] if label_key == "empresa" else None,
                "cliente": item["cliente"] if label_key == "cliente" else None,
                "moeda": item["moeda"],
                "saldo_due": Decimal("0"),
                "saldo_contrato": Decimal("0"),
                "saldo_compativel": Decimal("0"),
                "_empresa_id": item.get("_empresa_id"),
                "_empresa_prioridade": item.get("_empresa_prioridade"),
                "_cliente_key": item.get("_cliente_key"),
            })
            summary["saldo_due"] += item["saldo_due"]
            summary["saldo_contrato"] += item["saldo_contrato"]
            summary["saldo_compativel"] += item["saldo_compativel"]
            if label_key == "cliente":
                current_company_order = (
                    summary.get("_empresa_prioridade") is None,
                    summary.get("_empresa_prioridade") or 0,
                    summary.get("_empresa_id") or 0,
                )
                candidate_company_order = (
                    item.get("_empresa_prioridade") is None,
                    item.get("_empresa_prioridade") or 0,
                    item.get("_empresa_id") or 0,
                )
                if candidate_company_order < current_company_order:
                    summary["_empresa_id"] = item.get("_empresa_id")
                    summary["_empresa_prioridade"] = item.get("_empresa_prioridade")
        return list(aggregated.values())

    totais_cliente_moeda = aggregate_rows(
        lambda item: (item["_cliente_key"], item["moeda"]),
        "cliente",
    )
    totais_empresa_moeda = aggregate_rows(
        lambda item: (item["_empresa_id"], item["moeda"]),
        "empresa",
    )

    details_by_client = {}
    for item in suggestions:
        group = groups[item["_group_key"]]
        client_key = item["_cliente_key"]
        detail = details_by_client.setdefault(client_key, {
            "cliente": item["cliente"],
            "saldo_due": Decimal("0"),
            "saldo_contrato": Decimal("0"),
            "saldo_compativel": Decimal("0"),
            "grupos": [],
        })
        detail["saldo_due"] += item["saldo_due"]
        detail["saldo_contrato"] += item["saldo_contrato"]
        detail["saldo_compativel"] += item["saldo_compativel"]

        contratos_detalhe = sorted(
            (
                {
                    "numero": contrato.get("numero_contrato"),
                    "data": contrato.get("data_contrato"),
                    "saldo": contrato["saldo"],
                    "_id": contrato.get("id"),
                }
                for contrato in group["contratos"]
            ),
            key=lambda contrato: (
                normalize_date(contrato.get("data")) is None,
                normalize_date(contrato.get("data")) or "",
                contrato.get("_id") or 0,
            ),
        )
        dues_detalhe = sorted(
            (
                {
                    "numero": due.get("numero_due"),
                    "data": due.get("data_due") or due.get("created_at"),
                    "saldo": due["saldo"],
                    "_id": due.get("id"),
                }
                for due in group["dues"]
            ),
            key=lambda due: (
                normalize_date(due.get("data")) is None,
                normalize_date(due.get("data")) or "",
                due.get("_id") or 0,
            ),
        )
        detail["grupos"].append({
            "empresa": item["empresa"],
            "moeda": item["moeda"],
            "saldo_due": item["saldo_due"],
            "saldo_contrato": item["saldo_contrato"],
            "saldo_compativel": item["saldo_compativel"],
            "contratos": contratos_detalhe,
            "dues": dues_detalhe,
            "_empresa_prioridade": item.get("_empresa_prioridade"),
            "_empresa_id": item.get("_empresa_id"),
        })

    detail_list = []
    for index, (client_key, detail) in enumerate(sorted(
        details_by_client.items(),
        key=lambda entry: normalize_client_name_key(entry[1].get("cliente")),
    ), start=1):
        detail["id"] = f"saldo-cliente-{index}"
        detail["grupos"].sort(key=lambda group: (
            group.get("_empresa_prioridade") is None,
            group.get("_empresa_prioridade") or 0,
            group.get("_empresa_id") or 0,
            group.get("moeda") or "",
        ))
        detail_list.append(detail)
        for item in suggestions:
            if item["_cliente_key"] == client_key:
                item["_detail_id"] = detail["id"]
        for item in totais_cliente_moeda:
            if item["_cliente_key"] == client_key:
                item["_detail_id"] = detail["id"]

    return {
        "sugestoes": suggestions,
        "resumo": resumo,
        "totais_cliente_moeda": totais_cliente_moeda,
        "totais_empresa_moeda": totais_empresa_moeda,
        "detalhes_clientes": detail_list,
    }


def consulta_analise_saldos(conn, incluir_resumo=False):
    dados = _montar_analise_saldos(conn)
    suggestions = [_analise_saldos_publica(item) for item in dados["sugestoes"]]
    if incluir_resumo:
        return suggestions, dados["resumo"]
    return suggestions


@app.route("/contratos/analise-saldos")
def analise_saldos_contratos():
    conn = db()
    try:
        dados = _montar_analise_saldos(conn)
    finally:
        conn.close()
    _, sort, direction, sort_links = analise_saldos_sorting(request.args)
    principal_rows = _ordenar_analise_saldos(
        dados["totais_cliente_moeda"], sort, direction
    )
    pagination = build_pagination(
        request.args, len(principal_rows), endpoint="analise_saldos_contratos"
    )
    start = pagination["offset"]
    visible_principal_rows = principal_rows[start:start + pagination["per_page"]]
    visible_detail_ids = {
        item.get("_detail_id") for item in visible_principal_rows
    }
    visible_details = [
        detail for detail in dados["detalhes_clientes"]
        if detail["id"] in visible_detail_ids
    ]
    return render_template(
        "contratos_analise_saldos.html",
        total_sugestoes=len(principal_rows),
        resumo=dados["resumo"],
        totais_cliente_moeda=visible_principal_rows,
        totais_empresa_moeda=dados["totais_empresa_moeda"],
        detalhes_clientes=visible_details,
        sort=sort,
        direction=direction,
        sort_links=sort_links,
        pagination=pagination,
    )


@app.route("/contratos/analise-vinculos")
def analise_vinculos_contratos():
    conn = db()
    try:
        dados = _montar_analise_vinculos(conn)
    finally:
        conn.close()

    _, sort, direction, sort_links = analise_vinculos_sorting(request.args)
    principal_rows = _ordenar_analise_vinculos(
        dados["linhas"], sort, direction
    )
    pagination = build_pagination(
        request.args,
        len(principal_rows),
        endpoint="analise_vinculos_contratos",
    )
    start = pagination["offset"]
    visible_rows = principal_rows[start:start + pagination["per_page"]]
    return render_template(
        "contratos_analise_vinculos.html",
        linhas=visible_rows,
        totais_gerais=dados["totais_gerais"],
        total_linhas=len(principal_rows),
        sem_selecao=dados["sem_selecao"],
        parte_selecionada=dados["parte_selecionada"],
        sort=sort,
        direction=direction,
        sort_links=sort_links,
        pagination=pagination,
    )

@app.route("/contratos/excluir-lote", methods=["POST"])
def excluir_contratos_lote():
    conn = db()
    try:
        contrato_ids = selected_record_ids(request.form)
        conn.execute("BEGIN IMMEDIATE")
        ensure_existing_record_ids(conn, "contratos", contrato_ids, "contratos")
        placeholders = ",".join("?" for _ in contrato_ids)
        invoice_links = conn.execute(f"""
            SELECT COUNT(*)
            FROM invoice_contrato_cambio
            WHERE contrato_id IN ({placeholders})
        """, contrato_ids).fetchone()[0]
        fechamento_links = conn.execute(f"""
            SELECT COUNT(*)
            FROM fechamentos_cambio
            WHERE contrato_id IN ({placeholders})
        """, contrato_ids).fetchone()[0]
        central_links = conn.execute(f"""
            SELECT COUNT(*)
            FROM fechamentos
            WHERE contrato_id IN ({placeholders})
        """, contrato_ids).fetchone()[0]
        if invoice_links or fechamento_links or central_links:
            raise ValueError("Contratos Câmbio derivados de Invoices devem ser excluídos pelos vínculos da própria Invoice.")
        due_rows = conn.execute(f"""
            SELECT DISTINCT due_id
            FROM due_movimentacoes
            WHERE contrato_id IN ({placeholders})
            UNION
            SELECT DISTINCT due_id
            FROM due_contratos
            WHERE contrato_id IN ({placeholders})
        """, contrato_ids + contrato_ids).fetchall()
        due_ids = [row[0] for row in due_rows]

        conn.execute(f"""
            DELETE FROM due_movimentacoes
            WHERE contrato_id IN ({placeholders})
               OR due_contrato_id IN (
                   SELECT id FROM due_contratos WHERE contrato_id IN ({placeholders})
               )
        """, contrato_ids + contrato_ids)
        conn.execute(f"DELETE FROM due_contratos WHERE contrato_id IN ({placeholders})", contrato_ids)
        conn.execute(f"DELETE FROM contratos WHERE id IN ({placeholders})", contrato_ids)
        recalculate_statuses(conn, due_ids=due_ids, contrato_ids=[])
        conn.commit()
        flash(f"{len(contrato_ids)} Contrato(s) Câmbio excluído(s) com sucesso.", "success")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    except (sqlite3.Error, OverflowError):
        conn.rollback()
        flash("Não foi possível concluir a exclusão dos Contratos Câmbio.", "danger")
    except Exception:
        conn.rollback()
        flash("Não foi possível concluir a exclusão dos Contratos Câmbio.", "danger")
    finally:
        conn.close()
    return redirect_batch_result("lista_contratos")

@app.route("/contratos/exportar")
def exportar_contratos():
    import pandas as pd
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    conn = db()
    try:
        rows, _ = consulta_contratos(conn, request.args)
        contrato_ids = [row["id"] for row in rows]
        invoice_links = []
        if contrato_ids:
            placeholders = ",".join("?" for _ in contrato_ids)
            selected_contract_values = ",".join("(?)" for _ in contrato_ids)
            invoice_links = conn.execute(f"""
                WITH selected_contracts(id) AS (VALUES {selected_contract_values})
                SELECT c.id AS contrato_id, c.numero_contrato,
                       i.id AS invoice_id, i.numero_invoice, i.tipo_documento,
                       COALESCE(NULLIF(TRIM(e.apelido), ''), e.razao_social) AS empresa,
                       cl.nome AS cliente, i.moeda,
                       i.valor_moeda AS valor_invoice,
                       v.valor_alocado AS valor_vinculado,
                       'Vínculo direto' AS origem,
                       NULL AS fechamento_id,
                       v.created_at AS data_vinculo,
                       v.observacao,
                       1 AS origem_ordem, v.id AS relacao_id
                FROM invoice_contrato_cambio v
                JOIN contratos c ON c.id=v.contrato_id
                JOIN selected_contracts sc ON sc.id=v.contrato_id
                JOIN invoices i ON i.id=v.invoice_id
                JOIN empresas e ON e.id=i.empresa_id
                LEFT JOIN clientes cl ON cl.id=i.cliente_id

                UNION ALL

                SELECT c.id AS contrato_id, c.numero_contrato,
                       i.id AS invoice_id, i.numero_invoice, i.tipo_documento,
                       COALESCE(NULLIF(TRIM(e.apelido), ''), e.razao_social) AS empresa,
                       cl.nome AS cliente, i.moeda,
                       i.valor_moeda AS valor_invoice,
                       f.valor_moeda AS valor_vinculado,
                       'Fechamento legado' AS origem,
                       NULL AS fechamento_id,
                       f.data_fechamento AS data_vinculo,
                       f.observacao,
                       2 AS origem_ordem, f.id AS relacao_id
                FROM fechamentos_cambio f
                JOIN contratos c ON c.id=f.contrato_id
                JOIN selected_contracts sc ON sc.id=f.contrato_id
                JOIN invoices i ON i.id=f.invoice_id
                JOIN empresas e ON e.id=i.empresa_id
                LEFT JOIN clientes cl ON cl.id=i.cliente_id
                WHERE f.fechamento_id IS NULL

                UNION ALL

                SELECT c.id AS contrato_id, c.numero_contrato,
                       i.id AS invoice_id, i.numero_invoice, i.tipo_documento,
                       COALESCE(NULLIF(TRIM(e.apelido), ''), e.razao_social) AS empresa,
                       cl.nome AS cliente, i.moeda,
                       i.valor_moeda AS valor_invoice,
                       f.valor_moeda AS valor_vinculado,
                       'Fechamento centralizado' AS origem,
                       h.id AS fechamento_id,
                       COALESCE(h.data_fechamento, f.data_fechamento) AS data_vinculo,
                       f.observacao,
                       3 AS origem_ordem, f.id AS relacao_id
                FROM fechamentos_cambio f
                JOIN fechamentos h ON h.id=f.fechamento_id
                JOIN contratos c ON c.id=h.contrato_id
                JOIN selected_contracts sc ON sc.id=h.contrato_id
                JOIN invoices i ON i.id=f.invoice_id
                JOIN empresas e ON e.id=i.empresa_id
                LEFT JOIN clientes cl ON cl.id=i.cliente_id

                ORDER BY numero_contrato, origem_ordem, numero_invoice, relacao_id
            """, contrato_ids).fetchall()
    except ValueError as exc:
        conn.close()
        return str(exc), 400
    vinculos = []
    if contrato_ids:
        placeholders = ",".join("?" for _ in contrato_ids)
        vinculos = conn.execute(f"""
            SELECT v.id, v.due_id, v.contrato_id, v.valor_vinculado, v.observacao,
                   v.created_at, c.numero_contrato, c.moeda AS contrato_moeda,
                   c.cliente AS cliente,
                   d.numero_due, d.chave_acesso, d.created_at AS data_lancamento,
                   COALESCE(SUM(m.valor), v.valor_vinculado) AS valor_calculado
            FROM due_contratos v
            JOIN contratos c ON c.id=v.contrato_id
            JOIN dues d ON d.id=v.due_id
            LEFT JOIN due_movimentacoes m ON m.due_contrato_id=v.id AND m.tipo='VINCULACAO'
            WHERE v.contrato_id IN ({placeholders})
            GROUP BY v.id
            ORDER BY c.numero_contrato, d.numero_due, v.id
        """, contrato_ids).fetchall()
    conn.close()

    def excel_value(value, field=None):
        if value is None:
            return None
        if field in {"data_contrato", "data_recebimento", "data_liquidacao", "created_at", "data_lancamento"}:
            return date_br(value)
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, bool):
            return "Sim" if value else "Não"
        return value

    invoice_numbers_by_contract = {}
    invoice_ids_by_contract = {}
    for row in invoice_links:
        contract_id = row["contrato_id"]
        invoice_numbers_by_contract.setdefault(contract_id, [])
        invoice_ids_by_contract.setdefault(contract_id, set())
        if row["invoice_id"] not in invoice_ids_by_contract[contract_id]:
            invoice_ids_by_contract[contract_id].add(row["invoice_id"])
            invoice_numbers_by_contract[contract_id].append(row["numero_invoice"])

    empresa_apelido_by_contract = {
        row["id"]: row["empresa_apelido"] for row in rows
    }
    contract_export_fields_by_id = {}

    labels = {
        "id": "ID", "numero_contrato": "Número do contrato", "banco": "Banco legado",
        "banco_credito": "Banco de Crédito", "banco_liquidacao": "Banco de Liquidação",
        "data_contrato": "Data do contrato", "data_recebimento": "Data de recebimento",
        "data_liquidacao": "Data de liquidação", "cnpj": "CNPJ", "cliente": "Cliente",
        "moeda": "Moeda", "valor_moeda": "Valor na moeda", "taxa_cambio": "Taxa de câmbio",
        "valor_reais": "Valor em reais", "status": "Status", "saldo_zerado_manual": "Saldo zerado manualmente",
        "categoria_cambio": "Categoria Câmbio",
        "observacao": "Observação", "created_at": "Criado em", "competencia_id": "Competência ID",
        "empresa_id_filtro": "Empresa ID", "empresa_razao_social": "Empresa - Razão social",
        "empresa_apelido": "Empresa - Apelido", "competencia_descricao": "Competência",
        "vinculado": "Total vinculado", "saldo": "Saldo disponível",
        "invoices_relacionadas": "Invoices relacionadas",
    }
    contratos_data = []
    for row in rows:
        item = decorate_contract(row)
        contract_export_fields_by_id[item["id"]] = {
            "valor_moeda": item["valor_moeda"],
            "status": item["status"],
        }
        item["invoices_relacionadas"] = " | ".join(
            str(numero) for numero in invoice_numbers_by_contract.get(item["id"], [])
        ) or None
        contratos_data.append({labels.get(key, key): excel_value(value, key) for key, value in item.items()})

    invoice_labels = {
        "contrato_id": "Contrato ID", "numero_contrato": "Número do contrato",
        "invoice_id": "Invoice ID", "numero_invoice": "Invoice",
        "tipo_documento": "Tipo de documento", "empresa": "Empresa",
        "cliente": "Cliente", "moeda": "Moeda", "valor_invoice": "Valor da Invoice",
        "valor_vinculado": "Valor vinculado", "origem": "Origem do vínculo",
        "fechamento_id": "Fechamento ID", "data_vinculo": "Data do vínculo",
        "observacao": "Observação",
    }

    def invoice_excel_value(value, field):
        if value is None:
            return None
        if field == "data_vinculo":
            return date_br(value)
        if field in {"valor_invoice", "valor_vinculado"}:
            return float(decimal_value(value))
        return value

    invoices_data = []
    for row in invoice_links:
        item = dict(row)
        invoices_data.append({
            invoice_labels[key]: invoice_excel_value(item.get(key), key)
            for key in invoice_labels
        })

    vinculos_data = []
    vinculo_labels = {
        "id": "Vínculo ID", "due_id": "DU-E ID", "contrato_id": "Contrato ID",
        "numero_contrato": "Número do contrato", "cliente": "Clientes",
        "numero_due": "Número da DU-E",
        "chave_acesso": "Chave de acesso", "data_lancamento": "Data de lançamento",
        "contrato_moeda": "Moeda do contrato", "valor_moeda": "Valor na moeda",
        "valor_vinculado": "Valor vinculado registrado",
        "valor_calculado": "Valor vinculado calculado", "observacao": "Observação",
        "created_at": "Vínculo criado em",
        "empresa_apelido": "Empresa - Apelido",
        "invoices_relacionadas": "Invoices relacionadas",
        "status": "Status",
    }
    for row in vinculos:
        item = dict(row)
        contrato_id = item.get("contrato_id")
        contract_export_fields = contract_export_fields_by_id.get(contrato_id, {})
        item["valor_moeda"] = contract_export_fields.get("valor_moeda")
        item["status"] = contract_export_fields.get("status")
        item["empresa_apelido"] = empresa_apelido_by_contract.get(contrato_id)
        item["invoices_relacionadas"] = " | ".join(
            str(numero) for numero in invoice_numbers_by_contract.get(contrato_id, [])
        ) or None
        vinculos_data.append({
            vinculo_labels.get(key, key): excel_value(value, key)
            for key, value in item.items()
        })

    contrato_columns = list(labels.values())
    invoice_columns = list(invoice_labels.values())
    vinculo_columns = list(vinculo_labels.values())
    contratos_df = pd.DataFrame(contratos_data, columns=contrato_columns)
    invoices_df = pd.DataFrame(invoices_data, columns=invoice_columns)
    vinculos_df = pd.DataFrame(vinculos_data, columns=vinculo_columns)
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        contratos_df.to_excel(writer, index=False, sheet_name="Contratos")
        invoices_df.to_excel(writer, index=False, sheet_name="Invoices")
        vinculos_df.to_excel(writer, index=False, sheet_name="Vínculos")
        for worksheet in writer.book.worksheets:
            worksheet.freeze_panes = "A2"
            worksheet.auto_filter.ref = worksheet.dimensions
            for cell in worksheet[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="1769AA")
                cell.alignment = Alignment(horizontal="center")
            for column in worksheet.columns:
                letter = get_column_letter(column[0].column)
                width = min(max(max(len(str(cell.value or "")) for cell in column) + 2, 12), 45)
                worksheet.column_dimensions[letter].width = width
        invoice_worksheet = writer.book["Invoices"]
        invoice_headers = {
            cell.value: cell.column for cell in invoice_worksheet[1]
        }
        for field in ("Valor da Invoice", "Valor vinculado"):
            column_index = invoice_headers[field]
            for row in invoice_worksheet.iter_rows(
                min_row=2, min_col=column_index, max_col=column_index
            ):
                row[0].number_format = "#,##0.00"
    output.seek(0)
    return send_file(output, as_attachment=True, download_name="contratos_exportacao.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

REPORT_GRANULARITIES = ("diario", "semanal", "mensal")
REPORT_GRANULARITY_LABELS = {"diario": "diário", "semanal": "semanal", "mensal": "mensal"}
REPORT_COMPANY_BAR_PALETTE = (
    ("#B8D8EA", "#18324F"),  # azul-claro
    ("#E7D7B3", "#18324F"),  # bege
    ("#4F7255", "#FFFFFF"),  # verde-escuro
    ("#294C6B", "#FFFFFF"),  # azul-escuro
)

def report_date(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None

def report_bucket(value, granularity):
    current = report_date(value)
    if not current:
        return None
    if granularity == "semanal":
        current -= timedelta(days=current.weekday())
    elif granularity == "mensal":
        current = current.replace(day=1)
    return current.isoformat()

def report_period_label(value, granularity):
    current = report_date(value)
    if not current:
        return "Data não informada"
    if granularity == "semanal":
        return f"Semana de {current.strftime('%d/%m/%Y')}"
    if granularity == "mensal":
        return current.strftime("%m/%Y")
    return current.strftime("%d/%m/%Y")

def report_chart_label(value, granularity):
    current = report_date(value)
    if not current:
        return "-"
    if granularity == "semanal":
        return f"Sem. {current.strftime('%d/%m')}"
    if granularity == "mensal":
        return current.strftime("%m/%Y")
    return current.strftime("%d/%m")

def choose_report_granularity(items):
    dates = [report_date(item.get("data_contrato")) for item in items]
    dates = [item for item in dates if item]
    if not dates:
        return "diario"
    span_days = (max(dates) - min(dates)).days
    distinct_days = len(set(dates))
    record_count = len(items)
    if record_count <= 60 and distinct_days <= 45:
        return "diario"
    if span_days <= 365 and distinct_days <= 180 and record_count <= 3000:
        return "semanal"
    return "mensal"

def report_summary():
    return {
        "contratos": 0, "volume": Decimal("0"), "usd_volume": Decimal("0"),
        "brl_total": Decimal("0"), "resultado": Decimal("0"), "resultado_count": 0,
        "taxa_valor": Decimal("0"), "taxa_volume": Decimal("0"),
        "ptax_valor": Decimal("0"), "ptax_volume": Decimal("0"),
        "ptax_dia": None,
    }

def report_brl_value(item):
    if item.get("taxa_cambio") is not None:
        # Relatórios agregam o BRL bruto e arredondam somente na exibição.
        # ``valor_reais`` é um cache persistido e pode ter sido calculado com
        # uma precisão/versão diferente da base consolidada do contrato.
        return closing_brl_unrounded_value(item["valor_moeda"], item["taxa_cambio"])
    if item.get("valor_reais") is not None:
        return item["valor_reais"]
    return None

def add_report_item(summary, item):
    volume = item["valor_moeda"]
    summary["contratos"] += 1
    summary["volume"] += volume
    if item.get("moeda") == "USD":
        summary["usd_volume"] += volume
    brl_value = item.get("valor_brl")
    if brl_value is not None:
        summary["brl_total"] += brl_value
    if item["resultado"] is not None:
        summary["resultado"] += item["resultado"]
        summary["resultado_count"] += 1
    if item["taxa_cambio"] is not None and volume > 0:
        summary["taxa_valor"] += item["taxa_cambio"] * volume
        summary["taxa_volume"] += volume
    if item.get("ptax_venda") is not None and volume > 0:
        summary["ptax_valor"] += item["ptax_venda"] * volume
        summary["ptax_volume"] += volume
    if item.get("ptax_venda") is not None and summary["ptax_dia"] is None:
        summary["ptax_dia"] = item["ptax_venda"]

def finish_report_summary(summary):
    summary["taxa_ponderada"] = summary["taxa_valor"] / summary["taxa_volume"] if summary["taxa_volume"] else None
    summary["ptax_ponderada"] = summary["ptax_valor"] / summary["ptax_volume"] if summary["ptax_volume"] else None
    summary["resultado"] = summary["resultado"] if summary["resultado_count"] else None
    return summary

def add_result_accumulated(summaries):
    acumulado = Decimal("0")
    tem_resultado = False
    for summary in summaries:
        if summary["resultado"] is not None:
            acumulado += summary["resultado"]
            tem_resultado = True
        summary["resultado_acumulado"] = acumulado if tem_resultado else None

def add_result_accumulated_by_period(items):
    """Aplica o mesmo acumulado a todas as moedas de cada período."""
    acumulado = Decimal("0")
    tem_resultado = False
    index = 0
    while index < len(items):
        periodo = items[index]["periodo"]
        end = index
        resultado_periodo = Decimal("0")
        tem_resultado_periodo = False
        while end < len(items) and items[end]["periodo"] == periodo:
            resumo = items[end]["resumo"]
            if resumo["resultado"] is not None:
                resultado_periodo += resumo["resultado"]
                tem_resultado_periodo = True
            end += 1
        if tem_resultado_periodo:
            acumulado += resultado_periodo
            tem_resultado = True
        for item in items[index:end]:
            item["resumo"]["resultado_acumulado"] = acumulado if tem_resultado else None
        index = end

def grouped_report_summaries(items, granularity):
    grouped = {}
    for item in items:
        bucket = report_bucket(item.get("data_contrato"), granularity)
        if not bucket:
            continue
        key = (bucket, item["moeda"])
        grouped.setdefault(key, report_summary())
        add_report_item(grouped[key], item)
    result = []
    for (bucket, moeda), summary in sorted(grouped.items(), key=lambda entry: (entry[0][0], entry[0][1])):
        result.append({"periodo": bucket, "rotulo": report_period_label(bucket, granularity),
                       "moeda": moeda, "resumo": finish_report_summary(summary)})
    add_result_accumulated_by_period(result)
    return result

def build_contract_report_chart(rows, moeda, granularity="diario"):
    """Prepara a série temporal compartilhada pela tela e pelo PDF."""
    daily = {}
    for row in rows:
        if row["moeda"] != moeda or not row["data_contrato"]:
            continue
        item = daily.setdefault(row["data_contrato"], {"date": row["data_contrato"], "ptax_soma": Decimal("0"), "ptax_count": 0, "volume": Decimal("0"), "weighted_rate": Decimal("0")})
        if row["ptax_venda"] is not None:
            item["ptax_soma"] += row["ptax_venda"]
            item["ptax_count"] += 1
        if row["taxa_cambio"] is not None and row["valor_moeda"] > 0:
            item["volume"] += row["valor_moeda"]
            item["weighted_rate"] += row["valor_moeda"] * row["taxa_cambio"]
    daily = sorted(daily.values(), key=lambda item: report_date(item["date"]) or date.max)
    for item in daily:
        item["ptax"] = item["ptax_soma"] / item["ptax_count"] if item["ptax_count"] else None
        item["fechamento"] = item["weighted_rate"] / item["volume"] if item["volume"] else None
    if granularity != "diario":
        grouped = {}
        for item in daily:
            bucket = report_bucket(item["date"], granularity)
            target = grouped.setdefault(bucket, {"date": bucket, "ptax_soma": Decimal("0"), "ptax_count": 0, "volume": Decimal("0"), "weighted_rate": Decimal("0")})
            if item["ptax"] is not None:
                target["ptax_soma"] += item["ptax"]
                target["ptax_count"] += 1
            target["volume"] += item["volume"]
            target["weighted_rate"] += item["weighted_rate"]
        daily = sorted(grouped.values(), key=lambda item: report_date(item["date"]) or date.max)
        for item in daily:
            item["ptax"] = item["ptax_soma"] / item["ptax_count"] if item["ptax_count"] else None
            item["fechamento"] = item["weighted_rate"] / item["volume"] if item["volume"] else None
    values = [value for item in daily for value in (item["ptax"], item["fechamento"]) if value is not None]
    base = {"moeda": moeda, "granularidade": granularity,
            "granularidade_label": REPORT_GRANULARITY_LABELS[granularity], "points": []}
    if not values:
        return base
    minimum, maximum = min(values), max(values)
    padding = max((maximum - minimum) * Decimal("0.12"), Decimal("0.001"))
    minimum -= padding; maximum += padding
    count = max(len(daily) - 1, 1)
    label_step = max(1, (len(daily) + 7) // 8)
    points = []
    for index, item in enumerate(daily):
        show_label = index == 0 or index == len(daily) - 1 or index % label_step == 0
        point = {"date": item["date"], "label": report_chart_label(item["date"], granularity),
                 "show_label": show_label, "x": round(40 + index * 720 / count, 2),
                 "ptax_valor": item["ptax"], "fechamento_valor": item["fechamento"]}
        for key in ("ptax", "fechamento"):
            value = item[key]
            point[key] = round(float(160 - ((value - minimum) / (maximum - minimum) * 130)), 2) if value is not None else None
        points.append(point)
    segments = {"ptax": [], "fechamento": []}
    for key in segments:
        current = []
        for point in points:
            if point[key] is None:
                if current: segments[key].append(current); current = []
            else:
                current.append(f"{point['x']},{point[key]}")
        if current: segments[key].append(current)
    base["points"] = points
    base["segments"] = segments
    return base

def empresa_sort_key(item):
    """Chave Python equivalente a empresa_order_sql()."""
    prioridade = item.get("empresa_prioridade", item.get("prioridade"))
    empresa_id = item.get("empresa_id", item.get("id"))
    nome = (item.get("empresa_nome") or item.get("empresa") or
            item.get("razao_social") or item.get("apelido") or "")
    try:
        prioridade = int(prioridade) if prioridade is not None else None
    except (TypeError, ValueError):
        prioridade = None
    try:
        empresa_id = int(empresa_id) if empresa_id is not None else None
    except (TypeError, ValueError):
        empresa_id = None
    return (
        prioridade is None,
        prioridade if prioridade is not None else 0,
        empresa_id is None,
        empresa_id if empresa_id is not None else 0,
        str(nome).casefold(),
    )

def report_dimension_rows(items, name_getter, total_brl, group_key_getter=None,
                          sort_key_getter=None):
    grouped = {}
    representatives = {}
    for item in items:
        name = name_getter(item) or "Não informado"
        key = group_key_getter(item) if group_key_getter else name
        summary = grouped.setdefault(key, report_summary())
        add_report_item(summary, item)
        representatives.setdefault(key, item)
    result = []
    for key, summary in grouped.items():
        item = representatives[key]
        name = name_getter(item) or "Não informado"
        participation = summary["brl_total"] / total_brl * Decimal("100") if total_brl else Decimal("0")
        result.append({"nome": name, "total_usd": summary["usd_volume"],
                       "total_brl": summary["brl_total"], "participacao": participation,
                       "participacao_label": report_percent_label(participation),
                       "_sort_key": (sort_key_getter(item) if sort_key_getter
                                     else str(name).casefold())})
    result.sort(key=lambda item: item["_sort_key"])
    for item in result:
        item.pop("_sort_key", None)
    return result

def report_dimension_rows_by_total(rows):
    """Ordena uma dimensão agregada sem recalcular seus valores."""
    return sorted(
        rows,
        key=lambda item: (-item["total_brl"], str(item["nome"]).casefold()),
    )

def report_millions_label(value):
    """Formata um valor BRL em milhões para os elementos visuais do relatório."""
    amount = decimal_value(value)
    millions = amount / Decimal("1000000")
    formatted = f"{millions:,.1f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{formatted} mi"

def report_percent_label(value):
    amount = decimal_value(value)
    formatted = f"{amount:,.1f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return f"{formatted}%"

def report_company_chart_rows(rows):
    """Prepara as barras por empresa usando os totais já agregados."""
    ordered = report_dimension_rows_by_total(rows)
    maximum = max((item["total_brl"] for item in ordered), default=Decimal("0"))
    chart_rows = []
    for index, item in enumerate(ordered):
        total_brl = item["total_brl"]
        width = (
            (total_brl / maximum * Decimal("100")).quantize(Decimal("0.01"))
            if maximum > 0 else Decimal("0")
        )
        fill_color, label_color = REPORT_COMPANY_BAR_PALETTE[index % len(REPORT_COMPANY_BAR_PALETTE)]
        chart_rows.append({
            "nome": item["nome"],
            "total_brl": total_brl,
            "total_milhoes": total_brl / Decimal("1000000"),
            "total_label": report_millions_label(total_brl),
            "bar_width": width,
            "bar_color": fill_color,
            "label_color": label_color,
        })
    return chart_rows

def report_period_range_label(inicio, fim, periodo):
    if inicio and fim:
        return f"{date_br(inicio)} a {date_br(fim)}"
    if inicio:
        return f"A partir de {date_br(inicio)}"
    if fim:
        return f"Até {date_br(fim)}"
    if periodo != "todos":
        return f"Últimos {periodo} dias"
    return "Todo o período"

def parse_report_filters(args, forced_granularity=None):
    data_de = (args.get("data_de", "") or "").strip()
    data_ate = (args.get("data_ate", "") or "").strip()
    numero_contrato = (args.get("numero_contrato", "") or "").strip()
    moeda = (args.get("moeda", "") or "").strip().upper()
    periodo = (args.get("periodo", "todos") or "todos").strip()
    if periodo not in {"todos", "30", "90", "180", "365"}:
        periodo = "todos"
    agrupamento_solicitado = forced_granularity or (args.get("agrupamento", "auto") or "auto").strip().lower()
    if agrupamento_solicitado not in {"auto", *REPORT_GRANULARITIES}:
        agrupamento_solicitado = "auto"
    try:
        inicio = parse_date(data_de) if data_de else None
        fim = parse_date(data_ate) if data_ate else None
    except ValueError:
        raise ValueError("Data inválida. Use o formato dd/mm/aaaa.")
    if not data_de and not data_ate and periodo != "todos":
        fim = date.today().isoformat()
        inicio = (date.today() - timedelta(days=int(periodo) - 1)).isoformat()
    if inicio and fim and inicio > fim:
        raise ValueError("A data inicial não pode ser posterior à data final.")
    return {
        "data_de": data_de, "data_ate": data_ate, "numero_contrato": numero_contrato,
        "moeda": moeda, "periodo": periodo, "inicio": inicio, "fim": fim,
        "agrupamento_solicitado": agrupamento_solicitado,
        "empresa_id": form_record_id(args.get("empresa_id")),
        "competencia_id": form_record_id(args.get("competencia_id")),
    }

def build_contract_report_context(args, forced_granularity=None):
    filters = parse_report_filters(args, forced_granularity=forced_granularity)
    where, params = [], []
    if filters["inicio"]:
        where.append("c.data_contrato >= ?"); params.append(filters["inicio"])
    if filters["fim"]:
        where.append("c.data_contrato <= ?"); params.append(filters["fim"])
    if filters["numero_contrato"]:
        where.append("c.numero_contrato LIKE ?"); params.append(f"%{filters['numero_contrato']}%")
    if filters["moeda"]:
        where.append("c.moeda = ?"); params.append(filters["moeda"])
    if filters["empresa_id"]:
        where.append("e.id = ?"); params.append(filters["empresa_id"])
    if filters["competencia_id"]:
        where.append("c.competencia_id = ?"); params.append(filters["competencia_id"])
    clause = " WHERE " + " AND ".join(where) if where else ""
    conn = db()
    try:
        rows = conn.execute(f"""SELECT c.id, c.numero_contrato, c.data_contrato, c.cnpj, c.moeda,
                c.valor_moeda, {contract_total_sql("c")} AS valor_moeda_consolidado,
                c.taxa_cambio, c.valor_reais, c.cliente, c.cliente_id,
                c.banco, c.banco_credito, c.banco_liquidacao, c.banco_liquidacao_id,
                bl.regra_conversao_brl, c.competencia_id,
                c.categoria_cambio,
                e.id AS empresa_id, e.razao_social AS empresa_razao_social,
                e.apelido AS empresa_apelido, e.prioridade AS empresa_prioridade,
                comp.descricao AS competencia_descricao,
                cl.nome AS cliente_base_nome,
                p.ptax_venda
            FROM contratos c
            LEFT JOIN empresas e ON REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.cnpj,''),'.',''),'/',''),'-',''),' ','')=e.cnpj
            LEFT JOIN competencias comp ON comp.id=c.competencia_id
            LEFT JOIN clientes cl ON cl.id=c.cliente_id
            LEFT JOIN contrapartes bl ON bl.id=c.banco_liquidacao_id
            LEFT JOIN ptax_cotacoes p ON p.moeda=c.moeda AND p.data_cotacao=date(c.data_contrato)
            {clause}
            ORDER BY """ + empresa_order_sql("e") + """,
                     CASE WHEN c.data_contrato IS NULL OR c.data_contrato='' THEN 1 ELSE 0 END,
                     c.data_contrato ASC, c.numero_contrato ASC""", params).fetchall()
        empresas = conn.execute("""SELECT id, razao_social, apelido, cnpj, prioridade FROM empresas
                                  ORDER BY """ + empresa_order_sql() + """
        """).fetchall()
        competencias = conn.execute("""SELECT comp.id, comp.empresa_id, comp.descricao,
                comp.data_inicial, comp.data_final, e.apelido, e.razao_social,
                e.prioridade AS empresa_prioridade
            FROM competencias comp JOIN empresas e ON e.id=comp.empresa_id
            ORDER BY """ + empresa_order_sql("e") + ", comp.data_inicial DESC, comp.descricao, comp.id""").fetchall()
    finally:
        conn.close()

    contratos = []
    for row in rows:
        item = dict(row)
        if item.get("valor_moeda_consolidado") is not None:
            item["valor_moeda"] = item["valor_moeda_consolidado"]
        item["valor_moeda"] = decimal_value(item.get("valor_moeda"))
        item["taxa_cambio"] = decimal_value(item["taxa_cambio"]) if item.get("taxa_cambio") is not None else None
        item["valor_reais"] = decimal_value(item["valor_reais"]) if item.get("valor_reais") is not None else None
        item["ptax_venda"] = decimal_value(item["ptax_venda"]) if item.get("ptax_venda") is not None else None
        item["resultado"] = (item["valor_moeda"] * (item["taxa_cambio"] - item["ptax_venda"])
                             if item["taxa_cambio"] is not None and item["ptax_venda"] is not None else None)
        item["cliente_nome"] = item.get("cliente_base_nome") or item.get("cliente") or "Não informado"
        item["empresa_nome"] = item.get("empresa_apelido") or item.get("empresa_razao_social") or item.get("cnpj") or "Não informado"
        item["banco_recebedor"] = item.get("banco_liquidacao") or item.get("banco_credito") or item.get("banco") or "Não informado"
        item["valor_brl"] = report_brl_value(item)
        contratos.append(item)

    granularidade = (choose_report_granularity(contratos)
                     if filters["agrupamento_solicitado"] == "auto"
                     else filters["agrupamento_solicitado"])
    monthly_groups = grouped_report_summaries(contratos, "mensal")
    daily_groups = grouped_report_summaries(contratos, "diario")
    period_groups = grouped_report_summaries(contratos, granularidade)
    mensais = [((item["periodo"], item["moeda"]), item["resumo"]) for item in monthly_groups]
    diarios = [((item["periodo"], item["moeda"]), item["resumo"]) for item in daily_groups]
    moedas = sorted({item["moeda"] for item in contratos if item["moeda"]})
    graficos = [build_contract_report_chart(contratos, item, granularidade) for item in moedas]

    total = report_summary()
    currency_totals = {}
    for item in contratos:
        add_report_item(total, item)
        currency_totals.setdefault(item["moeda"], report_summary())
        add_report_item(currency_totals[item["moeda"]], item)
    finish_report_summary(total)
    for summary in currency_totals.values():
        finish_report_summary(summary)
    operation_days = sorted({item["data_contrato"][:10] for item in contratos if item.get("data_contrato")})
    operations = len(contratos)
    day_count = len(operation_days)
    accumulated = next((item["resumo"]["resultado_acumulado"] for item in reversed(period_groups)
                        if item["resumo"].get("resultado_acumulado") is not None), None)
    kpis = {
        "total_usd": total["usd_volume"], "total_brl": total["brl_total"],
        "resultado": total["resultado"], "resultado_acumulado": accumulated,
        "operacoes": operations, "dias": day_count,
        "media_usd_operacao": total["usd_volume"] / operations if operations else Decimal("0"),
        "media_brl_operacao": total["brl_total"] / operations if operations else Decimal("0"),
        "media_usd_dia": total["usd_volume"] / day_count if day_count else Decimal("0"),
        "media_brl_dia": total["brl_total"] / day_count if day_count else Decimal("0"),
        "taxas": [{"moeda": moeda, "valor": summary["taxa_ponderada"]}
                  for moeda, summary in sorted(currency_totals.items())
                  if summary["taxa_ponderada"] is not None],
    }
    comparacoes_por_dia = {}
    for (dia, _moeda), resumo in diarios:
        if resumo.get("taxa_ponderada") is not None and resumo.get("ptax_dia") is not None:
            comparacoes_por_dia.setdefault(dia, []).append(resumo["taxa_ponderada"] - resumo["ptax_dia"])
    stats = {
        "dias_acima": sum(1 for deltas in comparacoes_por_dia.values() if any(delta > 0 for delta in deltas)),
        "dias_abaixo": sum(1 for deltas in comparacoes_por_dia.values() if any(delta < 0 for delta in deltas)),
        "dias_operacao": day_count,
        "resultado_acumulado": accumulated,
    }
    total_brl = total["brl_total"]
    por_empresa = report_dimension_rows(
        contratos, lambda item: item.get("empresa_nome"), total_brl,
        group_key_getter=lambda item: ("id", item.get("empresa_id"))
        if item.get("empresa_id") is not None else ("nome", item.get("empresa_nome")),
        sort_key_getter=empresa_sort_key,
    )
    por_cliente = report_dimension_rows(contratos, lambda item: item.get("cliente_nome"), total_brl)
    por_banco = report_dimension_rows(contratos, lambda item: item.get("banco_recebedor"), total_brl)
    por_empresa_grafico = report_company_chart_rows(por_empresa)
    por_trading = report_dimension_rows_by_total(por_cliente)
    selected_empresa = next((item for item in empresas if item["id"] == filters["empresa_id"]), None)
    selected_competencia = next((item for item in competencias if item["id"] == filters["competencia_id"]), None)
    empresa_label = ((selected_empresa["apelido"] or selected_empresa["razao_social"])
                     if selected_empresa else "Todas as empresas")
    safra_label = selected_competencia["descricao"] if selected_competencia else "Todas as safras"
    return {
        "contratos": contratos, "mensais": mensais, "diarios": diarios,
        "agrupados": period_groups, "periodos": period_groups,
        "agrupamento_solicitado": filters["agrupamento_solicitado"],
        "agrupamento": granularidade, "agrupamento_label": REPORT_GRANULARITY_LABELS[granularidade],
        "periodo": filters["periodo"], "periodo_label": report_period_range_label(filters["inicio"], filters["fim"], filters["periodo"]),
        "graficos": graficos, "moedas": moedas,
        "numero_contrato": filters["numero_contrato"], "moeda": filters["moeda"],
        "data_de": filters["data_de"], "data_ate": filters["data_ate"],
        "empresa_id": filters["empresa_id"], "competencia_id": filters["competencia_id"],
        "empresas": empresas, "competencias": competencias,
        "empresa_label": empresa_label, "safra_label": safra_label,
        "kpis": kpis, "stats": stats,
        "por_empresa": por_empresa, "por_empresa_grafico": por_empresa_grafico,
        "por_cliente": por_cliente, "por_trading": por_trading, "por_banco": por_banco,
        "data_emissao": datetime.now().strftime("%d/%m/%Y %H:%M"),
    }


CONTRACT_REPORT_EXCEL_DEFINITIONS = {
    "resumo": {
        "filename": "relatorio_contratos_resumo.xlsx",
        "sheet_name": "Resumo do período",
        "columns": (
            "Período", "Moeda", "Contratos Câmbio", "Volume em moeda",
            "Total BRL", "Taxa média ponderada", "Resultado (R$)",
            "Resultado acumulado",
        ),
        "number_formats": {
            "Contratos Câmbio": "0",
            "Volume em moeda": "#,##0.00",
            "Total BRL": "#,##0.00",
            "Taxa média ponderada": "0.0000",
            "Resultado (R$)": "#,##0.00",
            "Resultado acumulado": "#,##0.00",
        },
    },
    "mensal": {
        "filename": "relatorio_contratos_mensal.xlsx",
        "sheet_name": "Resumo Mensal",
        "columns": (
            "Mês", "Moeda", "Contratos Câmbio", "Volume em moeda",
            "Total BRL", "Taxa média ponderada", "Resultado (R$)",
            "Resultado acumulado",
        ),
        "number_formats": {
            "Contratos Câmbio": "0",
            "Volume em moeda": "#,##0.00",
            "Total BRL": "#,##0.00",
            "Taxa média ponderada": "0.0000",
            "Resultado (R$)": "#,##0.00",
            "Resultado acumulado": "#,##0.00",
        },
    },
    "diario": {
        "filename": "relatorio_contratos_diario.xlsx",
        "sheet_name": "Detalhamento Diário",
        "columns": (
            "Data", "Moeda", "Contratos Câmbio", "Volume em moeda",
            "Total BRL", "Taxa média ponderada", "PTAX BACEN do dia",
            "Resultado (R$)", "Resultado acumulado",
        ),
        "number_formats": {
            "Contratos Câmbio": "0",
            "Volume em moeda": "#,##0.00",
            "Total BRL": "#,##0.00",
            "Taxa média ponderada": "0.0000",
            "PTAX BACEN do dia": "0.0000",
            "Resultado (R$)": "#,##0.00",
            "Resultado acumulado": "#,##0.00",
        },
    },
    "contratos": {
        "filename": "relatorio_contratos_detalhamento.xlsx",
        "sheet_name": "Por Contrato",
        "columns": (
            "Contrato Câmbio", "Categoria Câmbio", "Data", "Moeda", "Volume",
            "Valor BRL", "Fechamento", "PTAX BACEN", "Resultado (R$)",
        ),
        "number_formats": {
            "Volume": "#,##0.00",
            "Valor BRL": "#,##0.00",
            "Fechamento": "0.0000",
            "PTAX BACEN": "0.0000",
            "Resultado (R$)": "#,##0.00",
        },
    },
}


def contract_report_excel_value(value):
    if value is None:
        return None
    if isinstance(value, Decimal):
        return float(value)
    return value


def contract_report_excel_date(value):
    return report_date(value) or value


def contract_report_excel_rows(context, table):
    if table == "resumo":
        return [
            {
                "Período": item["rotulo"],
                "Moeda": item["moeda"],
                "Contratos Câmbio": item["resumo"]["contratos"],
                "Volume em moeda": contract_report_excel_value(item["resumo"]["volume"]),
                "Total BRL": contract_report_excel_value(item["resumo"]["brl_total"]),
                "Taxa média ponderada": contract_report_excel_value(item["resumo"]["taxa_ponderada"]),
                "Resultado (R$)": contract_report_excel_value(item["resumo"]["resultado"]),
                "Resultado acumulado": contract_report_excel_value(item["resumo"]["resultado_acumulado"]),
            }
            for item in context["agrupados"]
        ]

    if table == "mensal":
        rows = []
        for (periodo, moeda), resumo in context["mensais"]:
            current = report_date(periodo)
            rows.append({
                "Mês": current.strftime("%m/%Y") if current else periodo,
                "Moeda": moeda,
                "Contratos Câmbio": resumo["contratos"],
                "Volume em moeda": contract_report_excel_value(resumo["volume"]),
                "Total BRL": contract_report_excel_value(resumo["brl_total"]),
                "Taxa média ponderada": contract_report_excel_value(resumo["taxa_ponderada"]),
                "Resultado (R$)": contract_report_excel_value(resumo["resultado"]),
                "Resultado acumulado": contract_report_excel_value(resumo["resultado_acumulado"]),
            })
        return rows

    if table == "diario":
        return [
            {
                "Data": contract_report_excel_date(periodo),
                "Moeda": moeda,
                "Contratos Câmbio": resumo["contratos"],
                "Volume em moeda": contract_report_excel_value(resumo["volume"]),
                "Total BRL": contract_report_excel_value(resumo["brl_total"]),
                "Taxa média ponderada": contract_report_excel_value(resumo["taxa_ponderada"]),
                "PTAX BACEN do dia": contract_report_excel_value(resumo["ptax_dia"]),
                "Resultado (R$)": contract_report_excel_value(resumo["resultado"]),
                "Resultado acumulado": contract_report_excel_value(resumo["resultado_acumulado"]),
            }
            for (periodo, moeda), resumo in context["diarios"]
        ]

    if table == "contratos":
        return [
            {
                "Contrato Câmbio": item["numero_contrato"],
                "Categoria Câmbio": item["categoria_cambio"],
                "Data": contract_report_excel_date(item.get("data_contrato")),
                "Moeda": item["moeda"],
                "Volume": contract_report_excel_value(item["valor_moeda"]),
                "Valor BRL": contract_report_excel_value(item["valor_brl"]),
                "Fechamento": contract_report_excel_value(item["taxa_cambio"]),
                "PTAX BACEN": contract_report_excel_value(item["ptax_venda"]),
                "Resultado (R$)": contract_report_excel_value(item["resultado"]),
            }
            for item in context["contratos"]
        ]

    raise ValueError("Tabela de relatório inválida.")


def exportar_relatorio_contratos_excel(table, args):
    import pandas as pd
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    definition = CONTRACT_REPORT_EXCEL_DEFINITIONS.get(table)
    if definition is None:
        raise ValueError("Tabela de relatório inválida.")

    context = build_contract_report_context(args)
    data = contract_report_excel_rows(context, table)
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        dataframe = pd.DataFrame(data, columns=definition["columns"])
        dataframe.to_excel(writer, index=False, sheet_name=definition["sheet_name"])
        worksheet = writer.book[definition["sheet_name"]]
        worksheet.freeze_panes = "A2"
        worksheet.auto_filter.ref = worksheet.dimensions
        for cell in worksheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1769AA")
            cell.alignment = Alignment(horizontal="center", vertical="center")
        headers = {cell.value: cell.column for cell in worksheet[1]}
        for label, number_format in definition["number_formats"].items():
            column = headers[label]
            for row in worksheet.iter_rows(min_row=2, min_col=column, max_col=column):
                row[0].number_format = number_format
        if "Data" in headers:
            column = headers["Data"]
            for row in worksheet.iter_rows(min_row=2, min_col=column, max_col=column):
                row[0].number_format = "dd/mm/yyyy"
        for column in worksheet.columns:
            letter = get_column_letter(column[0].column)
            width = min(max(max(len(str(cell.value or "")) for cell in column) + 2, 12), 42)
            worksheet.column_dimensions[letter].width = width
    output.seek(0)
    return send_file(
        output,
        as_attachment=True,
        download_name=definition["filename"],
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


CONTRACT_LINK_REPORT_COLUMNS = (
    "EMPRESA", "DATA LANÇAMENTO", "CNPJ", "BANCO", "CONTRATO", "VALOR EM USD",
    "TRADING", "DUE", "CHAVE DE ACESSO", "VALOR UTILIZADO",
)


def contrato_vinculo_sorting(args):
    fields = {
        "empresa": ("empresa", "text"),
        "data_lancamento": ("data_lancamento", "date"),
        "cnpj": ("cnpj", "text"),
        "banco": ("banco", "text"),
        "contrato": ("contrato", "text"),
        "valor_usd": ("valor_usd", "number"),
        "trading": ("trading", "text"),
        "due": ("due", "text"),
        "chave_acesso": ("chave_acesso", "text"),
        "valor_utilizado": ("valor_utilizado", "number"),
    }
    return fields, *build_sorting(
        args, fields, default_sort=None, default_direction="ASC"
    )


def consulta_vinculos_contratos(conn, args):
    """Consulta os vínculos contrato–DUE com os filtros dos relatórios."""
    filters = parse_report_filters(args)
    where = [
        "c.status = ?",
        "COALESCE(NULLIF(TRIM(c.categoria_cambio), ''), ?) = ?",
    ]
    params = [STATUS_CONCLUIDO, CATEGORIA_CAMBIO_EXPORTACAO, CATEGORIA_CAMBIO_EXPORTACAO]
    if filters["inicio"]:
        where.append("c.data_contrato >= ?")
        params.append(filters["inicio"])
    if filters["fim"]:
        where.append("c.data_contrato <= ?")
        params.append(filters["fim"])
    if filters["numero_contrato"]:
        where.append("c.numero_contrato LIKE ?")
        params.append(f"%{filters['numero_contrato']}%")
    if filters["moeda"]:
        where.append("c.moeda = ?")
        params.append(filters["moeda"])
    if filters["empresa_id"]:
        where.append("e.id = ?")
        params.append(filters["empresa_id"])
    if filters["competencia_id"]:
        where.append("c.competencia_id = ?")
        params.append(filters["competencia_id"])

    # O CNPJ do contrato continua sendo a fonte principal. Alguns registros
    # antigos, porém, foram gravados sem esse campo; nesses casos a DUE
    # vinculada preserva o CNPJ da mesma empresa e permite recuperar o
    # vínculo sem alterar os dados do contrato.
    contract_cnpj_sql = (
        "COALESCE(NULLIF(TRIM(c.cnpj), ''), NULLIF(TRIM(d.cnpj), ''))"
    )
    contract_cnpj_normalized_sql = (
        "REPLACE(REPLACE(REPLACE(REPLACE("
        + contract_cnpj_sql
        + ",'.',''),'/',''),'-',''),' ','')"
    )
    company_cnpj_normalized_sql = (
        "REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(e.cnpj,''),'.',''),'/',''),'-',''),' ','')"
    )
    sort_fields, sort, direction, _ = contrato_vinculo_sorting(args)
    order_sql = (
        f"{sort_sql_term(sort_fields[sort][0], direction, sort_fields[sort][1])}, v.id {direction}"
        if sort else f"{empresa_order_sql('e')}, c.numero_contrato, d.numero_due, v.id"
    )
    rows = conn.execute(f"""
        SELECT
            COALESCE(NULLIF(TRIM(e.apelido), ''), NULLIF(TRIM(e.razao_social), ''),
                     'Empresa não identificada') AS empresa,
            MAX(m.data_movimentacao) AS data_lancamento,
            {contract_cnpj_sql} AS cnpj,
            COALESCE(NULLIF(TRIM(c.banco_liquidacao), ''),
                     NULLIF(TRIM(c.banco_credito), ''),
                     NULLIF(TRIM(c.banco), '')) AS banco,
            c.numero_contrato AS contrato,
            {contract_total_sql("c")} AS valor_usd,
            COALESCE(NULLIF(TRIM(cl.nome), ''), NULLIF(TRIM(c.cliente), '')) AS trading,
            d.numero_due AS due,
            d.chave_acesso,
            COALESCE(SUM(m.valor), v.valor_vinculado) AS valor_utilizado,
            c.id AS contrato_id,
            v.id AS vinculo_id
        FROM due_contratos v
        JOIN contratos c ON c.id=v.contrato_id
        JOIN dues d ON d.id=v.due_id
        JOIN empresas e
          ON {contract_cnpj_normalized_sql} = {company_cnpj_normalized_sql}
        LEFT JOIN clientes cl ON cl.id=c.cliente_id
        LEFT JOIN due_movimentacoes m
          ON m.due_contrato_id=v.id AND m.tipo='VINCULACAO'
        WHERE {' AND '.join(where)}
        GROUP BY v.id
        ORDER BY {order_sql}
    """, params).fetchall()
    return rows, filters


def contrato_vinculo_report_data(args):
    conn = db()
    try:
        rows, filters = consulta_vinculos_contratos(conn, args)
        empresas = conn.execute(
            "SELECT id, razao_social, apelido, cnpj, prioridade "
            "FROM empresas ORDER BY " + empresa_order_sql()
        ).fetchall()
        competencias = conn.execute("""
            SELECT comp.id, comp.empresa_id, comp.descricao,
                   comp.data_inicial, comp.data_final,
                   e.apelido, e.razao_social,
                   e.prioridade AS empresa_prioridade
            FROM competencias comp
            JOIN empresas e ON e.id=comp.empresa_id
            ORDER BY """ + empresa_order_sql("e") + """,
                   comp.data_inicial DESC, comp.descricao, comp.id
        """).fetchall()
        moedas = [
            row[0] for row in conn.execute(
                "SELECT DISTINCT moeda FROM contratos "
                "WHERE moeda IS NOT NULL AND TRIM(moeda) <> '' ORDER BY moeda"
            ).fetchall()
        ]
    finally:
        conn.close()

    vinculos = []
    for row in rows:
        item = dict(row)
        item["empresa"] = item.get("empresa") or "Empresa não identificada"
        item["cnpj"] = format_cnpj(item.get("cnpj")) or "Não informado"
        item["banco"] = item.get("banco") or "Não informado"
        item["trading"] = item.get("trading") or "Não informado"
        item["chave_acesso"] = item.get("chave_acesso") or "Não informada"
        item["valor_usd"] = decimal_value(item.get("valor_usd"))
        item["valor_utilizado"] = decimal_value(item.get("valor_utilizado"))
        vinculos.append(item)

    selected_empresa = next(
        (item for item in empresas if item["id"] == filters["empresa_id"]), None
    )
    selected_competencia = next(
        (item for item in competencias if item["id"] == filters["competencia_id"]), None
    )
    empresa_label = (
        selected_empresa["apelido"] or selected_empresa["razao_social"]
        if selected_empresa else "Todas as empresas"
    )
    safra_label = selected_competencia["descricao"] if selected_competencia else "Todas as safras"
    return {
        "vinculos": vinculos,
        "total_registros": len(vinculos),
        "empresas": empresas,
        "competencias": competencias,
        "moedas": moedas,
        "empresa_id": filters["empresa_id"],
        "competencia_id": filters["competencia_id"],
        "empresa_label": empresa_label,
        "safra_label": safra_label,
        "numero_contrato": filters["numero_contrato"],
        "moeda": filters["moeda"],
        "periodo": filters["periodo"],
        "data_de": filters["data_de"],
        "data_ate": filters["data_ate"],
        "periodo_label": report_period_range_label(
            filters["inicio"], filters["fim"], filters["periodo"]
        ),
    }


def contrato_vinculo_report_excel_value(value, field):
    if value is None:
        return None
    if field == "data_lancamento":
        normalized = normalize_date(value)
        if not normalized:
            return None
        try:
            return date.fromisoformat(normalized)
        except ValueError:
            return value
    if field in {"valor_usd", "valor_utilizado"}:
        return float(value) if isinstance(value, Decimal) else float(decimal_value(value))
    return value


def exportar_relatorio_vinculos_excel(args):
    import pandas as pd
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    conn = db()
    try:
        rows, _ = consulta_vinculos_contratos(conn, args)
    finally:
        conn.close()

    fields = (
        ("empresa", "EMPRESA"),
        ("data_lancamento", "DATA LANÇAMENTO"),
        ("cnpj", "CNPJ"),
        ("banco", "BANCO"),
        ("contrato", "CONTRATO"),
        ("valor_usd", "VALOR EM USD"),
        ("trading", "TRADING"),
        ("due", "DUE"),
        ("chave_acesso", "CHAVE DE ACESSO"),
        ("valor_utilizado", "VALOR UTILIZADO"),
    )
    data = []
    for row in rows:
        item = dict(row)
        item["empresa"] = item.get("empresa") or "Empresa não identificada"
        item["cnpj"] = format_cnpj(item.get("cnpj")) or "Não informado"
        item["banco"] = item.get("banco") or "Não informado"
        item["trading"] = item.get("trading") or "Não informado"
        item["chave_acesso"] = item.get("chave_acesso") or "Não informada"
        item["valor_usd"] = decimal_value(item.get("valor_usd"))
        item["valor_utilizado"] = decimal_value(item.get("valor_utilizado"))
        data.append({
            label: contrato_vinculo_report_excel_value(item.get(key), key)
            for key, label in fields
        })

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        dataframe = pd.DataFrame(data, columns=CONTRACT_LINK_REPORT_COLUMNS)
        dataframe.to_excel(writer, index=False, sheet_name="Vínculos")
        worksheet = writer.book["Vínculos"]
        worksheet.freeze_panes = "A2"
        worksheet.auto_filter.ref = worksheet.dimensions
        for cell in worksheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1769AA")
            cell.alignment = Alignment(horizontal="center", vertical="center")
        for row in worksheet.iter_rows(min_row=2, min_col=2, max_col=2):
            row[0].number_format = "dd/mm/yyyy"
        for row in worksheet.iter_rows(min_row=2, min_col=6, max_col=6):
            row[0].number_format = "#,##0.00"
        for row in worksheet.iter_rows(min_row=2, min_col=10, max_col=10):
            row[0].number_format = "#,##0.00"
        for column in worksheet.columns:
            letter = get_column_letter(column[0].column)
            width = min(max(max(len(str(cell.value or "")) for cell in column) + 2, 12), 42)
            worksheet.column_dimensions[letter].width = width
    output.seek(0)
    return send_file(
        output,
        as_attachment=True,
        download_name="relatorio_vinculos_contratos.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/contratos/relatorio-vinculos")
def relatorio_vinculos_contratos():
    try:
        context = contrato_vinculo_report_data(request.args)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("relatorio_vinculos_contratos"))
    pagination = build_pagination(
        request.args, context["total_registros"], endpoint="relatorio_vinculos_contratos"
    )
    _, sort, direction, sort_links = contrato_vinculo_sorting(request.args)
    start = pagination["offset"]
    context["vinculos"] = context["vinculos"][start:start + pagination["per_page"]]
    context["pagination"] = pagination
    context["sort"] = sort
    context["direction"] = direction
    context["sort_links"] = sort_links
    return render_template("contratos_relatorio_vinculos.html", **context)


@app.route("/contratos/relatorio-vinculos/exportar")
def exportar_relatorio_vinculos_contratos():
    try:
        return exportar_relatorio_vinculos_excel(request.args)
    except ValueError as exc:
        return str(exc), 400

@app.route("/contratos/relatorios")
def relatorios_contratos():
    try:
        context = build_contract_report_context(request.args)
    except ValueError as exc:
        flash(str(exc), "danger")
        return redirect(url_for("relatorios_contratos"))
    return render_template("contratos_relatorios.html", **context)


@app.route("/contratos/relatorios/exportar/<tabela>")
def exportar_relatorio_contratos(tabela):
    if tabela not in CONTRACT_REPORT_EXCEL_DEFINITIONS:
        return "Tabela de relatório inválida.", 404
    try:
        return exportar_relatorio_contratos_excel(tabela, request.args)
    except ValueError as exc:
        return str(exc), 400


def report_pdf_fonts():
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    candidates = (
        (Path("C:/Windows/Fonts/arial.ttf"), Path("C:/Windows/Fonts/arialbd.ttf")),
        (Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"), Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf")),
    )
    for regular_path, bold_path in candidates:
        if not regular_path.exists():
            continue
        try:
            if "DueReport" not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont("DueReport", str(regular_path)))
            if bold_path.exists() and "DueReportBold" not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont("DueReportBold", str(bold_path)))
            return "DueReport", "DueReportBold" if bold_path.exists() else "DueReport"
        except Exception:
            continue
    return "Helvetica", "Helvetica-Bold"

def report_pdf_styles():
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet

    regular, bold = report_pdf_fonts()
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle("DuePdfTitle", parent=styles["Title"], fontName=bold,
                              fontSize=18, leading=21, textColor=colors.HexColor("#18324f"),
                              spaceAfter=3))
    styles.add(ParagraphStyle("DuePdfSubtitle", parent=styles["Normal"], fontName=regular,
                              fontSize=8.5, leading=11, textColor=colors.HexColor("#557084"),
                              spaceAfter=8))
    styles.add(ParagraphStyle("DuePdfSection", parent=styles["Heading2"], fontName=bold,
                              fontSize=10.5, leading=13, textColor=colors.HexColor("#18324f"),
                              spaceBefore=8, spaceAfter=4))
    styles.add(ParagraphStyle("DuePdfBody", parent=styles["BodyText"], fontName=regular,
                              fontSize=7.5, leading=9.5, textColor=colors.HexColor("#263b4d")))
    styles.add(ParagraphStyle("DuePdfSmall", parent=styles["BodyText"], fontName=regular,
                              fontSize=6.8, leading=8, textColor=colors.HexColor("#557084")))
    styles.add(ParagraphStyle("DuePdfTableHeader", parent=styles["BodyText"], fontName=bold,
                              fontSize=7, leading=8.5, textColor=colors.HexColor("#18324f")))
    styles.add(ParagraphStyle("DuePdfKpiLabel", parent=styles["BodyText"], fontName=regular,
                              fontSize=6.8, leading=8, textColor=colors.HexColor("#557084")))
    styles.add(ParagraphStyle("DuePdfKpiValue", parent=styles["BodyText"], fontName=bold,
                              fontSize=10.5, leading=12, textColor=colors.HexColor("#18324f")))
    styles.add(ParagraphStyle("DuePdfChartLabel", parent=styles["BodyText"], fontName=regular,
                              fontSize=6.5, leading=7.5, textColor=colors.HexColor("#557084")))
    return styles, regular, bold

def report_pdf_paragraph(value, style, bold=False):
    from html import escape
    from reportlab.platypus import Paragraph

    text = "-" if value is None or str(value) == "" else str(value)
    text = escape(text, quote=False).replace("\n", "<br/>")
    if bold:
        text = f"<b>{text}</b>"
    return Paragraph(text, style)

def report_pdf_percent(value):
    if value is None:
        return "-"
    return f"{float(value):,.1f}%".replace(",", "X").replace(".", ",").replace("X", ".")

def report_pdf_currency_badge(value, styles):
    from html import escape
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph

    code = normalized_currency_code(value) or "-"
    palette_key = code if code in CURRENCY_PALETTE else "_fallback"
    palette = CURRENCY_PALETTE[palette_key]
    badge_style = ParagraphStyle(
        f"DuePdfCurrency{palette_key}", parent=styles["DuePdfBody"],
        fontName=styles["DuePdfKpiValue"].fontName, fontSize=7.5, leading=9,
        textColor=colors.HexColor(palette["text"]),
        backColor=colors.HexColor(palette["background"]),
        borderPadding=(2, 4, 2, 4), alignment=1,
    )
    return Paragraph(f"<b>{escape(code)}</b>", badge_style)

def report_pdf_currency_amount(value, currency, styles):
    from html import escape
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Paragraph

    code = normalized_currency_code(currency)
    palette_key = code if code in CURRENCY_PALETTE else "_fallback"
    palette = CURRENCY_PALETTE[palette_key]
    badge_style = ParagraphStyle(
        f"DuePdfCurrencyAmount{palette_key}", parent=styles["DuePdfBody"],
        fontName=styles["DuePdfKpiValue"].fontName, fontSize=7.5, leading=9,
        textColor=colors.HexColor(palette["text"]),
        backColor=colors.HexColor(palette["background"]),
        borderPadding=(2, 4, 2, 4), alignment=2,
    )
    return Paragraph(f"<b>{escape(str(value))}</b>", badge_style)

def report_pdf_table(story, title, headers, rows, widths, styles, accent="#EAF3FA",
                     currency_columns=(), currency_amount_resolver=None):
    from reportlab.lib import colors
    from reportlab.platypus import Table, TableStyle

    story.append(report_pdf_paragraph(title, styles["DuePdfSection"], bold=True))
    if not rows:
        story.append(report_pdf_paragraph("Nenhum registro encontrado para os filtros informados.", styles["DuePdfSmall"]))
        return
    currency_columns = set(currency_columns)
    data = [[report_pdf_paragraph(header, styles["DuePdfTableHeader"]) for header in headers]]
    for row in rows:
        rendered_row = []
        for index, value in enumerate(row):
            currency = currency_amount_resolver(row, index, value) if currency_amount_resolver else None
            if currency:
                rendered_row.append(report_pdf_currency_amount(value, currency, styles))
            elif index in currency_columns:
                rendered_row.append(report_pdf_currency_badge(value, styles))
            else:
                rendered_row.append(report_pdf_paragraph(value, styles["DuePdfBody"]))
        data.append(rendered_row)
    table = Table(data, colWidths=widths, repeatRows=1, hAlign="LEFT")
    table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(accent)),
        ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#D8E1E8")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#FAFCFD")]),
    ]))
    story.append(table)

def report_pdf_kpis(story, kpis, styles, available_width):
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import Table, TableStyle

    rates = "\n".join(
        f"{item['moeda']}: {rate(item['valor']) if item['valor'] is not None else '-'}"
        for item in kpis["taxas"]
    ) or "-"
    pair_width = (available_width - 8) / 2

    def currency_text(value, currency):
        return money(value)

    def kpi_card(label, value, background, width, centered=False, currency=None):
        label_style = styles["DuePdfKpiLabel"]
        value_style = styles["DuePdfKpiValue"]
        if currency in CURRENCY_PALETTE:
            palette = CURRENCY_PALETTE[currency]
            background = palette["background"]
            label_style = ParagraphStyle(
                f"DuePdfKpiLabel{currency}", parent=label_style,
                textColor=colors.HexColor(palette["text"]),
            )
            value_style = ParagraphStyle(
                f"DuePdfKpiValue{currency}", parent=value_style,
                textColor=colors.HexColor(palette["text"]),
            )
        card = Table([
            [report_pdf_paragraph(label, label_style)],
            [report_pdf_paragraph(value, value_style)],
        ], colWidths=[width])
        card.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor(background)),
            ("BOX", (0, 0), (-1, -1), 0.4, colors.HexColor("#D8E1E8")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("ALIGN", (0, 0), (-1, -1), "CENTER" if centered else "LEFT"),
            ("LEFTPADDING", (0, 0), (-1, -1), 7),
            ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        return card

    def kpi_pair(left, right):
        table = Table([[left, right]], colWidths=[pair_width, pair_width], hAlign="LEFT")
        table.setStyle(TableStyle([
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (0, -1), 4),
            ("LEFTPADDING", (1, 0), (1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
        ]))
        return table

    story.append(report_pdf_paragraph("Indicadores do período", styles["DuePdfSection"], bold=True))
    story.append(kpi_pair(
        kpi_card("Total USD fechado", currency_text(kpis["total_usd"], "USD"), "#EAF3FA", pair_width, currency="USD"),
        kpi_card("Total BRL", currency_text(kpis["total_brl"], "BRL"), "#FFF5D6", pair_width, currency="BRL"),
    ))
    story.append(kpi_pair(
        kpi_card("TAXA PONDERADA", rates, "#E5F4E8", pair_width, centered=True),
        kpi_card("Resultado acumulado x PTAX", currency_text(kpis["resultado_acumulado"], "BRL") if kpis["resultado_acumulado"] is not None else "-", "#EAF3FA", pair_width),
    ))
    story.append(kpi_pair(
        kpi_card("Quantidade de operações", str(kpis["operacoes"]), "#E5F4E8", pair_width),
        kpi_card("Dias com operação", str(kpis["dias"]), "#EAF3FA", pair_width),
    ))
    story.append(kpi_pair(
        kpi_card("Volume médio/operação USD", currency_text(kpis["media_usd_operacao"], "USD"), "#EAF3FA", pair_width, currency="USD"),
        kpi_card("Volume médio/operação BRL", currency_text(kpis["media_brl_operacao"], "BRL"), "#FFF5D6", pair_width, currency="BRL"),
    ))
    story.append(kpi_pair(
        kpi_card("Volume médio/dia USD", currency_text(kpis["media_usd_dia"], "USD"), "#E5F4E8", pair_width, currency="USD"),
        kpi_card("Volume médio/dia BRL", currency_text(kpis["media_brl_dia"], "BRL"), "#EAF3FA", pair_width, currency="BRL"),
    ))

def report_pdf_company_bar_drawing(rows, styles, width=790):
    from reportlab.graphics.shapes import Drawing, Line, Rect, String
    from reportlab.lib import colors

    if not rows:
        return None
    row_height = 24
    height = max(48, len(rows) * row_height + 10)
    left, right = 132, width - 10
    track_width = right - left
    drawing = Drawing(width, height)
    for index, row in enumerate(rows):
        y = height - (index + 1) * row_height + 5
        drawing.add(String(0, y + 5, str(row["nome"]),
                          fontName=styles["DuePdfChartLabel"].fontName,
                          fontSize=6.5, fillColor=colors.HexColor("#557084")))
        drawing.add(Rect(left, y, track_width, 14,
                         fillColor=colors.HexColor("#F4F7F9"),
                         strokeColor=colors.HexColor("#D8E1E8"), strokeWidth=0.4))
        fill_width = max(2.0, track_width * float(row["bar_width"]) / 100) if row["total_brl"] else 2.0
        drawing.add(Rect(left, y, fill_width, 14,
                         fillColor=colors.HexColor(row["bar_color"]), strokeColor=None))
        drawing.add(String(left + fill_width / 2, y + 4, row["total_label"],
                          fontName=styles["DuePdfKpiValue"].fontName,
                          fontSize=6.5, textAnchor="middle",
                          fillColor=colors.HexColor(row["label_color"])))
    drawing.add(Line(left, 2, right, 2, strokeColor=colors.HexColor("#CBD7E2"), strokeWidth=0.5))
    return drawing

def report_pdf_chart_drawing(grafico, styles, width=790, height=175):
    from reportlab.graphics.shapes import Drawing, Line, PolyLine, String
    from reportlab.lib import colors

    points = grafico.get("points", [])
    values = [point[key] for point in points for key in ("ptax_valor", "fechamento_valor") if point.get(key) is not None]
    if not values:
        return None
    minimum, maximum = min(values), max(values)
    padding = max((maximum - minimum) * Decimal("0.12"), Decimal("0.001"))
    minimum -= padding; maximum += padding
    left, right, bottom, top = 34, width - 18, 25, height - 15
    plot_height = top - bottom
    plot_width = right - left
    drawing = Drawing(width, height)
    drawing.add(Line(left, bottom, right, bottom, strokeColor=colors.HexColor("#CBD7E2"), strokeWidth=0.6))
    drawing.add(Line(left, bottom, left, top, strokeColor=colors.HexColor("#CBD7E2"), strokeWidth=0.6))
    drawing.add(String(2, bottom - 2, rate(minimum), fontName=styles["DuePdfChartLabel"].fontName,
                      fontSize=6.5, fillColor=colors.HexColor("#557084")))
    drawing.add(String(2, top - 2, rate(maximum), fontName=styles["DuePdfChartLabel"].fontName,
                      fontSize=6.5, fillColor=colors.HexColor("#557084")))
    scale_x = plot_width / Decimal("720")
    series = (("ptax_valor", "#1769AA"), ("fechamento_valor", "#2F9E54"))
    for key, color in series:
        segment = []
        for point in points:
            value = point.get(key)
            if value is None:
                if len(segment) > 1:
                    drawing.add(PolyLine(segment, strokeColor=colors.HexColor(color), strokeWidth=1.8))
                segment = []
                continue
            x = float(left + (Decimal(str(point["x"])) - Decimal("40")) * scale_x)
            y = float(bottom + ((value - minimum) / (maximum - minimum)) * Decimal(str(plot_height)))
            segment.append((x, y))
        if len(segment) > 1:
            drawing.add(PolyLine(segment, strokeColor=colors.HexColor(color), strokeWidth=1.8))
    for point in points:
        if not point.get("show_label"):
            continue
        x = float(left + (Decimal(str(point["x"])) - Decimal("40")) * scale_x)
        drawing.add(String(x, 8, str(point.get("label") or "-"),
                          fontName=styles["DuePdfChartLabel"].fontName, fontSize=6.5,
                          textAnchor="middle", fillColor=colors.HexColor("#557084")))
    return drawing

def report_pdf_html_metadata(source_html):
    from html.parser import HTMLParser

    class MetadataParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.in_title = False
            self.in_h1 = False
            self.title = []
            self.h1 = []

        def handle_starttag(self, tag, attrs):
            self.in_title = self.in_title or tag == "title"
            self.in_h1 = self.in_h1 or tag == "h1"

        def handle_endtag(self, tag):
            if tag == "title":
                self.in_title = False
            if tag == "h1":
                self.in_h1 = False

        def handle_data(self, data):
            if self.in_title:
                self.title.append(data)
            if self.in_h1:
                self.h1.append(data)

    parser = MetadataParser()
    parser.feed(source_html)
    return " ".join("".join(parser.h1).split()) or " ".join("".join(parser.title).split())

def render_contract_report_pdf(rendered_html, context):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.platypus import SimpleDocTemplate, Spacer

    styles, regular, bold = report_pdf_styles()
    title = report_pdf_html_metadata(rendered_html) or "PAINEL – FECHAMENTOS DE CÂMBIO DE PRONTO"
    output = io.BytesIO()
    page_width, page_height = landscape(A4)
    document = SimpleDocTemplate(output, pagesize=(page_width, page_height),
                                 leftMargin=24, rightMargin=24, topMargin=22, bottomMargin=24,
                                 title=title, author="DUE Control")
    story = [report_pdf_paragraph(title, styles["DuePdfTitle"], bold=True),
             report_pdf_paragraph(
                 f"Safra: {context['safra_label']}  |  Empresa: {context['empresa_label']}  |  "
                 f"Período de apuração: {context['periodo_label']}  |  "
                 f"Visualização: {context['agrupamento_label']}", styles["DuePdfSubtitle"])]
    available_width = page_width - 48
    report_pdf_kpis(story, context["kpis"], styles, available_width)
    story.append(Spacer(1, 2))

    story.append(report_pdf_paragraph("Fechamentos por Empresa — total BRL em milhões",
                                      styles["DuePdfSection"], bold=True))
    company_chart = report_pdf_company_bar_drawing(context["por_empresa_grafico"], styles, available_width)
    if company_chart:
        story.append(company_chart)
    else:
        story.append(report_pdf_paragraph("Nenhum registro encontrado para os filtros informados.", styles["DuePdfSmall"]))

    trading_rows = [
        [item["nome"], money(item["total_usd"]), money(item["total_brl"]), report_pdf_percent(item["participacao"])]
        for item in context["por_trading"]
    ]
    if trading_rows:
        trading_rows.append([
            "TOTAL GERAL",
            money(context["kpis"]["total_usd"]),
            money(context["kpis"]["total_brl"]),
            report_pdf_percent(100 if context["kpis"]["total_brl"] else 0),
        ])
    report_pdf_table(story, "Fechamentos por trading/cliente",
                     ["TRADING/CLIENTE", "TOTAL USD", "TOTAL BRL", "%"],
                     trading_rows,
                     [available_width * .43, available_width * .18, available_width * .21, available_width * .18], styles,
                     accent="#FFF5D6",
                     currency_amount_resolver=lambda row, index, value: {1: "USD", 2: "BRL"}.get(index))
    report_pdf_table(story, "Fechamentos por Banco Recebedor",
                     ["Banco", "Total BRL", "Participação %"],
                     [[item["nome"], money(item["total_brl"]), report_pdf_percent(item["participacao"])]
                      for item in context["por_banco"]],
                     [available_width * .61, available_width * .21, available_width * .18], styles,
                     accent="#E5F4E8",
                     currency_amount_resolver=lambda row, index, value: "BRL" if index == 1 else None)

    report_pdf_table(story, "Estatísticas",
                     ["Indicador", "Valor"],
                     [["Dias acima da PTAX", context["stats"]["dias_acima"]],
                      ["Dias abaixo da PTAX", context["stats"]["dias_abaixo"]],
                      ["Total de dias com operação", context["stats"]["dias_operacao"]],
                      ["Resultado acumulado", money(context["stats"]["resultado_acumulado"]) if context["stats"]["resultado_acumulado"] is not None else "-"]],
                     [available_width * .68, available_width * .32], styles, accent="#FFF5D6",
                     currency_amount_resolver=lambda row, index, value: "BRL" if index == 1 and row[0] == "Resultado acumulado" else None)
    report_pdf_table(story, f"Fechamentos por período — {context['agrupamento_label']}",
                     ["Período", "Moeda", "Operações", "Volume", "Total BRL", "Taxa ponderada", "Resultado acumulado", "Resultado (R$)"],
                     [[item["rotulo"], item["moeda"], item["resumo"]["contratos"], money(item["resumo"]["volume"]),
                       money(item["resumo"]["brl_total"]),
                       rate(item["resumo"]["taxa_ponderada"]) if item["resumo"]["taxa_ponderada"] is not None else "-",
                       money(item["resumo"]["resultado_acumulado"]) if item["resumo"].get("resultado_acumulado") is not None else "-",
                       money(item["resumo"]["resultado"]) if item["resumo"]["resultado"] is not None else "-"]
                      for item in context["periodos"]],
                     [available_width * .17, available_width * .08, available_width * .09, available_width * .13,
                      available_width * .14, available_width * .12, available_width * .15, available_width * .12], styles,
                     accent="#EAF3FA", currency_columns=(1,),
                     currency_amount_resolver=lambda row, index, value: {
                         3: row[1], 4: "BRL", 6: "BRL", 7: "BRL"
                     }.get(index))

    story.append(report_pdf_paragraph("Evolução por período — Taxa ponderada × PTAX BACEN", styles["DuePdfSection"], bold=True))
    for grafico in context["graficos"]:
        story.append(report_pdf_paragraph(f"{grafico['moeda']} — {grafico['granularidade_label']}", styles["DuePdfSmall"], bold=True))
        drawing = report_pdf_chart_drawing(grafico, styles)
        if drawing:
            story.append(drawing)
            story.append(report_pdf_paragraph("PTAX BACEN   •   Taxa média ponderada pelo volume", styles["DuePdfSmall"]))
        else:
            story.append(report_pdf_paragraph("Não há taxas suficientes para desenhar o gráfico.", styles["DuePdfSmall"]))

    def footer(canvas, doc):
        canvas.saveState()
        canvas.setFont(regular, 7)
        canvas.setFillColor(colors.HexColor("#557084"))
        canvas.drawString(24, 12, f"Emitido em {context['data_emissao']}")
        canvas.drawRightString(page_width - 24, 12, f"Página {doc.page}")
        canvas.restoreState()

    document.build(story, onFirstPage=footer, onLaterPages=footer)
    output.seek(0)
    return output

@app.route("/contratos/relatorios/pdf")
def relatorios_contratos_pdf():
    agrupamento = (request.args.get("agrupamento", "auto") or "auto").strip().lower()
    if agrupamento not in {"auto", *REPORT_GRANULARITIES}:
        return "Granularidade inválida. Use diário, semanal ou mensal.", 400
    try:
        context = build_contract_report_context(request.args, forced_granularity=agrupamento)
    except ValueError as exc:
        return str(exc), 400
    rendered_html = render_template("relatorios_fechamentos_pdf.html", **context)
    output = render_contract_report_pdf(rendered_html, context)
    filename = f"fechamentos_cambio_{context['agrupamento']}.pdf"
    response = send_file(output, as_attachment=False, download_name=filename, mimetype="application/pdf")
    response.headers["Content-Disposition"] = f'inline; filename="{filename}"'
    return response

def ndf_sorting(args, sort_param, direction_param, page_param, default_sort=None):
    fields = {
        "numero_operacao": ("numero_operacao", "text"),
        "contraparte": ("contraparte", "text"),
        "tipo": ("tipo", "text"),
        "posicao": ("posicao", "text"),
        "data_contratacao": ("data_contratacao", "date"),
        "data_vencimento": ("data_vencimento", "date"),
        "moeda": ("moeda", "text"),
        "valor_contratado": ("valor_contratado", "number"),
        "taxa_contratada": ("taxa_contratada", "number"),
        "status": ("status", "text"),
    }
    return fields, *build_sorting(
        args, fields, sort_param=sort_param,
        direction_param=direction_param, page_param=page_param,
        default_sort=default_sort, default_direction="DESC",
    )


@app.route("/derivativos")
def dashboard_derivativos():
    hoje = date.today().isoformat()
    conn = db()
    resumo_row = conn.execute("""
        SELECT COUNT(*) AS ativas,
               COALESCE(SUM(CASE WHEN moeda='USD' THEN valor_contratado ELSE 0 END), 0) AS usd_contratado,
               COALESCE(SUM(CASE WHEN moeda='USD' AND data_vencimento >= ?
                                 THEN valor_contratado ELSE 0 END), 0) AS usd_a_vencer
        FROM ndfs
        WHERE status=?
    """, (hoje, NDF_STATUS_ATIVA)).fetchone()
    proximos_total = resumo_row["ativas"]
    sort_fields, sort, direction, sort_links = ndf_sorting(
        request.args, "proximos_sort", "proximos_direction", "page", None
    )
    proximos_pagination = build_pagination(request.args, proximos_total, endpoint="dashboard_derivativos")
    if sort:
        order_sql = f"{sort_sql_term(sort_fields[sort][0], direction, sort_fields[sort][1])}, id {direction}"
    else:
        order_sql = "CASE WHEN data_vencimento < ? THEN 0 ELSE 1 END, data_vencimento ASC, id DESC"
    query_params = [NDF_STATUS_ATIVA]
    if not sort:
        query_params.append(hoje)
    query_params.extend([proximos_pagination["per_page"], proximos_pagination["offset"]])
    proximos = [decorate_ndf(row) for row in conn.execute("""
        SELECT *
        FROM ndfs
        WHERE status=?
        ORDER BY """ + order_sql + """
         LIMIT ? OFFSET ?
    """, query_params).fetchall()]
    conn.close()
    resumo = {
        "ativas": resumo_row["ativas"],
        "usd_contratado": decimal_value(resumo_row["usd_contratado"]),
        "usd_a_vencer": decimal_value(resumo_row["usd_a_vencer"]),
    }
    return render_template("derivativos.html", resumo=resumo, proximos=proximos,
                           proximos_pagination=proximos_pagination,
                           proximos_sort=sort, proximos_direction=direction,
                           proximos_sort_links=sort_links)

@app.route("/derivativos/ndfs")
def lista_ndfs():
    conn = db()
    ndfs_total = conn.execute("SELECT COUNT(*) FROM ndfs").fetchone()[0]
    sort_fields, sort, direction, sort_links = ndf_sorting(
        request.args, "sort", "direction", "page", None
    )
    pagination = build_pagination(request.args, ndfs_total, endpoint="lista_ndfs")
    order_sql = (
        f"{sort_sql_term(sort_fields[sort][0], direction, sort_fields[sort][1])}, id {direction}"
        if sort else "id DESC"
    )
    ndfs = [decorate_ndf(row) for row in conn.execute(
        "SELECT * FROM ndfs ORDER BY " + order_sql + " LIMIT ? OFFSET ?",
        (pagination["per_page"], pagination["offset"])
    ).fetchall()]
    conn.close()
    return render_template("ndfs.html", ndfs=ndfs, ndfs_total=ndfs_total,
                           pagination=pagination, sort=sort,
                           direction=direction, sort_links=sort_links)

@app.route("/ndf/novo", methods=["GET", "POST"])
def novo_ndf():
    conn = db()
    if request.method == "POST":
        try:
            data = parse_ndf_form(request.form, conn)
            conn.execute("""
                INSERT INTO ndfs
                    (numero_operacao,cnpj,cliente_id,contraparte_id,contraparte,tipo,moeda,valor_contratado,
                     taxa_contratada,data_contratacao,data_vencimento,posicao,
                     finalidade,observacao,status,competencia_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                data["numero_operacao"], data["cnpj"], data["cliente_id"], data["contraparte_id"],
                data["contraparte"], data["tipo"],
                data["moeda"], data["valor_contratado"], data["taxa_contratada"],
                data["data_contratacao"], data["data_vencimento"], data["posicao"],
                data["finalidade"], data["observacao"], data["status"], data["competencia_id"],
            ))
            ndf_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.commit()
            conn.close()
            flash("NDF cadastrada com sucesso.", "success")
            return redirect(url_for("detalhe_ndf", ndf_id=ndf_id))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe uma NDF com esse número/ID de operação.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
    empresas, empresa_id = empresas_for_form(
        conn, selected_id=request.form.get("empresa_id") if request.method == "POST" else None
    )
    clientes = clientes_for_form(conn)
    contrapartes = contrapartes_for_form(conn)
    cliente_id = form_record_id(request.form.get("cliente_id")) if request.method == "POST" else None
    contraparte_id = form_record_id(request.form.get("contraparte_id")) if request.method == "POST" else None
    competencias = competencias_for_empresa(conn, empresa_id)
    competencia_id = form_record_id(request.form.get("competencia_id")) if request.method == "POST" else None
    if not competencia_id and empresa_id:
        sugerida = sugerir_competencia(conn, empresa_id, request.form.get("data_contratacao") or date.today().isoformat())
        competencia_id = sugerida["id"] if sugerida else None
    conn.close()
    return render_template("ndf_form.html", ndf=None, empresas=empresas, empresa_id=empresa_id,
                           clientes=clientes, cliente_id=cliente_id,
                           contrapartes=contrapartes, contraparte_id=contraparte_id,
                           competencias=competencias, competencia_id=competencia_id,
                           ndf_tipos=NDF_TIPOS, ndf_posicoes=NDF_POSICOES, ndf_statuses=NDF_STATUSES)

@app.route("/ndf/<int:ndf_id>")
def detalhe_ndf(ndf_id):
    conn = db()
    ndf = conn.execute("""
        SELECT n.*, c.nome AS cliente_nome, c.pais AS cliente_pais
        FROM ndfs n
        LEFT JOIN clientes c ON c.id=n.cliente_id
        WHERE n.id=?
    """, (ndf_id,)).fetchone()
    conn.close()
    if not ndf:
        return "NDF não encontrada", 404
    return render_template("ndf_detalhe.html", ndf=decorate_ndf(ndf))

@app.route("/ndf/<int:ndf_id>/editar", methods=["GET", "POST"])
def editar_ndf(ndf_id):
    conn = db()
    ndf = conn.execute("SELECT * FROM ndfs WHERE id=?", (ndf_id,)).fetchone()
    if not ndf:
        conn.close()
        return "NDF não encontrada", 404
    if request.method == "POST":
        try:
            data = parse_ndf_form(request.form, conn, current=ndf)
            conn.execute("""
                UPDATE ndfs SET numero_operacao=?,cnpj=?,cliente_id=?,contraparte_id=?,contraparte=?,tipo=?,moeda=?,
                    valor_contratado=?,taxa_contratada=?,data_contratacao=?,data_vencimento=?,
                    posicao=?,finalidade=?,observacao=?,status=?,competencia_id=?
                WHERE id=?
            """, (
                data["numero_operacao"], data["cnpj"], data["cliente_id"], data["contraparte_id"],
                data["contraparte"], data["tipo"],
                data["moeda"], data["valor_contratado"], data["taxa_contratada"],
                data["data_contratacao"], data["data_vencimento"], data["posicao"],
                data["finalidade"], data["observacao"], data["status"], data["competencia_id"], ndf_id,
            ))
            conn.commit()
            conn.close()
            flash("NDF atualizada com sucesso.", "success")
            return redirect(url_for("detalhe_ndf", ndf_id=ndf_id))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe uma NDF com esse número/ID de operação.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
    empresas, empresa_id = empresas_for_form(
        conn, ndf["cnpj"], request.form.get("empresa_id") if request.method == "POST" else None
    )
    clientes = clientes_for_form(conn)
    contrapartes = contrapartes_for_form(conn)
    empresa_id = empresa_id_por_cnpj(conn, ndf["cnpj"])
    competencias = competencias_for_empresa(conn, empresa_id)
    competencia_id = form_record_id(request.form.get("competencia_id"), ndf["competencia_id"] if "competencia_id" in ndf.keys() else None)
    cliente_id = form_record_id(
        request.form.get("cliente_id") if request.method == "POST" else ndf["cliente_id"]
    )
    contraparte_id = form_record_id(
        request.form.get("contraparte_id") if request.method == "POST" else ndf["contraparte_id"]
    )
    ndf_data = decorate_ndf(ndf)
    conn.close()
    return render_template("ndf_form.html", ndf=ndf_data, empresas=empresas, empresa_id=empresa_id,
                           clientes=clientes, cliente_id=cliente_id,
                           contrapartes=contrapartes, contraparte_id=contraparte_id,
                           competencias=competencias, competencia_id=competencia_id,
                           ndf_tipos=NDF_TIPOS, ndf_posicoes=NDF_POSICOES, ndf_statuses=NDF_STATUSES)

@app.route("/derivativos/ndfs/excluir-lote", methods=["POST"])
def excluir_ndfs_lote():
    conn = db()
    try:
        ndf_ids = selected_record_ids(request.form)
        conn.execute("BEGIN IMMEDIATE")
        ensure_existing_record_ids(conn, "ndfs", ndf_ids, "NDFs")
        placeholders = ",".join("?" for _ in ndf_ids)
        conn.execute(f"DELETE FROM ndfs WHERE id IN ({placeholders})", ndf_ids)
        conn.commit()
        flash(f"{len(ndf_ids)} NDF(s) excluída(s) com sucesso.", "success")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    except (sqlite3.Error, OverflowError):
        conn.rollback()
        flash("Não foi possível concluir a exclusão das NDFs.", "danger")
    except Exception:
        conn.rollback()
        flash("Não foi possível concluir a exclusão das NDFs.", "danger")
    finally:
        conn.close()
    return redirect_batch_result("lista_ndfs")

@app.route("/derivativos/ptax")
def ptax():
    return render_ptax_page()

@app.route("/derivativos/ptax/consultar", methods=["POST"])
def consultar_ptax():
    consulta = {
        "moeda": request.form.get("moeda"),
        "data_inicial": request.form.get("data_inicial"),
        "data_final": request.form.get("data_final"),
    }
    try:
        moeda, data_inicial, data_final = parse_ptax_period(request.form)
        previsao = consultar_ptax_api(moeda, data_inicial, data_final)
        return render_ptax_page(previsao=previsao, consulta=consulta)
    except ValueError as exc:
        flash(str(exc), "danger")
        return render_ptax_page(consulta=consulta)

@app.route("/derivativos/ptax/importar", methods=["POST"])
def importar_ptax():
    conn = db()
    try:
        registros = parse_ptax_importacao(request.form)
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany("""
            INSERT INTO ptax_cotacoes (data_cotacao,moeda,ptax_compra,ptax_venda)
            VALUES (?,?,?,?)
            ON CONFLICT(moeda,data_cotacao) DO UPDATE SET
                ptax_compra=excluded.ptax_compra,
                ptax_venda=excluded.ptax_venda
        """, [(
            registro["data_cotacao"], registro["moeda"],
            registro["ptax_compra"], registro["ptax_venda"],
        ) for registro in registros])
        conn.commit()
        flash(f"{len(registros)} cotação(ões) PTAX importada(s)/atualizada(s) com sucesso.", "success")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    except sqlite3.Error:
        conn.rollback()
        flash("Não foi possível gravar as cotações PTAX.", "danger")
    finally:
        conn.close()
    return redirect(url_for("ptax"))

@app.route("/configuracoes")
def configuracoes():
    return render_template("configuracoes.html")


@app.route("/configuracoes/produtos", methods=["GET", "POST"])
def cadastro_produtos():
    conn = db()
    selected_empresa_id = (
        form_record_id(request.form.get("empresa_id"))
        if request.method == "POST"
        else form_record_id(request.args.get("empresa_id"))
    )
    nome = request.form.get("nome", "") if request.method == "POST" else ""
    if request.method == "POST":
        try:
            data = produto_form_data(request.form, conn)
            conn.execute(
                "INSERT INTO produtos (empresa_id, nome) VALUES (?, ?)",
                (data["empresa_id"], data["nome"]),
            )
            conn.commit()
            conn.close()
            flash("Produto cadastrado com sucesso.", "success")
            return redirect(url_for("cadastro_produtos"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe um produto com esse nome para a empresa selecionada.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")

    empresas = conn.execute(
        "SELECT id, razao_social, apelido, cnpj, prioridade FROM empresas ORDER BY "
        + empresa_order_sql()
    ).fetchall()
    produtos_total = conn.execute("SELECT COUNT(*) FROM produtos").fetchone()[0]
    pagination = build_pagination(request.args, produtos_total, endpoint="cadastro_produtos")
    produtos = conn.execute(
        f"""
        SELECT p.id, p.empresa_id, p.nome, p.ativo, p.created_at, p.updated_at,
               e.razao_social, e.apelido
        FROM produtos p
        JOIN empresas e ON e.id=p.empresa_id
        ORDER BY {empresa_order_sql('e')}, p.nome, p.id
        LIMIT ? OFFSET ?
        """,
        (pagination["per_page"], pagination["offset"]),
    ).fetchall()
    conn.close()
    return render_template(
        "produtos.html", produtos=produtos, empresas=empresas,
        produto_em_edicao=None, nome=nome,
        empresa_id=selected_empresa_id, pagination=pagination,
    )


@app.route("/configuracoes/produtos/<int:produto_id>/editar", methods=["GET", "POST"])
def editar_produto(produto_id):
    conn = db()
    produto = conn.execute(
        "SELECT id, empresa_id, nome, ativo FROM produtos WHERE id=?", (produto_id,)
    ).fetchone()
    if not produto:
        conn.close()
        return "Produto não encontrado", 404

    nome = produto["nome"]
    selected_empresa_id = produto["empresa_id"]
    if request.method == "POST":
        nome = request.form.get("nome", "")
        selected_empresa_id = form_record_id(request.form.get("empresa_id"))
        try:
            data = produto_form_data(request.form, conn, current=produto)
            conn.execute(
                "UPDATE produtos SET empresa_id=?, nome=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (data["empresa_id"], data["nome"], produto_id),
            )
            conn.commit()
            conn.close()
            flash("Produto atualizado com sucesso.", "success")
            return redirect(url_for("cadastro_produtos"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe um produto com esse nome para a empresa selecionada.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
        produto = dict(produto)
        produto.update(request.form)
        produto["id"] = produto_id

    empresas = conn.execute(
        "SELECT id, razao_social, apelido, cnpj, prioridade FROM empresas ORDER BY "
        + empresa_order_sql()
    ).fetchall()
    produtos_total = conn.execute("SELECT COUNT(*) FROM produtos").fetchone()[0]
    pagination = build_pagination(request.args, produtos_total, endpoint="cadastro_produtos")
    produtos = conn.execute(
        f"""
        SELECT p.id, p.empresa_id, p.nome, p.ativo, p.created_at, p.updated_at,
               e.razao_social, e.apelido
        FROM produtos p
        JOIN empresas e ON e.id=p.empresa_id
        ORDER BY {empresa_order_sql('e')}, p.nome, p.id
        LIMIT ? OFFSET ?
        """,
        (pagination["per_page"], pagination["offset"]),
    ).fetchall()
    conn.close()
    return render_template(
        "produtos.html", produtos=produtos, empresas=empresas,
        produto_em_edicao=produto, nome=nome,
        empresa_id=selected_empresa_id, pagination=pagination,
    )


@app.route("/configuracoes/produtos/<int:produto_id>/alternar", methods=["POST"])
def alternar_produto(produto_id):
    conn = db()
    produto = conn.execute(
        "SELECT id, nome, ativo FROM produtos WHERE id=?", (produto_id,)
    ).fetchone()
    if not produto:
        conn.close()
        return "Produto não encontrado", 404
    ativo = 0 if produto["ativo"] else 1
    conn.execute(
        "UPDATE produtos SET ativo=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (ativo, produto_id),
    )
    conn.commit()
    conn.close()
    flash(
        f"Produto {produto['nome']} {'ativado' if ativo else 'inativado'} com sucesso.",
        "success",
    )
    return redirect(url_for("cadastro_produtos"))


@app.route("/configuracoes/unidades", methods=["GET", "POST"])
def cadastro_unidades():
    conn = db()
    nome = request.form.get("nome", "") if request.method == "POST" else ""
    if request.method == "POST":
        try:
            data = unidade_form_data(request.form)
            conn.execute(
                "INSERT INTO unidades (nome) VALUES (?)", (data["nome"],)
            )
            conn.commit()
            conn.close()
            flash("Unidade cadastrada com sucesso.", "success")
            return redirect(url_for("cadastro_unidades"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe uma unidade com esse nome.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")

    unidades_total = conn.execute("SELECT COUNT(*) FROM unidades").fetchone()[0]
    pagination = build_pagination(request.args, unidades_total, endpoint="cadastro_unidades")
    unidades = conn.execute(
        """
        SELECT id, nome, ativo, created_at, updated_at
        FROM unidades
        ORDER BY nome, id
        LIMIT ? OFFSET ?
        """,
        (pagination["per_page"], pagination["offset"]),
    ).fetchall()
    conn.close()
    return render_template(
        "unidades.html", unidades=unidades, unidade_em_edicao=None,
        nome=nome, pagination=pagination,
    )


@app.route("/configuracoes/unidades/<int:unidade_id>/editar", methods=["GET", "POST"])
def editar_unidade(unidade_id):
    conn = db()
    unidade = conn.execute(
        "SELECT id, nome, ativo FROM unidades WHERE id=?", (unidade_id,)
    ).fetchone()
    if not unidade:
        conn.close()
        return "Unidade não encontrada", 404

    nome = unidade["nome"]
    if request.method == "POST":
        nome = request.form.get("nome", "")
        try:
            data = unidade_form_data(request.form)
            conn.execute(
                "UPDATE unidades SET nome=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (data["nome"], unidade_id),
            )
            conn.commit()
            conn.close()
            flash("Unidade atualizada com sucesso.", "success")
            return redirect(url_for("cadastro_unidades"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe uma unidade com esse nome.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
        unidade = dict(unidade)
        unidade.update(request.form)
        unidade["id"] = unidade_id

    unidades_total = conn.execute("SELECT COUNT(*) FROM unidades").fetchone()[0]
    pagination = build_pagination(request.args, unidades_total, endpoint="cadastro_unidades")
    unidades = conn.execute(
        """
        SELECT id, nome, ativo, created_at, updated_at
        FROM unidades
        ORDER BY nome, id
        LIMIT ? OFFSET ?
        """,
        (pagination["per_page"], pagination["offset"]),
    ).fetchall()
    conn.close()
    return render_template(
        "unidades.html", unidades=unidades, unidade_em_edicao=unidade,
        nome=nome, pagination=pagination,
    )


@app.route("/configuracoes/unidades/<int:unidade_id>/alternar", methods=["POST"])
def alternar_unidade(unidade_id):
    conn = db()
    unidade = conn.execute(
        "SELECT id, nome, ativo FROM unidades WHERE id=?", (unidade_id,)
    ).fetchone()
    if not unidade:
        conn.close()
        return "Unidade não encontrada", 404
    ativo = 0 if unidade["ativo"] else 1
    conn.execute(
        "UPDATE unidades SET ativo=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (ativo, unidade_id),
    )
    conn.commit()
    conn.close()
    flash(
        f"Unidade {unidade['nome']} {'ativada' if ativo else 'inativada'} com sucesso.",
        "success",
    )
    return redirect(url_for("cadastro_unidades"))


@app.route("/configuracoes/padroes", methods=["GET", "POST"])
def configuracoes_padroes():
    conn = db()
    selected_empresa_id = (
        form_record_id(request.form.get("empresa_id"))
        if request.method == "POST"
        else form_record_id(request.args.get("empresa_id"))
    )
    form_values = None
    if request.method == "POST":
        form_values = {
            "empresa_id": request.form.get("empresa_id", ""),
            "banco_credito_id": request.form.get("banco_credito_id", ""),
            "banco_referenciado_id": request.form.get("banco_referenciado_id", ""),
            "banco_liquidacao_id": request.form.get("banco_liquidacao_id", ""),
            "previsao_embarque_dias": request.form.get("previsao_embarque_dias", ""),
        }
        try:
            data = configuracoes_padrao_form_data(request.form, conn)
            if all(data[field] is None for field in (
                "banco_credito_id", "banco_referenciado_id", "banco_liquidacao_id",
                "previsao_embarque_dias",
            )):
                conn.execute(
                    "DELETE FROM configuracoes_padrao WHERE empresa_id=?",
                    (data["empresa_id"],),
                )
            else:
                conn.execute("""
                    INSERT INTO configuracoes_padrao
                        (empresa_id,banco_credito_id,banco_referenciado_id,banco_liquidacao_id,
                         previsao_embarque_dias,updated_at)
                    VALUES (?,?,?,?,?,CURRENT_TIMESTAMP)
                    ON CONFLICT(empresa_id) DO UPDATE SET
                        banco_credito_id=excluded.banco_credito_id,
                        banco_referenciado_id=excluded.banco_referenciado_id,
                        banco_liquidacao_id=excluded.banco_liquidacao_id,
                        previsao_embarque_dias=excluded.previsao_embarque_dias,
                        updated_at=CURRENT_TIMESTAMP
                """, (
                    data["empresa_id"], data["banco_credito_id"],
                    data["banco_referenciado_id"], data["banco_liquidacao_id"],
                    data["previsao_embarque_dias"],
                ))
            conn.commit()
            conn.close()
            flash("Configurações padrão salvas com sucesso.", "success")
            return redirect(url_for("configuracoes_padroes", empresa_id=data["empresa_id"]))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Não foi possível salvar as configurações padrão.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")

    empresas = conn.execute(
        "SELECT id, razao_social, apelido, cnpj, prioridade FROM empresas ORDER BY "
        + empresa_order_sql()
    ).fetchall()
    contrapartes = contrapartes_for_form(conn)
    padroes = configuracoes_padrao_for_empresa(conn, selected_empresa_id)
    if form_values is None:
        form_values = {
            "empresa_id": str(selected_empresa_id) if selected_empresa_id else "",
            "banco_credito_id": str(padroes["banco_credito_id"]) if padroes and padroes["banco_credito_id"] else "",
            "banco_referenciado_id": str(padroes["banco_referenciado_id"]) if padroes and padroes["banco_referenciado_id"] else "",
            "banco_liquidacao_id": str(padroes["banco_liquidacao_id"]) if padroes and padroes["banco_liquidacao_id"] else "",
            "previsao_embarque_dias": (
                str(padroes["previsao_embarque_dias"])
                if padroes and padroes["previsao_embarque_dias"] is not None
                else ""
            ),
        }
    configuracoes_total = conn.execute("SELECT COUNT(*) FROM empresas").fetchone()[0]
    configuracoes_pagination = build_pagination(
        request.args, configuracoes_total, endpoint="configuracoes_padroes"
    )
    configuracoes = conn.execute("""
        SELECT e.id AS empresa_id, e.razao_social, e.apelido,
               cp.nome AS banco_credito_nome,
               br.nome AS banco_referenciado_nome,
               bl.nome AS banco_liquidacao_nome,
               p.previsao_embarque_dias
        FROM empresas e
        LEFT JOIN configuracoes_padrao p ON p.empresa_id=e.id
        LEFT JOIN contrapartes cp ON cp.id=p.banco_credito_id
        LEFT JOIN contrapartes br ON br.id=p.banco_referenciado_id
        LEFT JOIN contrapartes bl ON bl.id=p.banco_liquidacao_id
        ORDER BY """ + empresa_order_sql("e") + " LIMIT ? OFFSET ?",
        (configuracoes_pagination["per_page"], configuracoes_pagination["offset"])
    ).fetchall()
    conn.close()
    return render_template(
        "configuracoes_padroes.html", empresas=empresas,
        contrapartes=contrapartes, form_values=form_values,
        configuracoes=configuracoes,
        pagination=configuracoes_pagination,
    )

@app.route("/configuracoes/empresas", methods=["GET", "POST"])
def cadastro_empresas():
    conn = db()
    if request.method == "POST":
        try:
            data = empresa_form_data(request.form, conn)
            conn.execute(
                "INSERT INTO empresas (razao_social, cnpj, apelido, prioridade) VALUES (?,?,?,?)",
                (data["razao_social"], data["cnpj"], data["apelido"], data["prioridade"]),
            )
            conn.commit()
            conn.close()
            flash("Empresa cadastrada com sucesso.", "success")
            return redirect(url_for("cadastro_empresas"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe uma empresa cadastrada com este CNPJ.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
    empresas_total = conn.execute("SELECT COUNT(*) FROM empresas").fetchone()[0]
    pagination = build_pagination(request.args, empresas_total, endpoint="cadastro_empresas")
    empresas = conn.execute(
        "SELECT id, razao_social, cnpj, apelido, prioridade FROM empresas ORDER BY "
        + empresa_order_sql() + " LIMIT ? OFFSET ?",
        (pagination["per_page"], pagination["offset"])
    ).fetchall()
    conn.close()
    form_values = {
        "razao_social": request.form.get("razao_social", "") if request.method == "POST" else "",
        "cnpj": request.form.get("cnpj", "") if request.method == "POST" else "",
        "apelido": request.form.get("apelido", "") if request.method == "POST" else "",
        "prioridade": request.form.get("prioridade", "") if request.method == "POST" else "",
    }
    return render_template("empresas.html", empresas=empresas,
                           empresa_em_edicao=None, form_values=form_values,
                           pagination=pagination)

@app.route("/configuracoes/empresas/<int:empresa_id>/editar", methods=["GET", "POST"])
def editar_empresa(empresa_id):
    conn = db()
    empresa = conn.execute(
        "SELECT id, razao_social, cnpj, apelido, prioridade FROM empresas WHERE id=?",
        (empresa_id,),
    ).fetchone()
    if not empresa:
        conn.close()
        return "Empresa não encontrada", 404

    if request.method == "POST":
        try:
            data = empresa_form_data(request.form, conn, current=empresa)
            conn.execute(
                "UPDATE empresas SET razao_social=?, cnpj=?, apelido=?, prioridade=? WHERE id=?",
                (data["razao_social"], data["cnpj"], data["apelido"], data["prioridade"], empresa_id),
            )
            conn.commit()
            conn.close()
            flash("Empresa atualizada com sucesso.", "success")
            return redirect(url_for("cadastro_empresas"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe uma empresa cadastrada com este CNPJ.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")

    empresas_total = conn.execute("SELECT COUNT(*) FROM empresas").fetchone()[0]
    pagination = build_pagination(request.args, empresas_total, endpoint="cadastro_empresas")
    empresas = conn.execute(
        "SELECT id, razao_social, cnpj, apelido, prioridade FROM empresas ORDER BY "
        + empresa_order_sql() + " LIMIT ? OFFSET ?",
        (pagination["per_page"], pagination["offset"])
    ).fetchall()
    form_values = {
        "razao_social": request.form.get("razao_social", empresa["razao_social"]),
        "cnpj": request.form.get("cnpj", empresa["cnpj"]),
        "apelido": request.form.get("apelido", empresa["apelido"] or ""),
        "prioridade": request.form.get("prioridade", empresa["prioridade"] or ""),
    }
    conn.close()
    return render_template("empresas.html", empresas=empresas,
                           empresa_em_edicao=empresa, form_values=form_values,
                           pagination=pagination)

@app.route("/configuracoes/clientes", methods=["GET", "POST"])
def cadastro_clientes():
    conn = db()
    nome = normalize_client_name_display(request.form.get("nome")) if request.method == "POST" else ""
    pais_selecionado = request.form.get("pais") if request.method == "POST" else ""
    if request.method == "POST":
        try:
            if not nome:
                raise ValueError("O nome do cliente é obrigatório.")
            pais = normalize_pais(pais_selecionado)
            existing_clients = conn.execute(
                "SELECT id, nome FROM clientes WHERE pais=?", (pais,)
            ).fetchall()
            if any(normalize_client_name_key(client["nome"]) == normalize_client_name_key(nome)
                   for client in existing_clients):
                raise ValueError("Já existe um cliente equivalente cadastrado para este país.")
            conn.execute(
                "INSERT INTO clientes (nome, pais) VALUES (?, ?)",
                (nome, pais),
            )
            conn.commit()
            conn.close()
            flash("Cliente cadastrado com sucesso.", "success")
            return redirect(url_for("cadastro_clientes"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe um cliente cadastrado com este nome e país.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
    clientes_total = conn.execute("SELECT COUNT(*) FROM clientes").fetchone()[0]
    pagination = build_pagination(request.args, clientes_total, endpoint="cadastro_clientes")
    clientes = clientes_com_vinculos(conn, pagination)
    conn.close()
    return render_template(
        "clientes.html", clientes=clientes, paises=CLIENTE_PAISES_ORDENADOS,
        nome=nome, pais_selecionado=pais_selecionado, cliente_em_edicao=None,
        pagination=pagination,
    )

@app.route("/configuracoes/clientes/<int:cliente_id>/editar", methods=["GET", "POST"])
def editar_cliente(cliente_id):
    conn = db()
    cliente = conn.execute(
        "SELECT id, nome, pais FROM clientes WHERE id=?", (cliente_id,)
    ).fetchone()
    if not cliente:
        conn.close()
        return "Cliente não encontrado", 404

    nome = normalize_client_name_display(request.form.get("nome")) if request.method == "POST" else cliente["nome"]
    pais_selecionado = request.form.get("pais") if request.method == "POST" else cliente["pais"]
    if request.method == "POST":
        try:
            conn.execute("BEGIN IMMEDIATE")
            data = cliente_form_data(request.form, conn, current_id=cliente_id)
            conn.execute(
                "UPDATE clientes SET nome=?, pais=? WHERE id=?",
                (data["nome"], data["pais"], cliente_id),
            )
            conn.execute(
                "UPDATE contratos SET cliente=? WHERE cliente_id=?",
                (data["nome"], cliente_id),
            )
            conn.execute(
                "UPDATE dues SET cliente=? WHERE cliente_id=?",
                (data["nome"], cliente_id),
            )
            conn.commit()
            conn.close()
            flash("Cliente atualizado com sucesso.", "success")
            return redirect(url_for("cadastro_clientes"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe um cliente cadastrado com este nome e país.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
        except sqlite3.Error:
            conn.rollback()
            flash("Não foi possível atualizar o cliente.", "danger")

    clientes_total = conn.execute("SELECT COUNT(*) FROM clientes").fetchone()[0]
    pagination = build_pagination(request.args, clientes_total, endpoint="cadastro_clientes")
    clientes = clientes_com_vinculos(conn, pagination)
    conn.close()
    return render_template(
        "clientes.html", clientes=clientes, paises=CLIENTE_PAISES_ORDENADOS,
        nome=nome, pais_selecionado=pais_selecionado, cliente_em_edicao=cliente,
        pagination=pagination,
    )

@app.route("/configuracoes/clientes/<int:cliente_id>/excluir", methods=["POST"])
def excluir_cliente(cliente_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        cliente = conn.execute(
            "SELECT id FROM clientes WHERE id=?", (cliente_id,)
        ).fetchone()
        if not cliente:
            conn.rollback()
            return "Cliente não encontrado", 404

        vinculos = cliente_vinculos(conn, cliente_id)
        total_vinculos = sum(len(registros) for registros in vinculos.values())
        if total_vinculos:
            conn.rollback()
            flash(
                "Não é possível excluir este cliente porque existem "
                f"{total_vinculos} vínculo(s) com Invoice, Contrato comercial, "
                "Contrato Câmbio ou NDF.",
                "danger",
            )
            return redirect(url_for("cadastro_clientes") + f"#cliente-{cliente_id}")

        conn.execute("DELETE FROM clientes WHERE id=?", (cliente_id,))
        conn.commit()
        flash("Cliente excluído com sucesso.", "success")
    except sqlite3.Error:
        conn.rollback()
        flash("Não foi possível excluir o cliente.", "danger")
    finally:
        conn.close()
    return redirect(url_for("cadastro_clientes"))


@app.route("/configuracoes/contratos-comerciais/opcoes")
def opcoes_contratos_comerciais_invoice():
    cliente_id = form_record_id(request.args.get("cliente_id"))
    if not cliente_id:
        return jsonify([])
    conn = db()
    rows = invoice_commercial_contracts_for_form(conn, cliente_id)
    conn.close()
    return jsonify([{"id": row["id"], "nome": row["nome"]} for row in rows])


@app.route("/configuracoes/contratos-comerciais", methods=["GET", "POST"])
def cadastro_contratos_comerciais():
    conn = db()
    nome = request.form.get("nome", "") if request.method == "POST" else ""
    selected_cliente_id = (
        form_record_id(request.form.get("cliente_id"))
        if request.method == "POST"
        else form_record_id(request.args.get("cliente_id"))
    )
    if request.method == "POST":
        try:
            data = invoice_commercial_contract_form_data(request.form, conn)
            conn.execute("""
                INSERT INTO invoice_contratos_comerciais (cliente_id, nome)
                VALUES (?, ?)
            """, (data["cliente_id"], data["nome"]))
            conn.commit()
            conn.close()
            flash("Contrato comercial cadastrado com sucesso.", "success")
            return redirect(url_for("cadastro_contratos_comerciais"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe esse Contrato comercial para o Cliente selecionado.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")

    clientes = clientes_for_form(conn)
    total = conn.execute("SELECT COUNT(*) FROM invoice_contratos_comerciais").fetchone()[0]
    pagination = build_pagination(
        request.args, total, endpoint="cadastro_contratos_comerciais"
    )
    contratos = conn.execute(f"""
        SELECT cc.id, cc.cliente_id, cc.nome,
               cl.nome AS cliente_nome, cl.pais AS cliente_pais,
               COUNT(DISTINCT {invoice_mother_id_sql("i", "d")}) AS total_invoices,
               COUNT(i.id) AS linked_invoice_records
        FROM invoice_contratos_comerciais cc
        JOIN clientes cl ON cl.id=cc.cliente_id
        LEFT JOIN invoices i ON i.contrato_comercial_id=cc.id
        LEFT JOIN invoice_desdobramentos d ON d.invoice_id=i.id
        GROUP BY cc.id
        ORDER BY cl.nome, cl.pais, cc.nome, cc.id
        LIMIT ? OFFSET ?
    """, (pagination["per_page"], pagination["offset"])).fetchall()
    conn.close()
    return render_template(
        "invoice_commercial_contracts.html",
        contratos=contratos,
        clientes=clientes,
        nome=nome,
        selected_cliente_id=selected_cliente_id,
        contrato_em_edicao=None,
        pagination=pagination,
    )


@app.route("/configuracoes/contratos-comerciais/<int:contrato_id>/editar", methods=["GET", "POST"])
def editar_contrato_comercial_invoice(contrato_id):
    conn = db()
    current = conn.execute("""
        SELECT id, cliente_id, nome
        FROM invoice_contratos_comerciais
        WHERE id=?
    """, (contrato_id,)).fetchone()
    if not current:
        conn.close()
        return "Contrato comercial não encontrado", 404

    linked_invoice_count = conn.execute(
        "SELECT COUNT(*) FROM invoices WHERE contrato_comercial_id=?",
        (contrato_id,),
    ).fetchone()[0]
    linked_invoice_mother_count = invoice_mother_count(
        conn, "WHERE i.contrato_comercial_id=?", (contrato_id,)
    )
    form_data = {
        "cliente_id": current["cliente_id"],
        "nome": current["nome"],
    }
    if request.method == "POST":
        try:
            data = invoice_commercial_contract_form_data(request.form, conn, current=current)
            linked = linked_invoice_count
            if linked and data["cliente_id"] != current["cliente_id"]:
                raise ValueError(
                    "Não é possível alterar o Cliente de um Contrato comercial já vinculado a Invoices."
                )
            conn.execute("""
                UPDATE invoice_contratos_comerciais
                SET cliente_id=?, nome=?, updated_at=CURRENT_TIMESTAMP
                WHERE id=?
            """, (data["cliente_id"], data["nome"], contrato_id))
            if data["nome"] != current["nome"]:
                conn.execute(
                    "UPDATE invoices SET contrato_comercial=? WHERE contrato_comercial_id=?",
                    (data["nome"], contrato_id),
                )
            conn.commit()
            conn.close()
            flash("Contrato comercial atualizado com sucesso.", "success")
            return redirect(url_for("cadastro_contratos_comerciais"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe esse Contrato comercial para o Cliente selecionado.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
        form_data = {
            "cliente_id": form_record_id(request.form.get("cliente_id")),
            "nome": request.form.get("nome", ""),
        }

    clientes = clientes_for_form(conn)
    conn.close()
    return render_template(
        "invoice_commercial_contracts.html",
        contratos=[], clientes=clientes,
        nome=form_data["nome"],
        selected_cliente_id=form_data["cliente_id"],
        contrato_em_edicao={
            "id": contrato_id,
            "total_invoices": linked_invoice_mother_count,
            "linked_invoice_records": linked_invoice_count,
            **form_data,
        },
        pagination=None,
    )


@app.route("/configuracoes/contratos-comerciais/<int:contrato_id>/excluir", methods=["POST"])
def excluir_contrato_comercial_invoice(contrato_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        contrato = conn.execute(
            "SELECT id FROM invoice_contratos_comerciais WHERE id=?", (contrato_id,)
        ).fetchone()
        if not contrato:
            conn.rollback()
            return "Contrato comercial não encontrado", 404
        linked = conn.execute(
            "SELECT COUNT(*) FROM invoices WHERE contrato_comercial_id=?",
            (contrato_id,),
        ).fetchone()[0]
        if linked:
            conn.rollback()
            flash(
                "Não é possível excluir este Contrato comercial porque existem "
                f"{linked} Invoice(s) vinculada(s).",
                "danger",
            )
            return redirect(url_for("cadastro_contratos_comerciais"))
        conn.execute(
            "DELETE FROM invoice_contratos_comerciais WHERE id=?", (contrato_id,)
        )
        conn.commit()
        flash("Contrato comercial excluído com sucesso.", "success")
    except sqlite3.Error:
        conn.rollback()
        flash("Não foi possível excluir o Contrato comercial.", "danger")
    finally:
        conn.close()
    return redirect(url_for("cadastro_contratos_comerciais"))

@app.route("/configuracoes/contrapartes", methods=["GET", "POST"])
def cadastro_contrapartes():
    conn = db()
    nome = (request.form.get("nome") or "").strip() if request.method == "POST" else ""
    regra_conversao_brl = (
        request.form.get("regra_conversao_brl", CONVERSION_RULE_DEFAULT)
        if request.method == "POST" else CONVERSION_RULE_DEFAULT
    )
    if request.method == "POST":
        try:
            if not nome:
                raise ValueError("O nome do Banco / Contraparte é obrigatório.")
            regra_conversao_brl = normalize_conversion_rule(regra_conversao_brl)
            conn.execute(
                "INSERT INTO contrapartes (nome, regra_conversao_brl) VALUES (?,?)",
                (nome, regra_conversao_brl),
            )
            conn.commit()
            conn.close()
            flash("Banco / Contraparte cadastrado com sucesso.", "success")
            return redirect(url_for("cadastro_contrapartes"))
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe um Banco / Contraparte cadastrado com este nome.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
    contrapartes_total = conn.execute("SELECT COUNT(*) FROM contrapartes").fetchone()[0]
    pagination = build_pagination(request.args, contrapartes_total, endpoint="cadastro_contrapartes")
    contrapartes = contrapartes_com_vinculos(conn, pagination)
    conn.close()
    return render_template(
        "contrapartes.html", contrapartes=contrapartes, nome=nome,
        regra_conversao_brl=regra_conversao_brl,
        regras_conversao=CONVERSION_RULES,
        contraparte_em_edicao=None, pagination=pagination,
    )


@app.route("/configuracoes/contrapartes/<int:contraparte_id>/editar", methods=["GET", "POST"])
def editar_contraparte(contraparte_id):
    conn = db()
    contraparte = conn.execute(
        "SELECT id, nome, regra_conversao_brl FROM contrapartes WHERE id=?",
        (contraparte_id,),
    ).fetchone()
    if not contraparte:
        conn.close()
        return "Banco / Contraparte não encontrado", 404

    nome = (request.form.get("nome") or "").strip() if request.method == "POST" else contraparte["nome"]
    regra_conversao_brl = (
        request.form.get("regra_conversao_brl", CONVERSION_RULE_DEFAULT)
        if request.method == "POST"
        else contraparte["regra_conversao_brl"]
    )
    if request.method == "POST":
        try:
            if not nome:
                raise ValueError("O nome do Banco / Contraparte é obrigatório.")
            regra_conversao_brl = normalize_conversion_rule(regra_conversao_brl)
            conn.execute("BEGIN IMMEDIATE")
            duplicate = conn.execute(
                "SELECT 1 FROM contrapartes WHERE nome=? COLLATE NOCASE AND id<>?",
                (nome, contraparte_id),
            ).fetchone()
            if duplicate:
                raise ValueError("Já existe um Banco / Contraparte cadastrado com este nome.")

            old_name = contraparte["nome"]
            conn.execute(
                "UPDATE contrapartes SET nome=?, regra_conversao_brl=? WHERE id=?",
                (nome, regra_conversao_brl, contraparte_id),
            )

            # Contratos legados mantêm os nomes bancários como texto além dos IDs.
            # Atualize apenas os tokens que representam esta contraparte para não
            # deixar a tela de Contratos divergente da configuração central.
            contrato_rows = conn.execute(
                "SELECT id, banco, banco_credito, banco_liquidacao FROM contratos"
            ).fetchall()
            for contrato in contrato_rows:
                updates = {}
                for field in ("banco", "banco_credito", "banco_liquidacao"):
                    value = contrato[field]
                    if not value:
                        continue
                    parts = str(value).split(",")
                    changed = False
                    normalized_parts = []
                    for part in parts:
                        stripped = part.strip()
                        if stripped.casefold() == old_name.casefold():
                            normalized_parts.append(nome)
                            changed = True
                        else:
                            normalized_parts.append(stripped)
                    if changed:
                        updates[field] = ", ".join(normalized_parts)
                if updates:
                    assignments = ", ".join(f"{field}=?" for field in updates)
                    conn.execute(
                        f"UPDATE contratos SET {assignments} WHERE id=?",
                        (*updates.values(), contrato["id"]),
                    )

            conn.execute(
                "UPDATE ndfs SET contraparte=? WHERE contraparte=? COLLATE NOCASE",
                (nome, old_name),
            )
            conn.commit()
            conn.close()
            flash("Banco / Contraparte atualizado com sucesso.", "success")
            return redirect(url_for("cadastro_contrapartes") + f"#contraparte-{contraparte_id}")
        except sqlite3.IntegrityError:
            conn.rollback()
            flash("Já existe um Banco / Contraparte cadastrado com este nome.", "danger")
        except ValueError as exc:
            conn.rollback()
            flash(str(exc), "danger")
        except sqlite3.Error:
            conn.rollback()
            flash("Não foi possível atualizar o Banco / Contraparte.", "danger")

    contrapartes_total = conn.execute("SELECT COUNT(*) FROM contrapartes").fetchone()[0]
    pagination = build_pagination(request.args, contrapartes_total, endpoint="cadastro_contrapartes")
    contrapartes = contrapartes_com_vinculos(conn, pagination)
    conn.close()
    return render_template(
        "contrapartes.html", contrapartes=contrapartes, nome=nome,
        regra_conversao_brl=regra_conversao_brl,
        regras_conversao=CONVERSION_RULES,
        contraparte_em_edicao=contraparte, pagination=pagination,
    )


@app.route("/configuracoes/contrapartes/<int:contraparte_id>/excluir", methods=["POST"])
def excluir_contraparte(contraparte_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        contraparte = conn.execute(
            "SELECT id, nome FROM contrapartes WHERE id=?", (contraparte_id,)
        ).fetchone()
        if not contraparte:
            conn.rollback()
            return "Banco / Contraparte não encontrado", 404

        vinculos = contraparte_vinculos(conn, contraparte_id)
        total_vinculos = sum(len(registros) for registros in vinculos.values())
        if total_vinculos:
            conn.rollback()
            categorias = {
                "configuracoes": "configurações padrão",
                "contratos": "contratos",
                "fechamentos": "fechamentos",
                "invoices": "Invoices",
                "recebimentos": "recebimentos",
                "ndfs": "NDFs",
            }
            resumo = ", ".join(
                f"{categorias[chave]} ({len(registros)})"
                for chave, registros in vinculos.items()
                if registros
            )
            flash(
                f"Não é possível excluir {contraparte['nome']}: existem "
                f"{total_vinculos} vínculo(s) ({resumo}). Remova os vínculos antes de excluir.",
                "danger",
            )
            return redirect(url_for("cadastro_contrapartes") + f"#contraparte-{contraparte_id}")

        conn.execute("DELETE FROM contrapartes WHERE id=?", (contraparte_id,))
        conn.commit()
        flash("Banco / Contraparte excluído com sucesso.", "success")
    except sqlite3.IntegrityError:
        conn.rollback()
        flash(
            "Não foi possível excluir este Banco / Contraparte porque ele possui vínculos.",
            "danger",
        )
    except sqlite3.Error:
        conn.rollback()
        flash("Não foi possível excluir o Banco / Contraparte.", "danger")
    finally:
        conn.close()
    return redirect(url_for("cadastro_contrapartes"))

def competencias_sorting(args):
    fields = {
        "descricao": ("c.descricao", "text"),
        "empresa": ("COALESCE(NULLIF(TRIM(e.apelido), ''), e.razao_social)", "text"),
        "data_inicial": ("c.data_inicial", "date"),
        "data_final": ("c.data_final", "date"),
        "status": ("c.status", "text"),
    }
    return fields, *build_sorting(
        args, fields, default_sort=None, default_direction="DESC"
    )


def carregar_competencias_lista(conn, args):
    sort_fields, sort, direction, sort_links = competencias_sorting(args)
    total = conn.execute("SELECT COUNT(*) FROM competencias").fetchone()[0]
    pagination = build_pagination(args, total, endpoint="cadastro_competencias")
    order_sql = (
        f"{sort_sql_term(sort_fields[sort][0], direction, sort_fields[sort][1])}, "
        f"{empresa_order_sql('e')}, c.id {direction}"
        if sort else f"{empresa_order_sql('e')}, c.data_inicial DESC, c.descricao, c.id"
    )
    competencias = conn.execute("""SELECT c.id, c.empresa_id, c.descricao, c.data_inicial, c.data_final, c.status,
        e.razao_social, e.apelido, e.prioridade AS empresa_prioridade
        FROM competencias c JOIN empresas e ON e.id=c.empresa_id
        ORDER BY """ + order_sql + " LIMIT ? OFFSET ?",
        (pagination["per_page"], pagination["offset"])).fetchall()
    return competencias, pagination, sort, direction, sort_links


@app.route("/configuracoes/competencias", methods=["GET", "POST"])
def cadastro_competencias():
    conn = db()
    competencia = None
    if request.method == "POST":
        try:
            data = competencia_data(request.form, conn)
            salvar_competencia(conn, data)
            flash("Competência cadastrada com sucesso.", "success")
            conn.close()
            return redirect(url_for("cadastro_competencias"))
        except sqlite3.IntegrityError:
            conn.rollback(); flash("Já existe uma competência com essa descrição para a empresa selecionada.", "danger")
        except ValueError as exc:
            conn.rollback(); flash(str(exc), "danger")
        except sqlite3.Error as exc:
            conn.rollback(); flash(f"Não foi possível salvar a competência: {exc}", "danger")
        competencia = dict(request.form)
    competencias, pagination, sort, direction, sort_links = carregar_competencias_lista(
        conn, request.args
    )
    empresas = conn.execute("SELECT id, razao_social, apelido, cnpj, prioridade FROM empresas ORDER BY " + empresa_order_sql()).fetchall()
    conn.close()
    return render_template("competencias.html", competencia=competencia, competencias=competencias, empresas=empresas,
                           statuses=COMPETENCIA_STATUSES, pagination=pagination,
                           sort=sort, direction=direction, sort_links=sort_links)

@app.route("/configuracoes/competencias/<int:competencia_id>/editar", methods=["GET", "POST"])
def editar_competencia(competencia_id):
    conn = db()
    competencia = conn.execute("SELECT * FROM competencias WHERE id=?", (competencia_id,)).fetchone()
    if not competencia:
        conn.close(); return "Competência não encontrada", 404
    if request.method == "POST":
        try:
            data = competencia_data(request.form, conn, current=competencia)
            salvar_competencia(conn, data, competencia_id=competencia_id)
            flash("Competência atualizada com sucesso.", "success")
            conn.close()
            return redirect(url_for("cadastro_competencias"))
        except sqlite3.IntegrityError:
            conn.rollback(); flash("Já existe uma competência com essa descrição para a empresa selecionada.", "danger")
        except ValueError as exc:
            conn.rollback(); flash(str(exc), "danger")
        except sqlite3.Error as exc:
            conn.rollback(); flash(f"Não foi possível salvar a competência: {exc}", "danger")
        competencia = dict(request.form); competencia["id"] = competencia_id
    empresas = conn.execute("SELECT id, razao_social, apelido, cnpj, prioridade FROM empresas ORDER BY " + empresa_order_sql()).fetchall()
    competencias, pagination, sort, direction, sort_links = carregar_competencias_lista(
        conn, request.args
    )
    conn.close()
    return render_template("competencias.html", competencia=competencia, competencias=competencias, empresas=empresas,
                           statuses=COMPETENCIA_STATUSES, pagination=pagination,
                           sort=sort, direction=direction, sort_links=sort_links)

@app.route("/configuracoes/competencias/<int:competencia_id>/encerrar", methods=["POST"])
def encerrar_competencia(competencia_id):
    conn = db()
    if not conn.execute("SELECT id FROM competencias WHERE id=?", (competencia_id,)).fetchone():
        conn.close(); return "Competência não encontrada", 404
    conn.execute("UPDATE competencias SET status=? WHERE id=?", (COMPETENCIA_STATUS_ENCERRADA, competencia_id))
    conn.commit(); conn.close()
    flash("Competência encerrada com sucesso.", "success")
    return redirect(url_for("cadastro_competencias"))

@app.route("/configuracoes/competencias/<int:competencia_id>/excluir", methods=["POST"])
def excluir_competencia(competencia_id):
    conn = db()
    if not conn.execute("SELECT id FROM competencias WHERE id=?", (competencia_id,)).fetchone():
        conn.close(); return "Competência não encontrada", 404
    conn.execute("DELETE FROM competencias WHERE id=?", (competencia_id,))
    conn.commit(); conn.close()
    flash("Competência excluída com sucesso.", "success")
    return redirect(url_for("cadastro_competencias"))

def optional_number(value):
    return parse_number(value) if value and str(value).strip() else None

@app.route("/contrato/novo", methods=["GET", "POST"])
def novo_contrato():
    return redirect(url_for("lista_invoices"))
    if request.method == "POST":
        f = request.form
        conn = db()
        try:
            valor_moeda = parse_number(f.get("valor_moeda"))
            ensure_non_negative_balance(valor_moeda, "O valor do contrato não pode ser negativo.")
            banco_id, banco, banco_liquidacao_id, banco_liquidacao = bancos_do_contrato(conn, f)
            cliente_id, cliente = cliente_do_contrato(
                conn, f.get("cliente_id"), legacy_name=f.get("cliente")
            )
            cnpj = cnpj_da_empresa(conn, f.get("empresa_id"))
            empresa_id = form_record_id(f.get("empresa_id"), empresa_id_por_cnpj(conn, cnpj))
            data_contrato = parse_date(f.get("data_contrato"))
            data_recebimento = parse_date(f.get("data_recebimento"))
            data_liquidacao = parse_date(f.get("data_liquidacao"))
            competencia_id = competencia_da_operacao(conn, f.get("competencia_id"), empresa_id, data_contrato or date.today().isoformat())
            conn.execute("""INSERT INTO contratos
                (numero_contrato,banco_id,banco,banco_credito,banco_liquidacao,data_contrato,data_recebimento,data_liquidacao,cnpj,cliente_id,cliente,moeda,valor_moeda,taxa_cambio,valor_reais,status,observacao,competencia_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (f["numero_contrato"].strip(), banco_id, banco, banco, banco_liquidacao,
                 data_contrato, data_recebimento, data_liquidacao, cnpj, cliente_id, cliente,
                 f.get("moeda") or "USD", valor_moeda,
                 optional_number(f.get("taxa_cambio")), optional_number(f.get("valor_reais")),
                 status_from_balance(valor_moeda), f.get("observacao"), competencia_id))
            conn.commit(); conn.close()
            flash("Contrato Câmbio cadastrado com sucesso.", "success")
            return redirect(url_for("lista_contratos"))
        except sqlite3.IntegrityError:
            conn.close()
            flash("Já existe um Contrato Câmbio com esse número.", "danger")
        except ValueError as exc:
            conn.close()
            flash(str(exc), "danger")
    conn = db()
    empresas, empresa_id = empresas_for_form(conn, selected_id=request.form.get("empresa_id"))
    contrapartes = contrapartes_for_form(conn)
    banco_credito_id, banco_liquidacao_id = banco_ids_for_contrato_form(
        conn, credito_id=request.form.get("banco_credito_id") or request.form.get("banco_id"),
        liquidacao_id=request.form.get("banco_liquidacao_id"),
    )
    clientes = clientes_for_form(conn)
    cliente_id = cliente_id_for_form(selected_id=request.form.get("cliente_id"))
    competencias = competencias_for_empresa(conn, empresa_id)
    competencia_id = form_record_id(request.form.get("competencia_id"))
    if not competencia_id and empresa_id:
        sugerida = sugerir_competencia(conn, empresa_id, request.form.get("data_contrato") or date.today().isoformat())
        competencia_id = sugerida["id"] if sugerida else None
    conn.close()
    return render_template("contrato_form.html", contrato=None, empresas=empresas, empresa_id=empresa_id,
                           contrapartes=contrapartes, banco_id=banco_credito_id,
                           banco_credito_id=banco_credito_id, banco_liquidacao_id=banco_liquidacao_id,
                           clientes=clientes, cliente_id=cliente_id,
                           competencias=competencias, competencia_id=competencia_id)

def _cliente_id_unico_para_priorizacao(conn, registro, cache=None):
    """Resolve a identidade do cliente sem inferir vínculos ambíguos."""
    cliente_id = registro["cliente_id"] if "cliente_id" in registro.keys() else None
    if cliente_id is not None:
        return cliente_id

    cliente = registro["cliente"] if "cliente" in registro.keys() else None
    cache_key = normalize_client_name_key(cliente)
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    candidatos = import_client_candidates(conn, cliente)
    resolved_id = candidatos[0]["id"] if len(candidatos) == 1 else None
    if cache is not None:
        cache[cache_key] = resolved_id
    return resolved_id


def _due_mesmocliente_para_priorizacao(conn, contrato_cliente_id, due, cache=None):
    due_cliente_id = _cliente_id_unico_para_priorizacao(conn, due, cache=cache)
    return (
        contrato_cliente_id is not None
        and due_cliente_id is not None
        and contrato_cliente_id == due_cliente_id
    )


def _due_data_lancamento_para_ordenacao(due):
    data = normalize_date(due.get("data_due") or due.get("created_at"))
    return (data is None, data or "", due.get("id") or 0)


def dues_disponiveis_para_vinculo(conn, contrato):
    empresa_id = empresa_id_por_cnpj(conn, contrato["cnpj"])
    if not empresa_id:
        return []
    due_cnpj_sql = _global_normalized_cnpj_sql("d.cnpj")
    empresa_cnpj_sql = _global_normalized_cnpj_sql("e.cnpj")
    rows = conn.execute(f"""
        SELECT d.*, COALESCE(SUM({movement_effect_sql()}), 0) AS utilizado
        FROM dues d
        LEFT JOIN due_movimentacoes m ON m.due_id=d.id
        JOIN empresas e ON e.id=? AND {due_cnpj_sql}={empresa_cnpj_sql}
        WHERE d.status_averbacao=?
        GROUP BY d.id
        HAVING d.valor_original-COALESCE(SUM({movement_effect_sql()}), 0)>?
        ORDER BY d.numero_due
    """, (empresa_id, STATUS_AVERBACAO_SIM, float(SALDO_TOLERANCE))).fetchall()
    dues = [decorate_due(row) for row in rows]
    cliente_cache = {}
    contrato_cliente_id = _cliente_id_unico_para_priorizacao(
        conn, contrato, cache=cliente_cache
    )
    for due in dues:
        due["mesmo_cliente"] = _due_mesmocliente_para_priorizacao(
            conn, contrato_cliente_id, due, cache=cliente_cache
        )
    return sorted(
        dues,
        key=lambda due: (
            not due["mesmo_cliente"],
            *_due_data_lancamento_para_ordenacao(due),
        ),
    )


def carregar_detalhe_contrato(conn, contrato_id):
    contrato = conn.execute("""
        SELECT c.*, cl.pais AS cliente_pais,
               e.razao_social AS empresa_razao_social,
               e.apelido AS empresa_apelido, e.prioridade AS empresa_prioridade,
               COALESCE(
                   (SELECT h.previsao_embarque_dias
                    FROM fechamentos h
                    WHERE h.contrato_id=c.id
                    ORDER BY h.id DESC LIMIT 1),
                   c.previsao_embarque_dias
               ) AS previsao_embarque_dias_exibicao
        FROM contratos c
        LEFT JOIN clientes cl ON cl.id=c.cliente_id
        LEFT JOIN empresas e ON e.cnpj=c.cnpj
        WHERE c.id=?
    """, (contrato_id,)).fetchone()
    if not contrato:
        return None
    vinculos = conn.execute("""
        SELECT v.*, m.id AS movimentacao_id, m.valor AS valor_movimentacao,
               d.chave_acesso, d.numero_due, d.created_at AS data_lancamento,
               d.cliente AS cliente_due
        FROM due_contratos v JOIN dues d ON d.id=v.due_id
        LEFT JOIN due_movimentacoes m ON m.due_contrato_id=v.id AND m.tipo='VINCULACAO'
        WHERE v.contrato_id=? ORDER BY v.id DESC
    """, (contrato_id,)).fetchall()
    invoice_links = conn.execute("""
        SELECT v.*, i.numero_invoice, i.tipo_documento, i.data_emissao, i.moeda AS invoice_moeda,
               e.apelido AS empresa_apelido, e.razao_social AS empresa_razao_social,
               e.prioridade AS empresa_prioridade,
               cl.nome AS cliente_nome
        FROM invoice_contrato_cambio v
        JOIN invoices i ON i.id=v.invoice_id
        JOIN empresas e ON e.id=i.empresa_id
        LEFT JOIN clientes cl ON cl.id=i.cliente_id
        WHERE v.contrato_id=? ORDER BY """ + empresa_order_sql("e") + """, v.id DESC
    """, (contrato_id,)).fetchall()
    fechamentos = conn.execute("""
        SELECT f.*, h.id AS fechamento_grupo_id,
               h.data_fechamento AS fechamento_data_fechamento,
               h.data_liquidacao AS fechamento_data_liquidacao,
               i.numero_invoice, i.tipo_documento, i.data_emissao,
               e.apelido AS empresa_apelido, e.razao_social AS empresa_razao_social,
               cl.nome AS cliente_nome
        FROM fechamentos_cambio f
        LEFT JOIN fechamentos h ON h.id=f.fechamento_id
        JOIN invoices i ON i.id=f.invoice_id
        JOIN empresas e ON e.id=i.empresa_id
        LEFT JOIN clientes cl ON cl.id=i.cliente_id
        WHERE (f.fechamento_id IS NULL AND f.contrato_id=?)
           OR h.contrato_id=?
        ORDER BY f.data_fechamento DESC, f.id DESC
    """, (contrato_id, contrato_id)).fetchall()
    invoice_links = [decorate_invoice_transfer_row(conn, row) for row in invoice_links]
    for row in fechamentos:
        item = decorate_invoice_transfer_row(conn, row)
        item["valor_alocado"] = row["valor_moeda"]
        invoice_links.append(item)
    pending_params = [contrato["moeda"]]
    pending_client_clause = ""
    if contrato["cliente_id"]:
        pending_client_clause = " AND i.cliente_id=?"
        pending_params.append(contrato["cliente_id"])
    fechamentos_pendentes = conn.execute(f"""
        SELECT f.*, i.numero_invoice, i.tipo_documento, i.data_emissao,
               e.apelido AS empresa_apelido, e.razao_social AS empresa_razao_social,
               cl.nome AS cliente_nome
        FROM fechamentos_cambio f
        JOIN invoices i ON i.id=f.invoice_id
        JOIN empresas e ON e.id=i.empresa_id
        LEFT JOIN clientes cl ON cl.id=i.cliente_id
        WHERE f.fechamento_id IS NULL AND f.contrato_id IS NULL AND f.moeda=?
          {pending_client_clause}
        ORDER BY f.data_fechamento, f.id
    """, pending_params).fetchall()
    fechamentos_pendentes = [decorate_invoice_transfer_row(conn, row) for row in fechamentos_pendentes]
    summary = contract_summary(conn, contrato_id)
    contrato = dict(contrato)
    contrato["valor_moeda"] = summary["valor_moeda"]
    contrato.update({"categoria_cambio": summary["categoria_cambio"],
                     "vinculado": summary["vinculado"], "saldo": summary["saldo"], "status": summary["status"],
                     "invoice_links": invoice_links, "fechamentos": fechamentos})
    return contrato, vinculos, summary, fechamentos_pendentes

@app.route("/contrato/<int:contrato_id>")
def detalhe_contrato(contrato_id):
    conn = db()
    dados = carregar_detalhe_contrato(conn, contrato_id)
    dues_disponiveis = dues_disponiveis_para_vinculo(conn, dados[0]) if dados else []
    conn.close()
    if not dados:
        return "Contrato Câmbio não encontrado", 404
    contrato, vinculos, summary, fechamentos_pendentes = dados
    return render_template("contrato_detalhe.html", contrato=contrato, vinculos=vinculos,
                           vinculado=summary["vinculado"], saldo=summary["saldo"],
                           fechamentos_pendentes=fechamentos_pendentes,
                           dues_disponiveis=dues_disponiveis)

@app.route("/contrato/<int:contrato_id>/relatorio")
def relatorio_contrato(contrato_id):
    conn = db()
    dados = carregar_detalhe_contrato(conn, contrato_id)
    conn.close()
    if not dados:
        return "Contrato Câmbio não encontrado", 404
    contrato, vinculos, summary, fechamentos_pendentes = dados
    return render_template("contrato_relatorio.html", contrato=contrato, vinculos=vinculos,
                           vinculado=summary["vinculado"], saldo=summary["saldo"],
                           fechamentos=contrato["fechamentos"])

@app.route("/contrato/<int:contrato_id>/editar", methods=["GET", "POST"])
def editar_contrato(contrato_id):
    conn = db()
    contrato = conn.execute("SELECT * FROM contratos WHERE id=?", (contrato_id,)).fetchone()
    if not contrato:
        conn.close(); return "Contrato Câmbio não encontrado", 404
    resumo = contract_summary(conn, contrato_id)
    if request.method == "GET":
        contrapartes = contrapartes_for_form(conn)
        conn.close()
        return render_template("contrato_form_derived.html", contrato=contrato, resumo=resumo,
                               contrapartes=contrapartes)
    if request.form.get("derived_contract_form") == "1":
        try:
            metadata = contract_metadata_from_form(request.form, conn)
            categoria_cambio = normalize_cambio_category(request.form.get("categoria_cambio"))
            central_header = conn.execute(
                """
                SELECT previsao_embarque_dias
                FROM fechamentos
                WHERE contrato_id=?
                """,
                (contrato_id,),
            ).fetchone()
            central_previsao = None
            if categoria_cambio == CATEGORIA_CAMBIO_EXPORTACAO:
                previsao_form = request.form.get("previsao_embarque_dias")
                previsao_atual = (
                    central_header["previsao_embarque_dias"]
                    if central_header and central_header["previsao_embarque_dias"] is not None
                    else contrato["previsao_embarque_dias"]
                )
                central_previsao = parse_previsao_embarque_dias(
                    previsao_form if str(previsao_form or "").strip() else previsao_atual,
                    required=True,
                )
            numero = metadata["numero_contrato"]
            if not numero:
                raise ValueError("O número do Contrato Câmbio é obrigatório.")
            duplicate = conn.execute("SELECT id FROM contratos WHERE numero_contrato=? AND id<>?", (numero, contrato_id)).fetchone()
            if duplicate:
                raise ValueError("Já existe um Contrato Câmbio com esse número.")
            if metadata["data_fechamento"] and metadata["data_liquidacao"] and metadata["data_liquidacao"] < metadata["data_fechamento"]:
                raise ValueError("A data de liquidação não pode ser anterior ao fechamento.")
            recalculate_brl = (
                metadata["banco_liquidacao_id"] != contrato["banco_liquidacao_id"]
                or decimal_value(metadata["taxa_cambio"])
                != decimal_value(contrato["taxa_cambio"])
            )
            conn.execute("""
                UPDATE contratos SET numero_contrato=?, banco_liquidacao_id=?, banco_liquidacao=?,
                    data_fechamento=?, data_liquidacao=?, data_contrato=?, taxa_cambio=?,
                    observacao=?, categoria_cambio=?, previsao_embarque_dias=?
                WHERE id=?
            """, (numero, metadata["banco_liquidacao_id"], metadata["banco_liquidacao"],
                  metadata["data_fechamento"], metadata["data_liquidacao"], metadata["data_fechamento"],
                  metadata["taxa_cambio"], metadata["observacao"], categoria_cambio,
                  central_previsao, contrato_id))
            conn.execute(
                """
                UPDATE fechamentos
                SET categoria_cambio=?, previsao_embarque_dias=?
                WHERE contrato_id=?
                """,
                (categoria_cambio, central_previsao, contrato_id),
            )
            sync_contract_cache(conn, contrato_id, recalculate_brl=recalculate_brl)
            conn.commit(); conn.close()
            flash("Contrato Câmbio atualizado com sucesso.", "success")
            return redirect(url_for("detalhe_contrato", contrato_id=contrato_id))
        except (ValueError, sqlite3.Error) as exc:
            conn.rollback(); flash(str(exc), "danger")
            contrapartes = contrapartes_for_form(conn)
            conn.close()
            form_contrato = dict(contrato)
            if request.form.get("categoria_cambio"):
                form_contrato["categoria_cambio"] = request.form.get("categoria_cambio")
            if "previsao_embarque_dias" in request.form:
                form_contrato["previsao_embarque_dias"] = request.form.get("previsao_embarque_dias")
            return render_template("contrato_form_derived.html", contrato=form_contrato, resumo=resumo,
                                   contrapartes=contrapartes), 400
    conn.close()
    flash("Contratos Câmbio são mantidos pelas Invoices vinculadas; edite-os a partir do fluxo de Invoice.", "danger")
    return redirect(url_for("detalhe_contrato", contrato_id=contrato_id))
    if request.method == "POST":
        f = request.form
        try:
            valor_moeda = parse_number(f.get("valor_moeda"))
            linked = resumo["vinculado"]
            ensure_non_negative_balance(
                decimal_value(valor_moeda) - linked,
                "O valor do contrato não pode ficar abaixo do total já vinculado."
            )
            banco_id, banco, banco_liquidacao_id, banco_liquidacao = bancos_do_contrato(conn, f, current=contrato)
            cliente_id, cliente = cliente_do_contrato(
                conn, f.get("cliente_id"), current=contrato, legacy_name=f.get("cliente")
            )
            cnpj = cnpj_da_empresa(conn, f.get("empresa_id"), contrato["cnpj"])
            empresa_id = form_record_id(f.get("empresa_id"), empresa_id_por_cnpj(conn, cnpj))
            data_contrato = parse_date(f.get("data_contrato"))
            data_recebimento = parse_date(f.get("data_recebimento"))
            data_liquidacao = parse_date(f.get("data_liquidacao"))
            competencia_id = competencia_da_operacao(conn, f.get("competencia_id"), empresa_id, data_contrato or date.today().isoformat(), contrato["competencia_id"] if "competencia_id" in contrato.keys() else None)
            conn.execute("""UPDATE contratos SET numero_contrato=?,banco_id=?,banco=?,banco_credito=?,banco_liquidacao=?,data_contrato=?,data_recebimento=?,data_liquidacao=?,cnpj=?,cliente_id=?,cliente=?,moeda=?,
                            valor_moeda=?,taxa_cambio=?,valor_reais=?,status=?,observacao=?,competencia_id=? WHERE id=?""",
                (f["numero_contrato"].strip(), banco_id, banco, banco, banco_liquidacao, data_contrato, data_recebimento, data_liquidacao, cnpj,
                 cliente_id, cliente, f.get("moeda") or "USD", valor_moeda,
                 optional_number(f.get("taxa_cambio")), optional_number(f.get("valor_reais")),
                 STATUS_CONCLUIDO if resumo["saldo_zerado_manual"] else status_from_balance(contract_balance(valor_moeda, linked), linked),
                 f.get("observacao"), competencia_id, contrato_id))
            conn.commit(); conn.close()
            flash("Contrato Câmbio atualizado com sucesso.", "success")
            return redirect(url_for("detalhe_contrato", contrato_id=contrato_id))
        except sqlite3.IntegrityError:
            flash("Já existe um Contrato Câmbio com esse número.", "danger")
        except ValueError as exc:
            flash(str(exc), "danger")
    empresas, empresa_id = empresas_for_form(
        conn, contrato["cnpj"], request.form.get("empresa_id") if request.method == "POST" else None
    )
    contrapartes = contrapartes_for_form(conn)
    banco_credito_id, banco_liquidacao_id = banco_ids_for_contrato_form(
        conn, contrato,
        request.form.get("banco_credito_id") if request.method == "POST" else None,
        request.form.get("banco_liquidacao_id") if request.method == "POST" else None,
    )
    clientes = clientes_for_form(conn)
    cliente_id = cliente_id_for_form(
        contrato,
        request.form.get("cliente_id") if request.method == "POST" else None,
    )
    competencias = competencias_for_empresa(conn, empresa_id)
    competencia_id = form_record_id(request.form.get("competencia_id"), contrato["competencia_id"] if "competencia_id" in contrato.keys() else None)
    conn.close()
    return render_template("contrato_form.html", contrato=contrato, resumo=resumo, empresas=empresas, empresa_id=empresa_id,
                           contrapartes=contrapartes, banco_id=banco_credito_id,
                           banco_credito_id=banco_credito_id, banco_liquidacao_id=banco_liquidacao_id,
                           clientes=clientes, cliente_id=cliente_id,
                           competencias=competencias, competencia_id=competencia_id)

@app.route("/contrato/<int:contrato_id>/zerar-saldo", methods=["POST"])
def zerar_saldo(contrato_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        contrato = contract_summary(conn, contrato_id)
        if not contrato:
            conn.rollback()
            return "Contrato Câmbio não encontrado", 404
        if contrato["saldo_zerado_manual"]:
            raise ValueError("O saldo deste Contrato Câmbio já foi zerado manualmente.")
        if contrato["saldo"] <= 0:
            raise ValueError("Só é possível zerar manualmente Contratos Câmbio com saldo positivo.")
        conn.execute("UPDATE contratos SET saldo_zerado_manual=1,status=? WHERE id=?",
                     (STATUS_CONCLUIDO, contrato_id))
        conn.commit()
        flash("Saldo do Contrato Câmbio zerado manualmente e Contrato Câmbio marcado como concluído.", "success")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    finally:
        conn.close()
    return redirect(url_for("editar_contrato", contrato_id=contrato_id))

@app.route("/contrato/<int:contrato_id>/reverter-saldo", methods=["POST"])
def reverter_saldo(contrato_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        contrato = conn.execute("SELECT saldo_zerado_manual FROM contratos WHERE id=?", (contrato_id,)).fetchone()
        if not contrato:
            conn.rollback()
            return "Contrato Câmbio não encontrado", 404
        if not contrato["saldo_zerado_manual"]:
            raise ValueError("Este Contrato Câmbio não possui zeramento manual ativo.")
        conn.execute("UPDATE contratos SET saldo_zerado_manual=0 WHERE id=?", (contrato_id,))
        update_contract_status(conn, contrato_id)
        conn.commit()
        flash("Zeramento manual revertido; saldo recalculado com os vínculos atuais.", "success")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    finally:
        conn.close()
    return redirect(url_for("editar_contrato", contrato_id=contrato_id))

@app.route("/contratos/<int:contrato_id>/saldo")
def saldo_contrato(contrato_id):
    conn = db()
    contrato = contract_summary(conn, contrato_id)
    conn.close()
    if not contrato:
        return jsonify({"error": "Contrato Câmbio não encontrado."}), 404
    total = monetary_float(contrato["valor_moeda"])
    vinculado = monetary_float(contrato["vinculado"])
    return jsonify({"id": contrato["id"], "numero_contrato": contrato["numero_contrato"],
                    "moeda": contrato["moeda"], "valor_total": total,
                    "total_vinculado": vinculado, "saldo_disponivel": monetary_float(contrato["saldo"]),
                    "status": contrato["status"],
                    "categoria_cambio": contrato["categoria_cambio"]})

def dues_filter_parts(args):
    """Monta os predicados compartilhados pela listagem e pela exportação de DU-Es."""
    where, params = [], []
    global_clause, global_params = global_context_sql("due", g.global_context)
    if global_clause:
        where.append(global_clause)
        params.extend(global_params)
    if args.get("numero_due"):
        try:
            numero_due = normalize_numero_due(args["numero_due"], allow_partial=True)
        except ValueError as exc:
            flash(str(exc), "danger")
            where.append("1=0")
        else:
            where.append("d.numero_due LIKE ?")
            params.append(f"%{numero_due}%")
    if args.get("chave_acesso"):
        where.append("d.chave_acesso LIKE ?")
        params.append(f"%{args['chave_acesso'].strip().upper()}%")
    if args.get("cliente"):
        where.append("d.cliente LIKE ?")
        params.append(f"%{args['cliente'].strip()}%")
    if args.get("cnpj"):
        where.append("d.cnpj LIKE ?")
        params.append(f"%{args['cnpj'].strip()}%")
    if args.get("moeda"):
        where.append("d.moeda = ?")
        params.append(args["moeda"].strip().upper())
    if args.get("status"):
        where.append("d.status = ?")
        params.append(args["status"].strip().upper())
    if args.get("status_averbacao"):
        try:
            status_averbacao = normalize_status_averbacao(args["status_averbacao"])
        except ValueError as exc:
            flash(str(exc), "danger")
            where.append("1=0")
        else:
            where.append("d.status_averbacao = ?")
            params.append(status_averbacao)
    for key, operator in (("data_de", ">="), ("data_ate", "<=")):
        if args.get(key):
            try:
                where.append(f"date(d.created_at) {operator} ?")
                params.append(parse_date(args[key]))
            except ValueError as exc:
                flash(str(exc), "danger")
    for key, operator in (("valor_min", ">="), ("valor_max", "<=")):
        if args.get(key):
            try:
                where.append(f"d.valor_original {operator} ?")
                params.append(parse_number(args[key]))
            except ValueError as exc:
                flash(str(exc), "danger")
    return where, params


def dues_sorting(args):
    sort_fields = {
        "chave_acesso": ("d.chave_acesso", "text"),
        "numero_due": ("d.numero_due", "text"),
        "empresa_apelido": ("e.apelido", "text"),
        "data_due": ("d.created_at", "date"),
        "cliente": ("d.cliente", "text"),
        "moeda": ("d.moeda", "text"),
        "valor_original": ("d.valor_original", "number"),
        "status": ("d.status", "text"),
        "status_averbacao": ("d.status_averbacao", "text"),
    }
    sort, direction, sort_links = build_sorting(
        args, sort_fields, default_sort="data_due", default_direction="DESC"
    )
    return sort_fields, sort, direction, sort_links


@app.route("/dues")
def consulta_dues():
    filters = {key: value for key, value in request.args.items()
               if key not in {"sort", "direction", "page"} and value}
    where, params = dues_filter_parts(request.args)
    sort_fields, sort, direction, sort_links = dues_sorting(request.args)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    conn = db()
    total = conn.execute(f"SELECT COUNT(*) FROM dues d{clause}", params).fetchone()[0]
    pagination = build_pagination(request.args, total, endpoint="consulta_dues")
    dues = [decorate_due(row) for row in conn.execute(f"""
        SELECT d.*, e.apelido AS empresa_apelido,
               COALESCE(SUM(CASE WHEN m.tipo IN ('UTILIZACAO','VINCULACAO') THEN m.valor ELSE -m.valor END),0) AS utilizado
        FROM dues d
        LEFT JOIN due_movimentacoes m ON m.due_id=d.id
        LEFT JOIN empresas e ON {_global_normalized_cnpj_sql("d.cnpj")}={_global_normalized_cnpj_sql("e.cnpj")}
        {clause} GROUP BY d.id
        ORDER BY {sort_sql_term(sort_fields[sort][0], direction, sort_fields[sort][1])}, d.id {direction}
        LIMIT ? OFFSET ?
    """, params + [pagination["per_page"], pagination["offset"]]).fetchall()]
    moedas = [row[0] for row in conn.execute("SELECT DISTINCT moeda FROM dues WHERE moeda IS NOT NULL ORDER BY moeda")]
    conn.close()
    return render_template("due_consulta.html", dues=dues, total=total,
                           filters=filters, moedas=moedas, sort=sort, direction=direction,
                           sort_links=sort_links, pagination=pagination,
                           status_concluido=STATUS_CONCLUIDO, status_parcial=STATUS_PARCIAL,
                           status_averbacao_options=STATUS_AVERBACAO_OPTIONS)


@app.route("/dues/exportar")
def exportar_dues():
    import pandas as pd
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    where, params = dues_filter_parts(request.args)
    sort_fields, sort, direction, _ = dues_sorting(request.args)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    order = f"{sort_sql_term(sort_fields[sort][0], direction, sort_fields[sort][1])}, d.id {direction}"
    normalized_due_cnpj = _global_normalized_cnpj_sql("d.cnpj")
    normalized_company_cnpj = _global_normalized_cnpj_sql("e.cnpj")

    conn = db()
    try:
        due_rows = conn.execute(f"""
            SELECT d.*, e.apelido AS empresa_apelido, COALESCE(SUM(
                       CASE WHEN m.tipo IN ('UTILIZACAO','VINCULACAO')
                            THEN m.valor ELSE -m.valor END
                   ), 0) AS utilizado
            FROM dues d
            LEFT JOIN empresas e ON {normalized_due_cnpj}={normalized_company_cnpj}
            LEFT JOIN due_movimentacoes m ON m.due_id=d.id
            {clause}
            GROUP BY d.id
            ORDER BY {order}
        """, params).fetchall()
        dues = [decorate_due(row) for row in due_rows]
        due_ids = [due["id"] for due in dues]

        movements = []
        links = []
        invoice_links = []
        if due_ids:
            placeholders = ",".join("?" for _ in due_ids)
            movements = conn.execute(f"""
                SELECT m.id AS movimentacao_id, m.due_id, d.numero_due, d.chave_acesso,
                       m.contrato_id, c.numero_contrato, m.due_contrato_id,
                       m.data_movimentacao, m.tipo, m.documento, m.valor,
                       m.observacao, m.created_at AS movimentacao_criada_em
                FROM due_movimentacoes m
                JOIN dues d ON d.id=m.due_id
                LEFT JOIN contratos c ON c.id=m.contrato_id
                WHERE m.due_id IN ({placeholders})
                ORDER BY d.numero_due, m.data_movimentacao, m.id
            """, due_ids).fetchall()
            links = conn.execute(f"""
                SELECT v.id AS vinculo_id, v.due_id, d.numero_due, d.chave_acesso,
                       v.contrato_id, c.numero_contrato, c.moeda AS contrato_moeda,
                       v.valor_vinculado,
                       COALESCE(SUM(m.valor), v.valor_vinculado) AS valor_calculado,
                       v.observacao, v.created_at AS vinculo_criado_em
                FROM due_contratos v
                JOIN dues d ON d.id=v.due_id
                JOIN contratos c ON c.id=v.contrato_id
                LEFT JOIN due_movimentacoes m
                       ON m.due_contrato_id=v.id AND m.tipo='VINCULACAO'
                WHERE v.due_id IN ({placeholders})
                GROUP BY v.id
                ORDER BY d.numero_due, c.numero_contrato, v.id
            """, due_ids).fetchall()
            invoice_links = conn.execute(f"""
                SELECT di.id AS vinculo_id, di.due_id, d.numero_due, d.chave_acesso,
                       di.invoice_id, i.numero_invoice, i.tipo_documento,
                       i.data_emissao, i.moeda AS invoice_moeda,
                       i.valor_moeda AS invoice_valor_moeda,
                       di.valor_vinculado, di.observacao,
                       di.created_at AS vinculo_criado_em
                FROM due_invoice di
                JOIN dues d ON d.id=di.due_id
                JOIN invoices i ON i.id=di.invoice_id
                WHERE di.due_id IN ({placeholders})
                ORDER BY d.numero_due, i.numero_invoice, di.id
            """, due_ids).fetchall()
    finally:
        conn.close()

    date_fields = {
        "data_due", "created_at", "data_movimentacao", "movimentacao_criada_em",
        "vinculo_criado_em", "data_emissao",
    }

    def excel_value(value, field=None):
        if value is None:
            return None
        if field in date_fields:
            return date_br(value)
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, bool):
            return "Sim" if value else "Não"
        return value

    def mapped_row(item, fields):
        data = dict(item)
        return {label: excel_value(data.get(key), key) for key, label in fields}

    due_fields = [
        ("id", "ID"), ("numero_due", "Número da DU-E"),
        ("chave_acesso", "Chave de acesso"), ("data_due", "Data da DU-E"),
        ("created_at", "Data de lançamento"), ("cnpj", "CNPJ"),
        ("empresa_apelido", "Apelido Empresa"),
        ("cliente", "Cliente"), ("moeda", "Moeda"),
        ("valor_original", "Valor original"), ("utilizado", "Total utilizado"),
        ("saldo", "Saldo disponível"), ("status", "Status"),
        ("status_averbacao", "STATUS AVERBAÇÃO"),
        ("observacao", "Observação"),
    ]
    due_data = []
    for due in dues:
        item = dict(due)
        item["cnpj"] = format_cnpj(item.get("cnpj")) or None
        due_data.append(mapped_row(item, due_fields))

    movement_fields = [
        ("movimentacao_id", "Movimentação ID"), ("due_id", "DU-E ID"),
        ("numero_due", "Número da DU-E"), ("chave_acesso", "Chave de acesso"),
        ("contrato_id", "Contrato ID"), ("numero_contrato", "Contrato Câmbio"),
        ("due_contrato_id", "Vínculo com contrato ID"),
        ("data_movimentacao", "Data da movimentação"), ("tipo", "Tipo"),
        ("documento", "Documento"), ("valor", "Valor"),
        ("observacao", "Observação"),
        ("movimentacao_criada_em", "Movimentação criada em"),
    ]
    movement_data = [mapped_row(row, movement_fields) for row in movements]

    link_fields = [
        ("vinculo_id", "Vínculo ID"), ("due_id", "DU-E ID"),
        ("numero_due", "Número da DU-E"), ("chave_acesso", "Chave de acesso"),
        ("contrato_id", "Contrato ID"), ("numero_contrato", "Contrato Câmbio"),
        ("contrato_moeda", "Moeda do contrato"),
        ("valor_vinculado", "Valor vinculado registrado"),
        ("valor_calculado", "Valor vinculado calculado"),
        ("observacao", "Observação"), ("vinculo_criado_em", "Vínculo criado em"),
    ]
    link_data = [mapped_row(row, link_fields) for row in links]

    invoice_link_fields = [
        ("vinculo_id", "Vínculo ID"), ("due_id", "DU-E ID"),
        ("numero_due", "Número da DU-E"), ("chave_acesso", "Chave de acesso"),
        ("invoice_id", "Invoice ID"), ("numero_invoice", "Número da Invoice"),
        ("tipo_documento", "Tipo"), ("data_emissao", "Data de emissão"),
        ("invoice_moeda", "Moeda da Invoice"),
        ("invoice_valor_moeda", "Valor da Invoice"),
        ("valor_vinculado", "Valor vinculado"), ("observacao", "Observação"),
        ("vinculo_criado_em", "Vínculo criado em"),
    ]
    invoice_link_data = []
    for row in invoice_links:
        item = dict(row)
        item["tipo_documento"] = invoice_type_label(item["tipo_documento"])
        invoice_link_data.append(mapped_row(item, invoice_link_fields))

    sheets = [
        ("DU-Es", due_data, [label for _, label in due_fields]),
        ("Movimentações", movement_data, [label for _, label in movement_fields]),
        ("Vínculos", link_data, [label for _, label in link_fields]),
        ("Invoices", invoice_link_data, [label for _, label in invoice_link_fields]),
    ]
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for sheet_name, data, columns in sheets:
            pd.DataFrame(data, columns=columns).to_excel(
                writer, index=False, sheet_name=sheet_name
            )
        for worksheet in writer.book.worksheets:
            worksheet.freeze_panes = "A2"
            worksheet.auto_filter.ref = worksheet.dimensions
            for cell in worksheet[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="1769AA")
                cell.alignment = Alignment(horizontal="center")
            for column in worksheet.columns:
                letter = get_column_letter(column[0].column)
                width = min(max(max(len(str(cell.value or "")) for cell in column) + 2, 12), 45)
                worksheet.column_dimensions[letter].width = width
    output.seek(0)
    return send_file(
        output,
        as_attachment=True,
        download_name="dues_exportacao.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.route("/dues/excluir-lote", methods=["POST"])
def excluir_dues_lote():
    conn = db()
    try:
        due_ids = selected_record_ids(request.form)
        conn.execute("BEGIN IMMEDIATE")
        ensure_existing_record_ids(conn, "dues", due_ids, "DU-Es")
        deleted = []
        blocked = []
        for due_id in due_ids:
            result = delete_due_if_unlinked(conn, due_id)
            if result["deleted"]:
                deleted.append(result["due"])
            else:
                blocked.append(result)
        conn.commit()
        if deleted:
            labels = ", ".join(due_deletion_label(due) for due in deleted)
            flash(f"DUE(s) excluida(s) com sucesso: {labels}.", "success")
        if blocked:
            details = " | ".join(
                due_deletion_blocked_message(result) for result in blocked
            )
            flash(f"DUE(s) nao excluida(s): {details}", "danger")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    except (sqlite3.Error, OverflowError):
        conn.rollback()
        flash("Não foi possível concluir a exclusão das DU-Es.", "danger")
    except Exception:
        conn.rollback()
        flash("Não foi possível concluir a exclusão das DU-Es.", "danger")
    finally:
        conn.close()
    return redirect_batch_result("consulta_dues")

def write_excel_model_orientations(
    writer, conn, pandas, include_invoice_contracts=False,
    include_due_status_averbacao=False,
):
    """Adiciona ao modelo uma lista de referência para preenchimento do Excel."""
    banks = [row["nome"] for row in conn.execute(
        "SELECT nome FROM contrapartes ORDER BY nome, id"
    ).fetchall()]
    clients = [row["nome"] for row in conn.execute(
        "SELECT nome FROM clientes ORDER BY nome, pais, id"
    ).fetchall()]
    companies = conn.execute("SELECT cnpj FROM empresas ORDER BY " + empresa_order_sql()).fetchall()
    company_cnpjs = [format_cnpj(row["cnpj"]) for row in companies]
    competencies = [row["descricao"] for row in conn.execute("""
        SELECT descricao
        FROM competencias
        ORDER BY data_inicial DESC, descricao
    """).fetchall()]
    invoice_contracts = [
        row["nome"]
        for row in conn.execute("""
            SELECT cc.nome
            FROM invoice_contratos_comerciais cc
            JOIN clientes cl ON cl.id=cc.cliente_id
            ORDER BY cl.nome, cl.pais, cc.nome, cc.id
        """).fetchall()
    ] if include_invoice_contracts else []

    orientation_data = {
        "BANCOS": pandas.Series(banks),
        "CLIENTES": pandas.Series(clients),
        "STATUS": pandas.Series(INVOICE_STATUS_OPTIONS),
        "CNPJ": pandas.Series(company_cnpjs),
        "COMPETENCIAS": pandas.Series(competencies),
    }
    if include_due_status_averbacao:
        orientation_data["STATUS_AVERBACAO"] = pandas.Series(STATUS_AVERBACAO_OPTIONS)
    if include_invoice_contracts:
        orientation_data["CONTRATOS_COMERCIAIS"] = pandas.Series(invoice_contracts)
    orientations = pandas.DataFrame(orientation_data)
    orientations.to_excel(writer, index=False, sheet_name="Orientações")

    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    worksheet = writer.book["Orientações"]
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    for cell in worksheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="1769AA")
        cell.alignment = Alignment(horizontal="center")
    for column in worksheet.columns:
        letter = get_column_letter(column[0].column)
        width = min(max(max(len(str(cell.value or "")) for cell in column) + 2, 14), 45)
        worksheet.column_dimensions[letter].width = width

@app.route("/dues/modelo")
def modelo_dues():
    import pandas as pd
    df = pd.DataFrame(columns=["numero_due", "chave_acesso", "cnpj", "cliente", "moeda", "valor_original", "status_averbacao"])
    out = io.BytesIO()
    conn = db()
    try:
        with pd.ExcelWriter(out, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name="DU-Es")
            write_excel_model_orientations(
                writer, conn, pd, include_due_status_averbacao=True
            )
    finally:
        conn.close()
    out.seek(0)
    return send_file(out, as_attachment=True, download_name="modelo_dues.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

@app.route("/dues/importar", methods=["POST"])
def importar_dues():
    import pandas as pd
    arquivo = request.files.get("arquivo")
    if not arquivo or not arquivo.filename:
        flash("Selecione um arquivo Excel de DU-Es.", "danger")
        return redirect(url_for("consulta_dues"))

    try:
        df = pd.read_excel(arquivo)
        df.columns = [str(c).strip().lower() for c in df.columns]
        obrigatorias = {"chave_acesso", "numero_due", "cnpj", "valor_original", "status_averbacao"}
        faltantes = sorted(obrigatorias - set(df.columns))
        if faltantes:
            flash("O Excel precisa conter as colunas obrigatórias: " + ", ".join(sorted(obrigatorias)) + ".", "danger")
            return redirect(url_for("consulta_dues"))
    except Exception as exc:
        flash(f"Não foi possível ler o arquivo Excel: {exc}", "danger")
        return redirect(url_for("consulta_dues"))

    registros, rejeitados, vistos_numeros, vistos_chaves = [], [], set(), set()
    clientes_normalizados = 0
    competencias_atribuidas = 0
    data_importacao = date.today().isoformat()

    conn = db()
    try:
        existentes = {str(row[0]).strip() for row in conn.execute("SELECT numero_due FROM dues")}
        chaves_existentes = {str(row[0]).strip().upper() for row in conn.execute("SELECT chave_acesso FROM dues WHERE chave_acesso IS NOT NULL AND chave_acesso <> ''")}
    finally:
        conn.close()

    def valor_linha(row, coluna, default=None):
        value = row[coluna] if coluna in df.columns else default
        return None if pd.isna(value) else value

    for indice, row in df.iterrows():
        linha = indice + 2
        numero_input = str(valor_linha(row, "numero_due", "") or "").strip()
        numero = numero_input
        chave = str(valor_linha(row, "chave_acesso", "") or "").strip()
        try:
            numero = normalize_numero_due(numero_input)
            chave = parse_chave_acesso(chave)
            status_averbacao = normalize_status_averbacao(
                valor_linha(row, "status_averbacao")
            )
            if numero in existentes:
                raise ValueError("a DU-E já está cadastrada no banco")
            if numero in vistos_numeros:
                raise ValueError("número de DU-E repetido no arquivo")
            if chave in chaves_existentes:
                raise ValueError("a Chave de Acesso já está cadastrada no banco")
            if chave in vistos_chaves:
                raise ValueError("Chave de Acesso repetida no arquivo")
            valor_bruto = valor_linha(row, "valor_original")
            if valor_bruto is None or str(valor_bruto).strip() == "":
                raise ValueError("valor_original é obrigatório")
            valor_original = parse_number(valor_bruto)
            cnpj = normalize_import_cnpj(valor_linha(row, "cnpj"))
            if not cnpj:
                raise ValueError("CNPJ obrigatorio e deve ser valido")
            ensure_non_negative_balance(valor_original, "valor_original não pode ser negativo")
            moeda = str(valor_linha(row, "moeda", "USD") or "USD").strip().upper()
            if not moeda:
                moeda = "USD"
            conn = db()
            try:
                empresa_id = empresa_id_por_cnpj(conn, cnpj)
                if not empresa_id:
                    raise ValueError(f"a empresa do CNPJ {format_cnpj(cnpj)} nao esta cadastrada")
                competencia = sugerir_competencia(conn, empresa_id, data_importacao)
                if not competencia:
                    raise ValueError(
                        f"nao existe competencia aberta para a empresa do CNPJ {format_cnpj(cnpj)} "
                        f"na data {date_br(data_importacao)}"
                    )
                competencia_id = competencia["id"]
            finally:
                conn.close()
            cliente_input = normalize_client_name_display(valor_linha(row, "cliente"))
            cliente_id = None
            cliente = cliente_input
            if cliente_input:
                conn = db()
                try:
                    cliente_registro, candidatos = resolve_import_client(conn, cliente_input)
                finally:
                    conn.close()
                if not cliente_registro:
                    if candidatos:
                        raise ValueError(
                            f"o cliente '{cliente_input}' corresponde a mais de um cliente cadastrado"
                        )
                    raise ValueError(
                        f"o cliente '{cliente_input}' não está cadastrado; "
                        "use o nome de um cliente cadastrado"
                    )
                cliente_id = cliente_registro["id"]
                cliente = cliente_registro["nome"]
                if cliente != cliente_input:
                    clientes_normalizados += 1
            competencias_atribuidas += 1
            created_at = launch_timestamp()
            registros.append((chave, numero, cnpj, cliente, cliente_id,
                              moeda, valor_original, status_from_balance(valor_original),
                              status_averbacao, created_at, data_importacao, competencia_id))
            vistos_numeros.add(numero)
            vistos_chaves.add(chave)
        except (TypeError, ValueError, InvalidOperation) as exc:
            rejeitados.append({"linha": linha, "chave": chave or "-", "numero": numero or "-", "motivo": str(exc)})

    conn = None
    try:
        if registros:
            conn = db()
            for tentativa in range(6):
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.executemany("""INSERT INTO dues
                        (chave_acesso,numero_due,cnpj,cliente,cliente_id,moeda,valor_original,status,status_averbacao,created_at,data_due,competencia_id)
                        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""", registros)
                    conn.commit()
                    break
                except sqlite3.OperationalError as exc:
                    conn.rollback()
                    if "locked" not in str(exc).lower() or tentativa == 5:
                        raise
                    time.sleep(0.5)
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        rejeitados.append({"linha": "-", "chave": "-", "numero": "-", "motivo": f"Falha ao gravar os registros válidos: {exc}"})
        registros = []
    finally:
        if conn is not None:
            conn.close()

    resumo = {"encontrados": len(df), "importados": len(registros), "rejeitados": len(rejeitados),
              "clientes_normalizados": clientes_normalizados,
              "competencias_atribuidas": competencias_atribuidas,
              "erros": rejeitados}
    return render_template("due_import_resultado.html", resumo=resumo)

@app.route("/due/nova", methods=["GET","POST"])
def nova_due():
    if request.method == "POST":
        f=request.form
        conn = None
        try:
            numero_due = normalize_numero_due(f.get("numero_due"))
            chave = parse_chave_acesso(f.get("chave_acesso"))
            status_averbacao = normalize_status_averbacao(f.get("status_averbacao"))
            valor_original = parse_number(f.get("valor_original"))
            ensure_non_negative_balance(valor_original, "O valor original da DU-E não pode ser negativo.")
            conn = db()
            cliente = cliente_da_selecao(conn, f.get("cliente_id"), required=True)
            cnpj = cnpj_da_empresa(conn, f.get("empresa_id"))
            empresa_id = form_record_id(f.get("empresa_id"), empresa_id_por_cnpj(conn, cnpj))
            created_at = launch_timestamp()
            data_due = created_at[:10]
            competencia_id = competencia_da_operacao(conn, f.get("competencia_id"), empresa_id, data_due)
            if conn.execute("SELECT 1 FROM dues WHERE chave_acesso=?", (chave,)).fetchone():
                raise ValueError("A Chave de Acesso já está cadastrada.")
            conn.execute("""INSERT INTO dues
                (chave_acesso,numero_due,cnpj,cliente,cliente_id,moeda,valor_original,status,status_averbacao,created_at,observacao,data_due,competencia_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (chave,numero_due,cnpj,cliente["nome"],cliente["id"],
                 f.get("moeda") or "USD",valor_original, status_from_balance(valor_original),
                 status_averbacao,
                 created_at,
                 f.get("observacao"), data_due, competencia_id))
            conn.commit()
            flash("DU-E cadastrada com sucesso.", "success")
            return redirect(url_for("index"))
        except sqlite3.IntegrityError:
            flash("Já existe uma DU-E com esse número ou Chave de Acesso.", "danger")
        except ValueError as exc:
            flash(str(exc), "danger")
        finally:
            if conn is not None:
                conn.close()
    conn = db()
    empresas, empresa_id = empresas_for_form(conn, selected_id=request.form.get("empresa_id"))
    clientes = clientes_for_form(conn)
    cliente_id = cliente_id_for_due_form(
        conn, selected_id=request.form.get("cliente_id") if request.method == "POST" else None
    )
    competencias = competencias_for_empresa(conn, empresa_id)
    competencia_id = form_record_id(request.form.get("competencia_id"))
    if not competencia_id and empresa_id:
        sugerida = sugerir_competencia(conn, empresa_id, date.today().isoformat())
        competencia_id = sugerida["id"] if sugerida else None
    status_averbacao = request.form.get("status_averbacao") if request.method == "POST" else None
    conn.close()
    return render_template("due_form.html", due=None, empresas=empresas, empresa_id=empresa_id,
                           clientes=clientes, cliente_id=cliente_id,
                           competencias=competencias, competencia_id=competencia_id,
                           status_averbacao=status_averbacao,
                           status_averbacao_options=STATUS_AVERBACAO_OPTIONS)

@app.route("/due/<int:due_id>/editar", methods=["GET", "POST"])
def editar_due(due_id):
    conn = db()
    due = conn.execute("SELECT * FROM dues WHERE id=?", (due_id,)).fetchone()
    if not due:
        conn.close(); return "DU-E não encontrada", 404
    if request.method == "POST":
        f = request.form
        try:
            numero_due = normalize_numero_due(f.get("numero_due"))
            chave = parse_chave_acesso(f.get("chave_acesso"))
            status_averbacao = normalize_status_averbacao(f.get("status_averbacao"))
            valor_original = parse_number(f.get("valor_original"))
            ensure_non_negative_balance(valor_original, "O valor original da DU-E não pode ser negativo.")
            utilizado_atual = due_effect(conn, due_id)
            ensure_non_negative_balance(
                decimal_value(valor_original) - decimal_value(utilizado_atual),
                "O valor original da DU-E não pode ficar abaixo do total utilizado."
            )
            cliente_id_atual = cliente_id_for_due_form(conn, due=due)
            cliente_registro = cliente_da_selecao(
                conn, f.get("cliente_id"), current_id=cliente_id_atual
            )
            cliente = cliente_registro["nome"] if cliente_registro else due["cliente"]
            cliente_id = cliente_registro["id"] if cliente_registro else due["cliente_id"]
            cnpj = cnpj_da_empresa(conn, f.get("empresa_id"), due["cnpj"])
            empresa_id = form_record_id(f.get("empresa_id"), empresa_id_por_cnpj(conn, cnpj))
            data_referencia = (
                due["data_due"]
                or (due["created_at"] or "")[:10]
                or date.today().isoformat()
            )
            competencia_id = competencia_da_operacao(
                conn, f.get("competencia_id"), empresa_id, data_referencia,
                due["competencia_id"] if "competencia_id" in due.keys() else None,
            )
            if conn.execute("SELECT 1 FROM dues WHERE chave_acesso=? AND id<>?", (chave, due_id)).fetchone():
                raise ValueError("A Chave de Acesso já está cadastrada.")
            conn.execute("""UPDATE dues SET chave_acesso=?,numero_due=?,cnpj=?,cliente=?,cliente_id=?,moeda=?,valor_original=?,status_averbacao=?,observacao=?,competencia_id=?
                            WHERE id=?""",
                         (chave, numero_due, cnpj,
                          cliente, cliente_id, f.get("moeda") or "USD", valor_original,
                          status_averbacao, f.get("observacao"), competencia_id, due_id))
            update_due_status(conn, due_id)
            conn.commit(); conn.close()
            flash("DU-E atualizada com sucesso.", "success")
            return redirect(url_for("due_detalhe", due_id=due_id))
        except sqlite3.IntegrityError:
            flash("Já existe uma DU-E com esse número ou Chave de Acesso.", "danger")
        except ValueError as exc:
            flash(str(exc), "danger")
    empresas, empresa_id = empresas_for_form(
        conn, due["cnpj"], request.form.get("empresa_id") if request.method == "POST" else None
    )
    competencias = competencias_for_empresa(conn, None)
    clientes = clientes_for_form(conn)
    cliente_id = cliente_id_for_due_form(
        conn,
        due=due,
        selected_id=request.form.get("cliente_id") if request.method == "POST" else None,
    )
    competencia_id = form_record_id(request.form.get("competencia_id"), due["competencia_id"] if "competencia_id" in due.keys() else None)
    status_averbacao = (
        request.form.get("status_averbacao")
        if request.method == "POST"
        else due["status_averbacao"]
    )
    deletion_blockers = due_deletion_blockers(conn, due_id)
    conn.close()
    return render_template("due_form.html", due=due, empresas=empresas, empresa_id=empresa_id,
                           clientes=clientes, cliente_id=cliente_id,
                           competencias=competencias, competencia_id=competencia_id,
                           status_averbacao=status_averbacao,
                           status_averbacao_options=STATUS_AVERBACAO_OPTIONS,
                           due_deletion_blockers=deletion_blockers)


@app.route("/due/<int:due_id>/excluir", methods=["POST"])
def excluir_due(due_id):
    conn = db()
    redirect_target = url_for("consulta_dues")
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = delete_due_if_unlinked(conn, due_id)
        if not result["deleted"]:
            conn.rollback()
            redirect_target = url_for("editar_due", due_id=due_id)
            flash(due_deletion_blocked_message(result), "danger")
        else:
            conn.commit()
            flash(
                f"{due_deletion_label(result['due'])} excluida com sucesso.",
                "success",
            )
    except ValueError as exc:
        conn.rollback()
        if "nao encontrada" in str(exc).lower():
            return "DU-E nao encontrada", 404
        flash(str(exc), "danger")
    except (sqlite3.Error, OverflowError):
        conn.rollback()
        flash("Nao foi possivel concluir a exclusao da DUE.", "danger")
    except Exception:
        conn.rollback()
        flash("Nao foi possivel concluir a exclusao da DUE.", "danger")
    finally:
        conn.close()
    return redirect(redirect_target)

def carregar_detalhe_due(conn, due_id):
    due_cnpj_sql = _global_normalized_cnpj_sql("d.cnpj")
    empresa_cnpj_sql = _global_normalized_cnpj_sql("e.cnpj")
    due_row=conn.execute(f"""
        SELECT d.*, e.apelido AS empresa_apelido
        FROM dues d
        LEFT JOIN empresas e ON {due_cnpj_sql}={empresa_cnpj_sql}
        WHERE d.id=?
    """, (due_id,)).fetchone()
    if not due_row:
        return None
    mov=conn.execute("""SELECT m.*,c.numero_contrato,c.moeda AS contrato_moeda
                       FROM due_movimentacoes m
                       LEFT JOIN contratos c ON c.id=m.contrato_id
                       WHERE m.due_id=? ORDER BY m.data_movimentacao DESC,m.id DESC""",(due_id,)).fetchall()
    vinc=conn.execute("""SELECT v.*,c.numero_contrato,c.moeda,c.valor_moeda,
                         m.id AS movimentacao_id,COALESCE(m.valor,v.valor_vinculado) AS valor_calculado
                         FROM due_contratos v JOIN contratos c ON c.id=v.contrato_id
                         LEFT JOIN due_movimentacoes m ON m.due_contrato_id=v.id AND m.tipo='VINCULACAO'
                         WHERE v.due_id=? ORDER BY v.id DESC""",(due_id,)).fetchall()
    due_empresa_id = empresa_id_por_cnpj(conn, due_row["cnpj"]) or 0
    contrato_cnpj_sql = _global_normalized_cnpj_sql("c.cnpj")
    empresa_cnpj_sql = _global_normalized_cnpj_sql("e.cnpj")
    contratos=[decorate_contract(row) for row in conn.execute(f"""SELECT c.*,
                               {contract_total_sql("c")} AS valor_moeda_consolidado,
                               {contract_due_link_sql("c")} AS vinculado_due,
                               COALESCE(SUM(CASE WHEN m.tipo='VINCULACAO' THEN m.valor ELSE 0 END),0)
                               + {contract_financing_link_sql("c")} AS vinculado
                               FROM contratos c
                               JOIN empresas e ON e.id=? AND {contrato_cnpj_sql}={empresa_cnpj_sql}
                               LEFT JOIN due_movimentacoes m ON m.contrato_id=c.id
                               GROUP BY c.id
                               HAVING c.saldo_zerado_manual=0
                                  AND valor_moeda_consolidado-COALESCE(SUM(CASE WHEN m.tipo='VINCULACAO' THEN m.valor ELSE 0 END),0)
                                      - {contract_financing_link_sql("c")}>?
                                  AND COALESCE(NULLIF(TRIM(c.categoria_cambio), ''), 'Câmbio Exportação')<>?
                               ORDER BY c.numero_contrato""",
                               (due_empresa_id, float(SALDO_TOLERANCE), CATEGORIA_CAMBIO_FINANCEIRO)).fetchall()]
    utilizado=due_effect(conn, due_id)
    due = decorate_due({**dict(due_row), "utilizado": utilizado})
    due["invoice_links"] = conn.execute("""
        SELECT di.*, i.numero_invoice, i.tipo_documento, i.moeda AS invoice_moeda
        FROM due_invoice di JOIN invoices i ON i.id=di.invoice_id
        WHERE di.due_id=? ORDER BY di.id DESC
    """, (due_id,)).fetchall()
    saldo=due["saldo"]
    return due, mov, vinc, contratos, utilizado, saldo

@app.route("/due/<int:due_id>")
def due_detalhe(due_id):
    conn=db()
    dados=carregar_detalhe_due(conn, due_id)
    conn.close()
    if not dados:
        return "DU-E não encontrada",404
    due, mov, vinc, contratos, utilizado, saldo = dados
    return render_template("due_detalhe.html", due=due, mov=mov, vinc=vinc, contratos=contratos,
                           utilizado=utilizado, saldo=saldo)

@app.route("/due/<int:due_id>/relatorio")
def relatorio_due(due_id):
    conn=db()
    dados=carregar_detalhe_due(conn, due_id)
    conn.close()
    if not dados:
        return "DU-E não encontrada",404
    due, mov, vinc, contratos, utilizado, saldo = dados
    historico=[]
    saldo_parcial=decimal_value(due.get("valor_original"))
    for item in reversed(mov):
        valor=decimal_value(item["valor"])
        if item["tipo"] in ("UTILIZACAO", "VINCULACAO"):
            saldo_parcial-=valor
        elif item["tipo"] == "DEVOLUCAO":
            saldo_parcial+=valor
        historico.append({"mov": item, "saldo": saldo_parcial})
    return render_template("due_relatorio.html", due=due, vinc=vinc, historico=historico,
                           utilizado=utilizado, saldo=saldo)

@app.route("/due/<int:due_id>/movimentacao", methods=["POST"])
def movimentacao(due_id):
    f=request.form
    conn = None
    try:
        conn=db()
        due = conn.execute("SELECT id,valor_original FROM dues WHERE id=?", (due_id,)).fetchone()
        if not due:
            raise ValueError("DU-E não encontrada.")
        tipo = f.get("tipo", "UTILIZACAO").upper()
        if tipo not in {"UTILIZACAO", "DEVOLUCAO"}:
            raise ValueError("Tipo de movimentação inválido.")
        valor = parse_number(f.get("valor"))
        if valor <= 0:
            raise ValueError("O valor da movimentação deve ser maior que zero.")
        utilizado_atual = decimal_value(due_effect(conn, due_id))
        if tipo == "UTILIZACAO":
            ensure_non_negative_balance(
                decimal_value(due["valor_original"]) - utilizado_atual - decimal_value(valor),
                "A utilização não pode ultrapassar o saldo disponível da DU-E."
            )
        else:
            ensure_non_negative_balance(
                utilizado_atual - decimal_value(valor),
                "A devolução não pode ultrapassar o total utilizado da DU-E."
            )
        conn.execute("""INSERT INTO due_movimentacoes
            (due_id,data_movimentacao,tipo,documento,valor,observacao)
            VALUES (?,?,?,?,?,?)""",
            (due_id,parse_date(f["data_movimentacao"]),tipo,f.get("documento"),valor,f.get("observacao")))
        update_due_status(conn, due_id)
        conn.commit(); conn.close()
        flash("Movimentação registrada com sucesso.", "success")
    except ValueError as exc:
        if conn is not None:
            conn.close()
        flash(str(exc), "danger")
    return redirect(url_for("due_detalhe", due_id=due_id))

def registrar_vinculo_due(conn, due_id, contrato_id, form):
    due=conn.execute(
        "SELECT valor_original, cnpj, status_averbacao FROM dues WHERE id=?",
        (due_id,),
    ).fetchone()
    if not due:
        raise ValueError("DU-E não encontrada.")
    if due["status_averbacao"] != STATUS_AVERBACAO_SIM:
        raise ValueError("A DU-E não está averbada e não pode receber vínculos de saldo.")
    contrato=contract_summary(conn, contrato_id)
    if not contrato:
        raise ValueError("Contrato Câmbio não encontrado.")
    if contrato["categoria_cambio"] == CATEGORIA_CAMBIO_FINANCEIRO:
        raise ValueError("Contratos de Câmbio Financeiro não podem receber vínculos DU-E.")
    if contrato["saldo_zerado_manual"]:
        raise ValueError("O Contrato Câmbio foi zerado manualmente e não pode receber vínculos.")
    if contrato["status"] not in {STATUS_PENDENTE, STATUS_PARCIAL}:
        raise ValueError("O Contrato Câmbio selecionado não possui saldo disponível.")
    due_empresa_id = empresa_id_por_cnpj(conn, due["cnpj"])
    contrato_empresa_id = empresa_id_por_cnpj(conn, contrato["cnpj"])
    if not due_empresa_id or not contrato_empresa_id or due_empresa_id != contrato_empresa_id:
        raise ValueError("A DU-E e o Contrato Câmbio devem pertencer à mesma empresa.")
    valor=Decimal(str(parse_number(form.get("valor_vinculado"))))
    if valor<=0:
        raise ValueError("O valor do vínculo deve ser maior que zero.")
    saldo_due=due_balance(due["valor_original"], due_effect(conn, due_id))
    saldo_contrato=contract_balance(contrato["valor_moeda"], contrato["vinculado"])
    if saldo_due <= 0:
        raise ValueError("A DU-E não possui saldo disponível.")
    if saldo_contrato <= 0:
        raise ValueError("O Contrato Câmbio não possui saldo disponível.")
    if valor-saldo_due > SALDO_TOLERANCE:
        raise ValueError(f"Valor maior que o saldo disponível da DU-E ({money(saldo_due)}).")
    if valor-saldo_contrato > SALDO_TOLERANCE:
        raise ValueError(f"Valor maior que o saldo disponível do Contrato Câmbio ({money(saldo_contrato)}).")
    link=conn.execute("SELECT id,valor_vinculado FROM due_contratos WHERE due_id=? AND contrato_id=?",
                      (due_id,contrato_id)).fetchone()
    if link:
        due_contrato_id=link["id"]
        conn.execute("UPDATE due_contratos SET valor_vinculado=valor_vinculado+?,observacao=? WHERE id=?",
                     (float(valor),form.get("observacao"),due_contrato_id))
    else:
        conn.execute("""INSERT INTO due_contratos(due_id,contrato_id,valor_vinculado,observacao)
                        VALUES (?,?,?,?)""",(due_id,contrato_id,float(valor),form.get("observacao")))
        due_contrato_id=conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute("""INSERT INTO due_movimentacoes
        (due_id,contrato_id,due_contrato_id,data_movimentacao,tipo,documento,valor,observacao)
        VALUES (?,?,?,?,?,?,?,?)""",(due_id,contrato_id,due_contrato_id,date.today().isoformat(),
                                      "VINCULACAO",f"CONTRATO:{contrato['numero_contrato']}",float(valor),form.get("observacao")))
    recalculate_statuses(conn, due_ids=[due_id], contrato_ids=[contrato_id])


def processar_vinculo_due(conn, due_id, contrato_id, form):
    conn.execute("BEGIN IMMEDIATE")
    registrar_vinculo_due(conn, due_id, contrato_id, form)
    conn.commit()


@app.route("/due/<int:due_id>/vincular", methods=["POST"])
def vincular(due_id):
    f=request.form
    conn=None
    try:
        conn=db()
        processar_vinculo_due(conn, due_id, int(f["contrato_id"]), f)
        flash("Contrato Câmbio vinculado e movimentação registrada com sucesso.", "success")
    except sqlite3.IntegrityError:
        if conn: conn.rollback()
        flash("Esse Contrato Câmbio já está vinculado a esta DU-E.", "danger")
    except ValueError as exc:
        if conn: conn.rollback()
        flash(str(exc), "danger")
    finally:
        if conn: conn.close()
    return redirect(url_for("due_detalhe", due_id=due_id))


@app.route("/contrato/<int:contrato_id>/due", methods=["POST"])
def vincular_due_contrato(contrato_id):
    f=request.form
    conn=None
    try:
        due_id=int(f["due_id"])
    except (KeyError, TypeError, ValueError):
        flash("Selecione uma DU-E e informe um valor válido para o vínculo.", "danger")
        return redirect(url_for("detalhe_contrato", contrato_id=contrato_id))
    try:
        conn=db()
        processar_vinculo_due(conn, due_id, contrato_id, f)
        flash("Contrato Câmbio vinculado e movimentação registrada com sucesso.", "success")
    except sqlite3.IntegrityError:
        if conn: conn.rollback()
        flash("Esse Contrato Câmbio já está vinculado a esta DU-E.", "danger")
    except ValueError as exc:
        if conn: conn.rollback()
        flash(str(exc), "danger")
    finally:
        if conn: conn.close()
    return redirect(url_for("detalhe_contrato", contrato_id=contrato_id))

@app.route("/due/<int:due_id>/movimentacao/<int:mov_id>/excluir", methods=["POST"])
def excluir_movimentacao(due_id, mov_id):
    conn=db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        mov=conn.execute("SELECT * FROM due_movimentacoes WHERE id=? AND due_id=?",(mov_id,due_id)).fetchone()
        if not mov:
            raise ValueError("Movimentação não encontrada.")
        contrato_id = None
        if mov["tipo"]=="VINCULACAO":
            contrato_id = mov["contrato_id"]
            if mov["due_contrato_id"]:
                link=conn.execute("SELECT contrato_id,valor_vinculado FROM due_contratos WHERE id=?",(mov["due_contrato_id"],)).fetchone()
                if link:
                    contrato_id = contrato_id or link["contrato_id"]
                    saldo_link=decimal_value(link["valor_vinculado"])-decimal_value(mov["valor"])
                    if saldo_link <= SALDO_TOLERANCE:
                        conn.execute("DELETE FROM due_contratos WHERE id=?",(mov["due_contrato_id"],))
                    else:
                        conn.execute("UPDATE due_contratos SET valor_vinculado=? WHERE id=?",
                                     (float(saldo_link),mov["due_contrato_id"]))
            elif mov["contrato_id"]:
                link=conn.execute("SELECT id,valor_vinculado FROM due_contratos WHERE due_id=? AND contrato_id=?",
                                  (due_id,mov["contrato_id"])).fetchone()
                if link:
                    saldo_link=decimal_value(link["valor_vinculado"])-decimal_value(mov["valor"])
                    if saldo_link <= SALDO_TOLERANCE:
                        conn.execute("DELETE FROM due_contratos WHERE id=?",(link["id"],))
                    else:
                        conn.execute("UPDATE due_contratos SET valor_vinculado=? WHERE id=?",(float(saldo_link),link["id"]))
        conn.execute("DELETE FROM due_movimentacoes WHERE id=?",(mov_id,))
        recalculate_statuses(conn, due_ids=[due_id], contrato_ids=[contrato_id] if mov["tipo"] == "VINCULACAO" and contrato_id else [])
        conn.commit(); flash("Movimentação excluída e saldo revertido com sucesso.", "success")
    except ValueError as exc:
        conn.rollback(); flash(str(exc), "danger")
    finally:
        conn.close()
    return redirect(url_for("due_detalhe", due_id=due_id))

def contract_import_stage_path(token):
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", token):
        raise ValueError("A prévia da importação é inválida ou expirou.")
    return Path(tempfile.gettempdir()) / f"{CONTRACT_IMPORT_STAGE_PREFIX}{token}.json"

def cleanup_contract_import_stages():
    cutoff = time.time() - CONTRACT_IMPORT_STAGE_TTL
    directory = Path(tempfile.gettempdir())
    for path in directory.glob(f"{CONTRACT_IMPORT_STAGE_PREFIX}*.json"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
        except OSError:
            pass

def remove_contract_import_stage(token=None):
    stage_token = token if token is not None else session.get("contract_import_stage")
    if stage_token:
        try:
            contract_import_stage_path(stage_token).unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
    if session.get("contract_import_stage") == stage_token:
        session.pop("contract_import_stage", None)

def save_contract_import_stage(payload):
    cleanup_contract_import_stages()
    old_token = session.get("contract_import_stage")
    if old_token:
        remove_contract_import_stage(old_token)
    token = secrets.token_urlsafe(24)
    payload = dict(payload)
    payload["created_at"] = time.time()
    path = contract_import_stage_path(token)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    session["contract_import_stage"] = token
    return token

def load_contract_import_stage(token=None):
    token = (token or session.get("contract_import_stage") or "").strip()
    if not token or token != session.get("contract_import_stage"):
        raise ValueError("A prévia da importação não pertence a esta sessão.")
    path = contract_import_stage_path(token)
    try:
        if time.time() - path.stat().st_mtime > CONTRACT_IMPORT_STAGE_TTL:
            raise FileNotFoundError
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
        remove_contract_import_stage(token)
        raise ValueError("A prévia da importação é inválida ou expirou.")
    allowed_date_columns = {"data_recebimento", "data_liquidacao"}
    if (
        not isinstance(payload, dict)
        or payload.get("version") != 1
        or not isinstance(payload.get("rows"), list)
        or not isinstance(payload.get("date_columns", []), list)
        or not set(payload.get("date_columns", [])).issubset(allowed_date_columns)
    ):
        remove_contract_import_stage(token)
        raise ValueError("A prévia da importação é inválida ou expirou.")
    return payload

def contract_import_cell(record, columns, column, pandas, default=None):
    if column not in columns:
        return default
    value = record[column]
    return None if pandas.isna(value) else value

def contract_import_text(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None

def prepare_contract_import_rows(df, pandas):
    date_columns = {
        column for column in ("data_recebimento", "data_liquidacao")
        if column in df.columns
    }
    rows = []
    for line_number, (_, record) in enumerate(df.iterrows(), start=2):
        raw_number = contract_import_cell(record, df.columns, "numero_contrato", pandas, "")
        numero = contract_import_text(raw_number)
        if not numero:
            values = [contract_import_cell(record, df.columns, column, pandas) for column in df.columns]
            if any(contract_import_text(value) for value in values):
                raise ValueError(f"Linha {line_number}: o numero_contrato do Contrato Câmbio é obrigatório.")
            continue
        try:
            valor_moeda = parse_number(contract_import_cell(record, df.columns, "valor_moeda", pandas, 0))
            ensure_non_negative_balance(valor_moeda, "valor_moeda não pode ser negativo")
            data_contrato = parse_date(contract_import_cell(record, df.columns, "data_contrato", pandas))
            data_recebimento = parse_date(contract_import_cell(record, df.columns, "data_recebimento", pandas))
            data_liquidacao = parse_date(contract_import_cell(record, df.columns, "data_liquidacao", pandas))
            taxa_cambio = optional_number(contract_import_cell(record, df.columns, "taxa_cambio", pandas))
            valor_reais = optional_number(contract_import_cell(record, df.columns, "valor_reais", pandas))
        except ValueError as exc:
            raise ValueError(f"Linha {line_number}: {exc}") from exc
        banco_credito = contract_import_cell(record, df.columns, "banco_credito", pandas)
        banco_credito = banco_credito or contract_import_cell(record, df.columns, "banco", pandas)
        banco_credito = contract_import_text(banco_credito)
        banco_liquidacao = contract_import_cell(record, df.columns, "banco_liquidacao", pandas)
        banco_liquidacao = contract_import_text(banco_liquidacao) or banco_credito
        rows.append({
            "row_id": f"r{line_number}",
            "source_row": line_number,
            "numero_contrato": numero,
            "banco_credito": banco_credito,
            "banco_liquidacao": banco_liquidacao,
            "data_contrato": data_contrato,
            "data_recebimento": data_recebimento,
            "data_liquidacao": data_liquidacao,
            "cnpj": contract_import_text(contract_import_cell(record, df.columns, "cnpj", pandas)),
            "cliente": contract_import_text(contract_import_cell(record, df.columns, "cliente", pandas)),
            "moeda": (contract_import_text(contract_import_cell(record, df.columns, "moeda", pandas, "USD")) or "USD").upper(),
            "valor_moeda": float(valor_moeda),
            "taxa_cambio": taxa_cambio,
            "valor_reais": valor_reais,
        })
    if not rows:
        raise ValueError("A planilha não contém Contratos Câmbio válidos para importar.")
    return rows, date_columns

def contracts_for_import(conn, numbers):
    if not numbers:
        return {}
    numbers = [str(number).strip() for number in numbers]
    placeholders = ",".join("?" for _ in numbers)
    rows = conn.execute(f"""
        SELECT c.*, COALESCE(SUM(CASE WHEN m.tipo='VINCULACAO' THEN m.valor ELSE 0 END), 0)
               + {contract_financing_link_sql("c")} AS vinculado
        FROM contratos c
        LEFT JOIN due_movimentacoes m ON m.contrato_id=c.id
        WHERE TRIM(c.numero_contrato) IN ({placeholders})
        GROUP BY c.id
    """, numbers).fetchall()
    result = {}
    for row in rows:
        numero = str(row["numero_contrato"] or "").strip()
        if numero in result and result[numero]["id"] != row["id"]:
                raise ValueError(f"O banco contém mais de um Contrato Câmbio com o número {numero} após a normalização.")
        result[numero] = dict(row)
    return result

def contract_import_snapshot(row):
    if not row:
        return None
    data = dict(row)
    snapshot = {
        key: data.get(key) for key in (
            "id", "numero_contrato", "banco", "banco_credito", "banco_liquidacao",
            "data_contrato", "data_recebimento", "data_liquidacao", "cnpj", "cliente",
            "moeda", "valor_moeda", "taxa_cambio", "valor_reais", "status",
            "saldo_zerado_manual", "observacao", "competencia_id", "vinculado",
        )
    }
    if snapshot["vinculado"] is not None:
        snapshot["vinculado"] = float(snapshot["vinculado"])
    return snapshot

def build_contract_import_payload(conn, rows, date_columns):
    grouped = {}
    for row in rows:
        grouped.setdefault(row["numero_contrato"], []).append(row)
    existing = contracts_for_import(conn, list(grouped))
    existing_snapshots = {}
    for numero, group_rows in grouped.items():
        current = contract_import_snapshot(existing.get(numero))
        existing_snapshots[numero] = current
        if current:
            for row in group_rows:
                try:
                    ensure_non_negative_balance(
                        decimal_value(row["valor_moeda"]) - decimal_value(current.get("vinculado")),
                        "valor_moeda não pode ficar abaixo do total já vinculado"
                    )
                except ValueError as exc:
                    row["update_error"] = str(exc)
    return {
        "version": 1,
        "date_columns": sorted(date_columns),
        "rows": rows,
        "existing_by_number": existing_snapshots,
    }

def contract_import_preview_context(payload):
    grouped = {}
    for row in payload["rows"]:
        grouped.setdefault(row["numero_contrato"], []).append(row)
    conflicts = []
    new_rows = []
    for group_index, (numero, rows) in enumerate(grouped.items()):
        existing = payload.get("existing_by_number", {}).get(numero)
        if existing or len(rows) > 1:
            conflicts.append({
                "group_id": f"g{group_index}",
                "numero_contrato": numero,
                "rows": rows,
                "existing": existing,
                "kind": "existing" if existing else "planilha",
                "requires_choice": len(rows) > 1,
                "can_update": bool(existing) and any(not row.get("update_error") for row in rows),
            })
        else:
            new_rows.append(rows[0])
    return {
        "new_rows": new_rows,
        "conflicts": conflicts,
        "total_rows": len(payload["rows"]),
        "duplicate_rows": sum(len(group["rows"]) for group in conflicts),
        "date_columns": payload.get("date_columns", []),
    }

def render_contract_import_preview(payload, error=None):
    context = contract_import_preview_context(payload)
    context.update(stage_token=session.get("contract_import_stage"), error=error)
    return render_template("contrato_import_preview.html", **context)

def contract_import_decisions(payload, form):
    context = contract_import_preview_context(payload)
    rows_to_apply = list(context["new_rows"])
    discarded = 0
    for conflict in context["conflicts"]:
        rows = conflict["rows"]
        selected = rows[0]
        if conflict["requires_choice"]:
            selected_id = (form.get(f"chosen_row_{conflict['group_id']}") or "").strip()
            selected = next((row for row in rows if row["row_id"] == selected_id), None)
            if selected is None:
                raise ValueError(f"Escolha uma linha para o Contrato Câmbio {conflict['numero_contrato']}.")
        if conflict["existing"]:
            action = form.get(f"duplicate_action_{conflict['group_id']}")
            if action not in {"update", "discard"}:
                raise ValueError(f"Escolha uma ação para o Contrato Câmbio {conflict['numero_contrato']}.")
            if action == "update":
                if selected.get("update_error"):
                    raise ValueError(
                        f"Contrato Câmbio {conflict['numero_contrato']}: {selected['update_error']}."
                    )
                rows_to_apply.append(selected)
            discarded += len(rows) if action == "discard" else len(rows) - 1
        else:
            action = form.get(f"file_duplicate_action_{conflict['group_id']}")
            if action not in {"insert", "discard"}:
                raise ValueError(f"Escolha uma ação para o grupo do Contrato Câmbio {conflict['numero_contrato']}.")
            if action == "insert":
                rows_to_apply.append(selected)
                discarded += len(rows) - 1
            else:
                discarded += len(rows)
    return rows_to_apply, discarded

def apply_contract_import_rows(conn, rows, date_columns):
    allowed_date_columns = {"data_recebimento", "data_liquidacao"}
    date_columns = set(date_columns)
    if not date_columns.issubset(allowed_date_columns):
        raise ValueError("A prévia contém colunas de data inválidas.")
    update_columns = [
        "numero_contrato=?", "banco=?", "banco_credito=?", "banco_liquidacao=?",
        "data_contrato=?", "cnpj=?", "cliente=?", "moeda=?", "valor_moeda=?",
        "taxa_cambio=?", "valor_reais=?", "status=?",
    ]
    for column in sorted(date_columns):
        update_columns.insert(5, f"{column}=?")
    update_query = "UPDATE contratos SET " + ",".join(update_columns) + " WHERE id=?"
    insert_query = """INSERT INTO contratos
        (numero_contrato,banco,banco_credito,banco_liquidacao,data_contrato,data_recebimento,data_liquidacao,cnpj,cliente,moeda,valor_moeda,taxa_cambio,valor_reais,status)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """
    inserted = 0
    updated = 0
    contrato_ids = []
    for row in rows:
        existing = conn.execute(
            "SELECT id FROM contratos WHERE TRIM(numero_contrato)=?", (row["numero_contrato"],)
        ).fetchone()
        if existing:
            contract = contract_summary(conn, existing["id"])
            linked = contract["vinculado"]
            if contract_has_exchange_links(conn, existing["id"]):
                ensure_non_negative_balance(
                    decimal_value(row["valor_moeda"]) - decimal_value(contract["valor_moeda"]),
                    "valor_moeda não pode ficar abaixo do total de câmbio vinculado"
                )
            ensure_non_negative_balance(
                decimal_value(row["valor_moeda"]) - decimal_value(linked),
                "valor_moeda não pode ficar abaixo do total já vinculado"
            )
            updated += 1
        else:
            inserted += 1
        values = [
            row["numero_contrato"], row["banco_credito"], row["banco_credito"],
            row["banco_liquidacao"], row["data_contrato"], row["cnpj"], row["cliente"],
            row["moeda"], row["valor_moeda"], row["taxa_cambio"], row["valor_reais"],
            status_from_balance(row["valor_moeda"]),
        ]
        for column in sorted(date_columns):
            values.insert(5, row[column])
        if existing:
            conn.execute(update_query, values + [existing["id"]])
        else:
            conn.execute(insert_query, (
                row["numero_contrato"], row["banco_credito"], row["banco_credito"],
                row["banco_liquidacao"], row["data_contrato"], row["data_recebimento"],
                row["data_liquidacao"], row["cnpj"], row["cliente"], row["moeda"],
                row["valor_moeda"], row["taxa_cambio"], row["valor_reais"],
                status_from_balance(row["valor_moeda"]),
            ))
        contrato_id = conn.execute(
            "SELECT id FROM contratos WHERE TRIM(numero_contrato)=?", (row["numero_contrato"],)
        ).fetchone()[0]
        contrato_ids.append(contrato_id)
        if contract_has_exchange_links(conn, contrato_id):
            sync_contract_cache(conn, contrato_id)
    recalculate_statuses(conn, due_ids=[], contrato_ids=contrato_ids)
    return {"inserted": inserted, "updated": updated, "discarded": 0}

def revalidate_contract_import_stage(conn, payload):
    numbers = list(payload.get("existing_by_number", {}))
    current = contracts_for_import(conn, numbers)
    expected = payload.get("existing_by_number", {})
    for numero in numbers:
        if contract_import_snapshot(current.get(numero)) != expected.get(numero):
            raise ValueError(
                f"O contrato {numero} foi alterado desde a prévia. Analise a planilha novamente."
            )

@app.route("/contratos/importar", methods=["POST"])
def importar_contratos():
    return importar_invoices()
    conn = None
    try:
        import pandas as pd
        arquivo = request.files.get("arquivo")
        if not arquivo or not arquivo.filename:
            flash("Selecione um arquivo Excel.", "danger")
            return redirect(url_for("index"))
        df = pd.read_excel(arquivo)
        df.columns = normalize_contract_import_columns(df.columns)
        if "numero_contrato" not in df.columns:
            flash("O Excel precisa conter a coluna numero_contrato do Contrato Câmbio.", "danger")
            return redirect(url_for("index"))
        conn = db()
        rows, date_columns = prepare_contract_import_rows(df, pd)
        payload = build_contract_import_payload(conn, rows, date_columns)
        save_contract_import_stage(payload)
        return render_contract_import_preview(payload)
    except ValueError as exc:
        flash(str(exc), "danger")
    except Exception as exc:
        flash(f"Erro na análise da importação: {exc}", "danger")
    finally:
        if conn is not None:
            conn.close()
    return redirect(url_for("index"))

@app.route("/contratos/importar/confirmar", methods=["POST"])
def confirmar_importacao_contratos():
    return confirmar_importacao_invoices()
    token = request.form.get("stage_token")
    payload = None
    conn = None
    preview_error = None
    try:
        payload = load_contract_import_stage(token)
        conn = db()
        conn.execute("BEGIN IMMEDIATE")
        revalidate_contract_import_stage(conn, payload)
        rows, discarded = contract_import_decisions(payload, request.form)
        result = apply_contract_import_rows(conn, rows, set(payload.get("date_columns", [])))
        result["discarded"] = discarded
        conn.commit()
        remove_contract_import_stage(token)
        flash(
            f"Importação concluída: {result['inserted']} inserido(s), "
            f"{result['updated']} atualizado(s) e {result['discarded']} descartado(s).",
            "success",
        )
        return redirect(url_for("index"))
    except ValueError as exc:
        if conn is not None:
            conn.rollback()
        if payload is not None and session.get("contract_import_stage") == token:
            preview_error = str(exc)
        else:
            flash(str(exc), "danger")
    except Exception as exc:
        if conn is not None:
            conn.rollback()
        if payload is not None and session.get("contract_import_stage") == token:
            preview_error = f"Não foi possível concluir a importação: {exc}"
        else:
            flash(f"Erro na confirmação da importação: {exc}", "danger")
    finally:
        if conn is not None:
            conn.close()
    if preview_error:
        return render_contract_import_preview(payload, error=preview_error), 400
    return redirect(url_for("index"))

@app.route("/contratos/importar/cancelar", methods=["POST"])
def cancelar_importacao_contratos():
    return cancelar_importacao_invoices()
    token = request.form.get("stage_token")
    if token and token == session.get("contract_import_stage"):
        remove_contract_import_stage(token)
        flash("Importação cancelada.", "success")
    else:
        flash("A prévia da importação já expirou ou não é válida.", "danger")
    return redirect(url_for("index"))

@app.route("/contratos/modelo")
def modelo_contratos():
    return modelo_invoices()
    import pandas as pd
    df=pd.DataFrame(columns=["numero_contrato","banco_credito","banco_liquidacao","data_contrato","data_recebimento","data_liquidacao","cnpj","cliente","moeda","valor_moeda","taxa_cambio","valor_reais"])
    out=io.BytesIO()
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        df.to_excel(writer,index=False,sheet_name="Contratos")
    out.seek(0)
    return send_file(out,as_attachment=True,download_name="modelo_contratos.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

def invoice_type_label(value):
    return {
        "PROFORMA": "Proforma",
        "COMMERCIAL_INVOICE": "Commercial Invoice",
        "SERVICE_INVOICE": "Service Invoice",
        "DEBIT_NOTE": "Debit Note",
    }.get(str(value or "").upper(), value or "-")

app.jinja_env.filters["invoice_type_label"] = invoice_type_label

def invoice_status_class(status):
    return {
        INVOICE_STATUS_AGUARDANDO_RECEBIMENTO: "status-invoice-awaiting",
        INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO: "status-invoice-exchange",
        INVOICE_STATUS_AGUARDANDO_CONTRATO: "status-pendente",
        INVOICE_STATUS_LIQUIDADA: "status-invoice-settled",
    }.get(status, "status-pendente")

app.jinja_env.filters["invoice_status_class"] = invoice_status_class
app.jinja_env.filters["invoice_status_label"] = lambda value: INVOICE_STATUS_LABELS.get(value, value or "-")
app.jinja_env.globals["today_iso"] = lambda: date.today().isoformat()


def invoice_receipt_rows(conn, invoice_id):
    """Retorna os recebimentos efetivos de uma parcela sem duplicar o registro financeiro.

    Registros antigos continuam sendo lidos pela FK original. Quando existe uma
    alocação de desdobramento, ela substitui a leitura direta e permite que o
    mesmo recebimento seja apresentado em mais de uma parcela com valores
    distintos.
    """
    return conn.execute("""
        SELECT r.id, r.invoice_id AS recebimento_invoice_id,
               r.banco_credito_id, r.data_credito, r.moeda,
               r.valor_moeda AS valor_recebimento,
               COALESCE(a.valor_moeda, r.valor_moeda) AS valor_moeda,
               r.documento, r.observacao, r.created_at,
               cp.nome AS banco_credito_nome,
               CASE WHEN a.id IS NOT NULL AND EXISTS (
                   SELECT 1
                   FROM invoice_recebimento_alocacoes a_shared
                   WHERE a_shared.recebimento_id=a.recebimento_id
                     AND a_shared.invoice_id<>a.invoice_id
               ) THEN 1 ELSE 0 END AS recebimento_compartilhado
        FROM recebimentos_invoice r
        LEFT JOIN invoice_recebimento_alocacoes a
          ON a.recebimento_id=r.id AND a.invoice_id=?
        LEFT JOIN contrapartes cp ON cp.id=r.banco_credito_id
        WHERE a.id IS NOT NULL
           OR (r.invoice_id=? AND NOT EXISTS (
                SELECT 1 FROM invoice_recebimento_alocacoes ax
                WHERE ax.recebimento_id=r.id
           ))
        ORDER BY r.data_credito DESC, r.id DESC
    """, (invoice_id, invoice_id)).fetchall()


def invoice_receipt_total(conn, invoice_id):
    return sum(
        (decimal_value(row["valor_moeda"]) for row in invoice_receipt_rows(conn, invoice_id)),
        Decimal("0"),
    )


def receipt_is_shared(conn, receipt_id):
    return bool(conn.execute(
        """
        SELECT 1
        FROM invoice_recebimento_alocacoes
        WHERE recebimento_id=?
        GROUP BY recebimento_id
        HAVING COUNT(DISTINCT invoice_id)>1
        """,
        (receipt_id,),
    ).fetchone())


def invoice_lineage(conn, invoice_id):
    row = conn.execute("""
        SELECT d.*, root.numero_invoice AS numero_invoice_raiz,
               previous.numero_invoice AS numero_invoice_anterior
        FROM invoice_desdobramentos d
        JOIN invoices root ON root.id=d.invoice_raiz_id
        LEFT JOIN invoices previous ON previous.id=d.invoice_anterior_id
        WHERE d.invoice_id=?
    """, (invoice_id,)).fetchone()
    if not row:
        return {
            "invoice_id": invoice_id,
            "invoice_raiz_id": None,
            "invoice_anterior_id": None,
            "numero_base": None,
            "numero_parcela": None,
            "numero_invoice_raiz": None,
            "numero_invoice_anterior": None,
            "proxima_parcela": None,
            "parcelas": [],
        }
    parcelas = conn.execute("""
        SELECT d.invoice_id, d.numero_parcela, d.numero_base,
               i.numero_invoice, i.valor_moeda, i.status
        FROM invoice_desdobramentos d
        JOIN invoices i ON i.id=d.invoice_id
        WHERE d.invoice_raiz_id=?
        ORDER BY d.numero_parcela
    """, (row["invoice_raiz_id"],)).fetchall()
    return {
        **dict(row),
        "proxima_parcela": max(item["numero_parcela"] for item in parcelas) + 1,
        "numero_invoice_raiz": row["numero_base"] or row["numero_invoice_raiz"],
        "parcelas": parcelas,
    }

def invoice_status_from_totals(valor_invoice, total_recebido, total_cambio,
                               total_fechamentos_pendentes=0, total_baixado=0):
    valor_invoice = decimal_value(valor_invoice)
    total_recebido = decimal_value(total_recebido)
    total_cambio = decimal_value(total_cambio)
    total_fechamentos_pendentes = decimal_value(total_fechamentos_pendentes)
    total_baixado = decimal_value(total_baixado)
    saldo_recebimento = invoice_receipt_balance(
        valor_invoice, total_recebido, total_baixado
    )
    saldo_cambio = normalize_balance(total_recebido - total_cambio)
    if saldo_recebimento > SALDO_TOLERANCE:
        return INVOICE_STATUS_AGUARDANDO_RECEBIMENTO
    if total_fechamentos_pendentes > SALDO_TOLERANCE:
        return INVOICE_STATUS_AGUARDANDO_CONTRATO
    if saldo_cambio > SALDO_TOLERANCE:
        return INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO
    return INVOICE_STATUS_LIQUIDADA

def invoice_transfer_metadata(conn, invoice_id):
    """Retorna a linhagem de transferências sem alterar a titularidade atual."""
    rows = conn.execute("""
        SELECT t.id AS transferencia_id, t.data_transferencia, t.status AS transferencia_status,
               t.observacao, t.estornada_em, t.motivo_estorno,
               ti.id AS transferencia_item_id, ti.invoice_origem_id, ti.invoice_destino_id,
               ti.numero_invoice, ti.tipo_documento, ti.moeda, ti.valor_moeda,
               ti.tipo_transferencia, ti.valor_invoice_origem_antes,
               ti.valor_invoice_destino, ti.origem_empresa_id, ti.destino_empresa_id,
               ti.origem_empresa_nome, ti.origem_empresa_cnpj,
               ti.destino_empresa_nome, ti.destino_empresa_cnpj,
               ti.competencia_origem_id, ti.competencia_origem_descricao,
               ti.competencia_destino_id, ti.competencia_destino_descricao
        FROM transferencias_empresas_itens ti
        JOIN transferencias_empresas t ON t.id=ti.transferencia_id
        WHERE ti.invoice_origem_id=? OR ti.invoice_destino_id=?
        ORDER BY t.data_transferencia DESC, t.id DESC, ti.id DESC
    """, (invoice_id, invoice_id)).fetchall()
    history = [dict(row) for row in rows]
    active_destination = next(
        (row for row in history
         if row["transferencia_status"] == "ATIVA"
         and row["invoice_destino_id"] == invoice_id),
        None,
    )
    return {
        "transferida": bool(active_destination),
        "transferencia_id": active_destination["transferencia_id"] if active_destination else None,
        "transferencia_item_id": active_destination["transferencia_item_id"] if active_destination else None,
        "transferencia_status": active_destination["transferencia_status"] if active_destination else None,
        "transferencia_data": active_destination["data_transferencia"] if active_destination else None,
        "transferencia_tipo": active_destination["tipo_transferencia"] if active_destination else None,
        "empresa_origem_transferencia": active_destination["origem_empresa_nome"] if active_destination else None,
        "empresa_origem_transferencia_cnpj": active_destination["origem_empresa_cnpj"] if active_destination else None,
        "competencia_origem_transferencia": active_destination["competencia_origem_descricao"] if active_destination else None,
        "transferencias_historico": history,
    }


def invoice_transfer_available(summary):
    """Saldo que pode ser transferido no estado calculado da Invoice."""
    status = summary.get("status")
    if status == INVOICE_STATUS_AGUARDANDO_RECEBIMENTO:
        return normalize_balance(summary.get("saldo_recebimento", 0))
    if status == INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO:
        return normalize_balance(summary.get("saldo_cambio", 0))
    return Decimal("0")


def decorate_invoice_transfer_row(conn, row):
    """Adiciona a identificação visual a linhas SQL que não passam por invoice_summary."""
    data = dict(row)
    invoice_id = data.get("invoice_id") or data.get("id")
    if not invoice_id:
        return data
    metadata = invoice_transfer_metadata(conn, invoice_id)
    data.update(metadata)
    if metadata.get("transferida"):
        original_company_name = data.get("empresa_apelido") or data.get("empresa_razao_social") or "-"
        data["empresa_nome_original"] = original_company_name
        data["empresa_apelido"] = Markup(
            '<span class="invoice-company-display invoice-company-display--transferred">'
            '<span class="invoice-transfer-icon" title="Invoice transferida; empresa de origem: '
            f'{html_escape(metadata.get("empresa_origem_transferencia") or "empresa de origem")}" '
            'aria-label="Invoice transferida">⇄</span>'
            f'<span>{html_escape(original_company_name)}</span>'
            '<span class="invoice-transfer-badge">TRANSFERIDA</span>'
            f'<a class="invoice-transfer-history" href="/invoices/transferencias#transferencia-{metadata["transferencia_id"]}">histórico</a></span>'
        )
    return data


def invoice_summary(conn, invoice_id):
    invoice = conn.execute("""
        SELECT i.*, e.razao_social AS empresa_razao_social, e.apelido AS empresa_apelido,
               e.cnpj AS empresa_cnpj, e.prioridade AS empresa_prioridade,
               cl.nome AS cliente_nome, cl.pais AS cliente_pais,
               bank_ref.nome AS banco_referenciado_nome,
               comp.descricao AS competencia_descricao, comp.data_inicial AS competencia_data_inicial,
               comp.data_final AS competencia_data_final
        FROM invoices i
        JOIN empresas e ON e.id=i.empresa_id
        LEFT JOIN clientes cl ON cl.id=i.cliente_id
        LEFT JOIN contrapartes bank_ref ON bank_ref.id=i.banco_referenciado_id
        LEFT JOIN competencias comp ON comp.id=i.competencia_id
        WHERE i.id=?
    """, (invoice_id,)).fetchone()
    if not invoice:
        return None
    lineage = invoice_lineage(conn, invoice_id)
    recebimentos = invoice_receipt_rows(conn, invoice_id)
    cambios = conn.execute("""
        SELECT v.*, c.numero_contrato, c.moeda AS contrato_moeda,
               c.banco_liquidacao, c.banco_liquidacao_id,
               c.data_fechamento, c.data_liquidacao,
               c.taxa_cambio, c.valor_reais AS contrato_valor_reais,
               c.categoria_cambio
        FROM invoice_contrato_cambio v
        JOIN contratos c ON c.id=v.contrato_id
        WHERE v.invoice_id=? ORDER BY v.id DESC
    """, (invoice_id,)).fetchall()
    operacoes_financeiras = conn.execute("""
        SELECT oi.id AS vinculo_id, oi.invoice_id, oi.moeda, oi.valor_moeda,
               oi.created_at AS vinculo_created_at,
               o.id AS operacao_financeira_id, o.numero_operacao,
               o.cliente_id, o.banco_credito_id, o.moeda AS operacao_moeda,
               o.categoria_operacao, o.data_fechamento, o.data_liquidacao,
               o.banco_liquidacao_id, o.taxa_cambio, o.valor_brl,
               o.despesas_banco_intermediario_usd,
               o.despesas_banco_intermediario_brl,
               (SELECT COALESCE(SUM(oi_total.valor_moeda), 0)
                  FROM operacoes_financeiras_invoices oi_total
                 WHERE oi_total.operacao_financeira_id=o.id) AS operacao_valor_moeda,
               o.created_at,
               bank_credito.nome AS banco_credito_nome,
               bank_liquidacao.nome AS banco_liquidacao_nome,
               bank_liquidacao.regra_conversao_brl AS regra_conversao_brl
        FROM operacoes_financeiras_invoices oi
        JOIN operacoes_financeiras o ON o.id=oi.operacao_financeira_id
        LEFT JOIN contrapartes bank_credito ON bank_credito.id=o.banco_credito_id
        LEFT JOIN contrapartes bank_liquidacao ON bank_liquidacao.id=o.banco_liquidacao_id
        WHERE oi.invoice_id=?
        ORDER BY o.data_fechamento DESC, o.id DESC, oi.id DESC
    """, (invoice_id,)).fetchall()
    operacoes_financeiras = [
        financial_operation_breakdown(row, row["operacao_valor_moeda"])
        for row in operacoes_financeiras
    ]
    fechamentos = conn.execute("""
        SELECT f.*, h.id AS fechamento_id, h.cliente_id AS fechamento_cliente_id,
               h.banco_credito_id AS fechamento_banco_credito_id,
               h.data_fechamento AS fechamento_data_fechamento,
               h.data_liquidacao AS fechamento_data_liquidacao,
               h.banco_liquidacao_id AS fechamento_banco_liquidacao_id,
               h.taxa_cambio AS fechamento_taxa_cambio,
               h.valor_brl AS fechamento_valor_brl,
               bank_credito.nome AS fechamento_banco_credito_nome,
               bank_liquidacao.nome AS fechamento_banco_liquidacao_nome,
               COALESCE(h.contrato_id, f.contrato_id) AS contrato_id_efetivo,
               c.numero_contrato, c.moeda AS contrato_moeda,
               c.banco_liquidacao, c.banco_liquidacao_id,
               c.data_liquidacao, c.taxa_cambio,
               c.valor_reais AS contrato_valor_reais, c.categoria_cambio
        FROM fechamentos_cambio f
        LEFT JOIN fechamentos h ON h.id=f.fechamento_id
        LEFT JOIN contrapartes bank_credito ON bank_credito.id=h.banco_credito_id
        LEFT JOIN contrapartes bank_liquidacao ON bank_liquidacao.id=h.banco_liquidacao_id
        LEFT JOIN contratos c ON c.id=COALESCE(h.contrato_id, f.contrato_id)
        WHERE f.invoice_id=? ORDER BY f.data_fechamento DESC, f.id DESC
    """, (invoice_id,)).fetchall()
    contratos_cambio = []
    for row in cambios:
        item = dict(row)
        item["tipo_vinculo"] = "contrato"
        item["fechamento_id"] = None
        contratos_cambio.append(item)
    for row in fechamentos:
        if not row["contrato_id_efetivo"]:
            continue
        item = dict(row)
        item.update({
            "tipo_vinculo": "fechamento",
            "contrato_id": row["contrato_id_efetivo"],
            "banco_liquidacao": (
                row["fechamento_banco_liquidacao_nome"] or row["banco_liquidacao"]
            ),
            "data_fechamento": (
                row["fechamento_data_fechamento"] or row["data_fechamento"]
            ),
            "data_liquidacao": (
                row["fechamento_data_liquidacao"] or row["data_liquidacao"]
            ),
            "taxa_cambio": (
                row["fechamento_taxa_cambio"]
                if row["fechamento_taxa_cambio"] is not None
                else row["taxa_cambio"]
            ),
            "banco_liquidacao_id": (
                row["fechamento_banco_liquidacao_id"]
                if row["fechamento_banco_liquidacao_id"] is not None
                else row["banco_liquidacao_id"]
            ),
            "valor_alocado": row["valor_moeda"],
        })
        contratos_cambio.append(item)
    due_links = conn.execute("""
        SELECT di.*, d.numero_due, d.chave_acesso, d.moeda AS due_moeda
        FROM due_invoice di JOIN dues d ON d.id=di.due_id
        WHERE di.invoice_id=? ORDER BY di.id DESC
    """, (invoice_id,)).fetchall()
    baixas = conn.execute("""
        SELECT id, invoice_id, moeda, valor_moeda, justificativa_baixa,
               data_baixa, created_at
        FROM invoice_baixas
        WHERE invoice_id=?
        ORDER BY data_baixa DESC, id DESC
    """, (invoice_id,)).fetchall()
    total_recebido = sum((decimal_value(row["valor_moeda"]) for row in recebimentos), Decimal("0"))
    total_baixado = sum((decimal_value(row["valor_moeda"]) for row in baixas), Decimal("0"))
    total_cambio_legado = sum((decimal_value(row["valor_alocado"]) for row in cambios), Decimal("0"))
    total_fechamentos = sum((decimal_value(row["valor_moeda"]) for row in fechamentos), Decimal("0"))
    total_fechamentos_vinculados = sum(
        (decimal_value(row["valor_moeda"]) for row in fechamentos if row["contrato_id_efetivo"]), Decimal("0")
    )
    total_fechamentos_pendentes = total_fechamentos - total_fechamentos_vinculados
    total_operacoes_financeiras = sum(
        (decimal_value(row["valor_moeda"]) for row in operacoes_financeiras), Decimal("0")
    )
    total_cambio = total_cambio_legado + total_fechamentos_vinculados + total_operacoes_financeiras
    valor_invoice = decimal_value(invoice["valor_moeda"])
    saldo_recebimento = invoice_receipt_balance(
        valor_invoice, total_recebido, total_baixado
    )
    saldo_cambio = normalize_balance(total_recebido - total_cambio)
    saldo_fechamentos = normalize_balance(
        total_recebido - total_cambio_legado - total_fechamentos - total_operacoes_financeiras
    )
    taxa_rows = [
        (decimal_value(row["valor_alocado"]), row["taxa_cambio"])
        for row in cambios
    ] + [
        (decimal_value(row["valor_moeda"]), row["taxa_cambio"])
        for row in fechamentos if row["contrato_id_efetivo"]
    ] + [
        (decimal_value(row["valor_moeda"]), row["taxa_cambio"])
        for row in operacoes_financeiras
    ]
    taxa_volume = sum((valor for valor, taxa in taxa_rows if taxa is not None), Decimal("0"))
    taxa_valor = sum((valor * decimal_value(taxa) for valor, taxa in taxa_rows if taxa is not None), Decimal("0"))
    conversion_rows = [
        (
            decimal_value(row["valor_alocado"]),
            row["taxa_cambio"],
            row["banco_liquidacao_id"],
        )
        for row in cambios
        if row["taxa_cambio"] is not None
    ]
    conversion_rows.extend(
        (
            decimal_value(row["valor_moeda"]),
            row["fechamento_taxa_cambio"]
            if row["fechamento_taxa_cambio"] is not None
            else row["taxa_cambio"],
            row["fechamento_banco_liquidacao_id"]
            if row["fechamento_banco_liquidacao_id"] is not None
            else row["banco_liquidacao_id"],
        )
        for row in fechamentos if row["contrato_id_efetivo"]
    )
    conversion_rows.extend(
        (
            decimal_value(row["valor_moeda"]),
            row["taxa_cambio"],
            row["banco_liquidacao_id"],
        )
        for row in operacoes_financeiras
        if row["taxa_cambio"] is not None
    )
    valor_brl_calculado = sum(
        (
            closing_brl_value(
                amount, rate, get_bank_conversion_rule(conn, bank_id)
            )
            for amount, rate, bank_id in conversion_rows
            if rate is not None
        ),
        Decimal("0"),
    )
    try:
        status = normalize_invoice_status(invoice["status"], default=INVOICE_STATUS_AGUARDANDO_RECEBIMENTO)
    except ValueError:
        status = INVOICE_STATUS_AGUARDANDO_RECEBIMENTO
    if not invoice["status_manual"]:
        status = invoice_status_from_totals(
            valor_invoice, total_recebido, total_cambio, total_fechamentos_pendentes,
            total_baixado,
        )
    elif (
        status in INVOICE_STATUS_RECEBIDOS
        and total_fechamentos_pendentes > SALDO_TOLERANCE
        and total_recebido > SALDO_TOLERANCE
    ):
        status = INVOICE_STATUS_AGUARDANDO_CONTRATO
    datas_credito = {row["data_credito"] for row in recebimentos if row["data_credito"]}
    if invoice["data_credito"]:
        datas_credito.add(invoice["data_credito"])
    data = dict(invoice)
    data.update({
        "valor_moeda": valor_invoice,
        "total_recebido": total_recebido,
        "total_baixado": total_baixado,
        "total_cambio_legado": total_cambio_legado,
        "total_cambio": total_cambio,
        "total_fechamentos": total_fechamentos,
        "total_fechamentos_vinculados": total_fechamentos_vinculados,
        "total_fechamentos_pendentes": total_fechamentos_pendentes,
        "total_operacoes_financeiras": total_operacoes_financeiras,
        "saldo_recebimento": saldo_recebimento,
        "saldo_cambio": saldo_cambio,
        "saldo_fechamentos": saldo_fechamentos,
        "taxa_cambio_media": taxa_valor / taxa_volume if taxa_volume else None,
        "valor_brl": valor_brl_calculado if any(
            row["taxa_cambio"] is not None
            for row in cambios
            + [row for row in fechamentos if row["contrato_id_efetivo"]]
            + operacoes_financeiras
        ) else None,
        "status": status,
        "recebimentos": recebimentos,
        "baixas": baixas,
        "cambios": cambios,
        "contratos_cambio": contratos_cambio,
        "fechamentos": fechamentos,
        "operacoes_financeiras": operacoes_financeiras,
        "due_links": due_links,
        "bancos_credito": sorted({row["banco_credito_nome"] for row in recebimentos if row["banco_credito_nome"]}),
        "bancos_liquidacao": sorted(
            {row["banco_liquidacao"] for row in cambios if row["banco_liquidacao"]}
            | {row["banco_liquidacao"] for row in fechamentos if row["banco_liquidacao"]}
            | {row["fechamento_banco_liquidacao_nome"] for row in fechamentos
               if row["fechamento_banco_liquidacao_nome"]}
            | {row["banco_liquidacao_nome"] for row in operacoes_financeiras
               if row["banco_liquidacao_nome"]}
        ),
        "contratos_numeros": sorted(
            {row["numero_contrato"] for row in cambios if row["numero_contrato"]}
            | {row["numero_contrato"] for row in fechamentos if row["numero_contrato"]}
        ),
        "datas_credito": sorted(datas_credito),
        "datas_fechamento": sorted(
            {row["data_fechamento"] for row in cambios if row["data_fechamento"]}
            | {row["data_fechamento"] for row in fechamentos if row["data_fechamento"]}
            | {row["fechamento_data_fechamento"] for row in fechamentos
               if row["fechamento_data_fechamento"]}
            | {row["data_fechamento"] for row in operacoes_financeiras
               if row["data_fechamento"]}
        ),
        "datas_liquidacao": sorted(
            {row["data_liquidacao"] for row in cambios if row["data_liquidacao"]}
            | {row["data_liquidacao"] for row in fechamentos if row["data_liquidacao"]}
            | {row["fechamento_data_liquidacao"] for row in fechamentos
               if row["fechamento_data_liquidacao"]}
            | {row["data_liquidacao"] for row in operacoes_financeiras
               if row["data_liquidacao"]}
        ),
        "fechamentos_ids": sorted({row["fechamento_id"] for row in fechamentos if row["fechamento_id"]}),
        "operacoes_financeiras_ids": sorted({row["operacao_financeira_id"] for row in operacoes_financeiras}),
        "linhagem": lineage,
        "invoice_parcela": lineage.get("numero_parcela"),
        "invoice_numero_base": lineage.get("numero_base"),
        "invoice_raiz_id": lineage.get("invoice_raiz_id"),
        "invoice_anterior_id": lineage.get("invoice_anterior_id"),
        "invoice_parcelas": lineage.get("parcelas", []),
    })
    data.update(invoice_transfer_metadata(conn, invoice_id))
    if data.get("transferida"):
        original_company_name = data.get("empresa_apelido") or data.get("empresa_razao_social") or "-"
        origin_name = data.get("empresa_origem_transferencia") or "empresa de origem"
        data["empresa_nome_original"] = original_company_name
        data["empresa_apelido"] = Markup(
            '<span class="invoice-company-display invoice-company-display--transferred">'
            '<span class="invoice-transfer-icon" title="Invoice transferida; empresa de origem: '
            f'{html_escape(origin_name)}" aria-label="Invoice transferida">⇄</span>'
            f'<span>{html_escape(original_company_name)}</span>'
            '<span class="invoice-transfer-badge" title="Invoice transferida">TRANSFERIDA</span>'
            f'<a class="invoice-transfer-history" href="/invoices/transferencias#transferencia-{data["transferencia_id"]}" '
            'title="Ver histórico da transferência">histórico</a></span>'
        )
    return data

def refresh_invoice_status(conn, invoice_id, force=False):
    summary = invoice_summary(conn, invoice_id)
    if not summary:
        return None
    current = conn.execute("SELECT status, status_manual, data_credito FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    if current and (force or not current["status_manual"]):
        status = summary["status"]
        if force:
            status = invoice_status_from_totals(
                summary["valor_moeda"], summary["total_recebido"],
                summary["total_cambio"], summary["total_fechamentos_pendentes"],
                summary["total_baixado"],
            )
        data_credito = None
        if status in INVOICE_STATUS_RECEBIDOS | {INVOICE_STATUS_LIQUIDADA}:
            receipt_dates = [
                row["data_credito"] for row in invoice_receipt_rows(conn, invoice_id)
                if row["data_credito"]
            ]
            data_credito = min(receipt_dates) if receipt_dates else None
        status_manual = 0 if force else current["status_manual"]
        if (current["status"] != status or current["data_credito"] != data_credito
                or current["status_manual"] != status_manual):
            conn.execute("UPDATE invoices SET status=?, status_manual=?, data_credito=? WHERE id=?",
                         (status, status_manual, data_credito, invoice_id))
    return status if current and force else summary["status"]


def _transferencia_company(conn, empresa_id):
    empresa = conn.execute(
        "SELECT id, razao_social, apelido, cnpj FROM empresas WHERE id=?",
        (empresa_id,),
    ).fetchone()
    if not empresa:
        raise ValueError("A empresa selecionada não foi encontrada.")
    return empresa


def _transferencia_competencia(conn, competencia_id, empresa_id):
    try:
        competencia_id = int(competencia_id)
    except (TypeError, ValueError):
        competencia_id = None
    competencia = conn.execute("""
        SELECT c.*, e.razao_social AS empresa_razao_social
        FROM competencias c JOIN empresas e ON e.id=c.empresa_id
        WHERE c.id=? AND c.empresa_id=?
    """, (competencia_id, empresa_id)).fetchone() if competencia_id else None
    if not competencia:
        raise ValueError("A Competência de destino deve pertencer à empresa de destino.")
    return competencia


def _transferencia_eligible_summary(conn, invoice_id):
    summary = invoice_summary(conn, invoice_id)
    if not summary:
        raise ValueError("Invoice não encontrada.")
    # Revalida o status calculado dentro do mesmo lock da gravação.
    refresh_invoice_status(conn, invoice_id)
    summary = invoice_summary(conn, invoice_id)
    available = invoice_transfer_available(summary)
    if summary["status"] not in {
        INVOICE_STATUS_AGUARDANDO_RECEBIMENTO,
        INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO,
    }:
        raise ValueError(
            f"A Invoice {summary['numero_invoice']} está com status "
            f"{INVOICE_STATUS_LABELS.get(summary['status'], summary['status'])} "
            "e não pode ser transferida."
        )
    if available <= SALDO_TOLERANCE:
        raise ValueError(f"A Invoice {summary['numero_invoice']} não possui saldo disponível para transferência.")
    return summary, available


def _transferencia_move_receipts_back(conn, source_id, destination_id):
    allocations = conn.execute("""
        SELECT recebimento_id, valor_moeda
        FROM invoice_recebimento_alocacoes
        WHERE invoice_id=?
    """, (destination_id,)).fetchall()
    for allocation in allocations:
        existing = conn.execute("""
            SELECT id, valor_moeda FROM invoice_recebimento_alocacoes
            WHERE invoice_id=? AND recebimento_id=?
        """, (source_id, allocation["recebimento_id"])).fetchone()
        if existing:
            conn.execute(
                "UPDATE invoice_recebimento_alocacoes SET valor_moeda=? WHERE id=?",
                (float(decimal_value(existing["valor_moeda"]) + decimal_value(allocation["valor_moeda"])), existing["id"]),
            )
        else:
            conn.execute("""
                INSERT INTO invoice_recebimento_alocacoes(invoice_id, recebimento_id, valor_moeda)
                VALUES (?,?,?)
            """, (source_id, allocation["recebimento_id"], allocation["valor_moeda"]))
    conn.execute("DELETE FROM invoice_recebimento_alocacoes WHERE invoice_id=?", (destination_id,))
    conn.execute(
        "UPDATE recebimentos_invoice SET invoice_id=? WHERE invoice_id=?",
        (source_id, destination_id),
    )


def _transferencia_active_rows_for_invoice(conn, invoice_id):
    return conn.execute("""
        SELECT t.id AS transferencia_id, t.status, ti.*
        FROM transferencias_empresas_itens ti
        JOIN transferencias_empresas t ON t.id=ti.transferencia_id
        WHERE t.status='ATIVA' AND (ti.invoice_origem_id=? OR ti.invoice_destino_id=?)
        ORDER BY t.id DESC, ti.id DESC
    """, (invoice_id, invoice_id)).fetchall()


def registrar_transferencia_empresa(conn, form):
    """Registra um lote com uma única origem e destino sob BEGIN IMMEDIATE."""
    started_transaction = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_transaction = True
        selected_ids = []
        for raw_id in form.getlist("selected_ids"):
            try:
                invoice_id = int(raw_id)
            except (TypeError, ValueError):
                raise ValueError("A seleção contém uma Invoice inválida.")
            if invoice_id not in selected_ids:
                selected_ids.append(invoice_id)
        if not selected_ids:
            raise ValueError("Selecione ao menos uma Invoice para transferir.")
        try:
            destination_id = int(form.get("empresa_destino_id"))
        except (TypeError, ValueError):
            raise ValueError("Selecione uma empresa de destino.")
        destination = _transferencia_company(conn, destination_id)
        transfer_date = parse_date(form.get("data_transferencia")) or date.today().isoformat()
        observation = (form.get("observacao") or "").strip() or None
        prepared = []
        source_company_id = None
        for invoice_id in selected_ids:
            summary, available = _transferencia_eligible_summary(conn, invoice_id)
            if source_company_id is None:
                source_company_id = summary["empresa_id"]
            elif source_company_id != summary["empresa_id"]:
                raise ValueError("Um lote deve ter uma única empresa de origem.")
            if destination_id == summary["empresa_id"]:
                raise ValueError("A empresa de destino deve ser diferente da empresa de origem.")
            raw_amount = form.get(f"valor_transferencia_{invoice_id}")
            amount = parse_decimal_number(raw_amount)
            if not amount.is_finite() or amount <= SALDO_TOLERANCE:
                raise ValueError(f"Informe um valor positivo para a Invoice {summary['numero_invoice']}.")
            if amount > available + SALDO_TOLERANCE:
                raise ValueError(
                    f"O valor da Invoice {summary['numero_invoice']} excede o saldo disponível "
                    f"({available} {summary['moeda']})."
                )
            competence = _transferencia_competencia(
                conn, form.get(f"competencia_destino_{invoice_id}"), destination_id
            )
            conflict = conn.execute("""
                SELECT id FROM invoices
                WHERE empresa_id=? AND numero_invoice=? AND tipo_documento=? AND id<>?
                LIMIT 1
            """, (destination_id, summary["numero_invoice"], summary["tipo_documento"], summary["id"])).fetchone()
            if conflict:
                raise ValueError(
                    f"Conflito: já existe a Invoice {summary['numero_invoice']} "
                    f"({invoice_type_label(summary['tipo_documento'])}) na empresa de destino."
                )
            nominal = decimal_value(summary["valor_moeda"])
            is_total = abs(amount - nominal) <= SALDO_TOLERANCE
            if is_total and amount > available + SALDO_TOLERANCE:
                raise ValueError(
                    f"A transferência integral da Invoice {summary['numero_invoice']} "
                    "não está disponível porque há valores já consumidos."
                )
            if not is_total and nominal - amount <= SALDO_TOLERANCE:
                raise ValueError("Uma transferência parcial deve preservar saldo positivo na Invoice de origem.")
            prepared.append((summary, available, amount, competence, is_total))

        origin = _transferencia_company(conn, source_company_id)
        cursor = conn.execute("""
            INSERT INTO transferencias_empresas
                (data_transferencia, empresa_origem_id, empresa_destino_id, status, observacao)
            VALUES (?,?,?,?,?)
        """, (transfer_date, source_company_id, destination_id, "ATIVA", observation))
        transfer_id = cursor.lastrowid
        for summary, available, amount, competence, is_total in prepared:
            source_value_before = decimal_value(summary["valor_moeda"])
            if is_total:
                destination_invoice_id = summary["id"]
                conn.execute(
                    "UPDATE invoices SET empresa_id=?, competencia_id=? WHERE id=?",
                    (destination_id, competence["id"], summary["id"]),
                )
            else:
                source_value_after = normalize_balance(source_value_before - amount)
                conn.execute(
                    "UPDATE invoices SET valor_moeda=? WHERE id=?",
                    (float(source_value_after), summary["id"]),
                )
                child = conn.execute("""
                    INSERT INTO invoices
                        (empresa_id, numero_invoice, tipo_documento, competencia_id, cliente_id,
                         banco_referenciado_id, data_emissao, data_credito, moeda, valor_moeda,
                         status, status_manual, desdobramento_habilitado, observacao,
                         contrato_comercial, contrato_comercial_id)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (
                    destination_id, summary["numero_invoice"], summary["tipo_documento"],
                    competence["id"], summary["cliente_id"], summary["banco_referenciado_id"],
                    summary["data_emissao"], summary["data_credito"], summary["moeda"], float(amount),
                    INVOICE_STATUS_AGUARDANDO_RECEBIMENTO, 0, 1, summary["observacao"],
                    summary["contrato_comercial"], summary.get("contrato_comercial_id"),
                ))
                destination_invoice_id = child.lastrowid
                if invoice_receipt_rows(conn, summary["id"]):
                    allocate_invoice_receipts_for_split(
                        conn, summary["id"], destination_invoice_id, source_value_after
                    )
            source_competence = conn.execute(
                "SELECT descricao FROM competencias WHERE id=?", (summary["competencia_id"],)
            ).fetchone()
            conn.execute("""
                INSERT INTO transferencias_empresas_itens
                    (transferencia_id, invoice_origem_id, invoice_destino_id,
                     origem_empresa_id, destino_empresa_id, competencia_origem_id,
                     competencia_destino_id, numero_invoice, tipo_documento, moeda,
                     valor_moeda, tipo_transferencia, valor_invoice_origem_antes,
                     valor_invoice_destino, origem_empresa_nome, origem_empresa_cnpj,
                     destino_empresa_nome, destino_empresa_cnpj,
                     competencia_origem_descricao, competencia_destino_descricao)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                transfer_id, summary["id"], destination_invoice_id, source_company_id,
                destination_id, summary["competencia_id"], competence["id"],
                summary["numero_invoice"], summary["tipo_documento"], summary["moeda"],
                float(amount), "TOTAL" if is_total else "PARCIAL", float(source_value_before),
                float(amount if not is_total else source_value_before),
                origin["apelido"] or origin["razao_social"], origin["cnpj"],
                destination["apelido"] or destination["razao_social"], destination["cnpj"],
                source_competence["descricao"] if source_competence else None,
                competence["descricao"],
            ))
            refresh_invoice_status(conn, summary["id"], force=True)
            if destination_invoice_id != summary["id"]:
                refresh_invoice_status(conn, destination_invoice_id, force=True)
        safra_auditoria(
            conn, "TRANSFERENCIA_EMPRESAS", transfer_id, "CRIADA",
            novos={
                "data_transferencia": transfer_date,
                "empresa_origem_id": source_company_id,
                "empresa_destino_id": destination_id,
                "itens": [
                    {"invoice_id": item[0]["id"], "valor_moeda": str(item[2]),
                     "tipo": "TOTAL" if item[4] else "PARCIAL"}
                    for item in prepared
                ],
            },
        )
        if started_transaction:
            conn.commit()
        return transfer_id
    except Exception:
        if started_transaction:
            conn.rollback()
        raise


def transferencia_estorno_blockers(conn, transfer_id):
    transfer = conn.execute(
        "SELECT * FROM transferencias_empresas WHERE id=?", (transfer_id,)
    ).fetchone()
    if not transfer:
        return ["Transferência não encontrada."]
    if transfer["status"] != "ATIVA":
        return ["A transferência já está estornada."]
    blockers = []
    items = conn.execute(
        "SELECT * FROM transferencias_empresas_itens WHERE transferencia_id=? ORDER BY id",
        (transfer_id,),
    ).fetchall()
    for item in items:
        destination_id = item["invoice_destino_id"]
        if not destination_id:
            blockers.append(f"A Invoice {item['numero_invoice']} da transferência não está mais disponível.")
            continue
        later = conn.execute("""
            SELECT t.id, ti.numero_invoice
            FROM transferencias_empresas_itens ti
            JOIN transferencias_empresas t ON t.id=ti.transferencia_id
            WHERE t.status='ATIVA' AND t.id<>? AND ti.invoice_origem_id=?
            ORDER BY t.id DESC LIMIT 1
        """, (transfer_id, destination_id)).fetchone()
        if later:
            blockers.append(
                f"A Invoice {item['numero_invoice']} possui transferência posterior ativa "
                f"(#{later['id']}); estorne primeiro essa transferência."
            )
        liquidation = conn.execute("""
            SELECT o.numero_operacao
            FROM operacoes_financeiras_invoices oi
            JOIN operacoes_financeiras o ON o.id=oi.operacao_financeira_id
            WHERE oi.invoice_id=? AND (
                o.data_liquidacao IS NOT NULL
                OR EXISTS (
                    SELECT 1 FROM operacoes_financeiras_liquidacoes l
                    WHERE l.operacao_financeira_id=o.id
                )
            )
            LIMIT 1
        """, (destination_id,)).fetchone()
        if liquidation:
            blockers.append(
                f"há liquidação financeira vinculada à Invoice {item['numero_invoice']} "
                f"(operação {liquidation['numero_operacao'] or 'sem número'})."
            )
        direct_contract = conn.execute("""
            SELECT c.numero_contrato FROM invoice_contrato_cambio ic
            LEFT JOIN contratos c ON c.id=ic.contrato_id
            WHERE ic.invoice_id=? LIMIT 1
        """, (destination_id,)).fetchone()
        closing_contract = conn.execute("""
            SELECT c.numero_contrato
            FROM fechamentos_cambio f
            LEFT JOIN fechamentos h ON h.id=f.fechamento_id
            LEFT JOIN contratos c ON c.id=COALESCE(h.contrato_id, f.contrato_id)
            WHERE f.invoice_id=? AND COALESCE(h.contrato_id, f.contrato_id) IS NOT NULL
            LIMIT 1
        """, (destination_id,)).fetchone()
        operation_contract = conn.execute("""
            SELECT c.numero_contrato
            FROM operacoes_financeiras_invoices oi
            JOIN operacoes_financeiras_contratos oc
              ON oc.operacao_financeira_id=oi.operacao_financeira_id
            LEFT JOIN contratos c ON c.id=oc.contrato_id
            WHERE oi.invoice_id=? LIMIT 1
        """, (destination_id,)).fetchone()
        contract = direct_contract or closing_contract or operation_contract
        if contract:
            blockers.append(
                f"há Contrato de Câmbio vinculado à Invoice {item['numero_invoice']} "
                f"({contract['numero_contrato'] or 'sem número'})."
            )
    return list(dict.fromkeys(blockers))


def _transferencia_move_invoice_links_back(conn, source_id, destination_id):
    _transferencia_move_receipts_back(conn, source_id, destination_id)
    for table, keys in (
        ("invoice_baixas", ("moeda", "justificativa_baixa", "data_baixa")),
        ("fechamentos_cambio", ("fechamento_id", "contrato_id", "moeda", "data_fechamento")),
        ("operacoes_financeiras_invoices", ("operacao_financeira_id", "moeda")),
        ("due_invoice", ("due_id",)),
    ):
        value_column = "valor_vinculado" if table == "due_invoice" else "valor_moeda"
        rows = conn.execute(f"SELECT * FROM {table} WHERE invoice_id=?", (destination_id,)).fetchall()
        for row in rows:
            where = " AND ".join(f"{key}=?" for key in keys)
            values = [row[key] for key in keys]
            existing = conn.execute(
                f"SELECT id, {value_column} FROM {table} WHERE invoice_id=? AND {where}",
                [source_id, *values],
            ).fetchone()
            if existing:
                conn.execute(
                    f"UPDATE {table} SET {value_column}=? WHERE id=?",
                    (float(decimal_value(existing[value_column]) + decimal_value(row[value_column])), existing["id"]),
                )
                conn.execute(f"DELETE FROM {table} WHERE id=?", (row["id"],))
            else:
                conn.execute(
                    f"UPDATE {table} SET invoice_id=? WHERE id=?",
                    (source_id, row["id"]),
                )


def estornar_transferencia_empresa(conn, transfer_id, motivo=None):
    started_transaction = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_transaction = True
        transfer = conn.execute(
            "SELECT * FROM transferencias_empresas WHERE id=?", (transfer_id,)
        ).fetchone()
        if not transfer:
            raise ValueError("Transferência não encontrada.")
        blockers = transferencia_estorno_blockers(conn, transfer_id)
        if blockers:
            raise ValueError("Não é possível estornar: " + " ".join(blockers))
        items = conn.execute(
            "SELECT * FROM transferencias_empresas_itens WHERE transferencia_id=? ORDER BY id DESC",
            (transfer_id,),
        ).fetchall()
        for item in items:
            source_id = item["invoice_origem_id"]
            destination_id = item["invoice_destino_id"]
            source = conn.execute("SELECT * FROM invoices WHERE id=?", (source_id,)).fetchone()
            destination = conn.execute("SELECT * FROM invoices WHERE id=?", (destination_id,)).fetchone()
            if not source or not destination:
                raise ValueError(f"A Invoice {item['numero_invoice']} não está disponível para estorno.")
            if item["tipo_transferencia"] != "TOTAL" and source["empresa_id"] != item["origem_empresa_id"]:
                raise ValueError("A empresa de origem da Invoice divergiu do histórico da transferência.")
            if destination["empresa_id"] != item["destino_empresa_id"]:
                raise ValueError("A empresa atual da Invoice divergiu do histórico da transferência.")
            if item["tipo_transferencia"] == "TOTAL":
                conn.execute(
                    "UPDATE invoices SET empresa_id=?, competencia_id=? WHERE id=?",
                    (item["origem_empresa_id"], item["competencia_origem_id"], destination_id),
                )
            else:
                _transferencia_move_invoice_links_back(conn, source_id, destination_id)
                conn.execute(
                    "UPDATE invoices SET valor_moeda=? WHERE id=?",
                    (float(decimal_value(source["valor_moeda"]) + decimal_value(destination["valor_moeda"])), source_id),
                )
                conn.execute(
                    "DELETE FROM invoices WHERE id=?", (destination_id,)
                )
            refresh_invoice_status(conn, source_id, force=True)
            if item["tipo_transferencia"] == "TOTAL":
                refresh_invoice_status(conn, destination_id, force=True)
        reason = (motivo or "").strip() or None
        conn.execute("""
            UPDATE transferencias_empresas
            SET status='ESTORNADA', estornada_em=CURRENT_TIMESTAMP, motivo_estorno=?
            WHERE id=?
        """, (reason, transfer_id))
        safra_auditoria(
            conn, "TRANSFERENCIA_EMPRESAS", transfer_id, "ESTORNADA",
            anteriores={"status": "ATIVA"},
            novos={"status": "ESTORNADA", "motivo": reason},
        )
        if started_transaction:
            conn.commit()
        return transfer_id
    except Exception:
        if started_transaction:
            conn.rollback()
        raise


def refresh_invoice_status_after_closing(conn, invoice_id):
    """Recalcula o status após o fechamento ser incluído na transação atual."""
    current = conn.execute(
        "SELECT status FROM invoices WHERE id=?", (invoice_id,)
    ).fetchone()
    if not current:
        return None
    try:
        current_status = normalize_invoice_status(current["status"])
    except ValueError:
        current_status = None
    force = current_status in INVOICE_STATUS_RECEBIDOS
    return refresh_invoice_status(conn, invoice_id, force=force)


def refresh_invoice_status_after_receipt(conn, invoice_id):
    """Atualiza o status após um recebimento confirmado e com saldo quitado."""
    status = refresh_invoice_status(conn, invoice_id)
    if status != INVOICE_STATUS_AGUARDANDO_RECEBIMENTO:
        return status

    summary = invoice_summary(conn, invoice_id)
    if (
        not summary
        or summary["total_recebido"] <= SALDO_TOLERANCE
        or summary["saldo_recebimento"] > SALDO_TOLERANCE
    ):
        return status

    current = conn.execute(
        "SELECT status, data_credito FROM invoices WHERE id=?", (invoice_id,)
    ).fetchone()
    if not current or current["status"] != INVOICE_STATUS_AGUARDANDO_RECEBIMENTO:
        return status

    receipt_dates = [
        row["data_credito"] for row in invoice_receipt_rows(conn, invoice_id)
        if row["data_credito"]
    ]
    data_credito = min(receipt_dates) if receipt_dates else None
    conn.execute(
        "UPDATE invoices SET status=?, data_credito=? WHERE id=?",
        (INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO, data_credito, invoice_id),
    )
    return INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO


def invoice_report_copy_text(rows, total, variant):
    include_bank = variant == "exchange"
    lines = ["Cliente / Trading        Banco                USD" if include_bank else "Cliente / Trading        USD"]
    for row in rows:
        if include_bank:
            lines.append(f"{row['cliente']:<24} {row['banco']:<20} USD {money(row['valor'])}")
        else:
            lines.append(f"{row['cliente']:<24} USD {money(row['valor'])}")
    lines.extend([
        "------------------------------------------------------------" if include_bank else "--------------------------------",
        (f"{'TOTAL':<24} {'':<20} USD {money(total)}" if include_bank
         else f"{'TOTAL':<24} USD {money(total)}"),
    ])
    return "\n".join(lines)


def invoice_report_copy_html(rows, total, variant):
    palettes = {
        "exchange": {"header": "#dcefe1", "body": "#f4fbf5", "total": "#e8f5ea", "color": "#245c32"},
        "awaiting": {"header": "#f8dfdf", "body": "#fdf5f5", "total": "#f9e9e9", "color": "#7a3030"},
    }
    palette = palettes[variant]
    cell_style = "border:1px solid #d8e1e8;padding:8px;text-align:left;font-family:Arial,sans-serif;font-size:13px"
    header_style = f"{cell_style};background:{palette['header']};color:{palette['color']};font-weight:600"
    body_style = f"{cell_style};background:{palette['body']}"
    total_style = f"{cell_style};background:{palette['total']};color:{palette['color']};font-weight:700"
    lines = [
        '<div style="font-family:Arial,sans-serif;color:#222">',
        '<table style="border-collapse:collapse;width:100%;max-width:720px">',
        f'<thead><tr><th style="{header_style}">Cliente / Trading</th>'
        f'{f"<th style=\"{header_style}\">Banco</th>" if variant == "exchange" else ""}'
        f'<th style="{header_style}">USD</th></tr></thead>',
        '<tbody>',
    ]
    for row in rows:
        bank_cell = (
            f'<td style="{body_style}">{html_escape(str(row["banco"]))}</td>'
            if variant == "exchange" else ""
        )
        lines.append(
            f'<tr><td style="{body_style}">{html_escape(str(row["cliente"]))}</td>{bank_cell}'
            f'<td style="{body_style}">USD {money(row["valor"])}</td></tr>'
        )
    lines.extend([
        '</tbody>',
        (f'<tfoot><tr><th style="{total_style}">TOTAL</th><th style="{total_style}"></th>'
         f'<th style="{total_style}">USD {money(total)}</th></tr></tfoot>'
         if variant == "exchange" else
         f'<tfoot><tr><th style="{total_style}">TOTAL</th><th style="{total_style}">USD {money(total)}</th></tr></tfoot>'),
        '</table></div>',
    ])
    return "".join(lines)


def build_invoice_report_context():
    conn = db()
    try:
        invoice_ids = [row["id"] for row in conn.execute("SELECT id FROM invoices").fetchall()]
        for invoice_id in invoice_ids:
            refresh_invoice_status(conn, invoice_id)
        conn.commit()
        summaries = [invoice_summary(conn, invoice_id) for invoice_id in invoice_ids]
    finally:
        conn.close()

    summaries = [
        summary for summary in summaries
        if summary and str(summary.get("moeda") or "").upper() == "USD"
    ]

    def grouped_rows(status, value_key, include_bank=False):
        grouped = {}
        for summary in summaries:
            if summary["status"] != status:
                continue
            amount = decimal_value(summary[value_key])
            if amount <= SALDO_TOLERANCE:
                continue
            cliente = summary.get("cliente_nome") or "Não informado"
            if include_bank:
                entry = grouped.setdefault(cliente, {"valor": Decimal("0"), "bancos": set()})
                entry["valor"] += amount
                entry["bancos"].update(summary.get("bancos_credito") or [])
            else:
                grouped[cliente] = grouped.get(cliente, Decimal("0")) + amount
        if include_bank:
            rows = [
                {"cliente": cliente, "banco": ", ".join(sorted(entry["bancos"])) or "-", "valor": entry["valor"]}
                for cliente, entry in grouped.items()
            ]
        else:
            rows = [{"cliente": cliente, "valor": valor} for cliente, valor in grouped.items()]
        rows.sort(key=lambda row: (-row["valor"], row["cliente"].casefold()))
        total = sum((row["valor"] for row in rows), Decimal("0"))
        return rows, total

    def hierarchical_rows(status, value_key):
        grouped = {}
        for summary in summaries:
            if summary["status"] != status:
                continue
            banco = ", ".join(sorted(summary.get("bancos_credito") or [])) or "-"
            empresa = summary.get("empresa_apelido") or summary.get("empresa_razao_social") or "Não informado"
            cliente = summary.get("cliente_nome") or "Não informado"
            amount = decimal_value(summary[value_key])
            if amount <= SALDO_TOLERANCE:
                continue

            banco_group = grouped.setdefault(banco, {"banco": banco, "subtotal": Decimal("0"), "empresas": {}})
            empresa_id = summary.get("empresa_id")
            empresa_key = empresa_id if empresa_id is not None else empresa
            empresa_group = banco_group["empresas"].setdefault(
                empresa_key, {"empresa": empresa, "empresa_id": empresa_id,
                              "empresa_prioridade": summary.get("empresa_prioridade"),
                              "subtotal": Decimal("0"), "clientes": {}}
            )
            cliente_group = empresa_group["clientes"].setdefault(
                cliente, {"cliente": cliente, "subtotal": Decimal("0"), "invoices": []}
            )
            invoice = {
                "id": summary["id"],
                "numero": summary["numero_invoice"],
                "valor": amount,
            }
            cliente_group["invoices"].append(invoice)
            cliente_group["subtotal"] += amount
            empresa_group["subtotal"] += amount
            banco_group["subtotal"] += amount

        def by_subtotal(item):
            label = item.get("banco") or item.get("empresa") or item.get("cliente") or ""
            return (-item["subtotal"], label.casefold())

        result = []
        for banco_group in sorted(grouped.values(), key=by_subtotal):
            empresas = []
            for empresa_group in sorted(banco_group["empresas"].values(), key=empresa_sort_key):
                clientes = []
                for cliente_group in sorted(empresa_group["clientes"].values(), key=by_subtotal):
                    cliente_group["invoices"].sort(key=lambda item: str(item["numero"]).casefold())
                    clientes.append(cliente_group)
                empresa_group["clientes"] = clientes
                empresas.append(empresa_group)
            banco_group["empresas"] = empresas
            result.append(banco_group)
        return result

    def company_rows(detail_groups):
        grouped = {}
        for banco_group in detail_groups:
            for empresa_group in banco_group["empresas"]:
                empresa = empresa_group["empresa"]
                empresa_key = empresa_group.get("empresa_id") or empresa
                entry = grouped.setdefault(empresa_key, {
                    "empresa": empresa, "empresa_id": empresa_group.get("empresa_id"),
                    "valor": Decimal("0"),
                    "empresa_prioridade": empresa_group.get("empresa_prioridade"),
                })
                entry["valor"] += empresa_group["subtotal"]
        rows = list(grouped.values())
        rows.sort(key=empresa_sort_key)
        return [{"empresa": row["empresa"], "valor": row["valor"]} for row in rows]

    recebido_aguardando_cambio, total_recebido_aguardando_cambio = grouped_rows(
        INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO, "saldo_cambio", include_bank=True
    )
    recebido_aguardando_cambio_detalhes = hierarchical_rows(
        INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO, "saldo_cambio"
    )
    recebido_aguardando_cambio_empresas = company_rows(recebido_aguardando_cambio_detalhes)
    aguardando_recebimento, total_aguardando_recebimento = grouped_rows(
        INVOICE_STATUS_AGUARDANDO_RECEBIMENTO, "saldo_recebimento"
    )
    aguardando_recebimento_detalhes = hierarchical_rows(
        INVOICE_STATUS_AGUARDANDO_RECEBIMENTO, "saldo_recebimento"
    )
    aguardando_recebimento_empresas = company_rows(aguardando_recebimento_detalhes)
    total_recebido = sum((decimal_value(summary["total_recebido"]) for summary in summaries), Decimal("0"))
    total_cambio = sum((decimal_value(summary["total_cambio"]) for summary in summaries), Decimal("0"))

    tables = [
        {"title": "RECEBIDO AGUARDANDO CÂMBIO", "variant": "exchange", "rows": recebido_aguardando_cambio,
         "total": total_recebido_aguardando_cambio, "detail_groups": recebido_aguardando_cambio_detalhes,
         "empresa_totals": recebido_aguardando_cambio_empresas},
        {"title": "AGUARDANDO RECEBIMENTO", "variant": "awaiting", "rows": aguardando_recebimento,
         "total": total_aguardando_recebimento, "detail_groups": aguardando_recebimento_detalhes,
         "empresa_totals": aguardando_recebimento_empresas},
    ]
    for table in tables:
        table["copy_text"] = invoice_report_copy_text(table["rows"], table["total"], table["variant"])
        table["copy_html"] = invoice_report_copy_html(table["rows"], table["total"], table["variant"])

    return {
        "kpis": {
            "total_recebido": total_recebido,
            "total_cambio": total_cambio,
            "total_aguardando_recebimento": total_aguardando_recebimento,
        },
        "tables": tables,
    }

def validate_invoice_balances(summary, extra_recebido=0, extra_cambio=0,
                              replacement_recebido=None, replacement_cambio=None):
    valor = decimal_value(summary["valor_moeda"])
    baixado = decimal_value(summary.get("total_baixado", 0))
    recebido = decimal_value(summary["total_recebido"]) + decimal_value(extra_recebido)
    cambio = decimal_value(summary["total_cambio"]) + decimal_value(extra_cambio)
    if replacement_recebido is not None:
        recebido = decimal_value(replacement_recebido)
    if replacement_cambio is not None:
        cambio = decimal_value(replacement_cambio)
    cambio += decimal_value(summary.get("total_fechamentos_pendentes", 0))
    ensure_non_negative_balance(invoice_receipt_balance(valor, recebido, baixado),
                                "O recebimento não pode ultrapassar o valor da Invoice.")
    ensure_non_negative_balance(recebido - cambio,
                                "O câmbio não pode ultrapassar o total recebido da Invoice.")

def validate_invoice_closing_total(summary, total_fechamentos):
    """Valida fechamentos novos reservando também os que aguardam Contrato."""
    reservado = decimal_value(summary["total_cambio_legado"]) + decimal_value(total_fechamentos)
    ensure_non_negative_balance(
        decimal_value(summary["total_recebido"]) - reservado,
        "O fechamento não pode ultrapassar o saldo disponível dos recebimentos da Invoice.",
    )


def validate_invoice_operation_total(summary, total_operacoes):
    """Valida uma nova operação financeira contra todo o consumo da Invoice."""
    reservado = (
        decimal_value(summary["total_cambio_legado"])
        + decimal_value(summary["total_fechamentos"])
        + decimal_value(total_operacoes)
    )
    ensure_non_negative_balance(
        decimal_value(summary["total_recebido"]) - reservado,
        "A operação financeira não pode ultrapassar o saldo disponível dos recebimentos da Invoice.",
    )

def invoice_split_conflict(conn, invoice_id):
    """Retorna o motivo que impede repartir uma Invoice com vinculos antigos."""
    if conn.execute(
        "SELECT 1 FROM invoice_contrato_cambio WHERE invoice_id=? LIMIT 1",
        (invoice_id,),
    ).fetchone():
        return "alocacoes legadas de cambio"
    if conn.execute(
        "SELECT 1 FROM due_invoice WHERE invoice_id=? LIMIT 1",
        (invoice_id,),
    ).fetchone():
        return "vinculos com DU-E"
    if conn.execute(
        "SELECT 1 FROM operacoes_financeiras_invoices WHERE invoice_id=? LIMIT 1",
        (invoice_id,),
    ).fetchone():
        return "operacoes financeiras"
    return None


def allocate_invoice_receipts_for_split(conn, source_id, child_id, source_amount):
    """Reparticiona a posse contabil dos recebimentos entre duas parcelas."""
    rows = list(invoice_receipt_rows(conn, source_id))
    rows.sort(key=lambda row: (row["data_credito"] or "", row["id"]))
    conn.execute(
        "DELETE FROM invoice_recebimento_alocacoes WHERE invoice_id=?",
        (source_id,),
    )
    remaining_for_source = decimal_value(source_amount)
    for row in rows:
        available = decimal_value(row["valor_moeda"])
        source_value = min(available, max(remaining_for_source, Decimal("0")))
        child_value = available - source_value
        if source_value > SALDO_TOLERANCE:
            conn.execute("""
                INSERT INTO invoice_recebimento_alocacoes
                    (invoice_id,recebimento_id,valor_moeda)
                VALUES (?,?,?)
            """, (source_id, row["id"], float(source_value)))
        if child_value > SALDO_TOLERANCE:
            conn.execute("""
                INSERT INTO invoice_recebimento_alocacoes
                    (invoice_id,recebimento_id,valor_moeda)
                VALUES (?,?,?)
            """, (child_id, row["id"], float(child_value)))
        remaining_for_source -= source_value

    if remaining_for_source > SALDO_TOLERANCE:
        raise ValueError(
            "Não foi possível repartir integralmente os recebimentos da Invoice."
        )


def split_invoice_for_closing(conn, summary, closing_amount, allocation_label="fechamento"):
    """Cria a parcela remanescente de um fechamento parcial.

    O chamador deve manter a transacao aberta. Nenhum recebimento fisico e
    inserido, atualizado ou excluido nesta operacao.
    """
    closing_amount = decimal_value(closing_amount)
    available = decimal_value(summary["saldo_fechamentos"])
    if closing_amount >= available - SALDO_TOLERANCE:
        return None
    if not summary.get("desdobramento_habilitado"):
        raise ValueError(
            f"A Invoice {summary['numero_invoice']} é legada e não pode ser desdobrada para {allocation_label}."
        )
    if summary["saldo_recebimento"] > SALDO_TOLERANCE:
        raise ValueError(
            f"A Invoice {summary['numero_invoice']} precisa estar totalmente recebida para um {allocation_label} parcial."
        )
    if (
        decimal_value(summary["total_fechamentos"])
        + decimal_value(summary.get("total_operacoes_financeiras", 0))
        > SALDO_TOLERANCE
    ):
        raise ValueError(
            f"A Invoice {summary['numero_invoice']} já possui consumo financeiro e não pode ser desdobrada novamente."
        )
    conflict = invoice_split_conflict(conn, summary["id"])
    if conflict:
        raise ValueError(
            f"A Invoice {summary['numero_invoice']} possui {conflict} e não pode ser desdobrada."
        )

    lineage = summary["linhagem"]
    if lineage.get("invoice_raiz_id"):
        root_id = lineage["invoice_raiz_id"]
        base_number = lineage["numero_base"]
        current_part = lineage["numero_parcela"]
        next_part = lineage["proxima_parcela"]
    else:
        root_id = summary["id"]
        base_number = summary["numero_invoice"]
        current_part = 1
        next_part = 2

    current_number = f"{base_number} - {current_part}"
    if not lineage.get("invoice_raiz_id") and conn.execute("""
        SELECT 1 FROM invoices
        WHERE empresa_id=? AND numero_invoice=? AND tipo_documento=? AND id<>?
        LIMIT 1
    """, (summary["empresa_id"], current_number, summary["tipo_documento"], summary["id"])).fetchone():
        raise ValueError(
            f"Já existe a Invoice {current_number}; não foi possível renomear a parcela."
        )
    child_number = f"{base_number} - {next_part}"
    duplicate = conn.execute("""
        SELECT 1 FROM invoices
        WHERE empresa_id=? AND numero_invoice=? AND tipo_documento=?
        LIMIT 1
    """, (summary["empresa_id"], child_number, summary["tipo_documento"])).fetchone()
    if duplicate:
        raise ValueError(
            f"Já existe a Invoice {child_number}; não foi possível criar a nova parcela."
        )

    if not lineage.get("invoice_raiz_id"):
        conn.execute("""
            INSERT INTO invoice_desdobramentos
                (invoice_id,invoice_raiz_id,invoice_anterior_id,numero_base,numero_parcela)
            VALUES (?,?,?,?,?)
        """, (summary["id"], root_id, None, base_number, current_part))
        conn.execute(
            "UPDATE invoices SET numero_invoice=? WHERE id=?",
            (current_number, summary["id"]),
        )

    # A baixa manual remains attached to the source parcel. Keep its value in
    # that parcel so the split preserves the invoice total, while the child
    # continues to represent only the physically received amount left over.
    remaining = normalize_balance(available - closing_amount)
    source_value = normalize_balance(decimal_value(summary["valor_moeda"]) - remaining)
    conn.execute(
        "UPDATE invoices SET valor_moeda=? WHERE id=?",
        (float(source_value), summary["id"]),
    )
    cursor = conn.execute("""
        INSERT INTO invoices
            (empresa_id,numero_invoice,tipo_documento,competencia_id,cliente_id,
             banco_referenciado_id,data_emissao,data_credito,moeda,valor_moeda,
             status,status_manual,desdobramento_habilitado,observacao,contrato_comercial,contrato_comercial_id)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        summary["empresa_id"], child_number, summary["tipo_documento"],
        summary["competencia_id"], summary["cliente_id"],
        summary["banco_referenciado_id"], summary["data_emissao"],
        summary["data_credito"], summary["moeda"], float(remaining),
        INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO, 0, 1,
        summary["observacao"], summary["contrato_comercial"], summary.get("contrato_comercial_id"),
    ))
    child_id = cursor.lastrowid
    conn.execute("""
        INSERT INTO invoice_desdobramentos
            (invoice_id,invoice_raiz_id,invoice_anterior_id,numero_base,numero_parcela)
        VALUES (?,?,?,?,?)
    """, (child_id, root_id, summary["id"], base_number, next_part))
    allocate_invoice_receipts_for_split(
        conn, summary["id"], child_id, closing_amount
    )
    return child_id


def normalize_contract_commercial(value):
    return normalize_invoice_commercial_contract_name(value)


def resolve_invoice_commercial_contract(conn, cliente_id, raw_id):
    if raw_id in (None, ""):
        return None
    contrato_id = form_record_id(raw_id)
    if not contrato_id:
        raise ValueError("Selecione um Contrato comercial válido.")
    contrato = conn.execute("""
        SELECT id, cliente_id, nome
        FROM invoice_contratos_comerciais
        WHERE id=?
    """, (contrato_id,)).fetchone()
    if not contrato:
        raise ValueError("O Contrato comercial selecionado não foi encontrado.")
    if not cliente_id or contrato["cliente_id"] != cliente_id:
        raise ValueError("O Contrato comercial selecionado não pertence ao Cliente informado.")
    return contrato


def invoice_form_data(form, conn, current=None):
    try:
        empresa_id = int(form.get("empresa_id"))
    except (TypeError, ValueError):
        empresa_id = current["empresa_id"] if current else None
    if not empresa_id or not conn.execute("SELECT id FROM empresas WHERE id=?", (empresa_id,)).fetchone():
        raise ValueError("Selecione uma empresa cadastrada.")
    numero = (form.get("numero_invoice") or "").strip()
    if not numero:
        raise ValueError("O número da Invoice é obrigatório.")
    tipo = (form.get("tipo_documento") or "").strip().upper()
    if tipo not in INVOICE_TYPE_CODES:
        raise ValueError("Selecione um tipo de documento válido.")
    data_emissao = parse_date(form.get("data_emissao"))
    moeda = (form.get("moeda") or "USD").strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", moeda):
        raise ValueError("Informe uma moeda válida com três letras.")
    valor = parse_number(form.get("valor_moeda"))
    if decimal_value(valor) <= 0:
        raise ValueError("O valor da Invoice deve ser maior que zero.")
    competencia_id = competencia_da_operacao(
        conn, form.get("competencia_id"), empresa_id,
        data_emissao or date.today().isoformat(),
        current["competencia_id"] if current and "competencia_id" in current.keys() else None,
    )
    cliente_id = form_record_id(form.get("cliente_id"), current["cliente_id"] if current else None)
    if cliente_id and not conn.execute("SELECT id FROM clientes WHERE id=?", (cliente_id,)).fetchone():
        raise ValueError("O cliente selecionado não foi encontrado.")
    if not current and not cliente_id:
        raise ValueError("Selecione um Cliente / Contraparte para a nova Invoice.")
    if "banco_referenciado_id" in form:
        banco_referenciado = resolve_counterparty(conn, form.get("banco_referenciado_id"))
        banco_referenciado_id = banco_referenciado["id"] if banco_referenciado else None
    elif current and "banco_referenciado_id" in current.keys():
        banco_referenciado_id = current["banco_referenciado_id"]
    else:
        banco_referenciado_id = None
    contrato_id = None
    contrato_comercial = None
    contrato = resolve_invoice_commercial_contract(
        conn, cliente_id, form.get("contrato_comercial_id")
    )
    if contrato:
        contrato_id = contrato["id"]
        contrato_comercial = contrato["nome"]
    elif current and cliente_id == current["cliente_id"]:
        # Historical invoices without a master link remain editable without
        # forcing an invented contract. A selected master replaces the legacy
        # text explicitly.
        contrato_id = (
            current["contrato_comercial_id"]
            if "contrato_comercial_id" in current.keys()
            else None
        )
        contrato_comercial = (
            normalize_invoice_commercial_contract_name(form.get("contrato_comercial"))
            if "contrato_comercial" in form
            else current["contrato_comercial"]
        )
        if "contrato_comercial" in form:
            contrato_id = None
    else:
        contrato_comercial = normalize_invoice_commercial_contract_name(
            form.get("contrato_comercial")
        )
    if "status" in form:
        status = normalize_invoice_status(form.get("status"))
        status_manual = 1
    elif current:
        status = normalize_invoice_status(
            current["status"], default=INVOICE_STATUS_AGUARDANDO_RECEBIMENTO
        )
        status_manual = int(current["status_manual"]) if "status_manual" in current.keys() else 0
    else:
        status = INVOICE_STATUS_AGUARDANDO_RECEBIMENTO
        status_manual = 0
    if "data_credito" in form:
        data_credito = parse_date(form.get("data_credito"))
    elif current:
        data_credito = current["data_credito"] if "data_credito" in current.keys() else None
    else:
        data_credito = None
    if status == INVOICE_STATUS_AGUARDANDO_RECEBIMENTO:
        data_credito = None
    elif status in INVOICE_STATUS_RECEBIDOS and not data_credito:
        raise ValueError("Informe a data do crédito para alterar o status para recebido.")
    return {
        "empresa_id": empresa_id, "numero_invoice": numero, "tipo_documento": tipo,
        "competencia_id": competencia_id, "cliente_id": cliente_id, "data_emissao": data_emissao, "moeda": moeda,
        "valor_moeda": valor, "contrato_comercial": contrato_comercial,
        "contrato_comercial_id": contrato_id,
        "banco_referenciado_id": banco_referenciado_id,
        "status": status, "status_manual": status_manual, "data_credito": data_credito,
        "observacao": (form.get("observacao") or "").strip() or None,
    }

INVOICE_TYPE_CODES = set(INVOICE_STATUS_TYPES)

def distinct_display(values):
    values = [str(value) for value in values if value]
    if not values:
        return "-"
    if len(values) == 1:
        return values[0]
    return "Vários"

app.jinja_env.globals["distinct_display"] = distinct_display

def resolve_counterparty(conn, raw_id, required=False):
    if raw_id in (None, ""):
        if required:
            raise ValueError("Selecione um Banco / Contraparte cadastrado.")
        return None
    try:
        record_id = int(raw_id)
    except (TypeError, ValueError):
        raise ValueError("Selecione um Banco / Contraparte válido.")
    row = conn.execute(
        "SELECT id, nome, regra_conversao_brl FROM contrapartes WHERE id=?",
        (record_id,),
    ).fetchone()
    if not row:
        raise ValueError("O Banco / Contraparte selecionado não foi encontrado.")
    return row


def prepare_invoice_receipt(conn, invoice_id, amount, banco_credito_id,
                            data_credito, require_bank=False):
    """Valida e prepara um recebimento usando as regras do fluxo individual."""
    summary = invoice_summary(conn, invoice_id)
    if not summary:
        raise ValueError("Invoice não encontrada.")

    amount = decimal_value(amount)
    if amount <= 0:
        raise ValueError("O valor do recebimento deve ser maior que zero.")
    validate_invoice_balances(summary, extra_recebido=amount)

    central_header = conn.execute("""
        SELECT h.banco_credito_id
        FROM fechamentos_cambio f
        JOIN fechamentos h ON h.id=f.fechamento_id
        WHERE f.invoice_id=? LIMIT 1
    """, (invoice_id,)).fetchone()
    bank = resolve_counterparty(
        conn, banco_credito_id, required=require_bank or bool(central_header)
    )
    if central_header and (not bank or bank["id"] != central_header["banco_credito_id"]):
        raise ValueError("O Banco de Crédito deve permanecer igual ao do Fechamento centralizado.")

    parsed_date = parse_date(data_credito) or date.today().isoformat()
    if not parsed_date:
        raise ValueError("A data de crédito é obrigatória.")
    return {
        "summary": summary,
        "amount": amount,
        "bank": bank,
        "data_credito": parsed_date,
    }


def insert_invoice_receipt(conn, receipt, documento=None, observacao=None):
    summary = receipt["summary"]
    bank = receipt["bank"]
    conn.execute("""
        INSERT INTO recebimentos_invoice
            (invoice_id,banco_credito_id,data_credito,moeda,valor_moeda,documento,observacao)
        VALUES (?,?,?,?,?,?,?)
    """, (
        summary["id"], bank["id"] if bank else None, receipt["data_credito"],
        summary["moeda"], float(receipt["amount"]),
        (documento or "").strip() or None,
        (observacao or "").strip() or None,
    ))


def contract_metadata_from_form(form, conn):
    bank = resolve_counterparty(conn, form.get("banco_liquidacao_id"))
    numero_contrato = (form.get("numero_contrato_cambio") or form.get("numero_contrato") or "").strip()
    return {
        "numero_contrato": numero_contrato,
        "banco_liquidacao_id": bank["id"] if bank else None,
        "banco_liquidacao": bank["nome"] if bank else None,
        "data_fechamento": parse_date(form.get("data_fechamento")) or date.today().isoformat(),
        "data_liquidacao": parse_date(form.get("data_liquidacao")),
        "taxa_cambio": optional_number(form.get("taxa_cambio")),
        "observacao": (form.get("contrato_observacao") or "").strip() or None,
    }

def contract_for_invoice(conn, invoice, metadata):
    contrato_id = form_record_id(metadata.get("contrato_id"))
    if contrato_id:
        contrato = conn.execute("SELECT * FROM contratos WHERE id=?", (contrato_id,)).fetchone()
        if not contrato:
            raise ValueError("O Contrato Câmbio selecionado não foi encontrado.")
    else:
        numero = metadata.get("numero_contrato")
        if not numero:
            raise ValueError("Informe um Contrato Câmbio existente ou o número de um novo Contrato Câmbio.")
        contrato = conn.execute("SELECT * FROM contratos WHERE numero_contrato=?", (numero,)).fetchone()
        if not contrato:
            conn.execute("""
                INSERT INTO contratos
                    (numero_contrato,banco_liquidacao_id,banco_liquidacao,data_fechamento,
                     data_liquidacao,moeda,taxa_cambio,observacao,status,data_contrato)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (numero, metadata.get("banco_liquidacao_id"), metadata.get("banco_liquidacao"),
                  metadata.get("data_fechamento"), metadata.get("data_liquidacao"), invoice["moeda"],
                  metadata.get("taxa_cambio"), metadata.get("observacao"), STATUS_PENDENTE,
                  metadata.get("data_fechamento")))
            contrato = conn.execute("SELECT * FROM contratos WHERE id=last_insert_rowid()").fetchone()
    has_allocations = conn.execute(
        """SELECT 1 FROM invoice_contrato_cambio WHERE contrato_id=?
           UNION ALL
           SELECT 1 FROM fechamentos_cambio WHERE contrato_id=? LIMIT 1""",
        (contrato["id"], contrato["id"]),
    ).fetchone()
    if conn.execute("SELECT 1 FROM fechamentos WHERE contrato_id=?", (contrato["id"],)).fetchone():
        raise ValueError("Este Contrato Câmbio já está associado a um fechamento centralizado.")
    if contrato["moeda"] and contrato["moeda"] != invoice["moeda"] and has_allocations:
        raise ValueError("A moeda do Contrato Câmbio deve ser igual à moeda da Invoice.")
    if not has_allocations and contrato["moeda"] != invoice["moeda"]:
        conn.execute("UPDATE contratos SET moeda=? WHERE id=?", (invoice["moeda"], contrato["id"]))
    updates = {}
    for key in ("banco_liquidacao_id", "banco_liquidacao", "data_fechamento", "data_liquidacao", "taxa_cambio", "observacao"):
        if metadata.get(key) not in (None, "") and not contrato[key]:
            updates[key] = metadata[key]
    if updates:
        updates["data_contrato"] = updates.get("data_fechamento", contrato["data_contrato"])
        assignments = ",".join(f"{key}=?" for key in updates)
        conn.execute(f"UPDATE contratos SET {assignments} WHERE id=?",
                     tuple(updates.values()) + (contrato["id"],))
    return contrato["id"]

def sync_contract_cache(conn, contrato_id, recalculate_brl=False):
    contrato = conn.execute("SELECT * FROM contratos WHERE id=?", (contrato_id,)).fetchone()
    if not contrato:
        return None
    total = conn.execute("""
        SELECT COALESCE(SUM(x.valor),0) AS total,
               MIN(x.moeda) AS moeda, MIN(x.empresa_id) AS empresa_id,
               MIN(x.cliente_id) AS cliente_id, MIN(x.cnpj) AS cnpj,
               MIN(x.cliente) AS cliente, MIN(x.data_emissao) AS data_emissao
        FROM (
            SELECT v.invoice_id, v.valor_alocado AS valor, i.moeda, i.empresa_id,
                   i.cliente_id, e.cnpj, cl.nome AS cliente, i.data_emissao
            FROM invoice_contrato_cambio v
            JOIN invoices i ON i.id=v.invoice_id
            LEFT JOIN empresas e ON e.id=i.empresa_id
            LEFT JOIN clientes cl ON cl.id=i.cliente_id
            WHERE v.contrato_id=?
            UNION ALL
            SELECT f.invoice_id, f.valor_moeda AS valor, i.moeda, i.empresa_id,
                   i.cliente_id, e.cnpj, cl.nome AS cliente, i.data_emissao
            FROM fechamentos_cambio f
            JOIN invoices i ON i.id=f.invoice_id
            LEFT JOIN empresas e ON e.id=i.empresa_id
            LEFT JOIN clientes cl ON cl.id=i.cliente_id
            WHERE f.contrato_id=? AND f.fechamento_id IS NULL
            UNION ALL
            SELECT f.invoice_id, f.valor_moeda AS valor, h.moeda, i.empresa_id,
                   h.cliente_id, e.cnpj, cl.nome AS cliente, i.data_emissao
            FROM fechamentos_cambio f
            JOIN fechamentos h ON h.id=f.fechamento_id AND h.contrato_id=?
            JOIN invoices i ON i.id=f.invoice_id
            LEFT JOIN empresas e ON e.id=i.empresa_id
            LEFT JOIN clientes cl ON cl.id=h.cliente_id
        ) x
    """, (contrato_id, contrato_id, contrato_id)).fetchone()
    linked_invoice_ids = [row[0] for row in conn.execute("""
        SELECT invoice_id FROM invoice_contrato_cambio WHERE contrato_id=?
        UNION
        SELECT invoice_id FROM fechamentos_cambio
        WHERE contrato_id=? AND fechamento_id IS NULL
        UNION
        SELECT f.invoice_id
        FROM fechamentos_cambio f
        JOIN fechamentos h ON h.id=f.fechamento_id AND h.contrato_id=?
    """, (contrato_id, contrato_id, contrato_id)).fetchall()]
    bank_names = set()
    for linked_invoice_id in linked_invoice_ids:
        bank_names.update(
            row["banco_credito_nome"] for row in invoice_receipt_rows(conn, linked_invoice_id)
            if row["banco_credito_nome"]
        )
    banks = [{"nome": name} for name in sorted(bank_names)]
    total_value = decimal_value(total["total"])
    central_header = conn.execute(
        "SELECT valor_brl, categoria_cambio FROM fechamentos WHERE contrato_id=?",
        (contrato_id,),
    ).fetchone()
    if central_header and central_header["valor_brl"] is not None:
        valor_reais = decimal_value(central_header["valor_brl"])
    else:
        same_financial_inputs = (
            not recalculate_brl
            and contrato["valor_reais"] is not None
            and decimal_value(contrato["valor_moeda"]) == total_value
            and contrato["taxa_cambio"] is not None
        )
        if same_financial_inputs:
            valor_reais = decimal_value(contrato["valor_reais"])
        else:
            valor_reais = (
                closing_brl_value(
                    total_value,
                    contrato["taxa_cambio"],
                    get_bank_conversion_rule(conn, contrato["banco_liquidacao_id"]),
                )
                if contrato["taxa_cambio"] is not None else None
            )
    due_linked = decimal_value(conn.execute("""
        SELECT COALESCE(SUM(valor),0) FROM due_movimentacoes
        WHERE contrato_id=? AND tipo='VINCULACAO'
    """, (contrato_id,)).fetchone()[0])
    categoria = normalize_cambio_category(contrato["categoria_cambio"], required=False)
    if (not contrato["categoria_cambio"] or not str(contrato["categoria_cambio"]).strip()) and central_header:
        categoria = normalize_cambio_category(central_header["categoria_cambio"], required=False)
    financeiro = categoria == CATEGORIA_CAMBIO_FINANCEIRO
    saldo = Decimal("0") if financeiro else contract_balance(total_value, due_linked)
    status = (
        STATUS_CONCLUIDO
        if contrato["saldo_zerado_manual"] or financeiro
        else status_from_balance(saldo, due_linked)
    )
    conn.execute("""
        UPDATE contratos SET valor_moeda=?, valor_reais=?, moeda=COALESCE(?,moeda),
            cnpj=?, cliente=?, cliente_id=?, banco=?, banco_credito=?,
            data_contrato=COALESCE(data_contrato,data_fechamento), categoria_cambio=?, status=?
        WHERE id=?
    """, (float(total_value), float(valor_reais) if valor_reais is not None else None,
          total["moeda"] or contrato["moeda"], total["cnpj"], total["cliente"], total["cliente_id"],
          contrato["banco_liquidacao"], ", ".join(row["nome"] for row in banks) or None,
          categoria, status, contrato_id))
    return conn.execute("SELECT * FROM contratos WHERE id=?", (contrato_id,)).fetchone()

def sync_contracts_for_invoice(conn, invoice_id):
    contract_ids = [row[0] for row in conn.execute(
        """SELECT contrato_id FROM invoice_contrato_cambio WHERE invoice_id=?
           UNION
           SELECT contrato_id FROM fechamentos_cambio
           WHERE invoice_id=? AND contrato_id IS NOT NULL AND fechamento_id IS NULL
           UNION
           SELECT h.contrato_id FROM fechamentos_cambio f
           JOIN fechamentos h ON h.id=f.fechamento_id
           WHERE f.invoice_id=? AND h.contrato_id IS NOT NULL""",
        (invoice_id, invoice_id, invoice_id),
    ).fetchall()]
    for contract_id in contract_ids:
        sync_contract_cache(conn, contract_id)

def invoice_contracts_for_currency(conn, invoice):
    return conn.execute(f"""
        SELECT c.*, {contract_total_sql("c")} AS valor_moeda_calculado
        FROM contratos c
        LEFT JOIN invoice_contrato_cambio v ON v.contrato_id=c.id
        WHERE c.moeda=? OR NOT EXISTS (
            SELECT 1 FROM invoice_contrato_cambio x WHERE x.contrato_id=c.id
            UNION ALL
            SELECT 1 FROM fechamentos_cambio y
            WHERE y.contrato_id=c.id AND y.fechamento_id IS NULL
            UNION ALL
            SELECT 1 FROM fechamentos z WHERE z.contrato_id=c.id
        )
        GROUP BY c.id ORDER BY c.numero_contrato
    """, (invoice["moeda"],)).fetchall()

def invoice_detail_data(conn, invoice_id):
    summary = invoice_summary(conn, invoice_id)
    if not summary:
        return None
    empresas = conn.execute("SELECT id, razao_social, apelido, cnpj, prioridade FROM empresas ORDER BY " + empresa_order_sql()).fetchall()
    clientes = clientes_for_form(conn)
    contrapartes = contrapartes_for_form(conn)
    dues = conn.execute("""
        SELECT d.id, d.numero_due, d.chave_acesso, d.moeda, d.valor_original
        FROM dues d ORDER BY d.numero_due
    """).fetchall()
    contratos = invoice_contracts_for_currency(conn, summary)
    return summary, empresas, clientes, contrapartes, dues, contratos

def automatic_invoice_split_plan(conn, invoice_id):
    """Descreve se uma parcela pode ser recomposta e excluída com segurança.

    As alocações de recebimentos só são consideradas automáticas quando a
    parcela pertence a uma linhagem válida e cada recebimento alocado foi
    registrado fisicamente na Invoice raiz. Nenhum recebimento físico é
    alterado nesta etapa.
    """
    split = conn.execute("""
        SELECT d.*, i.valor_moeda, i.empresa_id, i.tipo_documento
        FROM invoice_desdobramentos d
        JOIN invoices i ON i.id=d.invoice_id
        WHERE d.invoice_id=?
    """, (invoice_id,)).fetchone()
    if not split or not split["invoice_anterior_id"]:
        return None

    parent = conn.execute("""
        SELECT i.id, i.valor_moeda, i.empresa_id, i.tipo_documento
        FROM invoices i
        JOIN invoice_desdobramentos d ON d.invoice_id=i.id
        WHERE i.id=? AND d.invoice_raiz_id=?
    """, (split["invoice_anterior_id"], split["invoice_raiz_id"])).fetchone()

    blockers = []
    if not parent:
        blockers.append("desdobramento sem parcela anterior identificável")

    descendants = conn.execute(
        "SELECT 1 FROM invoice_desdobramentos WHERE invoice_anterior_id=? LIMIT 1",
        (invoice_id,),
    ).fetchone()
    if descendants:
        blockers.append("possui parcela(s) dependente(s); exclua a última parcela primeiro")

    lineage_rows = conn.execute("""
        SELECT invoice_id
        FROM invoice_desdobramentos
        WHERE invoice_raiz_id=?
        ORDER BY numero_parcela
    """, (split["invoice_raiz_id"],)).fetchall()
    lineage_ids = [row["invoice_id"] for row in lineage_rows]
    if split["invoice_raiz_id"] not in lineage_ids:
        blockers.append("linhagem de desdobramento incompleta")

    other_lineage_ids = [item for item in lineage_ids if item != invoice_id]
    if other_lineage_ids:
        placeholders = ",".join("?" for _ in other_lineage_ids)
        params = tuple(other_lineage_ids)
        if conn.execute(
            f"SELECT 1 FROM operacoes_financeiras_invoices WHERE invoice_id IN ({placeholders}) LIMIT 1",
            params,
        ).fetchone():
            blockers.append("a cadeia do desdobramento possui operação financeira vinculada")
        if conn.execute(
            f"SELECT 1 FROM fechamentos_cambio WHERE invoice_id IN ({placeholders}) LIMIT 1",
            params,
        ).fetchone():
            blockers.append("a cadeia do desdobramento possui fechamento(s) vinculado(s)")
        if conn.execute(
            f"SELECT 1 FROM invoice_contrato_cambio WHERE invoice_id IN ({placeholders}) LIMIT 1",
            params,
        ).fetchone():
            blockers.append("a cadeia do desdobramento possui contrato(s) de câmbio vinculado(s)")
        if conn.execute(
            f"SELECT 1 FROM due_invoice WHERE invoice_id IN ({placeholders}) LIMIT 1",
            params,
        ).fetchone():
            blockers.append("a cadeia do desdobramento possui DU-E(s) vinculada(s)")

        non_root_ids = [
            item for item in other_lineage_ids if item != split["invoice_raiz_id"]
        ]
        if non_root_ids:
            child_placeholders = ",".join("?" for _ in non_root_ids)
            if conn.execute(
                f"SELECT 1 FROM recebimentos_invoice WHERE invoice_id IN ({child_placeholders}) LIMIT 1",
                tuple(non_root_ids),
            ).fetchone():
                blockers.append("a cadeia do desdobramento possui recebimento físico em outra parcela")

    allocations = conn.execute("""
        SELECT a.id, a.recebimento_id, a.valor_moeda,
               r.invoice_id AS recebimento_invoice_id,
               r.valor_moeda AS valor_recebimento
        FROM invoice_recebimento_alocacoes a
        LEFT JOIN recebimentos_invoice r ON r.id=a.recebimento_id
        WHERE a.invoice_id=?
        ORDER BY a.id
    """, (invoice_id,)).fetchall()
    invalid_allocation = any(
        row["recebimento_invoice_id"] != split["invoice_raiz_id"]
        for row in allocations
    )
    if invalid_allocation:
        blockers.append("possui vínculo de recebimento que não pode ser identificado como automático")

    root_receipt_totals = conn.execute("""
        SELECT r.id, r.valor_moeda AS valor_recebimento,
               COALESCE(SUM(a.valor_moeda), 0) AS valor_alocado
        FROM recebimentos_invoice r
        LEFT JOIN invoice_recebimento_alocacoes a ON a.recebimento_id=r.id
        WHERE r.invoice_id=?
        GROUP BY r.id, r.valor_moeda
    """, (split["invoice_raiz_id"],)).fetchall()
    if any(
        abs(decimal_value(row["valor_alocado"]) - decimal_value(row["valor_recebimento"]))
        > SALDO_TOLERANCE
        for row in root_receipt_totals
    ):
        blockers.append("os recebimentos da raiz não estão integralmente alocados na cadeia")
    if conn.execute("""
        SELECT 1
        FROM invoice_recebimento_alocacoes a
        JOIN recebimentos_invoice r ON r.id=a.recebimento_id
        WHERE r.invoice_id=?
          AND NOT EXISTS (
              SELECT 1
              FROM invoice_desdobramentos d
              WHERE d.invoice_raiz_id=? AND d.invoice_id=a.invoice_id
          )
        LIMIT 1
    """, (split["invoice_raiz_id"], split["invoice_raiz_id"])).fetchone():
        blockers.append("há alocação da raiz vinculada a uma Invoice fora da cadeia")

    if allocations:
        allocation_receipt_ids = [row["recebimento_id"] for row in allocations]
        placeholders = ",".join("?" for _ in allocation_receipt_ids)
        totals = conn.execute(
            f"""
            SELECT r.id, r.valor_moeda AS valor_recebimento,
                   COALESCE(SUM(a.valor_moeda), 0) AS valor_alocado
            FROM recebimentos_invoice r
            LEFT JOIN invoice_recebimento_alocacoes a ON a.recebimento_id=r.id
            WHERE r.id IN ({placeholders})
            GROUP BY r.id, r.valor_moeda
            """,
            tuple(allocation_receipt_ids),
        ).fetchall()
        if any(
            decimal_value(row["valor_alocado"])
            > decimal_value(row["valor_recebimento"]) + SALDO_TOLERANCE
            for row in totals
        ):
            blockers.append("possui alocação de recebimento acima do valor físico registrado")

    return {
        "eligible": not blockers,
        "blockers": blockers,
        "split": split,
        "parent": parent,
        "root_id": split["invoice_raiz_id"],
        "lineage_ids": lineage_ids,
        "allocations": allocations,
    }


def recombine_invoice_split(conn, plan):
    """Recompõe uma parcela-folha na parcela anterior e exclui a parcela."""
    if not plan or not plan["eligible"]:
        raise ValueError("A parcela não pode ter seu desdobramento recomposto.")

    split = plan["split"]
    parent = plan["parent"]
    child_id = split["invoice_id"]
    parent_id = parent["id"]

    for allocation in plan["allocations"]:
        existing = conn.execute("""
            SELECT id, valor_moeda
            FROM invoice_recebimento_alocacoes
            WHERE invoice_id=? AND recebimento_id=?
        """, (parent_id, allocation["recebimento_id"])).fetchone()
        if existing:
            conn.execute(
                "UPDATE invoice_recebimento_alocacoes SET valor_moeda=? WHERE id=?",
                (
                    float(decimal_value(existing["valor_moeda"]) + decimal_value(allocation["valor_moeda"])),
                    existing["id"],
                ),
            )
        else:
            conn.execute("""
                INSERT INTO invoice_recebimento_alocacoes
                    (invoice_id,recebimento_id,valor_moeda)
                VALUES (?,?,?)
            """, (parent_id, allocation["recebimento_id"], allocation["valor_moeda"]))

    parent_value = decimal_value(parent["valor_moeda"]) + decimal_value(split["valor_moeda"])
    conn.execute(
        "UPDATE invoices SET valor_moeda=? WHERE id=?",
        (float(parent_value), parent_id),
    )
    cursor = conn.execute("DELETE FROM invoices WHERE id=?", (child_id,))
    if cursor.rowcount != 1:
        raise sqlite3.DatabaseError("A parcela não foi excluída.")

    remaining_children = conn.execute("""
        SELECT 1
        FROM invoice_desdobramentos
        WHERE invoice_raiz_id=? AND invoice_id<>?
        LIMIT 1
    """, (plan["root_id"], plan["root_id"])).fetchone()
    if not remaining_children:
        root = conn.execute("""
            SELECT d.numero_base, i.empresa_id, i.tipo_documento, i.numero_invoice
            FROM invoice_desdobramentos d
            JOIN invoices i ON i.id=d.invoice_id
            WHERE d.invoice_id=? AND d.invoice_raiz_id=?
        """, (plan["root_id"], plan["root_id"])).fetchone()
        if root:
            duplicate = conn.execute("""
                SELECT 1 FROM invoices
                WHERE empresa_id=? AND numero_invoice=? AND tipo_documento=? AND id<>?
                LIMIT 1
            """, (
                root["empresa_id"], root["numero_base"], root["tipo_documento"],
                plan["root_id"],
            )).fetchone()
            if duplicate:
                raise ValueError(
                    f"Já existe a Invoice {root['numero_base']}; não foi possível restaurar o número original."
                )
            # A cadeia voltou a ser uma única Invoice. O recebimento físico
            # passa a ser lido pela FK original, sem manter uma alocação
            # artificial na raiz.
            conn.execute(
                "DELETE FROM invoice_recebimento_alocacoes WHERE invoice_id=?",
                (plan["root_id"],),
            )
            conn.execute(
                "DELETE FROM invoice_desdobramentos WHERE invoice_id=?",
                (plan["root_id"],),
            )
            conn.execute(
                "UPDATE invoices SET numero_invoice=? WHERE id=?",
                (root["numero_base"], plan["root_id"]),
            )

    refresh_invoice_status(conn, parent_id)
    return parent_id


def invoice_deletion_blockers(conn, invoice_id, ignore_reversible_allocations=False):
    """Retorna os vínculos que impedem a exclusão segura de uma Invoice."""
    blockers = []

    active_transfer = conn.execute("""
        SELECT t.id
        FROM transferencias_empresas_itens ti
        JOIN transferencias_empresas t ON t.id=ti.transferencia_id
        WHERE t.status='ATIVA'
          AND (ti.invoice_origem_id=? OR ti.invoice_destino_id=?)
        LIMIT 1
    """, (invoice_id, invoice_id)).fetchone()
    if active_transfer:
        blockers.append(
            f"transferência entre empresas ativa (#{active_transfer['id']}); use o estorno no módulo de transferências"
        )

    receipt_count = conn.execute(
        "SELECT COUNT(*) FROM recebimentos_invoice WHERE invoice_id=?",
        (invoice_id,),
    ).fetchone()[0]
    if receipt_count:
        blockers.append(f"{receipt_count} recebimento(s) registrado(s)")

    writeoff_count = conn.execute(
        "SELECT COUNT(*) FROM invoice_baixas WHERE invoice_id=?",
        (invoice_id,),
    ).fetchone()[0]
    if writeoff_count:
        blockers.append(f"{writeoff_count} baixa(s) manual(is) de saldo residual registrada(s)")

    if not ignore_reversible_allocations:
        receipt_allocation_count = conn.execute(
            "SELECT COUNT(*) FROM invoice_recebimento_alocacoes WHERE invoice_id=?",
            (invoice_id,),
        ).fetchone()[0]
        shared_receipt_count = conn.execute(
            """
            SELECT COUNT(*)
            FROM invoice_recebimento_alocacoes a
            WHERE a.invoice_id=?
              AND EXISTS (
                  SELECT 1
                  FROM invoice_recebimento_alocacoes ax
                  WHERE ax.recebimento_id=a.recebimento_id
                    AND ax.invoice_id<>a.invoice_id
              )
            """,
            (invoice_id,),
        ).fetchone()[0]
        if shared_receipt_count:
            blockers.append(
                f"{shared_receipt_count} recebimento(s) compartilhado(s) entre parcelas"
            )
        elif receipt_allocation_count and not conn.execute(
            "SELECT 1 FROM invoice_desdobramentos WHERE invoice_id=? LIMIT 1",
            (invoice_id,),
        ).fetchone():
            blockers.append(
                f"{receipt_allocation_count} alocação(ões) de recebimento não reconhecida(s)"
            )

    split_children = conn.execute(
        """
        SELECT COUNT(*)
        FROM invoice_desdobramentos
        WHERE invoice_anterior_id=?
        """,
        (invoice_id,),
    ).fetchone()[0]
    if split_children:
        blockers.append(
            f"{split_children} parcela(s) automática(s) ainda vinculada(s)"
        )

    allocation = conn.execute(
        """
        SELECT COUNT(*) AS total, GROUP_CONCAT(DISTINCT c.numero_contrato) AS contratos
        FROM invoice_contrato_cambio v
        LEFT JOIN contratos c ON c.id=v.contrato_id
        WHERE v.invoice_id=?
        """,
        (invoice_id,),
    ).fetchone()
    if allocation["total"]:
        contracts = allocation["contratos"] or ""
        suffix = f": {contracts}" if contracts else ""
        blockers.append(
            f"{allocation['total']} vínculo(s) com Contrato(s) Câmbio{suffix}"
        )

    closing = conn.execute(
        """
        SELECT COUNT(*) AS total,
               GROUP_CONCAT(DISTINCT c.numero_contrato) AS contratos,
               SUM(CASE WHEN COALESCE(h.contrato_id, f.contrato_id) IS NULL THEN 1 ELSE 0 END) AS pendentes
        FROM fechamentos_cambio f
        LEFT JOIN fechamentos h ON h.id=f.fechamento_id
        LEFT JOIN contratos c ON c.id=COALESCE(h.contrato_id, f.contrato_id)
        WHERE f.invoice_id=?
        """,
        (invoice_id,),
    ).fetchone()
    if closing["total"]:
        contracts = closing["contratos"] or ""
        suffix = f" (Contrato(s): {contracts})" if contracts else ""
        if closing["pendentes"]:
            suffix += " (há fechamento(s) aguardando vínculo)"
        blockers.append(f"{closing['total']} fechamento(s) de câmbio{suffix}")

    operation = conn.execute(
        """
        SELECT COUNT(*) AS total,
               GROUP_CONCAT(DISTINCT o.numero_operacao) AS numeros
        FROM operacoes_financeiras_invoices oi
        JOIN operacoes_financeiras o ON o.id=oi.operacao_financeira_id
        WHERE oi.invoice_id=?
        """,
        (invoice_id,),
    ).fetchone()
    if operation["total"]:
        numbers = operation["numeros"] or ""
        suffix = f": {numbers}" if numbers else ""
        blockers.append(f"{operation['total']} operação(ões) financeira(s){suffix}")

    due_link = conn.execute(
        """
        SELECT COUNT(*) AS total, GROUP_CONCAT(DISTINCT d.numero_due) AS dues
        FROM due_invoice di
        LEFT JOIN dues d ON d.id=di.due_id
        WHERE di.invoice_id=?
        """,
        (invoice_id,),
    ).fetchone()
    if due_link["total"]:
        dues = due_link["dues"] or ""
        suffix = f": {dues}" if dues else ""
        blockers.append(f"{due_link['total']} vínculo(s) com DU-E(s){suffix}")

    return blockers

def invoice_deletion_label(invoice):
    empresa = invoice["empresa_apelido"] or invoice["empresa_razao_social"]
    return (
        f"Invoice {invoice['numero_invoice']} "
        f"({invoice_type_label(invoice['tipo_documento'])} — {empresa})"
    )

def delete_invoice_if_unlinked(conn, invoice_id):
    """Exclui uma Invoice somente quando não há vínculos transacionais."""
    invoice = conn.execute(
        """
        SELECT i.id, i.numero_invoice, i.tipo_documento,
               e.razao_social AS empresa_razao_social, e.apelido AS empresa_apelido
        FROM invoices i
        JOIN empresas e ON e.id=i.empresa_id
        WHERE i.id=?
        """,
        (invoice_id,),
    ).fetchone()
    if not invoice:
        raise ValueError("Invoice não encontrada.")

    invoice = dict(invoice)
    split_plan = automatic_invoice_split_plan(conn, invoice_id)
    if split_plan and split_plan["eligible"]:
        blockers = invoice_deletion_blockers(
            conn, invoice_id, ignore_reversible_allocations=True
        )
    else:
        blockers = invoice_deletion_blockers(conn, invoice_id)
        if split_plan:
            for blocker in split_plan["blockers"]:
                if blocker not in blockers:
                    blockers.append(blocker)
    if blockers:
        return {"deleted": False, "invoice": invoice, "blockers": blockers}

    if split_plan:
        recomposed_parent_id = recombine_invoice_split(conn, split_plan)
        return {
            "deleted": True,
            "invoice": invoice,
            "blockers": [],
            "recomposed_parent_id": recomposed_parent_id,
        }

    cursor = conn.execute("DELETE FROM invoices WHERE id=?", (invoice_id,))
    if cursor.rowcount != 1:
        raise sqlite3.DatabaseError("A Invoice não foi excluída.")
    return {
        "deleted": True,
        "invoice": invoice,
        "blockers": [],
        "recomposed_parent_id": None,
    }

def invoice_deletion_blocked_message(result):
    return (
        f"{invoice_deletion_label(result['invoice'])}: "
        f"{'; '.join(result['blockers'])}. Remova os vínculos antes de tentar excluir."
    )

def invoice_deletion_order(conn, invoice_ids):
    """Processa parcelas automáticas da última para a primeira."""
    positions = {invoice_id: index for index, invoice_id in enumerate(invoice_ids)}
    ordered = []
    for invoice_id in invoice_ids:
        row = conn.execute(
            "SELECT numero_parcela FROM invoice_desdobramentos WHERE invoice_id=?",
            (invoice_id,),
        ).fetchone()
        ordered.append((
            0 if row else 1,
            -int(row["numero_parcela"]) if row else 0,
            positions[invoice_id],
            invoice_id,
        ))
    return [item[3] for item in sorted(ordered)]


def contract_has_exchange_links(conn, contrato_id):
    return bool(conn.execute("""
        SELECT 1 FROM invoice_contrato_cambio WHERE contrato_id=?
        UNION ALL
        SELECT 1 FROM fechamentos_cambio WHERE contrato_id=? AND fechamento_id IS NULL
        UNION ALL
        SELECT 1 FROM fechamentos WHERE contrato_id=?
        LIMIT 1
    """, (contrato_id, contrato_id, contrato_id)).fetchone())

def contract_for_fechamento(conn, invoice, form, data_fechamento):
    """Resolve um Contrato existente ou cria um novo sem alocação legada."""
    raw_contract_id = (form.get("contrato_id") or "").strip()
    contract_id = form_record_id(raw_contract_id) if raw_contract_id else None
    if raw_contract_id and not contract_id:
        raise ValueError("Selecione um Contrato Câmbio válido.")
    new_number = (form.get("numero_novo_contrato") or "").strip()
    if contract_id and new_number:
        raise ValueError("Escolha um Contrato existente ou informe um novo número, não os dois.")

    if contract_id:
        contrato = conn.execute("SELECT * FROM contratos WHERE id=?", (contract_id,)).fetchone()
        if not contrato:
            raise ValueError("O Contrato Câmbio selecionado não foi encontrado.")
        if conn.execute("SELECT 1 FROM fechamentos WHERE contrato_id=?", (contract_id,)).fetchone():
            raise ValueError("Este Contrato Câmbio já está associado a um fechamento centralizado.")
        if contrato["moeda"] != invoice["moeda"] and contract_has_exchange_links(conn, contract_id):
            raise ValueError("A moeda do Contrato Câmbio deve ser igual à moeda da Invoice.")
        if contrato["moeda"] != invoice["moeda"]:
            conn.execute("UPDATE contratos SET moeda=? WHERE id=?", (invoice["moeda"], contract_id))
        return contract_id

    if not new_number:
        return None
    if conn.execute("SELECT id FROM contratos WHERE numero_contrato=?", (new_number,)).fetchone():
        raise ValueError("Já existe um Contrato Câmbio com esse número; selecione-o na lista.")

    banco = resolve_counterparty(conn, form.get("banco_liquidacao_id"))
    data_contrato = parse_date(form.get("data_contrato")) or data_fechamento
    data_liquidacao = parse_date(form.get("data_liquidacao"))
    if data_liquidacao and data_liquidacao < data_fechamento:
        raise ValueError("A data de liquidação não pode ser anterior ao fechamento.")
    cursor = conn.execute("""
        INSERT INTO contratos
            (numero_contrato,banco_liquidacao_id,banco_liquidacao,data_contrato,
             data_fechamento,data_liquidacao,moeda,taxa_cambio,status,observacao)
        VALUES (?,?,?,?,?,?,?,?,?,?)
    """, (
        new_number, banco["id"] if banco else None, banco["nome"] if banco else None,
        data_contrato, data_fechamento, data_liquidacao, invoice["moeda"],
        optional_number(form.get("taxa_cambio")), STATUS_PENDENTE,
        (form.get("novo_contrato_observacao") or "").strip() or None,
    ))
    return cursor.lastrowid


def central_closing_invoice(conn, invoice_id):
    """Retorna uma Invoice elegível para a Gestão de Fechamentos."""
    summary = invoice_summary(conn, invoice_id)
    if not summary:
        raise ValueError("Uma das Invoices selecionadas não foi encontrada.")
    if not summary["cliente_id"] or not summary["cliente_nome"]:
        raise ValueError(
            f"A Invoice {summary['numero_invoice']} não possui Cliente cadastrado."
        )
    if summary["total_recebido"] <= SALDO_TOLERANCE:
        raise ValueError(
            f"A Invoice {summary['numero_invoice']} ainda não possui recebimento confirmado."
        )
    if summary["saldo_fechamentos"] <= SALDO_TOLERANCE:
        raise ValueError(
            f"A Invoice {summary['numero_invoice']} não possui saldo de câmbio disponível."
        )
    receipts = summary["recebimentos"]
    bank_ids = {row["banco_credito_id"] for row in receipts}
    if not receipts or None in bank_ids or len(bank_ids) != 1:
        raise ValueError(
            f"A Invoice {summary['numero_invoice']} precisa ter exatamente um Banco de Crédito "
            "informado em todos os recebimentos."
        )
    bank_id = next(iter(bank_ids))
    bank = conn.execute("SELECT id, nome FROM contrapartes WHERE id=?", (bank_id,)).fetchone()
    if not bank:
        raise ValueError(
            f"O Banco de Crédito da Invoice {summary['numero_invoice']} não foi encontrado."
        )
    data = dict(summary)
    data["banco_credito_id"] = bank["id"]
    data["banco_credito_nome"] = bank["nome"]
    padroes = configuracoes_padrao_for_empresa(conn, summary["empresa_id"])
    data["banco_liquidacao_padrao_id"] = (
        padroes["banco_liquidacao_id"] if padroes else None
    )
    banco_liquidacao_padrao = (
        conn.execute(
            "SELECT nome FROM contrapartes WHERE id=?",
            (data["banco_liquidacao_padrao_id"],),
        ).fetchone()
        if data["banco_liquidacao_padrao_id"]
        else None
    )
    data["banco_liquidacao_padrao_nome"] = (
        banco_liquidacao_padrao["nome"] if banco_liquidacao_padrao else None
    )
    data["previsao_embarque_dias_padrao"] = (
        padroes["previsao_embarque_dias"] if padroes else None
    )
    data["valor_fechamento"] = normalize_balance(summary["saldo_fechamentos"])
    return data


def closing_amounts_from_form(form):
    amounts = {}
    for key, value in form.items():
        match = re.fullmatch(r"valor_fechamento_([1-9]\d*)", str(key))
        if match:
            amounts[int(match.group(1))] = value
    return amounts


def financial_operation_amounts_from_form(form):
    amounts = {}
    for key, value in form.items():
        match = re.fullmatch(r"valor_operacao_([1-9]\d*)", str(key))
        if match:
            amounts[int(match.group(1))] = value
    return amounts


def financial_operation_expenses_from_form(form):
    expenses = {}
    for key, value in form.items():
        match = re.fullmatch(
            r"despesas_banco_intermediario_grupo_([1-9]\d*)_([A-Za-z0-9]+)",
            str(key),
        )
        if match:
            expenses[(int(match.group(1)), match.group(2).upper())] = value
    return expenses


def validate_financial_operation_expense(value, total, currency):
    expense = parse_money_decimal(
        value,
        "As despesas do banco intermedi\u00e1rio",
    )
    if expense < 0:
        raise ValueError("As despesas do banco intermedi\u00e1rio n\u00e3o podem ser negativas.")
    if expense > decimal_value(total):
        raise ValueError(
            "As despesas do banco intermedi\u00e1rio n\u00e3o podem superar o valor total da opera\u00e7\u00e3o."
        )
    if str(currency or "").upper() != "USD" and expense > 0:
        raise ValueError(
            "As despesas do banco intermedi\u00e1rio s\u00f3 podem ser informadas em opera\u00e7\u00f5es USD."
        )
    return expense


def central_closing_groups(conn, raw_ids, data_fechamento=None, data_liquidacao=None,
                           taxa_cambio=None, banco_liquidacao_id=None,
                           amounts=None, categoria_cambio=None,
                           previsao_embarque_dias=None):
    """Valida a seleção e monta grupos determinísticos sem gravar nada."""
    ids = []
    for raw_id in raw_ids:
        value = str(raw_id or "").strip()
        if not re.fullmatch(r"[1-9]\d*", value):
            raise ValueError("A seleção contém uma Invoice inválida.")
        invoice_id = int(value)
        if invoice_id not in ids:
            ids.append(invoice_id)
    if not ids:
        raise ValueError("Selecione pelo menos uma Invoice.")

    fechamento = parse_date(data_fechamento)
    liquidacao = parse_date(data_liquidacao)
    if not fechamento:
        raise ValueError("A Data de Fechamento é obrigatória.")
    if not liquidacao:
        raise ValueError("A Data de Liquidação é obrigatória.")
    if liquidacao < fechamento:
        raise ValueError("A Data de Liquidação não pode ser anterior à Data de Fechamento.")
    rate = parse_exchange_rate(taxa_cambio)
    banco_liquidacao = resolve_counterparty(conn, banco_liquidacao_id, required=True)
    regra_conversao_brl = normalize_conversion_rule(
        banco_liquidacao["regra_conversao_brl"]
    )
    categoria = normalize_cambio_category(categoria_cambio)

    invoices = [central_closing_invoice(conn, invoice_id) for invoice_id in ids]
    client_ids = {invoice["cliente_id"] for invoice in invoices}
    if len(client_ids) != 1:
        raise ValueError("Todas as Invoices selecionadas devem pertencer ao mesmo Cliente.")
    if categoria == CATEGORIA_CAMBIO_EXPORTACAO and str(previsao_embarque_dias or "").strip() == "":
        defaults = [
            invoice["previsao_embarque_dias_padrao"]
            for invoice in invoices
            if invoice["previsao_embarque_dias_padrao"] is not None
        ]
        if len(defaults) == len(invoices) and len(set(defaults)) == 1:
            previsao_embarque_dias = str(defaults[0])
    previsao = (
        parse_previsao_embarque_dias(previsao_embarque_dias, required=True)
        if categoria == CATEGORIA_CAMBIO_EXPORTACAO
        else None
    )

    groups_by_key = {}
    amounts = amounts or {}
    for invoice in invoices:
        raw_amount = amounts.get(invoice["id"], amounts.get(str(invoice["id"])))
        if raw_amount is None:
            requested_amount = invoice["valor_fechamento"]
        else:
            requested_amount = parse_decimal_number(raw_amount)
        if requested_amount <= SALDO_TOLERANCE:
            raise ValueError(
                f"Informe um valor de fechamento maior que zero para a Invoice {invoice['numero_invoice']}."
            )
        if requested_amount > invoice["valor_fechamento"] + SALDO_TOLERANCE:
            raise ValueError(
                f"O fechamento da Invoice {invoice['numero_invoice']} não pode ultrapassar o saldo disponível."
            )
        invoice = dict(invoice)
        invoice["valor_fechamento"] = normalize_balance(requested_amount)
        invoice["fechamento_parcial"] = (
            invoice["valor_fechamento"] < decimal_value(invoice["saldo_fechamentos"]) - SALDO_TOLERANCE
        )
        key = (invoice["banco_credito_id"], invoice["moeda"])
        group = groups_by_key.setdefault(key, {
            "cliente_id": invoice["cliente_id"],
            "cliente_nome": invoice["cliente_nome"],
            "banco_credito_id": invoice["banco_credito_id"],
            "banco_credito_nome": invoice["banco_credito_nome"],
            "moeda": invoice["moeda"],
            "valor_moeda": Decimal("0"),
            "invoices": [],
            "data_fechamento": fechamento,
            "data_liquidacao": liquidacao,
            "taxa_cambio": rate,
            "categoria_cambio": categoria,
            "previsao_embarque_dias": previsao,
            "valor_brl": Decimal("0"),
            "banco_liquidacao_id": banco_liquidacao["id"],
            "banco_liquidacao_nome": banco_liquidacao["nome"],
            "regra_conversao_brl": regra_conversao_brl,
        })
        item = {
            "id": invoice["id"],
            "numero_invoice": invoice["numero_invoice"],
            "tipo_documento": invoice["tipo_documento"],
            "empresa_id": invoice["empresa_id"],
            "empresa_apelido": invoice["empresa_apelido"],
            "empresa_razao_social": invoice["empresa_razao_social"],
            "valor_moeda": invoice["valor_fechamento"],
            "valor_brl": closing_brl_value(
                invoice["valor_fechamento"], rate, regra_conversao_brl
            ),
            "total_recebido": invoice["total_recebido"],
            "saldo_fechamentos": invoice["saldo_fechamentos"],
            "fechamento_parcial": invoice["fechamento_parcial"],
        }
        group["invoices"].append(item)
        group["valor_moeda"] += invoice["valor_fechamento"]

    for group in groups_by_key.values():
        group["valor_brl"] = closing_brl_value(
            group["valor_moeda"], group["taxa_cambio"], group["regra_conversao_brl"]
        )

    groups = list(groups_by_key.values())
    groups.sort(key=lambda group: (group["banco_credito_nome"].casefold(), group["moeda"]))
    for index, group in enumerate(groups):
        group["index"] = index
        group["invoices"].sort(key=lambda item: (str(item["numero_invoice"]).casefold(), item["id"]))
    return groups


def financial_operation_groups(conn, raw_ids, data_fechamento=None, data_liquidacao=None,
                               taxa_cambio=None, banco_liquidacao_id=None,
                               amounts=None, categoria_operacao=None, expenses=None):
    """Reaproveita a seleção, agrupamento e validações do fechamento centralizado."""
    # Keep the legacy positional argument, but use only the liquidation date.
    categoria = normalize_operacao_financeira_category(
        categoria_operacao, display_label="liquidação financeira"
    )
    operation_date = parse_date(data_liquidacao)
    if not operation_date:
        raise ValueError("A Data de Liquida\u00e7\u00e3o \u00e9 obrigat\u00f3ria.")
    groups = central_closing_groups(
        conn, raw_ids, operation_date, operation_date, taxa_cambio,
        banco_liquidacao_id, amounts=amounts,
        categoria_cambio=CATEGORIA_CAMBIO_FINANCEIRO,
        previsao_embarque_dias=None,
    )
    expenses = expenses or {}
    for group in groups:
        group["categoria_operacao"] = categoria
        expense_raw = expenses.get((group["banco_credito_id"], group["moeda"]))
        expense = validate_financial_operation_expense(
            expense_raw if expense_raw is not None else "0",
            group["valor_moeda"],
            group["moeda"],
        )
        group["despesas_banco_intermediario_usd"] = expense
        group["despesas_banco_intermediario_brl"] = closing_brl_value(
            expense, group["taxa_cambio"], group["regra_conversao_brl"]
        )
        group["amortizacao_principal_brl"] = financial_operation_principal_brl(
            group["valor_moeda"], expense, group["taxa_cambio"],
            group["regra_conversao_brl"]
        )
        group["amortizacao_principal_moeda"] = financial_operation_principal_moeda(
            group["valor_moeda"], expense, group["moeda"]
        )
        group["amortizacao_principal_usd"] = (
            group["amortizacao_principal_moeda"]
            if group["moeda"].upper() == "USD" else None
        )
        group.pop("categoria_cambio", None)
        group.pop("previsao_embarque_dias", None)
    return groups


def central_closing_filter_context(args):
    """Normaliza os filtros da tabela de Fechamentos registrados.

    Os nomes recebidos pela tela são prefixados para não interferirem nos
    filtros da tabela de Invoices elegíveis exibida na mesma página.
    """
    raw = {
        "cliente_id": (args.get("fechamento_cliente_id", "") or "").strip(),
        "data_fechamento_de": (args.get("fechamento_data_de", "") or "").strip(),
        "data_fechamento_ate": (args.get("fechamento_data_ate", "") or "").strip(),
        "data_liquidacao_de": (args.get("liquidacao_data_de", "") or "").strip(),
        "data_liquidacao_ate": (args.get("liquidacao_data_ate", "") or "").strip(),
        "banco_liquidacao_id": (args.get("fechamento_banco_liquidacao_id", "") or "").strip(),
    }
    query = {}
    if raw["cliente_id"]:
        cliente_id = form_record_id(raw["cliente_id"])
        if not cliente_id:
            raise ValueError("O Cliente selecionado para os Fechamentos é inválido.")
        query["cliente_id"] = cliente_id
    if raw["banco_liquidacao_id"]:
        banco_id = form_record_id(raw["banco_liquidacao_id"])
        if not banco_id:
            raise ValueError("O Banco de Liquidação selecionado é inválido.")
        query["banco_liquidacao_id"] = banco_id

    for key in (
        "data_fechamento_de", "data_fechamento_ate",
        "data_liquidacao_de", "data_liquidacao_ate",
    ):
        if raw[key]:
            query[key] = parse_date(raw[key])
    if (
        query.get("data_fechamento_de")
        and query.get("data_fechamento_ate")
        and query["data_fechamento_de"] > query["data_fechamento_ate"]
    ):
        raise ValueError("A data inicial de fechamento não pode ser posterior à data final.")
    if (
        query.get("data_liquidacao_de")
        and query.get("data_liquidacao_ate")
        and query["data_liquidacao_de"] > query["data_liquidacao_ate"]
    ):
        raise ValueError("A data inicial de liquidação não pode ser posterior à data final.")
    return {"raw": raw, "query": query}


CENTRAL_CLOSING_CONTEXT_ARGUMENTS = frozenset({
    "fechamento_cliente_id",
    "fechamento_data_de",
    "fechamento_data_ate",
    "liquidacao_data_de",
    "liquidacao_data_ate",
    "fechamento_banco_liquidacao_id",
    "fechamentos_page",
    "closing_sort",
    "closing_direction",
})


def central_closing_context_args(args):
    """Preserva somente o contexto relevante da listagem de Fechamentos."""
    return {
        key: value
        for key, value in args.items()
        if key in CENTRAL_CLOSING_CONTEXT_ARGUMENTS and value not in (None, "")
    }


def central_closing_filter_sql(filters=None, alias="h", global_context=None):
    filters = filters or {}
    if filters.get("_no_results"):
        return "WHERE 1=0", []
    clauses = []
    params = []
    if filters.get("cliente_id"):
        clauses.append(f"{alias}.cliente_id=?")
        params.append(filters["cliente_id"])
    if filters.get("banco_credito_id"):
        clauses.append(f"{alias}.banco_credito_id=?")
        params.append(filters["banco_credito_id"])
    if filters.get("moeda"):
        clauses.append(f"{alias}.moeda=?")
        params.append(filters["moeda"])
    for key, column, operator in (
        ("data_fechamento_de", "data_fechamento", ">="),
        ("data_fechamento_ate", "data_fechamento", "<="),
        ("data_liquidacao_de", "data_liquidacao", ">="),
        ("data_liquidacao_ate", "data_liquidacao", "<="),
    ):
        if filters.get(key):
            clauses.append(f"{alias}.{column} {operator} ?")
            params.append(filters[key])
    if filters.get("banco_liquidacao_id"):
        clauses.append(f"{alias}.banco_liquidacao_id=?")
        params.append(filters["banco_liquidacao_id"])
    if global_context is not None:
        global_clause, global_params = global_context_sql("closing", global_context, alias)
        if global_clause:
            clauses.append(global_clause)
            params.extend(global_params)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def central_closing_sorting(args):
    sort_fields = {
        "id": ("h.id", "number"),
        "categoria_cambio": ("h.categoria_cambio", "text"),
        "cliente": ("cl.nome", "text"),
        "banco_credito": ("bc.nome", "text"),
        "moeda": ("h.moeda", "text"),
        "valor_moeda": ("COALESCE(SUM(f.valor_moeda), 0)", "number"),
        "valor_brl": ("h.valor_brl", "number"),
        "taxa_cambio": ("h.taxa_cambio", "number"),
        "data_fechamento": ("h.data_fechamento", "date"),
        "data_liquidacao": ("h.data_liquidacao", "date"),
        "contrato": ("c.numero_contrato", "text"),
    }
    return (sort_fields, *build_sorting(
        args,
        sort_fields,
        sort_param="closing_sort",
        direction_param="closing_direction",
        page_param="fechamentos_page",
        default_sort=None,
        default_direction="DESC",
    ))


def central_closing_order_sql(sort=None, direction="DESC"):
    sort_fields, normalized_sort, _, _ = central_closing_sorting(
        {"closing_sort": sort, "closing_direction": direction}
    )
    if not normalized_sort:
        return """
            CASE WHEN MIN(e.prioridade) IS NULL THEN 1 ELSE 0 END,
            MIN(e.prioridade),
            CASE WHEN h.valor_brl IS NULL THEN 1 ELSE 0 END,
            h.valor_brl DESC, MIN(e.id), h.id DESC
        """
    expression, kind = sort_fields[normalized_sort]
    return f"""
        {sort_sql_term(expression, direction, kind)},
        CASE WHEN MIN(e.prioridade) IS NULL THEN 1 ELSE 0 END,
        MIN(e.prioridade), MIN(e.id), h.id {direction}
    """


def central_closing_headers(conn, filters=None, pagination=None, sort=None, direction="DESC",
                            global_context=None):
    where, params = central_closing_filter_sql(filters, global_context=global_context)
    limit_clause = ""
    query_params = list(params)
    if pagination:
        limit_clause = " LIMIT ? OFFSET ?"
        query_params.extend([pagination["per_page"], pagination["offset"]])
    rows = conn.execute(f"""
        SELECT h.*, cl.nome AS cliente_nome,
               bc.nome AS banco_credito_nome, bl.nome AS banco_liquidacao_nome,
               c.numero_contrato, c.status AS contrato_status,
               MIN(e.prioridade) AS empresa_prioridade,
               GROUP_CONCAT(DISTINCT COALESCE(NULLIF(TRIM(e.apelido), ''), e.razao_social))
                   AS empresas_apelidos,
               COALESCE(SUM(f.valor_moeda), 0) AS valor_moeda
        FROM fechamentos h
        JOIN clientes cl ON cl.id=h.cliente_id
        JOIN contrapartes bc ON bc.id=h.banco_credito_id
        JOIN contrapartes bl ON bl.id=h.banco_liquidacao_id
        LEFT JOIN contratos c ON c.id=h.contrato_id
        LEFT JOIN fechamentos_cambio f ON f.fechamento_id=h.id
        LEFT JOIN invoices i ON i.id=f.invoice_id
        LEFT JOIN empresas ec
               ON REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.cnpj,''),'.',''),'/',''),'-',''),' ','')=ec.cnpj
        LEFT JOIN empresas e ON e.id=COALESCE(ec.id, i.empresa_id)
        {where}
        GROUP BY h.id
        ORDER BY {central_closing_order_sql(sort, direction)}{limit_clause}
    """, query_params).fetchall()
    result = []
    for row in rows:
        data = dict(row)
        linked = conn.execute("""
            SELECT i.id, e.apelido AS empresa_apelido, e.razao_social AS empresa_razao_social
            FROM fechamentos_cambio f
            JOIN invoices i ON i.id=f.invoice_id
            JOIN empresas e ON e.id=i.empresa_id
            WHERE f.fechamento_id=? ORDER BY i.id
        """, (row["id"],)).fetchall()
        displayed = []
        for invoice_row in linked:
            displayed.append(decorate_invoice_transfer_row(conn, invoice_row)["empresa_apelido"] or invoice_row["empresa_razao_social"])
        if displayed:
            data["empresas_apelidos"] = Markup(", ".join(str(value) for value in displayed))
        result.append(data)
    return result


def central_closing_navigation(conn, fechamento_id, filters=None, sort=None, direction="DESC",
                               global_context=None):
    """Retorna os fechamentos vizinhos, usando o ID na ordem padrão."""
    where, params = central_closing_filter_sql(filters, global_context=global_context)
    navigation_sort = sort or "id"
    navigation_direction = direction if sort else "ASC"
    navigation_order = central_closing_order_sql(navigation_sort, navigation_direction)
    row = conn.execute(f"""
        WITH ranked AS (
            SELECT h.id,
                   LAG(h.id) OVER (ORDER BY {navigation_order}) AS previous_id,
                   LEAD(h.id) OVER (ORDER BY {navigation_order}) AS next_id
            FROM fechamentos h
            JOIN clientes cl ON cl.id=h.cliente_id
            JOIN contrapartes bc ON bc.id=h.banco_credito_id
            JOIN contrapartes bl ON bl.id=h.banco_liquidacao_id
            LEFT JOIN contratos c ON c.id=h.contrato_id
            LEFT JOIN fechamentos_cambio f ON f.fechamento_id=h.id
            LEFT JOIN invoices i ON i.id=f.invoice_id
            LEFT JOIN empresas ec
                   ON REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.cnpj,''),'.',''),'/',''),'-',''),' ','')=ec.cnpj
            LEFT JOIN empresas e ON e.id=COALESCE(ec.id, i.empresa_id)
            {where}
            GROUP BY h.id
        )
        SELECT previous_id, next_id
        FROM ranked
        WHERE id=?
    """, [*params, fechamento_id]).fetchone()
    return {
        "previous_id": row["previous_id"] if row else None,
        "next_id": row["next_id"] if row else None,
    }


def central_closing_headers_count(conn, filters=None, global_context=None):
    where, params = central_closing_filter_sql(filters, global_context=global_context)
    return conn.execute(f"""
        SELECT COUNT(DISTINCT h.id)
        FROM fechamentos h
        JOIN clientes cl ON cl.id=h.cliente_id
        JOIN contrapartes bc ON bc.id=h.banco_credito_id
        JOIN contrapartes bl ON bl.id=h.banco_liquidacao_id
        LEFT JOIN contratos c ON c.id=h.contrato_id
        LEFT JOIN fechamentos_cambio f ON f.fechamento_id=h.id
        LEFT JOIN invoices i ON i.id=f.invoice_id
        LEFT JOIN empresas ec
               ON REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.cnpj,''),'.',''),'/',''),'-',''),' ','')=ec.cnpj
        LEFT JOIN empresas e ON e.id=COALESCE(ec.id, i.empresa_id)
        {where}
    """, params).fetchone()[0]


def central_closing_report_items(conn, filters=None):
    where, params = central_closing_filter_sql(filters)
    rows = conn.execute(f"""
        SELECT h.id AS fechamento_id,
               f.invoice_id,
               COALESCE(NULLIF(TRIM(e.apelido), ''), e.razao_social) AS empresa_nome,
               cl.nome AS cliente_nome, bc.nome AS banco_credito_nome,
               e.id AS empresa_id, e.prioridade AS empresa_prioridade,
               c.numero_contrato, COALESCE(f.moeda, h.moeda) AS moeda,
               COALESCE(f.valor_moeda, 0) AS valor_moeda, h.taxa_cambio,
               h.banco_liquidacao_id, bl.regra_conversao_brl,
               h.valor_brl AS fechamento_valor_brl
        FROM fechamentos h
        JOIN clientes cl ON cl.id=h.cliente_id
        JOIN contrapartes bc ON bc.id=h.banco_credito_id
        JOIN contrapartes bl ON bl.id=h.banco_liquidacao_id
        LEFT JOIN contratos c ON c.id=h.contrato_id
        LEFT JOIN fechamentos_cambio f ON f.fechamento_id=h.id
        LEFT JOIN invoices i ON i.id=f.invoice_id
        LEFT JOIN empresas ec
               ON REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.cnpj,''),'.',''),'/',''),'-',''),' ','')=ec.cnpj
        LEFT JOIN empresas e ON e.id=COALESCE(ec.id, i.empresa_id)
        {where}
        ORDER BY CASE WHEN e.prioridade IS NULL THEN 1 ELSE 0 END,
                 e.prioridade, h.valor_brl DESC, e.id,
                 h.id DESC, c.numero_contrato, f.id
    """, params).fetchall()
    result = []
    for row in rows:
        data = dict(row)
        if row["invoice_id"]:
            decorated = decorate_invoice_transfer_row(conn, {
                "invoice_id": row["invoice_id"],
                "empresa_apelido": row["empresa_nome"],
                "empresa_razao_social": row["empresa_nome"],
            })
            if decorated.get("transferida"):
                data["empresa_nome"] = decorated["empresa_apelido"]
        result.append(data)
    return result


def closing_report_amounts_by_currency(items, currency_key="moeda", value_key="valor_moeda"):
    totals = {}
    for item in items:
        moeda = str(item[currency_key] or "-").upper()
        totals[moeda] = totals.get(moeda, Decimal("0")) + decimal_value(item[value_key])
    return [
        {"moeda": moeda, "valor": valor}
        for moeda, valor in sorted(totals.items())
    ]


def closing_report_brl_total(items, value_key="valor_brl"):
    """Soma o valor de cada Fechamento uma única vez no resumo."""
    total = Decimal("0")
    fechamento_ids = set()
    for item in items:
        fechamento_id = item.get("fechamento_id")
        fechamento_valor_brl = item.get("fechamento_valor_brl")
        if fechamento_id is not None and fechamento_valor_brl is not None:
            if fechamento_id in fechamento_ids:
                continue
            fechamento_ids.add(fechamento_id)
            total += decimal_value(fechamento_valor_brl)
        else:
            total += decimal_value(item.get(value_key))
    return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def closing_report_group_totals(items, group_key):
    grouped = {}
    for item in items:
        grouped.setdefault(item[group_key] or "-", []).append(item)
    return [
        {
            "nome": nome,
            "total_brl": closing_report_brl_total(group_items, "valor_brl"),
        }
        for nome, group_items in sorted(
            grouped.items(), key=lambda entry: str(entry[0]).casefold()
        )
    ]


def closing_report_company_sort_key(row):
    """Ordena empresas por prioridade e, dentro dela, por BRL decrescente."""
    base_key = empresa_sort_key({
        "empresa_nome": row["nome"],
        "empresa_id": row.get("_id"),
        "empresa_prioridade": row.get("_prioridade"),
    })
    return base_key[:2] + (-decimal_value(row["total_brl"]),) + base_key[2:]


def closing_report_contract_sort_key(row):
    """Ordena contratos pelo maior total BRL, usando o número como desempate."""
    return (
        -decimal_value(row["total_brl"]),
        str(row["nome"]).casefold(),
    )


def closing_report_hierarchy(items):
    """Agrupa o resumo visual por banco, empresa e contrato."""
    grouped = {}
    for item in items:
        banco = item["banco_credito_nome"] or "-"
        empresa = item["empresa_nome"] or "-"
        contrato = item["numero_contrato"] or "Pendente"
        empresas = grouped.setdefault(banco, {})
        empresa_data = empresas.setdefault(
            empresa,
            {
                "id": item.get("empresa_id"),
                "prioridade": item.get("empresa_prioridade"),
                "contratos": {},
            },
        )
        empresa_data["contratos"].setdefault(contrato, []).append(item)

    bancos = []
    for banco, empresas in sorted(grouped.items(), key=lambda entry: str(entry[0]).casefold()):
        empresa_rows = []
        banco_items = []
        for empresa_data in empresas.values():
            for contract_items in empresa_data["contratos"].values():
                banco_items.extend(contract_items)
        for empresa, empresa_data in sorted(
            empresas.items(),
            key=lambda entry: empresa_sort_key({
                "empresa_nome": entry[0],
                "empresa_id": entry[1]["id"],
                "empresa_prioridade": entry[1]["prioridade"],
            }),
        ):
            contrato_rows = []
            empresa_items = []
            contracts = empresa_data["contratos"]
            for contract_items in contracts.values():
                empresa_items.extend(contract_items)
            for contrato, contract_items in contracts.items():
                contrato_rows.append({
                    "nome": contrato,
                    "total_brl": closing_report_brl_total(contract_items),
                })
            contrato_rows.sort(key=closing_report_contract_sort_key)
            empresa_rows.append({
                "nome": empresa,
                "total_brl": closing_report_brl_total(empresa_items),
                "contratos": contrato_rows,
                "_id": empresa_data["id"],
                "_prioridade": empresa_data["prioridade"],
            })
        empresa_rows.sort(key=closing_report_company_sort_key)
        for row in empresa_rows:
            row.pop("_id", None)
            row.pop("_prioridade", None)
        bancos.append({
            "nome": banco,
            "total_brl": closing_report_brl_total(banco_items),
            "empresas": empresa_rows,
        })
    return bancos


def central_closing_report_invoice_display(conn, fechamentos):
    """Retorna as invoices consolidadas por linha da Parte 1 do relatório."""
    closing_ids = [fechamento["id"] for fechamento in fechamentos]
    if not closing_ids:
        return {}

    placeholders = ",".join("?" for _ in closing_ids)
    links = conn.execute(f"""
        SELECT h.id AS fechamento_id, i.id AS invoice_id, i.numero_invoice
        FROM fechamentos h
        JOIN fechamentos_cambio f ON f.fechamento_id=h.id
        JOIN invoices i ON i.id=f.invoice_id
        WHERE h.id IN ({placeholders})
        UNION ALL
        SELECT h.id AS fechamento_id, i.id AS invoice_id, i.numero_invoice
        FROM fechamentos h
        JOIN invoice_contrato_cambio v ON v.contrato_id=h.contrato_id
        JOIN invoices i ON i.id=v.invoice_id
        WHERE h.id IN ({placeholders}) AND h.contrato_id IS NOT NULL
        UNION ALL
        SELECT h.id AS fechamento_id, i.id AS invoice_id, i.numero_invoice
        FROM fechamentos h
        JOIN fechamentos_cambio f
          ON f.contrato_id=h.contrato_id AND f.fechamento_id IS NULL
        JOIN invoices i ON i.id=f.invoice_id
        WHERE h.id IN ({placeholders}) AND h.contrato_id IS NOT NULL
    """, [*closing_ids, *closing_ids, *closing_ids]).fetchall()

    invoice_numbers = {}
    for link in links:
        by_invoice = invoice_numbers.setdefault(link["fechamento_id"], {})
        by_invoice[link["invoice_id"]] = link["numero_invoice"]

    return {
        fechamento_id: [
            str(numero)
            for _, numero in sorted(
                by_invoice.items(),
                key=lambda item: (str(item[1]).casefold(), item[0]),
            )
        ]
        for fechamento_id, by_invoice in invoice_numbers.items()
    }


def central_closing_report_context(args):
    filters = central_closing_filter_context(args)
    conn = db()
    try:
        fechamentos = central_closing_headers(conn, filters["query"])
        invoice_display = central_closing_report_invoice_display(conn, fechamentos)
        report_items = central_closing_report_items(conn, filters["query"])
    finally:
        conn.close()

    report_items = [dict(item) for item in report_items]
    for item in report_items:
        item["valor_brl"] = (
            closing_brl_value(
                item["valor_moeda"], item["taxa_cambio"],
                item.get("regra_conversao_brl", CONVERSION_RULE_DEFAULT),
            )
            if item["taxa_cambio"] is not None
            else None
        )

    total_brl = Decimal("0")
    for fechamento in fechamentos:
        if fechamento["valor_brl"] is not None:
            total_brl += decimal_value(fechamento["valor_brl"])

    fechamentos_por_contrato = [
        {
            "nome": fechamento["numero_contrato"] or "Pendente",
            "invoices": invoice_display.get(fechamento["id"], []),
            "fechamento": fechamento,
        }
        for fechamento in fechamentos
    ]

    return {
        "fechamentos": fechamentos,
        "fechamentos_por_contrato": fechamentos_por_contrato,
        "closing_filters": filters["raw"],
        "totais_moeda": closing_report_amounts_by_currency(fechamentos),
        "total_brl": total_brl,
        "total_registros": len(fechamentos),
        "resumo_banco_empresa": closing_report_hierarchy(report_items),
        "totais_empresa": closing_report_group_totals(report_items, "empresa_nome"),
        "totais_cliente": closing_report_group_totals(
            [
                {
                    "cliente_nome": fechamento["cliente_nome"],
                    "valor_brl": fechamento["valor_brl"],
                }
                for fechamento in fechamentos
            ],
            "cliente_nome",
        ),
    }


def central_closing_detail(conn, fechamento_id):
    header = conn.execute("""
        SELECT h.*, cl.nome AS cliente_nome,
               bc.nome AS banco_credito_nome, bl.nome AS banco_liquidacao_nome,
               c.numero_contrato, c.status AS contrato_status,
               e.id AS empresa_id, e.apelido AS empresa_apelido,
               e.razao_social AS empresa_razao_social
        FROM fechamentos h
        JOIN clientes cl ON cl.id=h.cliente_id
        JOIN contrapartes bc ON bc.id=h.banco_credito_id
        JOIN contrapartes bl ON bl.id=h.banco_liquidacao_id
        LEFT JOIN contratos c ON c.id=h.contrato_id
        LEFT JOIN empresas ec
               ON REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(c.cnpj,''),'.',''),'/',''),'-',''),' ','')=ec.cnpj
        LEFT JOIN fechamentos_cambio f ON f.fechamento_id=h.id
        LEFT JOIN invoices i ON i.id=f.invoice_id
        LEFT JOIN empresas e ON e.id=COALESCE(ec.id, i.empresa_id)
        WHERE h.id=?
    """, (fechamento_id,)).fetchone()
    if not header:
        return None
    items = conn.execute("""
        SELECT f.*, i.numero_invoice, i.tipo_documento, i.moeda AS invoice_moeda,
               e.apelido AS empresa_apelido, e.razao_social AS empresa_razao_social
        FROM fechamentos_cambio f
        JOIN invoices i ON i.id=f.invoice_id
        JOIN empresas e ON e.id=i.empresa_id
        WHERE f.fechamento_id=?
        ORDER BY i.numero_invoice, i.id
    """, (fechamento_id,)).fetchall()
    items = [decorate_invoice_transfer_row(conn, row) for row in items]
    data = dict(header)
    data["items"] = items
    data["valor_moeda"] = sum((decimal_value(item["valor_moeda"]) for item in items), Decimal("0"))
    return data


def financial_operation_headers(conn):
    rows = conn.execute("""
        SELECT o.*, cl.nome AS cliente_nome,
               bc.nome AS banco_credito_nome, bl.nome AS banco_liquidacao_nome,
               bl.regra_conversao_brl AS regra_conversao_brl,
               MIN(e.prioridade) AS empresa_prioridade,
               GROUP_CONCAT(DISTINCT COALESCE(NULLIF(TRIM(e.apelido), ''), e.razao_social))
                   AS empresas_apelidos,
               COALESCE(SUM(oi.valor_moeda), 0) AS valor_moeda
        FROM operacoes_financeiras o
        JOIN clientes cl ON cl.id=o.cliente_id
        JOIN contrapartes bc ON bc.id=o.banco_credito_id
        JOIN contrapartes bl ON bl.id=o.banco_liquidacao_id
        LEFT JOIN operacoes_financeiras_invoices oi
               ON oi.operacao_financeira_id=o.id
        LEFT JOIN invoices i ON i.id=oi.invoice_id
        LEFT JOIN empresas e ON e.id=i.empresa_id
        GROUP BY o.id
        ORDER BY o.data_fechamento DESC, o.id DESC
    """).fetchall()
    result = []
    for row in rows:
        data = financial_operation_breakdown(row)
        linked = conn.execute("""
            SELECT i.id, e.apelido AS empresa_apelido, e.razao_social AS empresa_razao_social
            FROM operacoes_financeiras_invoices oi
            JOIN invoices i ON i.id=oi.invoice_id
            JOIN empresas e ON e.id=i.empresa_id
            WHERE oi.operacao_financeira_id=? ORDER BY i.id
        """, (row["id"],)).fetchall()
        displayed = []
        for invoice_row in linked:
            displayed.append(decorate_invoice_transfer_row(conn, invoice_row)["empresa_apelido"] or invoice_row["empresa_razao_social"])
        if displayed:
            data["empresas_apelidos"] = Markup(", ".join(str(value) for value in displayed))
        result.append(data)
    return result


def financial_operation_breakdown(operation, total_moeda=None):
    """Expose the composition without changing the Invoice consumption total."""
    data = dict(operation)
    total = decimal_value(
        total_moeda if total_moeda is not None else data.get("valor_moeda", 0)
    )
    expense_usd = decimal_value(data.get("despesas_banco_intermediario_usd", 0))
    expense_brl = decimal_value(data.get("despesas_banco_intermediario_brl", 0))
    total_brl = decimal_value(data.get("valor_brl", 0))
    conversion_rule = normalize_conversion_rule(data.get("regra_conversao_brl"))
    data["operacao_valor_moeda"] = total
    data["despesas_banco_intermediario_usd"] = expense_usd
    data["despesas_banco_intermediario_brl"] = expense_brl
    currency = str(data.get("operacao_moeda") or data.get("moeda") or "").upper()
    data["amortizacao_principal_moeda"] = financial_operation_principal_moeda(
        total, expense_usd, currency
    )
    data["amortizacao_principal_usd"] = (
        data["amortizacao_principal_moeda"] if currency == "USD" else None
    )
    if data.get("taxa_cambio") is not None:
        data["amortizacao_principal_brl"] = financial_operation_principal_brl(
            total, expense_usd, data["taxa_cambio"], conversion_rule
        )
    else:
        data["amortizacao_principal_brl"] = total_brl - expense_brl
    return data


def financial_operation_detail(conn, operacao_id):
    header = conn.execute("""
        SELECT o.*, cl.nome AS cliente_nome,
               bc.nome AS banco_credito_nome, bl.nome AS banco_liquidacao_nome,
               bl.regra_conversao_brl AS regra_conversao_brl,
               financiamento.id AS financiamento_id,
               financiamento.numero_contrato_cambio AS financiamento_numero_contrato,
               financiamento.categoria_operacao AS financiamento_categoria,
               financiamento.empresa_id AS financiamento_empresa_id
        FROM operacoes_financeiras o
        JOIN clientes cl ON cl.id=o.cliente_id
        JOIN contrapartes bc ON bc.id=o.banco_credito_id
        JOIN contrapartes bl ON bl.id=o.banco_liquidacao_id
        LEFT JOIN operacoes_financeiras financiamento
               ON financiamento.id=o.financiamento_exportacao_id
              AND financiamento.origem=?
        WHERE o.id=?
    """, (FINANCIAMENTO_ORIGEM, operacao_id)).fetchone()
    if not header:
        return None
    items = conn.execute("""
        SELECT oi.*, i.numero_invoice, i.tipo_documento, i.moeda AS invoice_moeda,
               e.apelido AS empresa_apelido, e.razao_social AS empresa_razao_social
        FROM operacoes_financeiras_invoices oi
        JOIN invoices i ON i.id=oi.invoice_id
        JOIN empresas e ON e.id=i.empresa_id
        WHERE oi.operacao_financeira_id=?
        ORDER BY i.numero_invoice, i.id
    """, (operacao_id,)).fetchall()
    items = [decorate_invoice_transfer_row(conn, row) for row in items]
    data = dict(header)
    data["items"] = items
    data["valor_moeda"] = sum((decimal_value(item["valor_moeda"]) for item in items), Decimal("0"))
    return financial_operation_breakdown(data)


@app.template_filter("financiamento_status_class")
def financiamento_status_class(status):
    return {
        FINANCIAMENTO_STATUS_ABERTA: "status-pendente",
        FINANCIAMENTO_STATUS_PARCIAL: "status-parcial",
        FINANCIAMENTO_STATUS_LIQUIDADA: "status-concluido",
    }.get(status, "status-pendente")


def financiamento_currency(value):
    currency = normalized_currency_code(value)
    if not re.fullmatch(r"[A-Z]{3}", currency):
        raise ValueError("Informe uma moeda válida com três letras.")
    return currency


def financiamento_moedas(conn):
    """Retorna as moedas j\u00e1 utilizadas pelos cadastros do ERP."""
    currencies = {"BRL", "USD"}
    for table, column in (
        ("operacoes_financeiras", "moeda"),
        ("operacoes_financeiras", "moeda_liberacao_recurso"),
        ("invoices", "moeda"),
        ("dues", "moeda"),
        ("contratos", "moeda"),
    ):
        currencies.update(
            normalized_currency_code(row[0])
            for row in conn.execute(
                f"SELECT DISTINCT {column} FROM {table} WHERE {column} IS NOT NULL"
            ).fetchall()
            if normalized_currency_code(row[0])
        )
    return sorted(currencies)


def financiamento_operation_total_liquidado(conn, operacao_id, exclude_id=None):
    query = """
        SELECT COALESCE(SUM(valor_liquidado_moeda), 0),
               COALESCE(SUM(valor_liquidado_brl), 0)
          FROM operacoes_financeiras_liquidacoes
         WHERE operacao_financeira_id=?
    """
    params = [operacao_id]
    if exclude_id is not None:
        query += " AND id<>?"
        params.append(exclude_id)
    row = conn.execute(query, params).fetchone()
    return decimal_value(row[0]), decimal_value(row[1])


def financiamento_operation_contract_total(conn, operacao_id, exclude_id=None):
    """Soma os contratos de câmbio vinculados à operação na moeda da operação."""
    query = """
        SELECT COALESCE(SUM(valor_vinculado), 0)
          FROM operacoes_financeiras_contratos
         WHERE operacao_financeira_id=?
    """
    params = [operacao_id]
    if exclude_id is not None:
        query += " AND id<>?"
        params.append(exclude_id)
    return decimal_value(conn.execute(query, params).fetchone()[0])


def financiamento_recalcular_status(conn, operacao_id):
    operation = conn.execute(
        "SELECT valor_contratado_moeda FROM operacoes_financeiras WHERE id=?",
        (operacao_id,),
    ).fetchone()
    if not operation:
        return None
    contracted = decimal_value(operation["valor_contratado_moeda"])
    liquidated, _ = financiamento_operation_total_liquidado(conn, operacao_id)
    if liquidated <= SALDO_TOLERANCE:
        status = FINANCIAMENTO_STATUS_ABERTA
    elif liquidated >= contracted - SALDO_TOLERANCE:
        status = FINANCIAMENTO_STATUS_LIQUIDADA
    else:
        status = FINANCIAMENTO_STATUS_PARCIAL
    conn.execute(
        "UPDATE operacoes_financeiras SET status=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
        (status, operacao_id),
    )
    return status


def financiamento_auditar(conn, operacao_id, acao, anteriores=None, novos=None,
                          entidade="operacao_financeira"):
    conn.execute(
        """
        INSERT INTO auditoria_eventos
            (entidade, entidade_id, acao, dados_anteriores, dados_novos, usuario)
        VALUES (?,?,?,?,?,?)
        """,
        (
            entidade,
            operacao_id,
            acao,
            json.dumps(anteriores, ensure_ascii=False, default=str)
            if anteriores is not None else None,
            json.dumps(novos, ensure_ascii=False, default=str)
            if novos is not None else None,
            session.get("usuario") or session.get("user") or session.get("username"),
        ),
    )


def financiamento_empresa(conn, raw_id, required=True):
    empresa_id = form_record_id(raw_id)
    row = conn.execute(
        "SELECT id, razao_social, apelido, cnpj FROM empresas WHERE id=?",
        (empresa_id,),
    ).fetchone() if empresa_id else None
    if required and not row:
        raise ValueError("Selecione uma Empresa válida.")
    return row


def financiamento_counterparty(conn, raw_id, categoria, current=None):
    """Resolve banco ou Cliente/Trading sem mudar o campo legado do formulário."""
    selection = str(raw_id or "").strip()
    if not selection and current:
        if current["cliente_id"]:
            selection = f"cliente:{current['cliente_id']}"
        elif current["banco_credito_id"]:
            selection = f"banco:{current['banco_credito_id']}"

    if selection.lower().startswith("cliente:"):
        if categoria != "PPE":
            raise ValueError("Clientes / Trading só podem ser usados em operações PPE.")
        try:
            cliente_id = int(selection.split(":", 1)[1])
        except (TypeError, ValueError):
            raise ValueError("Selecione um Cliente / Trading cadastrado.")
        cliente = conn.execute(
            "SELECT id, nome, pais FROM clientes WHERE id=?", (cliente_id,)
        ).fetchone()
        if not cliente:
            raise ValueError("O Cliente / Trading selecionado não foi encontrado.")
        return {
            "cliente_id": cliente["id"],
            "banco_credito_id": None,
            "nome": cliente["nome"],
            "regra_conversao_brl": CONVERSION_RULE_DEFAULT,
        }

    banco_id = selection.split(":", 1)[1] if selection.lower().startswith("banco:") else selection
    banco = resolve_counterparty(conn, banco_id, required=True)
    return {
        "cliente_id": None,
        "banco_credito_id": banco["id"],
        "nome": banco["nome"],
        "regra_conversao_brl": banco["regra_conversao_brl"],
    }


def financiamento_parse_form(form, conn, current=None):
    empresa = financiamento_empresa(conn, form.get("empresa_id"), required=True)
    categoria = normalize_operacao_financeira_category(
        form.get("categoria_operacao")
    )
    contraparte = financiamento_counterparty(
        conn, form.get("banco_credito_id"), categoria, current=current
    )
    data_contratacao = parse_date(form.get("data_contratacao"))
    raw_data_limite = (form.get("data_limite_liquidacao") or "").strip()
    data_limite_liquidacao = parse_date(raw_data_limite) if raw_data_limite else None
    if not data_contratacao:
        raise ValueError("A Data de contratação é obrigatória.")
    if raw_data_limite and not data_limite_liquidacao:
        raise ValueError("A Data limite de liquidacao e invalida.")
    if data_limite_liquidacao and data_limite_liquidacao < data_contratacao:
        raise ValueError("A Data limite de liquidacao nao pode ser anterior a contratacao.")
    moeda = financiamento_currency(form.get("moeda") or "USD")
    moeda_liberacao_recurso = None
    if categoria == "PPE":
        if not str(form.get("moeda_liberacao_recurso") or "").strip():
            raise ValueError("A moeda de libera\u00e7\u00e3o \u00e9 obrigat\u00f3ria para PPE.")
        moeda_liberacao_recurso = financiamento_currency(
            form.get("moeda_liberacao_recurso")
        )
        if moeda_liberacao_recurso not in financiamento_moedas(conn):
            raise ValueError("Selecione uma moeda de libera\u00e7\u00e3o cadastrada no ERP.")
    valor = parse_money_decimal(
        form.get("valor_contratado_moeda"), "O valor contratado"
    )
    if valor <= 0:
        raise ValueError("O valor contratado deve ser maior que zero.")
    regra = normalize_conversion_rule(contraparte["regra_conversao_brl"])
    taxa = None
    valor_contratado_brl = Decimal("0")
    valor_brl = None
    if categoria != "PPE" or moeda_liberacao_recurso == "BRL":
        taxa = parse_exchange_rate(form.get("taxa_contratada"))
        valor_contratado_brl = closing_brl_value(valor, taxa, regra)
        valor_brl = valor_contratado_brl
    numero_contrato = normalize_operacao_financeira_number(
        form.get("numero_contrato_cambio"), required=False
    )
    observacao = (form.get("observacao") or "").strip() or None
    return {
        "empresa_id": empresa["id"],
        "cliente_id": contraparte["cliente_id"],
        "banco_credito_id": contraparte["banco_credito_id"],
        "moeda": moeda,
        "categoria_operacao": categoria,
        "moeda_liberacao_recurso": moeda_liberacao_recurso,
        "numero_contrato_cambio": numero_contrato,
        "data_contratacao": data_contratacao,
        "data_limite_liquidacao": data_limite_liquidacao,
        "valor_contratado_moeda": valor,
        "taxa_contratada": taxa,
        "valor_contratado_brl": valor_contratado_brl,
        "taxa_cambio": taxa,
        "valor_brl": valor_brl,
        "observacao": observacao,
    }


def financiamento_operation_detail(conn, operacao_id):
    header = conn.execute("""
        SELECT o.*, e.razao_social AS empresa_razao_social, e.apelido AS empresa_apelido,
               e.cnpj AS empresa_cnpj, COALESCE(cp.nome, cl.nome) AS banco_credito_nome,
               cp.regra_conversao_brl AS regra_conversao_brl
          FROM operacoes_financeiras o
          LEFT JOIN empresas e ON e.id=o.empresa_id
          LEFT JOIN clientes cl ON cl.id=o.cliente_id
          LEFT JOIN contrapartes cp ON cp.id=o.banco_credito_id
         WHERE o.id=? AND o.origem=?
    """, (operacao_id, FINANCIAMENTO_ORIGEM)).fetchone()
    if not header:
        return None
    data = dict(header)
    data["valor_contratado_moeda"] = decimal_value(data.get("valor_contratado_moeda"))
    data["valor_contratado_brl"] = decimal_value(data.get("valor_contratado_brl"))
    data["possui_conversao_contratada_brl"] = data.get("taxa_contratada") is not None
    data["inconsistencias_vinculo"] = financiamento_registro_inconsistencias(
        conn, operacao_id
    )
    data["liquidacoes"] = conn.execute("""
        SELECT * FROM operacoes_financeiras_liquidacoes
         WHERE operacao_financeira_id=? ORDER BY data_liquidacao, id
    """, (operacao_id,)).fetchall()
    data["invoices"] = conn.execute("""
        SELECT oi.*, i.numero_invoice, i.tipo_documento, i.moeda AS invoice_moeda,
               i.valor_moeda AS invoice_valor_moeda, i.empresa_id AS invoice_empresa_id,
               e.apelido AS empresa_apelido, e.razao_social AS empresa_razao_social
          FROM operacoes_financeiras_invoices oi
          JOIN invoices i ON i.id=oi.invoice_id
          JOIN empresas e ON e.id=i.empresa_id
         WHERE oi.operacao_financeira_id=?
         ORDER BY i.numero_invoice, i.id
    """, (operacao_id,)).fetchall()
    linked_operations = conn.execute("""
        SELECT child.id AS operacao_id, child.numero_operacao,
               child.categoria_operacao, child.data_liquidacao,
               child.moeda AS operacao_moeda,
               child.valor_contratado_moeda AS valor_operacao_moeda,
               child.valor_brl AS valor_operacao_brl,
               child.despesas_banco_intermediario_usd,
               COUNT(oi.id) AS quantidade_invoices,
               COALESCE(SUM(oi.valor_moeda), 0) AS valor_invoices_moeda
          FROM operacoes_financeiras child
          LEFT JOIN operacoes_financeiras_invoices oi
                 ON oi.operacao_financeira_id=child.id
         WHERE child.financiamento_exportacao_id=?
         GROUP BY child.id
         ORDER BY child.data_liquidacao, child.id
    """, (operacao_id,)).fetchall()
    data["operacoes_financeiras_vinculadas"] = []
    for row in linked_operations:
        linked = dict(row)
        linked["valor_principal_moeda"] = financial_operation_principal_moeda(
            linked["valor_invoices_moeda"],
            linked["despesas_banco_intermediario_usd"],
            linked["operacao_moeda"],
        )
        data["operacoes_financeiras_vinculadas"].append(linked)
    data["invoices_operacoes_financeiras"] = conn.execute("""
        SELECT oi.*, linked.id AS operacao_id, linked.numero_operacao,
               linked.categoria_operacao, i.numero_invoice,
               i.tipo_documento, i.moeda AS invoice_moeda,
               i.valor_moeda AS invoice_valor_moeda,
               i.empresa_id AS invoice_empresa_id,
               e.apelido AS empresa_apelido, e.razao_social AS empresa_razao_social
          FROM operacoes_financeiras_invoices oi
          JOIN operacoes_financeiras linked
            ON linked.id=oi.operacao_financeira_id
          JOIN invoices i ON i.id=oi.invoice_id
          JOIN empresas e ON e.id=i.empresa_id
         WHERE linked.financiamento_exportacao_id=?
         ORDER BY i.numero_invoice, i.id
    """, (operacao_id,)).fetchall()
    data["dues"] = conn.execute("""
        SELECT od.*, d.numero_due, d.chave_acesso, d.cnpj AS due_cnpj,
               d.moeda AS due_moeda, d.valor_original AS due_valor_original,
               d.status_averbacao AS due_status_averbacao
          FROM operacoes_financeiras_dues od
          JOIN dues d ON d.id=od.due_id
         WHERE od.operacao_financeira_id=?
         ORDER BY d.numero_due, d.id
    """, (operacao_id,)).fetchall()
    data["contratos"] = conn.execute("""
        SELECT oc.*, c.numero_contrato, c.cnpj AS contrato_cnpj,
               c.moeda AS contrato_moeda, c.valor_moeda AS contrato_valor_moeda
          FROM operacoes_financeiras_contratos oc
          JOIN contratos c ON c.id=oc.contrato_id
         WHERE oc.operacao_financeira_id=?
         ORDER BY c.numero_contrato, c.id
    """, (operacao_id,)).fetchall()
    data["valor_liquidado_moeda"], data["valor_liquidado_brl"] = (
        financiamento_operation_total_liquidado(conn, operacao_id)
    )
    data["valor_vinculado_contratos_moeda"] = financiamento_operation_contract_total(
        conn, operacao_id
    )
    data["data_liquidacao_ultima"] = (
        data["liquidacoes"][-1]["data_liquidacao"] if data["liquidacoes"] else None
    )
    data["taxa_liquidacao_ultima"] = (
        data["liquidacoes"][-1]["taxa_liquidacao"] if data["liquidacoes"] else None
    )
    data["saldo_liquidacao_moeda"] = normalize_balance(
        data["valor_contratado_moeda"]
        - data["valor_liquidado_moeda"]
        - data["valor_vinculado_contratos_moeda"]
    )
    data["saldo_liquidacao_brl"] = (
        normalize_balance(data["valor_contratado_brl"] - data["valor_liquidado_brl"])
        if data["possui_conversao_contratada_brl"] else None
    )
    if data["inconsistencias_vinculo"]:
        data["valor_reservado_operacoes_moeda"] = None
        data["saldo_operacoes_moeda"] = None
    else:
        data["valor_reservado_operacoes_moeda"] = financiamento_registro_consumido(
            conn, operacao_id
        )
        data["saldo_operacoes_moeda"] = financiamento_registro_available(
            conn, operacao_id
        )
    data["status"] = data.get("status") or financiamento_recalcular_status(conn, operacao_id)
    return data


def financiamento_due_link_total(conn, due_id, exclude_id=None):
    query = "SELECT COALESCE(SUM(valor_vinculado),0) FROM operacoes_financeiras_dues WHERE due_id=?"
    params = [due_id]
    if exclude_id is not None:
        query += " AND id<>?"
        params.append(exclude_id)
    return decimal_value(conn.execute(query, params).fetchone()[0])


def financiamento_due_available(conn, due_id, exclude_id=None):
    due = conn.execute(
        "SELECT valor_original, status_averbacao FROM dues WHERE id=?", (due_id,)
    ).fetchone()
    if not due:
        return Decimal("0")
    if due["status_averbacao"] != STATUS_AVERBACAO_SIM:
        return Decimal("0")
    return due_balance(
        due["valor_original"],
        decimal_value(due_effect(conn, due_id))
        + financiamento_due_link_total(conn, due_id, exclude_id),
    )


def financiamento_contract_available(conn, contrato_id, exclude_id=None):
    contrato = contract_summary(conn, contrato_id)
    if not contrato:
        return Decimal("0")
    vinculado = decimal_value(contrato["vinculado"])
    if exclude_id is not None:
        current_link = conn.execute(
            """
            SELECT valor_vinculado
              FROM operacoes_financeiras_contratos
             WHERE id=? AND contrato_id=?
            """,
            (exclude_id, contrato_id),
        ).fetchone()
        if current_link:
            vinculado -= decimal_value(current_link["valor_vinculado"])
    return contract_balance(
        contrato["valor_moeda"],
        vinculado,
    )


def financiamento_invoice_available(conn, invoice_id, operacao_id=None, link_id=None):
    summary = invoice_summary(conn, invoice_id)
    if not summary:
        return Decimal("0")
    current = conn.execute("""
        SELECT valor_moeda FROM operacoes_financeiras_invoices
         WHERE invoice_id=? AND operacao_financeira_id=?
    """, (invoice_id, operacao_id)).fetchone() if operacao_id else None
    current_value = decimal_value(current["valor_moeda"]) if current else Decimal("0")
    if link_id and current and current["valor_moeda"] is not None:
        same = conn.execute(
            "SELECT valor_moeda FROM operacoes_financeiras_invoices WHERE id=?",
            (link_id,),
        ).fetchone()
        current_value = decimal_value(same["valor_moeda"]) if same else Decimal("0")
    return normalize_balance(decimal_value(summary["saldo_fechamentos"]) + current_value)


def financiamento_registro_inconsistencias(
    conn, financiamento_id, exclude_operation_id=None
):
    """Identifica vinculos filhos que nao permitem calcular um saldo seguro."""
    query = """
        SELECT linked.id AS operacao_id,
               linked.numero_operacao,
               linked.moeda AS operacao_moeda,
               linked.valor_contratado_moeda AS valor_operacao_moeda,
               linked.despesas_banco_intermediario_usd AS despesas_usd,
               COUNT(oi.id) AS quantidade_invoices,
               COALESCE(SUM(oi.valor_moeda), 0) AS valor_invoices_moeda,
               MIN(oi.moeda) AS invoice_moeda,
               COUNT(DISTINCT oi.moeda) AS quantidade_moedas_invoice
          FROM operacoes_financeiras linked
          LEFT JOIN operacoes_financeiras_invoices oi
                 ON oi.operacao_financeira_id=linked.id
         WHERE linked.financiamento_exportacao_id=?
    """
    params = [financiamento_id]
    if exclude_operation_id is not None:
        query += " AND linked.id<>?"
        params.append(exclude_operation_id)
    query += " GROUP BY linked.id ORDER BY linked.id"

    inconsistencies = []
    for row in conn.execute(query, params).fetchall():
        operation_id = row["operacao_id"]
        label = row["numero_operacao"] or str(operation_id)
        operation_currency = normalized_currency_code(row["operacao_moeda"])
        invoice_currency = normalized_currency_code(row["invoice_moeda"])
        operation_total = decimal_value(row["valor_operacao_moeda"])
        invoice_total = decimal_value(row["valor_invoices_moeda"])
        expense = decimal_value(row["despesas_usd"])

        def add(reason):
            inconsistencies.append(
                f"OperaÃ§Ã£o vinculada {label} (ID {operation_id}): {reason}."
            )

        if row["quantidade_invoices"] == 0:
            add("nÃ£o possui Invoice vinculada")
            continue
        if abs(operation_total - invoice_total) > SALDO_TOLERANCE:
            add(
                "o total da operaÃ§Ã£o diverge da soma das Invoices "
                f"({operation_total} contra {invoice_total})"
            )
        if row["quantidade_moedas_invoice"] > 1 or (
            invoice_currency and invoice_currency != operation_currency
        ):
            add("a moeda da operaÃ§Ã£o diverge da moeda das Invoices")
        if expense < 0:
            add("a despesa bancÃ¡ria Ã© negativa")
        if expense > invoice_total + SALDO_TOLERANCE:
            add("a despesa bancÃ¡ria supera o valor alocado nas Invoices")
        if operation_currency != "USD" and expense > SALDO_TOLERANCE:
            add("hÃ¡ despesa bancÃ¡ria em uma moeda diferente de USD")
    return inconsistencies


def financiamento_registro_consumido(conn, financiamento_id, exclude_operation_id=None):
    """Retorna o saldo de financiamento ja reservado por operacoes/Invoices."""
    if financiamento_registro_inconsistencias(
        conn, financiamento_id, exclude_operation_id
    ):
        return None
    direct = conn.execute(
        """
        SELECT COALESCE(SUM(valor_moeda), 0)
          FROM operacoes_financeiras_invoices
         WHERE operacao_financeira_id=?
        """,
        (financiamento_id,),
    ).fetchone()[0]
    query = """
        SELECT linked.id,
               linked.moeda,
               linked.despesas_banco_intermediario_usd,
               COALESCE(SUM(oi.valor_moeda), 0) AS valor_invoices_moeda
          FROM operacoes_financeiras linked
          JOIN operacoes_financeiras_invoices oi
            ON oi.operacao_financeira_id=linked.id
         WHERE linked.financiamento_exportacao_id=?
    """
    params = [financiamento_id]
    if exclude_operation_id is not None:
        query += " AND linked.id<>?"
        params.append(exclude_operation_id)
    query += " GROUP BY linked.id"
    linked_operations = Decimal("0")
    for row in conn.execute(query, params).fetchall():
        linked_operations += financial_operation_principal_moeda(
            row["valor_invoices_moeda"],
            row["despesas_banco_intermediario_usd"],
            row["moeda"],
        )
    return decimal_value(direct) + linked_operations


def financiamento_registro_available(conn, financiamento_id, exclude_operation_id=None):
    financing = conn.execute(
        """
        SELECT valor_contratado_moeda
          FROM operacoes_financeiras
         WHERE id=? AND origem=?
        """,
        (financiamento_id, FINANCIAMENTO_ORIGEM),
    ).fetchone()
    if not financing:
        return Decimal("0")
    consumed = financiamento_registro_consumido(
        conn, financiamento_id, exclude_operation_id
    )
    if consumed is None:
        return None
    return normalize_balance(
        decimal_value(financing["valor_contratado_moeda"])
        - consumed
    )


def financiamento_opcoes_registro(conn):
    """Lista financiamentos de exportação com saldo para novo lançamento."""
    rows = []
    for row in conn.execute(
        """
        SELECT o.id, o.numero_contrato_cambio, o.empresa_id,
               o.moeda, o.categoria_operacao,
               e.apelido AS empresa_apelido,
               e.razao_social AS empresa_razao_social
          FROM operacoes_financeiras o
          JOIN empresas e ON e.id=o.empresa_id
         WHERE o.origem=?
           AND o.empresa_id IS NOT NULL
         ORDER BY COALESCE(NULLIF(TRIM(o.numero_contrato_cambio), ''),
                           printf('#%d', o.id)), o.id
        """,
        (FINANCIAMENTO_ORIGEM,),
    ).fetchall():
        data = dict(row)
        data["moeda"] = normalized_currency_code(data["moeda"])
        data["numero_identificador"] = (
            normalize_operacao_financeira_number(
                data["numero_contrato_cambio"], required=False
            ) or str(data["id"])
        )
        data["saldo_financiamento"] = financiamento_registro_available(
            conn, data["id"]
        )
        if (
            data["saldo_financiamento"] is not None
            and data["saldo_financiamento"] > SALDO_TOLERANCE
        ):
            rows.append(data)
    return rows


def financiamento_validar_registro(conn, financiamento_id, group, categoria, amount):
    financiamento_id = form_record_id(financiamento_id)
    financiamento = conn.execute(
        """
        SELECT o.*, e.apelido AS empresa_apelido,
               e.razao_social AS empresa_razao_social
          FROM operacoes_financeiras o
          JOIN empresas e ON e.id=o.empresa_id
         WHERE o.id=? AND o.origem=?
        """,
        (financiamento_id, FINANCIAMENTO_ORIGEM),
    ).fetchone() if financiamento_id else None
    if not financiamento:
        raise ValueError(
            "Selecione um financiamento de origem válido."
        )
    company_ids = {
        item["empresa_id"]
        for item in group["invoices"]
        if item.get("empresa_id") is not None
    }
    if len(company_ids) != 1:
        raise ValueError(
            "As Invoices de cada grupo devem pertencer a uma única empresa "
            "para vincular um financiamento de origem."
        )
    company_id = next(iter(company_ids))
    if financiamento["empresa_id"] != company_id:
        raise ValueError(
            "O financiamento de origem e as Invoices devem pertencer à mesma empresa."
        )
    if normalized_currency_code(financiamento["moeda"]) != normalized_currency_code(group["moeda"]):
        raise ValueError(
            "A moeda do financiamento de origem deve ser igual à moeda das Invoices."
        )
    if financiamento["categoria_operacao"] != categoria:
        raise ValueError(
            "A modalidade do financiamento de origem deve ser igual à da liquidação financeira."
        )
    inconsistencies = financiamento_registro_inconsistencias(conn, financiamento_id)
    if inconsistencies:
        raise ValueError(
            "Nao e possivel criar uma liquidacao financeira: "
            "corrija primeiro os vinculos inconsistentes do financiamento. "
            + inconsistencies[0]
        )
    available = financiamento_registro_available(conn, financiamento_id)
    if available is None:
        raise ValueError(
            "Nao e possivel calcular o saldo disponivel do financiamento."
        )
    if amount > available + SALDO_TOLERANCE:
        raise ValueError(
            "O valor da liquidação financeira ultrapassa o saldo disponível do financiamento de origem."
        )
    data = dict(financiamento)
    data["numero_identificador"] = (
        normalize_operacao_financeira_number(
            data["numero_contrato_cambio"], required=False
        ) or str(data["id"])
    )
    data["saldo_financiamento"] = available
    return data


def financiamento_link_amount_for_operation(conn, table, operation_id, exclude_id=None):
    query = f"SELECT COALESCE(SUM(valor_{'moeda' if table.endswith('invoices') else 'vinculado'}),0) FROM {table} WHERE operacao_financeira_id=?"
    params = [operation_id]
    if exclude_id is not None:
        query += " AND id<>?"
        params.append(exclude_id)
    return decimal_value(conn.execute(query, params).fetchone()[0])


def financiamento_opcoes_invoices(conn, operation):
    rows = []
    query = "SELECT id FROM invoices WHERE empresa_id=? AND moeda=? ORDER BY numero_invoice, id"
    for item in conn.execute(query, (operation["empresa_id"], operation["moeda"])).fetchall():
        summary = invoice_summary(conn, item["id"])
        if summary:
            summary = dict(summary)
            summary["saldo_financiamento"] = financiamento_invoice_available(
                conn, item["id"], operation["id"]
            )
            if summary["saldo_financiamento"] > SALDO_TOLERANCE:
                rows.append(summary)
    return rows


def financiamento_opcoes_dues(conn, operation):
    empresa_cnpj = conn.execute(
        "SELECT cnpj FROM empresas WHERE id=?", (operation["empresa_id"],)
    ).fetchone()[0]
    rows = []
    for item in conn.execute(
        "SELECT * FROM dues WHERE moeda=? ORDER BY numero_due, id",
        (operation["moeda"],),
    ).fetchall():
        if item["status_averbacao"] != STATUS_AVERBACAO_SIM:
            continue
        if re.sub(r"\D", "", str(item["cnpj"] or "")) != re.sub(r"\D", "", str(empresa_cnpj or "")):
            continue
        data = dict(item)
        data["saldo_financiamento"] = financiamento_due_available(conn, item["id"])
        if data["saldo_financiamento"] > SALDO_TOLERANCE:
            rows.append(data)
    return rows


def financiamento_opcoes_contratos(conn, operation):
    empresa = conn.execute(
        "SELECT cnpj FROM empresas WHERE id=?", (operation["empresa_id"],)
    ).fetchone()
    rows = []
    for item in conn.execute(
        "SELECT id FROM contratos WHERE moeda=? ORDER BY numero_contrato, id",
        (operation["moeda"],),
    ).fetchall():
        summary = contract_summary(conn, item["id"])
        if not summary or re.sub(r"\D", "", str(summary["cnpj"] or "")) != re.sub(r"\D", "", str(empresa["cnpj"] or "")):
            continue
        data = dict(summary)
        data["saldo_financiamento"] = financiamento_contract_available(conn, item["id"])
        if data["saldo_financiamento"] > SALDO_TOLERANCE:
            rows.append(data)
    return rows


def create_central_closing_contract(conn, group, number):
    number = (number or "").strip()
    if not number:
        return None
    if conn.execute("SELECT id FROM contratos WHERE numero_contrato=?", (number,)).fetchone():
        raise ValueError(f"Já existe um Contrato Câmbio com o número {number}.")
    cursor = conn.execute("""
        INSERT INTO contratos
            (numero_contrato,banco_id,banco,banco_credito,banco_liquidacao_id,
             banco_liquidacao,data_contrato,data_fechamento,data_liquidacao,moeda,
             valor_moeda,taxa_cambio,valor_reais,status,cliente,cliente_id,categoria_cambio)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (
        number, group["banco_credito_id"], group["banco_credito_nome"],
        group["banco_credito_nome"], group["banco_liquidacao_id"],
        group["banco_liquidacao_nome"], group["data_fechamento"],
        group["data_fechamento"], group["data_liquidacao"], group["moeda"],
        float(group["valor_moeda"]), float(group["taxa_cambio"]), float(group["valor_brl"]),
        STATUS_PENDENTE, group["cliente_nome"],
        group["cliente_id"], group["categoria_cambio"],
    ))
    return cursor.lastrowid

def invoice_stage_path(token):
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", token):
        raise ValueError("A prévia da importação é inválida ou expirou.")
    return Path(tempfile.gettempdir()) / f"{INVOICE_IMPORT_STAGE_PREFIX}{token}.json"

def remove_invoice_stage(token=None):
    stage_token = token if token is not None else session.get("invoice_import_stage")
    if stage_token:
        try:
            invoice_stage_path(stage_token).unlink(missing_ok=True)
        except (OSError, ValueError):
            pass
    if session.get("invoice_import_stage") == stage_token:
        session.pop("invoice_import_stage", None)

def save_invoice_stage(payload):
    remove_invoice_stage()
    token = secrets.token_urlsafe(24)
    data = dict(payload)
    data["created_at"] = time.time()
    invoice_stage_path(token).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    session["invoice_import_stage"] = token
    return token

def load_invoice_stage(token=None):
    token = (token or session.get("invoice_import_stage") or "").strip()
    if not token or token != session.get("invoice_import_stage"):
        raise ValueError("A prévia da importação não pertence a esta sessão.")
    path = invoice_stage_path(token)
    try:
        if time.time() - path.stat().st_mtime > INVOICE_IMPORT_STAGE_TTL:
            raise FileNotFoundError
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError, json.JSONDecodeError):
        remove_invoice_stage(token)
        raise ValueError("A prévia da importação é inválida ou expirou.")
    if not isinstance(payload, dict) or payload.get("version") != 1 or not isinstance(payload.get("rows"), list):
        remove_invoice_stage(token)
        raise ValueError("A prévia da importação é inválida ou expirou.")
    return payload

def invoice_import_cell(record, columns, column, pandas, default=None):
    if column not in columns:
        return default
    value = record[column]
    return None if pandas.isna(value) else value

def normalize_invoice_import_columns(columns):
    aliases = {
        "cnpj": "cnpj", "empresa": "empresa", "numero_invoice": "numero_invoice",
        "invoice": "numero_invoice", "numero_da_invoice": "numero_invoice",
        "tipo_documento": "tipo_documento", "tipo": "tipo_documento",
        "status": "status", "status_invoice": "status", "situacao": "status",
        "data_credito": "data_credito", "data_de_credito": "data_credito", "credito": "data_credito",
        "banco_credito": "banco_credito", "banco_de_credito": "banco_credito",
        "banco_referenciado": "banco_referenciado", "banco_de_referenciado": "banco_referenciado",
        "banco_referencia": "banco_referenciado", "banco_esperado": "banco_referenciado",
        "cliente": "cliente", "nome_cliente": "cliente", "data_emissao": "data_emissao", "emissao": "data_emissao",
        "competencia": "competencia", "safra": "competencia", "periodo": "competencia",
        "descricao_competencia": "competencia", "competencia_descricao": "competencia",
        # Aliases legados permanecem aceitos para não quebrar reprocessamentos antigos.
        "cliente_pais": "cliente_pais", "pais_cliente": "cliente_pais", "pais": "cliente_pais",
        "country": "cliente_pais",
        "moeda": "moeda", "valor_invoice": "valor_invoice", "valor_moeda": "valor_invoice",
        "contrato_comercial": "contrato_comercial", "numero_contrato_comercial": "contrato_comercial",
        "numero_contrato_cambio": "numero_contrato_cambio", "contrato_cambio": "numero_contrato_cambio",
        "numero_contrato": "numero_contrato_cambio", "contrato": "numero_contrato_cambio",
        "valor_alocado": "valor_alocado", "valor_cambio": "valor_alocado",
        "banco_liquidacao": "banco_liquidacao", "banco_de_liquidacao": "banco_liquidacao",
        "data_fechamento": "data_fechamento", "data_do_fechamento": "data_fechamento",
        "data_liquidacao": "data_liquidacao", "data_de_liquidacao": "data_liquidacao",
        "taxa_cambio": "taxa_cambio", "taxa_de_cambio": "taxa_cambio",
        "valor_brl": "valor_brl", "valor_em_brl": "valor_brl", "valor_reais": "valor_brl",
        "observacao": "observacao", "observacao_invoice": "observacao",
    }
    normalized = []
    for column in columns:
        text_value = unicodedata.normalize("NFKD", str(column)).encode("ascii", "ignore").decode("ascii")
        key = re.sub(r"[^a-zA-Z0-9]+", "_", text_value.strip().lower()).strip("_")
        normalized.append(aliases.get(key, key))
    duplicates = sorted({column for column in normalized if normalized.count(column) > 1})
    if duplicates:
        raise ValueError("O Excel contém colunas duplicadas após a normalização: " + ", ".join(duplicates) + ".")
    return normalized

def normalize_invoice_type(value):
    text_value = unicodedata.normalize("NFKD", str(value or "")).encode("ascii", "ignore").decode("ascii")
    text_value = re.sub(r"[^A-Z0-9]+", "_", text_value.upper()).strip("_")
    return {
        "PROFORMA": "PROFORMA", "PROFORMA_INVOICE": "PROFORMA",
        "COMMERCIAL_INVOICE": "COMMERCIAL_INVOICE",
        "COMMERCIAL": "COMMERCIAL_INVOICE", "SERVICE_INVOICE": "SERVICE_INVOICE",
        "SERVICE": "SERVICE_INVOICE", "DEBIT_NOTE": "DEBIT_NOTE", "DEBIT": "DEBIT_NOTE",
    }.get(text_value, text_value)

def prepare_invoice_import_rows(df, pandas):
    required = {"numero_invoice", "tipo_documento", "competencia", "valor_invoice"}
    missing = sorted(required - set(df.columns))
    if "cnpj" not in df.columns and "empresa" not in df.columns:
        missing.append("empresa/cnpj")
    if missing:
        raise ValueError("O Excel precisa conter as colunas: " + ", ".join(missing) + ".")
    rows = []
    invoice_groups = {}
    for line_number, (_, record) in enumerate(df.iterrows(), start=2):
        raw_values = {column: invoice_import_cell(record, df.columns, column, pandas) for column in df.columns}
        if not any(str(value or "").strip() for value in raw_values.values()):
            continue
        raw_empresa = raw_values.get("empresa") if "empresa" in df.columns else raw_values.get("cnpj")
        empresa = str(raw_empresa or "").strip()
        if not empresa:
            raise ValueError(f"Linha {line_number}: a empresa/CNPJ é obrigatória.")
        cnpj = normalize_import_cnpj(empresa)
        numero = str(raw_values.get("numero_invoice") or "").strip()
        if not numero:
            raise ValueError(f"Linha {line_number}: o numero_invoice é obrigatório.")
        tipo = normalize_invoice_type(raw_values.get("tipo_documento"))
        if tipo not in INVOICE_TYPE_CODES:
            raise ValueError(f"Linha {line_number}: tipo_documento inválido.")
        valor_invoice = parse_number(raw_values.get("valor_invoice"))
        if decimal_value(valor_invoice) <= 0:
            raise ValueError(f"Linha {line_number}: valor_invoice deve ser maior que zero.")
        data_emissao = parse_date(raw_values.get("data_emissao"))
        moeda = str(raw_values.get("moeda") or "USD").strip().upper()
        if not re.fullmatch(r"[A-Z]{3}", moeda):
            raise ValueError(f"Linha {line_number}: moeda inválida.")
        raw_status = raw_values.get("status")
        status_provided = raw_status is not None and str(raw_status).strip() != ""
        status = normalize_invoice_status(raw_status) if status_provided else None
        raw_data_credito = raw_values.get("data_credito")
        data_credito_provided = raw_data_credito is not None and str(raw_data_credito).strip() != ""
        data_credito = parse_date(raw_data_credito)
        if status == INVOICE_STATUS_AGUARDANDO_RECEBIMENTO:
            data_credito = None
        competencia = normalize_competencia_import(raw_values.get("competencia"))
        if not competencia:
            raise ValueError(f"Linha {line_number}: competencia e obrigatoria.")
        contrato_comercial = normalize_contract_commercial(raw_values.get("contrato_comercial"))
        banco_credito = str(raw_values.get("banco_credito") or "").strip() or None
        banco_referenciado_raw = raw_values.get("banco_referenciado")
        banco_referenciado = str(banco_referenciado_raw or "").strip() or None
        banco_liquidacao = str(raw_values.get("banco_liquidacao") or "").strip() or None
        contrato = str(raw_values.get("numero_contrato_cambio") or "").strip() or None
        valor_brl = optional_number(raw_values.get("valor_brl"))
        importa_cambio = bool(
            contrato or banco_liquidacao or raw_values.get("data_fechamento") is not None
            or raw_values.get("data_liquidacao") is not None
            or raw_values.get("taxa_cambio") is not None or valor_brl is not None
            or "valor_alocado" in df.columns
        )
        valor_alocado = optional_number(raw_values.get("valor_alocado")) if "valor_alocado" in df.columns else None
        if contrato and valor_alocado is None:
            valor_alocado = valor_invoice
        if importa_cambio and not contrato and any((banco_liquidacao, valor_brl, valor_alocado,
                                                    raw_values.get("data_fechamento"),
                                                    raw_values.get("data_liquidacao"),
                                                    raw_values.get("taxa_cambio"))):
            raise ValueError(f"Linha {line_number}: os dados de câmbio exigem numero_contrato_cambio.")
        if contrato and (valor_alocado is None or decimal_value(valor_alocado) <= 0):
            raise ValueError(f"Linha {line_number}: valor_alocado é obrigatório quando há Contrato Câmbio.")
        data_fechamento = parse_date(raw_values.get("data_fechamento"))
        data_liquidacao = parse_date(raw_values.get("data_liquidacao"))
        taxa_cambio = optional_number(raw_values.get("taxa_cambio"))
        if data_fechamento and data_liquidacao and data_liquidacao < data_fechamento:
            raise ValueError(f"Linha {line_number}: data_liquidacao não pode ser anterior à data_fechamento.")
        if taxa_cambio is not None and decimal_value(taxa_cambio) <= 0:
            raise ValueError(f"Linha {line_number}: taxa_cambio deve ser maior que zero.")
        if valor_brl is not None and decimal_value(valor_brl) <= 0:
            raise ValueError(f"Linha {line_number}: valor_brl deve ser maior que zero.")
        if valor_brl is not None and taxa_cambio is None:
            raise ValueError(f"Linha {line_number}: taxa_cambio é obrigatória quando valor_brl é informado.")
        if valor_brl is not None and valor_alocado is not None and taxa_cambio is not None:
            calculado_brl = decimal_value(valor_alocado) * decimal_value(taxa_cambio)
            if abs(calculado_brl - decimal_value(valor_brl)) > Decimal("0.05"):
                raise ValueError(f"Linha {line_number}: valor_brl não corresponde ao valor_moeda x taxa_cambio.")
        row = {
            "row_id": f"r{line_number}", "source_row": line_number, "empresa": empresa, "cnpj": cnpj,
            "numero_invoice": numero, "tipo_documento": tipo, "competencia": competencia,
            "cliente": normalize_client_name_display(raw_values.get("cliente")),
            "cliente_column_present": "cliente" in df.columns,
            "data_emissao": data_emissao, "moeda": moeda, "valor_invoice": float(valor_invoice),
            "contrato_comercial": contrato_comercial,
            "contrato_comercial_column_present": "contrato_comercial" in df.columns,
            "status": status, "status_provided": status_provided,
            "data_credito": data_credito, "data_credito_provided": data_credito_provided,
            "banco_credito": banco_credito, "banco_referenciado": banco_referenciado,
            "banco_referenciado_column_present": "banco_referenciado" in df.columns,
            "banco_liquidacao": banco_liquidacao,
            "numero_contrato_cambio": contrato,
            "valor_brl": float(valor_brl) if valor_brl is not None else None,
            "valor_alocado": float(valor_alocado) if valor_alocado is not None else None,
            "legacy_valor_alocado": float(valor_alocado) if valor_alocado is not None else None,
            "importa_cambio": importa_cambio,
            "data_fechamento": data_fechamento,
            "data_liquidacao": data_liquidacao,
            "taxa_cambio": taxa_cambio,
            "observacao": str(raw_values.get("observacao") or "").strip() or None,
        }
        if not importa_cambio:
            row.pop("valor_alocado", None)
        company_key = cnpj or f"empresa:{normalize_client_name_key(empresa)}"
        key = (company_key, numero, tipo)
        invoice_groups.setdefault(key, []).append(row)
        rows.append(row)
    if not rows:
        raise ValueError("A planilha não contém Invoices válidas para importar.")
    for key, group in invoice_groups.items():
        first = group[0]
        for row in group[1:]:
            for field in ("valor_invoice", "cliente", "data_emissao", "moeda", "contrato_comercial", "competencia"):
                if str(row.get(field) or "") != str(first.get(field) or ""):
                    raise ValueError(
                        f"Invoice {key[1]} possui dados comerciais divergentes entre as linhas."
                    )
        statuses = {row["status"] for row in group if row.get("status_provided")}
        if len(statuses) > 1:
            raise ValueError(f"Invoice {key[1]} possui status divergentes entre as linhas.")
        if statuses:
            imported_status = statuses.pop()
            for row in group:
                row["status"] = imported_status
                row["status_provided"] = True
        credit_dates = {row["data_credito"] for row in group if row.get("data_credito_provided")}
        if len(credit_dates) > 1:
            raise ValueError(f"Invoice {key[1]} possui datas de crédito divergentes entre as linhas.")
        group_data_credito = credit_dates.pop() if credit_dates else None
        if group_data_credito:
            for row in group:
                row["data_credito"] = group_data_credito
                row["data_credito_provided"] = True
        credit_banks = {row["banco_credito"] for row in group if row.get("banco_credito")}
        if len(credit_banks) > 1:
            raise ValueError(f"Invoice {key[1]} possui bancos de crédito divergentes entre as linhas.")
        if credit_banks:
            group_banco_credito = credit_banks.pop()
            for row in group:
                row["banco_credito"] = group_banco_credito
        referenced_banks = {row["banco_referenciado"] for row in group if row.get("banco_referenciado")}
        if len(referenced_banks) > 1:
            raise ValueError(f"Invoice {key[1]} possui bancos referenciados divergentes entre as linhas.")
        if referenced_banks:
            group_banco_referenciado = referenced_banks.pop()
            for row in group:
                row["banco_referenciado"] = group_banco_referenciado
        group_status = next((row["status"] for row in group if row.get("status_provided")), None)
        if group_status in INVOICE_STATUS_RECEBIDOS and not group_data_credito:
            raise ValueError(
                f"Invoice {key[1]}: data_credito é obrigatória quando o status é RECEBIDO AGUARDANDO CAMBIO ou AGUARDANDO CONTRATO."
            )
    contract_groups = {}
    for row in rows:
        if row["numero_contrato_cambio"]:
            contract_groups.setdefault(row["numero_contrato_cambio"], []).append(row)
    for numero, group in contract_groups.items():
        fields = ("banco_liquidacao", "data_fechamento", "data_liquidacao", "taxa_cambio", "moeda")
        first = group[0]
        for row in group[1:]:
            if any(str(row.get(field) or "") != str(first.get(field) or "") for field in fields):
                raise ValueError(f"Contrato Câmbio {numero} possui metadados divergentes entre as linhas.")
    return rows

def invoice_identity_rows(conn, rows):
    result = {}
    for row in rows:
        empresa = conn.execute("SELECT id FROM empresas WHERE cnpj=?", (row["cnpj"],)).fetchone()
        if not empresa:
            raise ValueError(f"A empresa com CNPJ {row['cnpj']} não está cadastrada.")
        db_key = (empresa["id"], row["numero_invoice"], row["tipo_documento"])
        display_key = (row["cnpj"], row["numero_invoice"], row["tipo_documento"])
        result[display_key] = conn.execute("""
            SELECT i.*, COALESCE((
                       SELECT SUM(CASE WHEN EXISTS (
                                      SELECT 1 FROM invoice_recebimento_alocacoes ax
                                      WHERE ax.recebimento_id=r.id
                                  ) THEN COALESCE((
                                      SELECT SUM(a.valor_moeda)
                                      FROM invoice_recebimento_alocacoes a
                                      WHERE a.recebimento_id=r.id AND a.invoice_id=i.id
                                  ), 0) ELSE r.valor_moeda END)
                       FROM recebimentos_invoice r
                       WHERE r.invoice_id=i.id OR EXISTS (
                           SELECT 1 FROM invoice_recebimento_alocacoes ar
                           WHERE ar.recebimento_id=r.id AND ar.invoice_id=i.id
                       )
                    ),0) AS total_recebido,
                    COALESCE((SELECT SUM(valor_moeda) FROM invoice_baixas WHERE invoice_id=i.id),0)
                    AS total_baixado,
                    COALESCE((SELECT SUM(valor_alocado) FROM invoice_contrato_cambio WHERE invoice_id=i.id),0)
                   + COALESCE((SELECT SUM(valor_moeda) FROM fechamentos_cambio
                               WHERE invoice_id=i.id AND contrato_id IS NOT NULL AND fechamento_id IS NULL),0)
                   + COALESCE((SELECT SUM(f.valor_moeda) FROM fechamentos_cambio f
                               JOIN fechamentos h ON h.id=f.fechamento_id
                               WHERE f.invoice_id=i.id AND h.contrato_id IS NOT NULL),0) AS total_cambio
            FROM invoices i WHERE i.empresa_id=? AND i.numero_invoice=? AND i.tipo_documento=?
        """, db_key).fetchone()
    return result

def invoice_import_snapshot(row):
    if not row:
        return None
    data = dict(row)
    return {key: data.get(key) for key in (
        "id", "empresa_id", "numero_invoice", "tipo_documento", "competencia_id", "cliente_id", "data_emissao",
        "data_credito", "moeda", "valor_moeda", "contrato_comercial", "status", "status_manual",
        "contrato_comercial_id",
        "total_recebido", "total_baixado", "total_cambio", "banco_referenciado_id"
    )}


def resolve_invoice_import_commercial_contract(conn, row, current=None):
    nome = row.get("contrato_comercial")
    cliente_id = row.get("cliente_id")
    if nome:
        if not cliente_id:
            raise ValueError(
                f"Linha {row['source_row']}: Cliente é obrigatório para resolver o Contrato comercial."
            )
        contrato = conn.execute("""
            SELECT id, cliente_id, nome
            FROM invoice_contratos_comerciais
            WHERE cliente_id=? AND nome=?
        """, (cliente_id, nome)).fetchone()
        if not contrato:
            raise ValueError(
                f"Linha {row['source_row']}: o Contrato comercial {nome} "
                "não está cadastrado para o Cliente informado."
            )
        return contrato["id"], contrato["nome"]
    if current and current["cliente_id"] == cliente_id:
        return (
            current["contrato_comercial_id"],
            current["contrato_comercial"],
        )
    if current:
        raise ValueError(
            f"Linha {row['source_row']}: informe um Contrato comercial cadastrado "
            "ao alterar o Cliente da Invoice."
        )
    raise ValueError(
        f"Linha {row['source_row']}: Contrato comercial é obrigatório para uma Invoice nova."
    )


def invoice_import_counterparty(conn, name, field_label):
    name = str(name or "").strip()
    if not name:
        return None
    counterparty = conn.execute(
        "SELECT id, nome FROM contrapartes WHERE nome=? COLLATE NOCASE", (name,)
    ).fetchone()
    if not counterparty:
        raise ValueError(f"O {field_label} {name} não está cadastrado em Configurações.")
    return counterparty

def invoice_import_bank_key(field, name):
    return f"{field}|{normalize_client_name_key(name)}"

def resolve_invoice_import_banks(conn, rows, bank_overrides=None):
    """Valida bancos na previa e aplica o vinculo escolhido pelo usuario."""
    preview = bank_overrides is None
    bank_overrides = bank_overrides or {}
    counterparties = conn.execute("SELECT id, nome FROM contrapartes ORDER BY nome, id").fetchall()
    fields = (
        ("banco_credito", "Banco de Cr\u00e9dito"),
        ("banco_referenciado", "Banco Referenciado"),
        ("banco_liquidacao", "Banco de Liquida\u00e7\u00e3o"),
    )
    suggestions = []
    suggestions_by_key = {}
    for row in rows:
        for field, field_label in fields:
            name = str(row.get(field) or "").strip() or None
            if not name:
                continue
            counterparty = next((item for item in counterparties
                                 if item["nome"].casefold() == name.casefold()), None)
            if not counterparty:
                key = invoice_import_bank_key(field, name)
                selected_id = bank_overrides.get(key)
                if selected_id in (None, ""):
                    if preview:
                        suggestion = suggestions_by_key.get(key)
                        if not suggestion:
                            suggestion = {
                                "suggestion_id": f"b{len(suggestions) + 1}", "key": key,
                                "nome": name, "tipo": field_label, "linhas": [],
                            }
                            suggestions_by_key[key] = suggestion
                            suggestions.append(suggestion)
                        suggestion["linhas"].append(row["source_row"])
                        continue
                    raise ValueError(
                        f"O {field_label} n\u00e3o est\u00e1 cadastrado. Selecione um banco na pr\u00e9via."
                    )
                try:
                    selected_id = int(selected_id)
                except (TypeError, ValueError):
                    raise ValueError(f"O banco selecionado para {name} \u00e9 inv\u00e1lido.")
                counterparty = next((item for item in counterparties if item["id"] == selected_id), None)
                if not counterparty:
                    raise ValueError(f"O banco selecionado para {name} n\u00e3o foi encontrado.")
            row[field] = counterparty["nome"]
    return suggestions

def apply_invoice_import_receipt(conn, invoice_id, row, status=None):
    data_credito = row.get("data_credito")
    banco_nome = row.get("banco_credito")
    if banco_nome and not data_credito:
        raise ValueError("banco_credito exige data_credito para registrar o recebimento.")
    if not data_credito or status == INVOICE_STATUS_AGUARDANDO_RECEBIMENTO:
        return
    bank = invoice_import_counterparty(conn, banco_nome, "Banco de Crédito")
    amount = decimal_value(row["valor_invoice"])
    total_received = invoice_receipt_total(conn, invoice_id)
    total_written_off = decimal_value(conn.execute(
        "SELECT COALESCE(SUM(valor_moeda),0) FROM invoice_baixas WHERE invoice_id=?",
        (invoice_id,),
    ).fetchone()[0])
    if total_written_off > SALDO_TOLERANCE:
        return
    if total_received >= amount - SALDO_TOLERANCE:
        return
    remaining = amount - total_received
    conn.execute("""
        INSERT INTO recebimentos_invoice
            (invoice_id,banco_credito_id,data_credito,moeda,valor_moeda,documento,observacao)
        VALUES (?,?,?,?,?,?,?)
    """, (invoice_id, bank["id"] if bank else None, data_credito, row["moeda"], float(remaining), None, None))

def apply_invoice_import_rows(conn, rows, replace_existing=True, country_overrides=None,
                              competency_overrides=None, client_overrides=None, bank_overrides=None):
    resolve_invoice_import_companies(conn, rows)
    resolve_invoice_import_banks(conn, rows, bank_overrides=bank_overrides)
    ensure_invoice_import_clients(conn, rows, country_overrides=country_overrides,
                                  client_overrides=client_overrides)
    ensure_invoice_import_competencies(conn, rows, new_competency_overrides=competency_overrides)
    groups = {}
    for row in rows:
        groups.setdefault((row["cnpj"], row["numero_invoice"], row["tipo_documento"]), []).append(row)
    changed_invoices, changed_contracts = set(), set()
    inserted = updated = 0
    for key, group in groups.items():
        company = conn.execute("SELECT id FROM empresas WHERE cnpj=?", (key[0],)).fetchone()
        if not company:
            raise ValueError(f"A empresa com CNPJ {key[0]} não está cadastrada.")
        first = group[0]
        status_provided = first.get("status_provided", first.get("status") is not None)
        imported_status = first.get("status") if status_provided else None
        data_credito_provided = first.get(
            "data_credito_provided", first.get("data_credito") is not None
        )
        imported_data_credito = first.get("data_credito")
        if imported_status == INVOICE_STATUS_AGUARDANDO_RECEBIMENTO:
            imported_data_credito = None
        elif imported_status in INVOICE_STATUS_RECEBIDOS and not imported_data_credito:
            raise ValueError(
                f"Invoice {first['numero_invoice']}: data_credito é obrigatória quando o status é RECEBIDO AGUARDANDO CAMBIO ou AGUARDANDO CONTRATO."
            )
        cliente_id = first.get("cliente_id")
        current = conn.execute("""
            SELECT * FROM invoices WHERE empresa_id=? AND numero_invoice=? AND tipo_documento=?
        """, (company["id"], first["numero_invoice"], first["tipo_documento"])).fetchone()
        if current and not first.get("cliente_column_present"):
            cliente_id = current["cliente_id"]
            for row in group:
                row["cliente_id"] = cliente_id
        contract_id, contract_name = resolve_invoice_import_commercial_contract(
            conn, first, current=current
        )
        for row in group:
            row["contrato_comercial_id"] = contract_id
            row["contrato_comercial"] = contract_name
        banco_referenciado_nome = first.get("banco_referenciado")
        if (
            not first.get("banco_referenciado_column_present")
            and first.get("banco_credito")
            and first.get("data_credito")
            and imported_status != INVOICE_STATUS_AGUARDANDO_RECEBIMENTO
        ):
            banco_referenciado_nome = first["banco_credito"]
        banco_referenciado = invoice_import_counterparty(
            conn, banco_referenciado_nome, "Banco Referenciado"
        )
        banco_referenciado_id = banco_referenciado["id"] if banco_referenciado else None
        if current and not first.get("banco_referenciado_column_present"):
            banco_referenciado_id = current["banco_referenciado_id"] or banco_referenciado_id
        if current:
            summary = invoice_summary(conn, current["id"])
            if summary["linhagem"].get("numero_parcela") and decimal_value(first["valor_invoice"]) != decimal_value(current["valor_moeda"]):
                raise ValueError(
                    f"A Invoice desdobrada {first['numero_invoice']} não pode ter o valor alterado por importação."
                )
            central_header = conn.execute("""
                SELECT h.cliente_id, h.moeda
                FROM fechamentos_cambio f JOIN fechamentos h ON h.id=f.fechamento_id
                WHERE f.invoice_id=? LIMIT 1
            """, (current["id"],)).fetchone()
            if central_header and (
                central_header["cliente_id"] != cliente_id
                or central_header["moeda"] != first["moeda"]
            ):
                raise ValueError(
                    f"Invoice {first['numero_invoice']} pertence a um Fechamento centralizado e não pode mudar de Cliente ou moeda."
                )
            if decimal_value(first["valor_invoice"]) < (
                summary["total_recebido"] + summary["total_baixado"]
            ):
                raise ValueError(
                    f"Invoice {first['numero_invoice']} não pode ficar abaixo do total recebido e do saldo baixado."
                )
            if decimal_value(first["valor_invoice"]) < (
                summary["total_fechamentos"] + summary.get("total_operacoes_financeiras", 0)
            ):
                raise ValueError(f"Invoice {first['numero_invoice']} não pode ficar abaixo do total consumido por fechamentos e operações financeiras.")
            if first["moeda"] != current["moeda"] and (
                summary["total_recebido"] > SALDO_TOLERANCE or
                summary["total_baixado"] > SALDO_TOLERANCE or
                summary["total_cambio_legado"]
                + summary["total_fechamentos"]
                + summary.get("total_operacoes_financeiras", 0) > SALDO_TOLERANCE
            ):
                raise ValueError(f"Invoice {first['numero_invoice']} não pode mudar de moeda com recebimento ou câmbio vinculado.")
            updated += 1
            invoice_id = current["id"]
            if not data_credito_provided and current and imported_status != INVOICE_STATUS_AGUARDANDO_RECEBIMENTO:
                imported_data_credito = current["data_credito"]
            if status_provided:
                conn.execute("""
                    UPDATE invoices SET cliente_id=?, competencia_id=?, data_emissao=?, moeda=?, valor_moeda=?,
                        banco_referenciado_id=?, contrato_comercial=?, contrato_comercial_id=?, status=?, status_manual=1,
                        data_credito=?, observacao=? WHERE id=?
                """, (cliente_id, first["competencia_id"], first["data_emissao"], first["moeda"], first["valor_invoice"],
                      banco_referenciado_id, first["contrato_comercial"], first["contrato_comercial_id"], imported_status,
                      imported_data_credito, first["observacao"], invoice_id))
            else:
                conn.execute("""
                    UPDATE invoices SET cliente_id=?, competencia_id=?, data_emissao=?, moeda=?, valor_moeda=?,
                        banco_referenciado_id=?, contrato_comercial=?, contrato_comercial_id=?, data_credito=?, observacao=? WHERE id=?
                """, (cliente_id, first["competencia_id"], first["data_emissao"], first["moeda"], first["valor_invoice"],
                      banco_referenciado_id, first["contrato_comercial"], first["contrato_comercial_id"], imported_data_credito,
                      first["observacao"], invoice_id))
            old_contracts = [row[0] for row in conn.execute(
                "SELECT contrato_id FROM invoice_contrato_cambio WHERE invoice_id=?", (invoice_id,)
            ).fetchall()]
            if replace_existing:
                conn.execute("DELETE FROM invoice_contrato_cambio WHERE invoice_id=?", (invoice_id,))
                changed_contracts.update(old_contracts)
        else:
            inserted += 1
            cursor = conn.execute("""
                INSERT INTO invoices
                    (empresa_id,numero_invoice,tipo_documento,competencia_id,cliente_id,banco_referenciado_id,
                     data_emissao,moeda,valor_moeda,contrato_comercial,contrato_comercial_id,status,status_manual,
                     desdobramento_habilitado,data_credito,observacao)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (company["id"], first["numero_invoice"], first["tipo_documento"], first["competencia_id"], cliente_id,
                  banco_referenciado_id, first["data_emissao"], first["moeda"], first["valor_invoice"],
                  first["contrato_comercial"], first["contrato_comercial_id"],
                  imported_status or INVOICE_STATUS_AGUARDANDO_RECEBIMENTO,
                  1 if status_provided else 0, 1, imported_data_credito, first["observacao"]))
            invoice_id = cursor.lastrowid
        apply_invoice_import_receipt(conn, invoice_id, first, status=imported_status)
        allocation_total = sum((decimal_value(
            row.get("valor_alocado") if row.get("valor_alocado") is not None
            else row.get("legacy_valor_alocado")
        ) for row in group), Decimal("0"))
        summary_after_header = invoice_summary(conn, invoice_id)
        validate_invoice_balances(summary_after_header, replacement_cambio=allocation_total)
        allocation_by_contract = {}
        for row in group:
            if row["numero_contrato_cambio"]:
                allocation_by_contract.setdefault(row["numero_contrato_cambio"], []).append(row)
        for numero, contract_rows in allocation_by_contract.items():
            first_contract = contract_rows[0]
            bank = invoice_import_counterparty(conn, first_contract["banco_liquidacao"], "Banco de Liquidação")
            metadata = {
                "numero_contrato": numero, "banco_liquidacao_id": bank["id"] if bank else None,
                "banco_liquidacao": bank["nome"] if bank else None,
                "data_fechamento": first_contract["data_fechamento"],
                "data_liquidacao": first_contract["data_liquidacao"],
                "taxa_cambio": first_contract["taxa_cambio"],
                "observacao": first_contract["observacao"],
            }
            contract_id = contract_for_invoice(conn, {"moeda": first["moeda"]}, metadata)
            changed_contracts.add(contract_id)
            amount = sum((decimal_value(
                row.get("valor_alocado") if row.get("valor_alocado") is not None
                else row.get("legacy_valor_alocado")
            ) for row in contract_rows), Decimal("0"))
            conn.execute("""
                INSERT INTO invoice_contrato_cambio(invoice_id,contrato_id,valor_alocado,observacao)
                VALUES (?,?,?,?)
                ON CONFLICT(invoice_id,contrato_id) DO UPDATE SET valor_alocado=excluded.valor_alocado,
                    observacao=excluded.observacao
            """, (invoice_id, contract_id, float(amount), first_contract["observacao"]))
        changed_invoices.add(invoice_id)
    for contract_id in changed_contracts:
        if conn.execute("SELECT COUNT(*) FROM invoice_contrato_cambio WHERE contrato_id=?", (contract_id,)).fetchone()[0] \
           or conn.execute("SELECT COUNT(*) FROM fechamentos_cambio WHERE contrato_id=?", (contract_id,)).fetchone()[0] \
           or conn.execute("SELECT COUNT(*) FROM fechamentos WHERE contrato_id=?", (contract_id,)).fetchone()[0]:
            sync_contract_cache(conn, contract_id)
        elif not conn.execute("SELECT 1 FROM due_contratos WHERE contrato_id=?", (contract_id,)).fetchone():
            conn.execute("DELETE FROM contratos WHERE id=?", (contract_id,))
    for invoice_id in changed_invoices:
        sync_contracts_for_invoice(conn, invoice_id)
        refresh_invoice_status(conn, invoice_id)
    return {"inserted": inserted, "updated": updated, "invoices": len(changed_invoices)}

@app.route("/invoices/transferencias", methods=["GET", "POST"])
def transferencias_empresas():
    conn = db()
    if request.method == "POST":
        try:
            transfer_id = registrar_transferencia_empresa(conn, request.form)
            flash(f"Transferência #{transfer_id} registrada com sucesso.", "success")
            return redirect(url_for("transferencias_empresas"))
        except (ValueError, sqlite3.Error) as exc:
            conn.rollback()
            flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível registrar a transferência.", "danger")
        finally:
            conn.close()
        return redirect(url_for("transferencias_empresas"))

    for row in conn.execute("SELECT id FROM invoices").fetchall():
        refresh_invoice_status(conn, row["id"])
    conn.commit()
    origin_filter = request.args.get("empresa_origem_id")
    number_filter = (request.args.get("numero_invoice") or "").strip().casefold()
    currency_filter = (request.args.get("moeda") or "").strip().upper()
    eligible = []
    for row in conn.execute("SELECT id FROM invoices ORDER BY id DESC").fetchall():
        summary = invoice_summary(conn, row["id"])
        if not summary or summary["status"] not in {
            INVOICE_STATUS_AGUARDANDO_RECEBIMENTO,
            INVOICE_STATUS_RECEBIDA_AGUARDANDO_CAMBIO,
        }:
            continue
        if origin_filter and str(summary["empresa_id"]) != str(origin_filter):
            continue
        if number_filter and number_filter not in str(summary["numero_invoice"]).casefold():
            continue
        if currency_filter and str(summary["moeda"]).upper() != currency_filter:
            continue
        available = invoice_transfer_available(summary)
        if available <= SALDO_TOLERANCE:
            continue
        item = dict(summary)
        item["transfer_available"] = available
        item["competencias_destino"] = []
        eligible.append(item)
    destination_competencies = conn.execute("""
        SELECT c.id, c.empresa_id, c.descricao, c.data_inicial, c.data_final,
               e.apelido AS empresa_apelido, e.razao_social AS empresa_razao_social
        FROM competencias c JOIN empresas e ON e.id=c.empresa_id
        ORDER BY e.apelido, e.razao_social, c.data_inicial DESC, c.id DESC
    """).fetchall()
    companies = conn.execute(
        "SELECT id, razao_social, apelido, cnpj FROM empresas ORDER BY " + empresa_order_sql()
    ).fetchall()
    history_headers = conn.execute("""
        SELECT t.*, eo.apelido AS origem_apelido, eo.razao_social AS origem_razao_social,
               ed.apelido AS destino_apelido, ed.razao_social AS destino_razao_social
        FROM transferencias_empresas t
        JOIN empresas eo ON eo.id=t.empresa_origem_id
        JOIN empresas ed ON ed.id=t.empresa_destino_id
        ORDER BY t.data_transferencia DESC, t.id DESC
    """).fetchall()
    history = []
    for header in history_headers:
        data = dict(header)
        data["items"] = [dict(item) for item in conn.execute("""
            SELECT * FROM transferencias_empresas_itens
            WHERE transferencia_id=? ORDER BY id
        """, (header["id"],)).fetchall()]
        history.append(data)
    currencies = sorted({str(item["moeda"]).upper() for item in eligible})
    conn.close()
    return render_template(
        "invoice_transferencias.html",
        eligible_invoices=eligible,
        empresas=companies,
        competencias_destino=destination_competencies,
        transferencias=history,
        moedas=currencies,
        filters=request.args,
    )


@app.route("/invoices/transferencias/<int:transferencia_id>/estornar", methods=["POST"])
def estornar_transferencia(transferencia_id):
    conn = db()
    try:
        estornar_transferencia_empresa(conn, transferencia_id, request.form.get("motivo_estorno"))
        flash(f"Transferência #{transferencia_id} estornada; a linhagem histórica foi preservada.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível estornar a transferência.", "danger")
    finally:
        conn.close()
    return redirect(url_for("transferencias_empresas"))


def invoice_filter_query(args):
    where, params = [], []
    global_clause, global_params = global_context_sql("invoice", g.global_context)
    if global_clause:
        where.append(global_clause)
        params.extend(global_params)
    if args.get("numero_invoice"):
        where.append("i.numero_invoice LIKE ?"); params.append(f"%{args['numero_invoice'].strip()}%")
    if args.get("contrato_comercial"):
        where.append("i.contrato_comercial LIKE ?"); params.append(f"%{args['contrato_comercial'].strip()}%")
    if args.get("tipo_documento"):
        where.append("i.tipo_documento=?"); params.append(args["tipo_documento"].strip().upper())
    if args.get("empresa_id"):
        where.append("i.empresa_id=?"); params.append(form_record_id(args["empresa_id"]))
    if args.get("cliente_id"):
        where.append("i.cliente_id=?"); params.append(form_record_id(args["cliente_id"]))
    if args.get("competencia_id"):
        where.append("i.competencia_id=?"); params.append(form_record_id(args["competencia_id"]))
    if args.get("moeda"):
        where.append("i.moeda=?"); params.append(args["moeda"].strip().upper())
    if args.get("status"):
        try:
            status_filter = normalize_invoice_status(args["status"])
            where.append("i.status=?"); params.append(status_filter)
        except ValueError:
            flash("Status de Invoice invalido.", "danger")
    try:
        if args.get("data_de"):
            where.append("i.data_emissao>=?"); params.append(parse_date(args["data_de"]))
        if args.get("data_ate"):
            where.append("i.data_emissao<=?"); params.append(parse_date(args["data_ate"]))
    except ValueError as exc:
        flash(str(exc), "danger")
    clause = " WHERE " + " AND ".join(where) if where else ""
    return clause, params


def invoice_sorting(args):
    sort_fields = {
        "numero_invoice": ("i.numero_invoice", "text"),
        "contrato_comercial": ("i.contrato_comercial", "text"),
        "tipo_documento": ("i.tipo_documento", "text"),
        "competencia_id": ("i.competencia_id", "number"),
        "data_emissao": ("i.data_emissao", "date"),
        "moeda": ("i.moeda", "text"),
        "valor_moeda": ("i.valor_moeda", "number"),
        "status": ("i.status", "text"),
    }
    sort, direction, sort_links = build_sorting(
        args, sort_fields, default_sort="data_emissao", default_direction="DESC"
    )
    return sort_fields, sort, direction, sort_links


@app.route("/invoices")
def lista_invoices():
    filters = {key: value for key, value in request.args.items() if key not in {"sort", "direction", "page"} and value}
    clause, params = invoice_filter_query(request.args)
    sort_fields, sort, direction, sort_links = invoice_sorting(request.args)
    conn = db()
    for row in conn.execute("SELECT id FROM invoices").fetchall():
        refresh_invoice_status(conn, row["id"])
    conn.commit()
    total_records = conn.execute(f"SELECT COUNT(*) FROM invoices i{clause}", params).fetchone()[0]
    total = invoice_mother_count(conn, clause, params)
    pagination = build_pagination(request.args, total_records, endpoint="lista_invoices")
    order_sql = (
        f"{sort_sql_term(sort_fields[sort][0], direction, sort_fields[sort][1])}, "
        f"{empresa_order_sql('e')}, i.id {direction}"
        if request.args.get("sort") in sort_fields
        else f"{empresa_order_sql('e')}, i.data_emissao {direction}, i.id DESC"
    )
    rows = conn.execute(f"""
        SELECT i.id FROM invoices i
        LEFT JOIN empresas e ON e.id=i.empresa_id
        {clause}
        ORDER BY {order_sql}
        LIMIT ? OFFSET ?
    """, params + [pagination["per_page"], pagination["offset"]]).fetchall()
    invoices = []
    for row in rows:
        item = invoice_summary(conn, row["id"])
        invoices.append(item)
    empresas = conn.execute("SELECT id,razao_social,apelido,cnpj,prioridade FROM empresas ORDER BY " + empresa_order_sql()).fetchall()
    clientes = clientes_for_form(conn)
    competencias = competencias_for_empresa(conn, None)
    contrapartes = contrapartes_for_form(conn)
    moedas = [row[0] for row in conn.execute("SELECT DISTINCT moeda FROM invoices ORDER BY moeda").fetchall()]
    conn.commit(); conn.close()
    return render_template("invoices.html", invoices=invoices, total=total,
                           filters=filters, empresas=empresas, clientes=clientes, competencias=competencias,
                           contrapartes=contrapartes, moedas=moedas,
                           invoice_statuses=INVOICE_STATUS_LABELS, sort=sort, direction=direction,
                           sort_links=sort_links, pagination=pagination)


def eligible_invoice_sorting(args):
    sort_fields = {
        "numero_invoice": "numero_invoice",
        "empresa": "empresa_apelido",
        "cliente": "cliente_nome",
        "banco_credito": "banco_credito_nome",
        "moeda": "moeda",
        "total_recebido": "total_recebido",
        "valor_fechamento": "valor_fechamento",
    }
    return (sort_fields, *build_sorting(
        args,
        sort_fields,
        sort_param="eligible_sort",
        direction_param="eligible_direction",
        page_param="eligible_page",
        default_sort="numero_invoice",
        default_direction="ASC",
    ))


def sort_eligible_invoices(invoices, sort, direction):
    if not sort:
        return invoices
    key = eligible_invoice_sorting({})[0][sort]

    def value(item):
        raw = item.get(key)
        if sort == "empresa":
            raw = raw or item.get("empresa_razao_social")
        if isinstance(raw, str):
            return raw.casefold()
        return raw

    populated = [item for item in invoices if value(item) not in (None, "")]
    empty = [item for item in invoices if value(item) in (None, "")]
    reverse = direction == "DESC"
    populated.sort(key=lambda item: (value(item), item["id"]), reverse=reverse)
    empty.sort(key=lambda item: item["id"], reverse=reverse)
    return populated + empty


def central_closing_page_data(conn, closing_filters=None, closing_pagination=None,
                              closing_sort=None, closing_direction="DESC",
                              global_context=None):
    eligible = []
    invoice_global, invoice_params = global_context_sql("invoice", global_context or {})
    invoice_where = f" WHERE {invoice_global}" if invoice_global else ""
    for row in conn.execute(
        "SELECT i.id FROM invoices i" + invoice_where + " ORDER BY i.numero_invoice, i.id",
        invoice_params,
    ).fetchall():
        try:
            eligible.append(central_closing_invoice(conn, row["id"]))
        except ValueError:
            continue
    return {
        "eligible_invoices": eligible,
        "clientes": clientes_for_form(conn),
        "contrapartes": contrapartes_for_form(conn),
        "fechamentos": central_closing_headers(
            conn, closing_filters, closing_pagination,
            closing_sort, closing_direction, global_context,
        ),
        "operacoes_financeiras": financial_operation_headers(conn),
        "financiamentos_exportacao": financiamento_opcoes_registro(conn),
        "moedas": [row[0] for row in conn.execute(
            "SELECT DISTINCT moeda FROM invoices ORDER BY moeda"
        ).fetchall()],
    }


@app.route("/invoices/fechamentos")
def gestao_fechamentos_invoices():
    closing_filter_error = None
    try:
        closing_filter_context = central_closing_filter_context(request.args)
        closing_query = closing_filter_context["query"]
        closing_filters = closing_filter_context["raw"]
    except ValueError as exc:
        closing_filter_error = str(exc)
        closing_query = {"_no_results": True}
        closing_filters = {
            "cliente_id": (request.args.get("fechamento_cliente_id", "") or "").strip(),
            "data_fechamento_de": (request.args.get("fechamento_data_de", "") or "").strip(),
            "data_fechamento_ate": (request.args.get("fechamento_data_ate", "") or "").strip(),
            "data_liquidacao_de": (request.args.get("liquidacao_data_de", "") or "").strip(),
            "data_liquidacao_ate": (request.args.get("liquidacao_data_ate", "") or "").strip(),
            "banco_liquidacao_id": (
                request.args.get("fechamento_banco_liquidacao_id", "") or ""
            ).strip(),
        }
        flash(closing_filter_error, "danger")
    conn = db()
    _, closing_sort, closing_direction, closing_sort_links = central_closing_sorting(request.args)
    _, eligible_sort, eligible_direction, eligible_sort_links = eligible_invoice_sorting(request.args)
    try:
        closing_total = central_closing_headers_count(
            conn, closing_query, global_context=g.global_context
        )
        closing_pagination = build_pagination(
            request.args, closing_total, page_param="fechamentos_page",
            endpoint="gestao_fechamentos_invoices",
        )
        data = central_closing_page_data(
            conn, closing_query, closing_pagination,
            closing_sort, closing_direction,
            g.global_context,
        )
    finally:
        conn.close()
    filters = {
        "cliente_id": request.args.get("cliente_id", ""),
        "banco_credito_id": request.args.get("banco_credito_id", ""),
        "moeda": (request.args.get("moeda") or "").strip().upper(),
        "numero_invoice": (request.args.get("numero_invoice") or "").strip(),
    }
    data["eligible_invoices"] = [
        invoice for invoice in data["eligible_invoices"]
        if (not filters["cliente_id"] or str(invoice["cliente_id"]) == filters["cliente_id"])
        and (not filters["banco_credito_id"] or str(invoice["banco_credito_id"]) == filters["banco_credito_id"])
        and (not filters["moeda"] or invoice["moeda"] == filters["moeda"])
        and (not filters["numero_invoice"] or filters["numero_invoice"].casefold() in str(invoice["numero_invoice"]).casefold())
    ]
    data["eligible_invoices"] = sort_eligible_invoices(
        data["eligible_invoices"], eligible_sort, eligible_direction
    )
    eligible_pagination = build_pagination(
        request.args, len(data["eligible_invoices"]), page_param="eligible_page",
        endpoint="gestao_fechamentos_invoices",
    )
    start = eligible_pagination["offset"]
    end = start + eligible_pagination["per_page"]
    data["eligible_invoices"] = data["eligible_invoices"][start:end]
    return render_template(
        "invoice_fechamentos.html",
        filters=filters,
        closing_filters=closing_filters,
        closing_context_args=central_closing_context_args(request.args),
        closing_filter_error=closing_filter_error,
        eligible_pagination=eligible_pagination,
        eligible_sort=eligible_sort,
        eligible_direction=eligible_direction,
        eligible_sort_links=eligible_sort_links,
        closing_pagination=closing_pagination,
        closing_sort=closing_sort,
        closing_direction=closing_direction,
        closing_sort_links=closing_sort_links,
        **data,
    )


@app.route("/invoices/fechamentos/relatorio")
def relatorio_fechamentos_invoices():
    try:
        context = central_closing_report_context(request.args)
    except ValueError as exc:
        return str(exc), 400
    return render_template("invoice_fechamentos_relatorio.html", **context)


@app.route("/invoices/fechamentos/preview", methods=["POST"])
def previsualizar_fechamentos_invoices():
    conn = db()
    try:
        groups = central_closing_groups(
            conn, request.form.getlist("selected_ids"),
            request.form.get("data_fechamento"), request.form.get("data_liquidacao"),
            request.form.get("taxa_cambio"),
            request.form.get("banco_liquidacao_id"),
            amounts=closing_amounts_from_form(request.form),
            categoria_cambio=request.form.get("categoria_cambio"),
            previsao_embarque_dias=request.form.get("previsao_embarque_dias"),
        )
        form_data = {
            "data_fechamento": request.form.get("data_fechamento", ""),
            "data_liquidacao": request.form.get("data_liquidacao", ""),
            "taxa_cambio": request.form.get("taxa_cambio", ""),
            "banco_liquidacao_id": request.form.get("banco_liquidacao_id", ""),
            "regra_conversao_brl": groups[0]["regra_conversao_brl"] if groups else CONVERSION_RULE_DEFAULT,
            "categoria_cambio": request.form.get("categoria_cambio", ""),
            "previsao_embarque_dias": str(groups[0]["previsao_embarque_dias"])
            if groups and groups[0]["previsao_embarque_dias"] is not None
            else "",
            "selected_ids": request.form.getlist("selected_ids"),
        }
    except ValueError as exc:
        conn.close()
        flash(str(exc), "danger")
        return redirect(url_for("gestao_fechamentos_invoices"))
    conn.close()
    return render_template("invoice_fechamentos_preview.html", groups=groups, form_data=form_data)


@app.route("/invoices/fechamentos", methods=["POST"])
def registrar_fechamentos_invoices():
    conn = db()
    created_ids = []
    invoice_ids = set()
    split_children = {}
    try:
        conn.execute("BEGIN IMMEDIATE")
        groups = central_closing_groups(
            conn, request.form.getlist("selected_ids"),
            request.form.get("data_fechamento"), request.form.get("data_liquidacao"),
            request.form.get("taxa_cambio"),
            request.form.get("banco_liquidacao_id"),
            amounts=closing_amounts_from_form(request.form),
            categoria_cambio=request.form.get("categoria_cambio"),
            previsao_embarque_dias=request.form.get("previsao_embarque_dias"),
        )
        for group in groups:
            cursor = conn.execute("""
                INSERT INTO fechamentos
                    (cliente_id,banco_credito_id,moeda,data_fechamento,data_liquidacao,
                     categoria_cambio,banco_liquidacao_id,taxa_cambio,valor_brl,
                     previsao_embarque_dias)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """, (
                group["cliente_id"], group["banco_credito_id"], group["moeda"],
                group["data_fechamento"], group["data_liquidacao"],
                group["categoria_cambio"], group["banco_liquidacao_id"],
                float(group["taxa_cambio"]),
                float(group["valor_brl"]),
                group["previsao_embarque_dias"],
            ))
            fechamento_id = cursor.lastrowid
            number = request.form.get(
                f"numero_contrato_grupo_{group['banco_credito_id']}_{group['moeda']}"
            )
            if number is None:
                number = request.form.get(f"numero_contrato_{group['index']}")
            if number is None and len(groups) == 1:
                number = request.form.get("numero_contrato")
            contrato_id = create_central_closing_contract(conn, group, number)
            if contrato_id:
                conn.execute("UPDATE fechamentos SET contrato_id=? WHERE id=?", (contrato_id, fechamento_id))
            for item in group["invoices"]:
                if item["fechamento_parcial"]:
                    source_summary = invoice_summary(conn, item["id"])
                    split_children[item["id"]] = split_invoice_for_closing(
                        conn, source_summary, item["valor_moeda"]
                    )
                conn.execute("""
                    INSERT INTO fechamentos_cambio
                        (invoice_id,contrato_id,moeda,valor_moeda,data_fechamento,observacao,fechamento_id)
                    VALUES (?,?,?,?,?,?,?)
                """, (
                    item["id"], None, group["moeda"], float(item["valor_moeda"]),
                    group["data_fechamento"], "Gestão centralizada de Fechamentos", fechamento_id,
                ))
                invoice_ids.add(item["id"])
            if contrato_id:
                sync_contract_cache(conn, contrato_id)
            created_ids.append(fechamento_id)
        for invoice_id in invoice_ids:
            if invoice_id in split_children:
                refresh_invoice_status(conn, invoice_id, force=True)
                refresh_invoice_status(conn, split_children[invoice_id], force=True)
            else:
                refresh_invoice_status_after_closing(conn, invoice_id)
        conn.commit()
        flash("Fechamento(s) registrado(s): " + ", ".join(map(str, created_ids)) + ".", "success")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("Não foi possível registrar os Fechamentos. Verifique os números de Contrato e tente novamente.", "danger")
    except sqlite3.Error:
        conn.rollback()
        flash("Não foi possível registrar os Fechamentos; nenhuma alteração foi mantida.", "danger")
    finally:
        conn.close()
    return redirect(url_for("gestao_fechamentos_invoices"))


@app.route("/invoices/operacoes-financeiras", methods=["POST"])
def registrar_operacoes_financeiras():
    conn = db()
    created_ids = []
    invoice_ids = set()
    split_children = {}
    try:
        conn.execute("BEGIN IMMEDIATE")
        groups = financial_operation_groups(
            conn, request.form.getlist("selected_ids"),
            data_liquidacao=request.form.get("data_liquidacao"),
            taxa_cambio=request.form.get("taxa_cambio"),
            banco_liquidacao_id=request.form.get("banco_liquidacao_id"),
            amounts=financial_operation_amounts_from_form(request.form),
            expenses=financial_operation_expenses_from_form(request.form),
            categoria_operacao=request.form.get("categoria_operacao"),
        )
        for group in groups:
            financing_key = (
                f"financiamento_id_grupo_{group['banco_credito_id']}_"
                f"{group['moeda']}"
            )
            financing = financiamento_validar_registro(
                conn,
                request.form.get(financing_key),
                group,
                group["categoria_operacao"],
                group["amortizacao_principal_moeda"],
            )
            number = financing["numero_identificador"]
            empresa_id = next(
                item["empresa_id"] for item in group["invoices"]
            )
            cursor = conn.execute("""
                INSERT INTO operacoes_financeiras
                    (numero_operacao,cliente_id,empresa_id,banco_credito_id,moeda,categoria_operacao,
                     numero_contrato_cambio,data_contratacao,valor_contratado_moeda,taxa_contratada,
                     valor_contratado_brl,data_fechamento,data_liquidacao,banco_liquidacao_id,
                     taxa_cambio,valor_brl,despesas_banco_intermediario_usd,
                     despesas_banco_intermediario_brl,status,origem,
                     financiamento_exportacao_id)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                number, group["cliente_id"], empresa_id, group["banco_credito_id"], group["moeda"],
                group["categoria_operacao"], None, group["data_fechamento"],
                float(group["valor_moeda"]), float(group["taxa_cambio"]),
                float(group["valor_brl"]), group["data_fechamento"],
                group["data_liquidacao"], group["banco_liquidacao_id"],
                float(group["taxa_cambio"]), float(group["valor_brl"]),
                float(group["despesas_banco_intermediario_usd"]),
                float(group["despesas_banco_intermediario_brl"]),
                FINANCIAMENTO_STATUS_LIQUIDADA, FINANCIAMENTO_ORIGEM_LEGADO,
                financing["id"],
            ))
            operation_id = cursor.lastrowid
            conn.execute("""
                INSERT INTO operacoes_financeiras_liquidacoes
                    (operacao_financeira_id,data_liquidacao,taxa_liquidacao,
                     valor_liquidado_moeda,valor_liquidado_brl,observacao)
                VALUES (?,?,?,?,?,?)
            """, (
                operation_id, group["data_liquidacao"], float(group["taxa_cambio"]),
                float(group["valor_moeda"]), float(group["valor_brl"]),
                "Liquidação histórica do fluxo legado de Invoice",
            ))
            for item in group["invoices"]:
                if item["fechamento_parcial"]:
                    source_summary = invoice_summary(conn, item["id"])
                    split_children[item["id"]] = split_invoice_for_closing(
                        conn, source_summary, item["valor_moeda"],
                        allocation_label="liquidação financeira",
                    )
                conn.execute("""
                    INSERT INTO operacoes_financeiras_invoices
                        (operacao_financeira_id,invoice_id,moeda,valor_moeda)
                    VALUES (?,?,?,?)
                """, (
                    operation_id, item["id"], group["moeda"], float(item["valor_moeda"]),
                ))
                invoice_ids.add(item["id"])
            created_ids.append(operation_id)
        for invoice_id in invoice_ids:
            if invoice_id in split_children:
                refresh_invoice_status(conn, invoice_id, force=True)
                refresh_invoice_status(conn, split_children[invoice_id], force=True)
            else:
                refresh_invoice_status_after_closing(conn, invoice_id)
        conn.commit()
        flash(
            "Liquidação(ões) financeira(s) registrada(s): "
            + ", ".join(map(str, created_ids)) + ".", "success"
        )
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("Não foi possível registrar as liquidações financeiras. Verifique as Invoices selecionadas e tente novamente.", "danger")
    except sqlite3.Error:
        conn.rollback()
        flash("Não foi possível registrar as liquidações financeiras; nenhuma alteração foi mantida.", "danger")
    finally:
        conn.close()
    return redirect(url_for("gestao_fechamentos_invoices"))


@app.route("/invoices/operacoes-financeiras/<int:operacao_id>")
def detalhe_operacao_financeira(operacao_id):
    conn = db()
    detail = financial_operation_detail(conn, operacao_id)
    contrapartes = contrapartes_for_form(conn)
    conn.close()
    if not detail:
        return "Liquidação financeira não encontrada", 404
    return render_template(
        "invoice_operacao_financeira_detalhe.html",
        operacao=detail,
        contrapartes=contrapartes,
        categorias=OPERACAO_FINANCEIRA_CATEGORIAS,
    )


@app.route("/invoices/operacoes-financeiras/<int:operacao_id>/editar", methods=["POST"])
def editar_operacao_financeira(operacao_id):
    conn = db()
    invoice_ids = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        detail = financial_operation_detail(conn, operacao_id)
        if not detail:
            raise ValueError("Liquidação financeira não encontrada.")
        category = normalize_operacao_financeira_category(
            request.form.get("categoria_operacao"),
            display_label="liquidação financeira",
        )
        if detail.get("financiamento_exportacao_id"):
            if not detail.get("financiamento_id"):
                raise ValueError(
                    "O financiamento de origem vinculado não foi encontrado."
                )
            if category != detail.get("financiamento_categoria"):
                raise ValueError(
                    "A modalidade do financiamento de origem deve ser igual à da liquidação financeira."
                )
            number = (
                normalize_operacao_financeira_number(
                    detail.get("financiamento_numero_contrato"),
                    required=False,
                    display_label="liquidação financeira",
                )
                or str(detail["financiamento_id"])
            )
        else:
            number = normalize_operacao_financeira_number(
                request.form.get("numero_operacao"),
                display_label="liquidação financeira",
            )
        data_liquidacao = parse_date(request.form.get("data_liquidacao"))
        if not data_liquidacao:
            raise ValueError("A Data de Liquida\u00e7\u00e3o \u00e9 obrigat\u00f3ria.")
        data_fechamento = data_liquidacao
        rate = parse_exchange_rate(request.form.get("taxa_cambio"))
        bank = resolve_counterparty(
            conn, request.form.get("banco_liquidacao_id"), required=True
        )
        rule = normalize_conversion_rule(bank["regra_conversao_brl"])
        expense = validate_financial_operation_expense(
            request.form.get("despesas_banco_intermediario_usd") or "0",
            detail["valor_moeda"],
            detail["moeda"],
        )
        value_brl = closing_brl_value(detail["valor_moeda"], rate, rule)
        expense_brl = closing_brl_value(expense, rate, rule)
        conn.execute("""
            UPDATE operacoes_financeiras
            SET numero_operacao=?, categoria_operacao=?, data_fechamento=?,
                data_liquidacao=?, banco_liquidacao_id=?, taxa_cambio=?, valor_brl=?,
                despesas_banco_intermediario_usd=?,
                despesas_banco_intermediario_brl=?,
                updated_at=CURRENT_TIMESTAMP
            WHERE id=?
        """, (
            number, category, data_fechamento, data_liquidacao, bank["id"],
            float(rate), float(value_brl), float(expense), float(expense_brl),
            operacao_id,
        ))
        invoice_ids = [item["invoice_id"] for item in detail["items"]]
        for invoice_id in invoice_ids:
            refresh_invoice_status(conn, invoice_id)
        conn.commit()
        flash(f"Liquidação financeira {operacao_id} atualizada com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível atualizar a liquidação financeira.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_operacao_financeira", operacao_id=operacao_id))


@app.route("/invoices/operacoes-financeiras/<int:operacao_id>/excluir", methods=["POST"])
def excluir_operacao_financeira(operacao_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        detail = financial_operation_detail(conn, operacao_id)
        if not detail:
            raise ValueError("Liquidação financeira não encontrada.")
        invoice_ids = [item["invoice_id"] for item in detail["items"]]
        conn.execute("DELETE FROM operacoes_financeiras WHERE id=?", (operacao_id,))
        for invoice_id in invoice_ids:
            refresh_invoice_status(conn, invoice_id, force=True)
        conn.commit()
        flash(f"Liquidação financeira {operacao_id} excluída com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível excluir a liquidação financeira.", "danger")
    finally:
        conn.close()
    return redirect(url_for("gestao_fechamentos_invoices"))


def financiamento_filtros(args):
    filtros = {
        "categoria_operacao": (args.get("categoria_operacao") or "").strip().upper(),
        "empresa_id": form_record_id(args.get("empresa_id")),
        "banco_credito_id": form_record_id(args.get("banco_credito_id")),
        "numero_contrato_cambio": (args.get("numero_contrato_cambio") or "").strip(),
        "moeda": normalized_currency_code(args.get("moeda")),
        "status": (args.get("status") or "").strip().upper(),
        "data_contratacao_de": (args.get("data_contratacao_de") or "").strip(),
        "data_contratacao_ate": (args.get("data_contratacao_ate") or "").strip(),
        "data_liquidacao_de": (args.get("data_liquidacao_de") or "").strip(),
        "data_liquidacao_ate": (args.get("data_liquidacao_ate") or "").strip(),
    }
    where, params = ["o.origem=?"], [FINANCIAMENTO_ORIGEM]
    if filtros["categoria_operacao"]:
        if filtros["categoria_operacao"] not in OPERACAO_FINANCEIRA_CATEGORIAS:
            raise ValueError("Selecione uma modalidade válida: ACC, ACE ou PPE.")
        where.append("o.categoria_operacao=?")
        params.append(filtros["categoria_operacao"])
    if filtros["empresa_id"]:
        where.append("o.empresa_id=?")
        params.append(filtros["empresa_id"])
    if filtros["banco_credito_id"]:
        where.append("o.banco_credito_id=?")
        params.append(filtros["banco_credito_id"])
    if filtros["numero_contrato_cambio"]:
        where.append("o.numero_contrato_cambio LIKE ?")
        params.append(f"%{filtros['numero_contrato_cambio']}%")
    if filtros["moeda"]:
        where.append("o.moeda=?")
        params.append(filtros["moeda"])
    if filtros["status"]:
        if filtros["status"] not in FINANCIAMENTO_STATUS_OPTIONS:
            raise ValueError("Selecione um status válido.")
        where.append("o.status=?")
        params.append(filtros["status"])
    for key, column, operator in (
        ("data_contratacao_de", "o.data_contratacao", ">="),
        ("data_contratacao_ate", "o.data_contratacao", "<="),
    ):
        if filtros[key]:
            filtros[key] = parse_date(filtros[key])
            where.append(f"{column} {operator}?")
            params.append(filtros[key])
    for key, operator in (
        ("data_liquidacao_de", ">="),
        ("data_liquidacao_ate", "<="),
    ):
        if filtros[key]:
            filtros[key] = parse_date(filtros[key])
            where.append(
                "EXISTS (SELECT 1 FROM operacoes_financeiras_liquidacoes lf "
                "WHERE lf.operacao_financeira_id=o.id AND lf.data_liquidacao "
                + operator + "?)"
            )
            params.append(filtros[key])
    return filtros, where, params


def financiamento_sorting(args):
    fields = {
        "id": ("o.id", "number"),
        "modalidade": ("o.categoria_operacao", "text"),
        "empresa": ("e.apelido", "text"),
        "contrato": ("o.numero_contrato_cambio", "text"),
        "data_contratacao": ("o.data_contratacao", "date"),
        "moeda": ("o.moeda", "text"),
        "valor_contratado": ("o.valor_contratado_moeda", "number"),
        "valor_liquidado": ("COALESCE(SUM(l.valor_liquidado_moeda),0)", "number"),
        "status": ("o.status", "text"),
    }
    return fields, *build_sorting(
        args, fields, default_sort="data_contratacao", default_direction="DESC"
    )


def financiamento_decorate_row(row):
    data = dict(row)
    for key in (
        "valor_contratado_moeda", "valor_contratado_brl",
        "valor_liquidado_moeda", "valor_liquidado_brl",
    ):
        data[key] = decimal_value(data.get(key))
    data["possui_conversao_contratada_brl"] = data.get("taxa_contratada") is not None
    return data


def financiamento_form_context(conn, operation=None):
    empresas, _ = empresas_for_form(conn)
    return {
        "empresas": empresas,
        "contrapartes": contrapartes_for_form(conn),
        "clientes": clientes_for_form(conn),
        "moedas": financiamento_moedas(conn),
        "categorias": OPERACAO_FINANCEIRA_CATEGORIAS,
        "status_options": FINANCIAMENTO_STATUS_OPTIONS,
    }


@app.route("/financiamento-exportacoes", methods=["GET", "POST"])
def lista_financiamento_exportacoes():
    if request.method == "POST":
        return novo_financiamento_exportacao()
    try:
        filtros, where, params = financiamento_filtros(request.args)
        fields, sort, direction, sort_links = financiamento_sorting(request.args)
    except ValueError as exc:
        flash(str(exc), "danger")
        filtros, where, params = financiamento_filtros({})
        fields, sort, direction, sort_links = financiamento_sorting({})
    clause = " WHERE " + " AND ".join(where) if where else ""
    conn = db()
    total = conn.execute(
        "SELECT COUNT(*) FROM operacoes_financeiras o " + clause, params
    ).fetchone()[0]
    pagination = build_pagination(
        request.args, total, endpoint="lista_financiamento_exportacoes"
    )
    if request.args.get("sort") in fields:
        order = (
            f"{sort_sql_term(fields[sort][0], direction, fields[sort][1])}, "
            f"o.id {direction}"
        )
    else:
        order = "o.data_contratacao DESC, o.id DESC"
    rows = conn.execute(f"""
        SELECT o.*, e.apelido AS empresa_apelido, e.razao_social AS empresa_razao_social,
               e.cnpj AS empresa_cnpj, COALESCE(cp.nome, cl.nome) AS banco_credito_nome,
               COALESCE(SUM(l.valor_liquidado_moeda),0) AS valor_liquidado_moeda,
               COALESCE(SUM(l.valor_liquidado_brl),0) AS valor_liquidado_brl,
               MAX(l.data_liquidacao) AS data_liquidacao_ultima
          FROM operacoes_financeiras o
          LEFT JOIN empresas e ON e.id=o.empresa_id
          LEFT JOIN clientes cl ON cl.id=o.cliente_id
          LEFT JOIN contrapartes cp ON cp.id=o.banco_credito_id
          LEFT JOIN operacoes_financeiras_liquidacoes l
                 ON l.operacao_financeira_id=o.id
          {clause}
         GROUP BY o.id
         ORDER BY {order}
         LIMIT ? OFFSET ?
    """, params + [pagination["per_page"], pagination["offset"]]).fetchall()
    context = financiamento_form_context(conn)
    conn.close()
    return render_template(
        "financiamentos_exportacao.html",
        operacoes=[financiamento_decorate_row(row) for row in rows],
        total=total, filtros=filtros, sort=sort, direction=direction,
        sort_links=sort_links, pagination=pagination, **context,
    )


def render_financiamento_form(conn, operation=None, error=None):
    context = financiamento_form_context(conn, operation)
    return render_template(
        "financiamento_exportacao_form.html",
        operacao=operation, error=error, **context,
    )


@app.route("/financiamento-exportacoes/nova", methods=["GET", "POST"])
def novo_financiamento_exportacao():
    conn = db()
    if request.method == "GET":
        response = render_financiamento_form(conn)
        conn.close()
        return response
    try:
        conn.execute("BEGIN IMMEDIATE")
        values = financiamento_parse_form(request.form, conn)
        cursor = conn.execute("""
            INSERT INTO operacoes_financeiras
                (empresa_id,cliente_id,banco_credito_id,moeda,categoria_operacao,
                 moeda_liberacao_recurso,
                 numero_contrato_cambio,data_contratacao,data_limite_liquidacao,
                 valor_contratado_moeda,
                 taxa_contratada,valor_contratado_brl,data_fechamento,
                 taxa_cambio,valor_brl,status,observacao,origem)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, (
            values["empresa_id"], values["cliente_id"], values["banco_credito_id"], values["moeda"],
            values["categoria_operacao"], values["moeda_liberacao_recurso"],
            values["numero_contrato_cambio"],
            values["data_contratacao"], values["data_limite_liquidacao"],
            float(values["valor_contratado_moeda"]),
            float(values["taxa_contratada"]) if values["taxa_contratada"] is not None else None,
            float(values["valor_contratado_brl"]), values["data_contratacao"],
            float(values["taxa_cambio"]) if values["taxa_cambio"] is not None else None,
            float(values["valor_brl"]) if values["valor_brl"] is not None else None,
            FINANCIAMENTO_STATUS_ABERTA,
            values["observacao"], FINANCIAMENTO_ORIGEM,
        ))
        operacao_id = cursor.lastrowid
        financiamento_auditar(conn, operacao_id, "CRIACAO", None, values)
        conn.commit()
        flash("Operação Financeira cadastrada com sucesso.", "success")
        return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        response = render_financiamento_form(
            conn, error=str(exc) if isinstance(exc, ValueError) else "Não foi possível cadastrar a operação."
        )
        conn.close()
        return response, 400 if isinstance(exc, ValueError) else 500
    finally:
        if conn:
            try:
                conn.close()
            except sqlite3.Error:
                pass


@app.route("/financiamento-exportacoes/<int:operacao_id>/editar", methods=["GET", "POST"])
def editar_financiamento_exportacao(operacao_id):
    conn = db()
    operation = conn.execute(
        "SELECT * FROM operacoes_financeiras WHERE id=? AND origem=?",
        (operacao_id, FINANCIAMENTO_ORIGEM),
    ).fetchone()
    if not operation:
        conn.close()
        return "Operação Financeira não encontrada", 404
    if request.method == "GET":
        response = render_financiamento_form(conn, operation)
        conn.close()
        return response
    try:
        conn.execute("BEGIN IMMEDIATE")
        values = financiamento_parse_form(request.form, conn, operation)
        liquidated, _ = financiamento_operation_total_liquidado(conn, operacao_id)
        contract_linked = financiamento_operation_contract_total(conn, operacao_id)
        if values["valor_contratado_moeda"] < liquidated + contract_linked - SALDO_TOLERANCE:
            raise ValueError("O valor contratado não pode ser menor que as liquidações e os contratos vinculados.")
        for table, column in (
            ("operacoes_financeiras_invoices", "valor_moeda"),
            ("operacoes_financeiras_dues", "valor_vinculado"),
            ("operacoes_financeiras_contratos", "valor_vinculado"),
        ):
            linked = decimal_value(conn.execute(
                f"SELECT COALESCE(SUM({column}),0) FROM {table} WHERE operacao_financeira_id=?",
                (operacao_id,),
            ).fetchone()[0])
            if values["valor_contratado_moeda"] < linked - SALDO_TOLERANCE:
                raise ValueError("O valor contratado não pode ser menor que os valores vinculados.")
        linked_operation_value = conn.execute(
            """
            SELECT COALESCE(SUM(oi.valor_moeda), 0)
              FROM operacoes_financeiras_invoices oi
              JOIN operacoes_financeiras linked
                ON linked.id=oi.operacao_financeira_id
             WHERE linked.financiamento_exportacao_id=?
            """,
            (operacao_id,),
        ).fetchone()[0]
        if values["valor_contratado_moeda"] < decimal_value(linked_operation_value) - SALDO_TOLERANCE:
            raise ValueError(
                "O valor contratado não pode ser menor que as operações financeiras vinculadas."
            )
        linked_identity = conn.execute(
            """
            SELECT COUNT(*) AS total, MIN(empresa_id) AS empresa_id,
                   MIN(moeda) AS moeda, MIN(categoria_operacao) AS categoria_operacao
              FROM operacoes_financeiras
             WHERE financiamento_exportacao_id=?
            """,
            (operacao_id,),
        ).fetchone()
        if linked_identity["total"]:
            current_number = normalize_operacao_financeira_number(
                operation["numero_contrato_cambio"], required=False
            ) or ""
            new_number = values["numero_contrato_cambio"] or ""
            if (
                values["empresa_id"] != linked_identity["empresa_id"]
                or values["moeda"] != linked_identity["moeda"]
                or values["categoria_operacao"] != linked_identity["categoria_operacao"]
                or new_number != current_number
            ):
                raise ValueError(
                    "Empresa, moeda, modalidade e identificador de um cadastro com "
                    "Operações Financeiras vinculadas não podem ser alterados."
                )
        before = dict(operation)
        conn.execute("""
            UPDATE operacoes_financeiras
               SET empresa_id=?, cliente_id=?, banco_credito_id=?, moeda=?, categoria_operacao=?,
                   moeda_liberacao_recurso=?,
                   numero_contrato_cambio=?, data_contratacao=?, data_limite_liquidacao=?,
                   valor_contratado_moeda=?, taxa_contratada=?, valor_contratado_brl=?,
                   data_fechamento=?, taxa_cambio=?, valor_brl=?, observacao=?,
                   updated_at=CURRENT_TIMESTAMP
             WHERE id=?
        """, (
            values["empresa_id"], values["cliente_id"], values["banco_credito_id"], values["moeda"],
            values["categoria_operacao"], values["moeda_liberacao_recurso"],
            values["numero_contrato_cambio"],
            values["data_contratacao"], values["data_limite_liquidacao"],
            float(values["valor_contratado_moeda"]),
            float(values["taxa_contratada"]) if values["taxa_contratada"] is not None else None,
            float(values["valor_contratado_brl"]), values["data_contratacao"],
            float(values["taxa_cambio"]) if values["taxa_cambio"] is not None else None,
            float(values["valor_brl"]) if values["valor_brl"] is not None else None,
            values["observacao"], operacao_id,
        ))
        financiamento_recalcular_status(conn, operacao_id)
        financiamento_auditar(conn, operacao_id, "EDICAO", before, values)
        conn.commit()
        flash("Operação Financeira atualizada com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível atualizar a operação.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


@app.route("/financiamento-exportacoes/<int:operacao_id>")
def detalhe_financiamento_exportacao(operacao_id):
    conn = db()
    operation = financiamento_operation_detail(conn, operacao_id)
    if not operation:
        conn.close()
        return "Operação Financeira não encontrada", 404
    context = financiamento_form_context(conn, operation)
    context.update({
        "invoice_options": financiamento_opcoes_invoices(conn, operation),
        "due_options": financiamento_opcoes_dues(conn, operation),
        "contract_options": financiamento_opcoes_contratos(conn, operation),
        "auditoria": conn.execute("""
            SELECT * FROM auditoria_eventos
             WHERE entidade IN ('operacao_financeira','operacao_financeira_invoice',
                                'operacao_financeira_due','operacao_financeira_contrato',
                                'operacao_financeira_liquidacao')
               AND entidade_id=?
             ORDER BY created_at DESC, id DESC
        """, (operacao_id,)).fetchall(),
    })
    conn.close()
    return render_template("financiamento_exportacao_detalhe.html", operacao=operation, **context)


def financiamento_liquidacao_values(conn, operation, form, current=None):
    data = parse_date(form.get("data_liquidacao"))
    if not data:
        raise ValueError("A Data de liquidação é obrigatória.")
    if operation["data_contratacao"] and data < operation["data_contratacao"]:
        raise ValueError("A Data de liquidação não pode ser anterior à contratação.")
    value = parse_money_decimal(form.get("valor_liquidado_moeda"), "O valor liquidado")
    if value <= 0:
        raise ValueError("O valor liquidado deve ser maior que zero.")
    rate = parse_exchange_rate(form.get("taxa_liquidacao"))
    regra = normalize_conversion_rule(operation.get("regra_conversao_brl"))
    return {
        "data_liquidacao": data,
        "taxa_liquidacao": rate,
        "valor_liquidado_moeda": value,
        "valor_liquidado_brl": closing_brl_value(value, rate, regra),
        "observacao": (form.get("observacao") or "").strip() or None,
    }


@app.route("/financiamento-exportacoes/<int:operacao_id>/liquidacoes", methods=["POST"])
def adicionar_liquidacao_financiamento(operacao_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        operation = financiamento_operation_detail(conn, operacao_id)
        if not operation:
            raise ValueError("Operação Financeira não encontrada.")
        values = financiamento_liquidacao_values(conn, operation, request.form)
        existing, _ = financiamento_operation_total_liquidado(conn, operacao_id)
        contract_linked = financiamento_operation_contract_total(conn, operacao_id)
        if existing + contract_linked + values["valor_liquidado_moeda"] > operation["valor_contratado_moeda"] + SALDO_TOLERANCE:
            raise ValueError("A soma das liquidações e dos contratos vinculados não pode ultrapassar o valor contratado.")
        cursor = conn.execute("""
            INSERT INTO operacoes_financeiras_liquidacoes
                (operacao_financeira_id,data_liquidacao,taxa_liquidacao,
                 valor_liquidado_moeda,valor_liquidado_brl,observacao)
            VALUES (?,?,?,?,?,?)
        """, (
            operacao_id, values["data_liquidacao"], float(values["taxa_liquidacao"]),
            float(values["valor_liquidado_moeda"]), float(values["valor_liquidado_brl"]),
            values["observacao"],
        ))
        financiamento_recalcular_status(conn, operacao_id)
        financiamento_auditar(
            conn, operacao_id, "LIQUIDACAO_CRIADA", None,
            {**values, "id": cursor.lastrowid}, "operacao_financeira_liquidacao",
        )
        conn.commit()
        flash("Liquidação cambial registrada com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível registrar a liquidação.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


@app.route("/financiamento-exportacoes/<int:operacao_id>/liquidacoes/<int:liquidacao_id>/editar", methods=["POST"])
def editar_liquidacao_financiamento(operacao_id, liquidacao_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        operation = financiamento_operation_detail(conn, operacao_id)
        current = conn.execute(
            "SELECT * FROM operacoes_financeiras_liquidacoes WHERE id=? AND operacao_financeira_id=?",
            (liquidacao_id, operacao_id),
        ).fetchone()
        if not operation or not current:
            raise ValueError("Liquidação cambial não encontrada.")
        values = financiamento_liquidacao_values(conn, operation, request.form, current)
        existing, _ = financiamento_operation_total_liquidado(conn, operacao_id, liquidacao_id)
        contract_linked = financiamento_operation_contract_total(conn, operacao_id)
        if existing + contract_linked + values["valor_liquidado_moeda"] > operation["valor_contratado_moeda"] + SALDO_TOLERANCE:
            raise ValueError("A soma das liquidações e dos contratos vinculados não pode ultrapassar o valor contratado.")
        conn.execute("""
            UPDATE operacoes_financeiras_liquidacoes
               SET data_liquidacao=?, taxa_liquidacao=?, valor_liquidado_moeda=?,
                   valor_liquidado_brl=?, observacao=?, updated_at=CURRENT_TIMESTAMP
             WHERE id=? AND operacao_financeira_id=?
        """, (
            values["data_liquidacao"], float(values["taxa_liquidacao"]),
            float(values["valor_liquidado_moeda"]), float(values["valor_liquidado_brl"]),
            values["observacao"], liquidacao_id, operacao_id,
        ))
        financiamento_recalcular_status(conn, operacao_id)
        financiamento_auditar(conn, operacao_id, "LIQUIDACAO_EDITADA", dict(current), values, "operacao_financeira_liquidacao")
        conn.commit()
        flash("Liquidação cambial atualizada com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível atualizar a liquidação.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


@app.route("/financiamento-exportacoes/<int:operacao_id>/liquidacoes/<int:liquidacao_id>/excluir", methods=["POST"])
def excluir_liquidacao_financiamento(operacao_id, liquidacao_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute(
            "SELECT * FROM operacoes_financeiras_liquidacoes WHERE id=? AND operacao_financeira_id=?",
            (liquidacao_id, operacao_id),
        ).fetchone()
        if not current:
            raise ValueError("Liquidação cambial não encontrada.")
        conn.execute("DELETE FROM operacoes_financeiras_liquidacoes WHERE id=?", (liquidacao_id,))
        financiamento_recalcular_status(conn, operacao_id)
        financiamento_auditar(conn, operacao_id, "LIQUIDACAO_EXCLUIDA", dict(current), None, "operacao_financeira_liquidacao")
        conn.commit()
        flash("Liquidação cambial excluída com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível excluir a liquidação.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


def financiamento_validar_operacao(conn, operacao_id):
    operation = conn.execute(
        "SELECT * FROM operacoes_financeiras WHERE id=? AND origem=?",
        (operacao_id, FINANCIAMENTO_ORIGEM),
    ).fetchone()
    if not operation:
            raise ValueError("Operação Financeira não encontrada.")
    if not operation["empresa_id"]:
        raise ValueError("A operação legada não possui empresa definida para novos vínculos.")
    return operation


@app.route("/financiamento-exportacoes/<int:operacao_id>/invoices", methods=["POST"])
def vincular_invoice_financiamento(operacao_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        operation = financiamento_validar_operacao(conn, operacao_id)
        invoice_id = form_record_id(request.form.get("invoice_id"))
        invoice = conn.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
        if not invoice:
            raise ValueError("Invoice não encontrada.")
        if invoice["empresa_id"] != operation["empresa_id"]:
            raise ValueError("A Invoice e a operação devem pertencer à mesma empresa.")
        if normalized_currency_code(invoice["moeda"]) != normalized_currency_code(operation["moeda"]):
            raise ValueError("A moeda da Invoice deve ser igual à moeda da operação.")
        if conn.execute(
            "SELECT 1 FROM operacoes_financeiras_invoices WHERE operacao_financeira_id=? AND invoice_id=?",
            (operacao_id, invoice_id),
        ).fetchone():
            raise ValueError("A Invoice já está vinculada a esta operação.")
        amount = parse_money_decimal(request.form.get("valor_vinculado"), "O valor do vínculo")
        if amount <= 0:
            raise ValueError("O valor do vínculo deve ser maior que zero.")
        linked = financiamento_link_amount_for_operation(conn, "operacoes_financeiras_invoices", operacao_id)
        if linked + amount > decimal_value(operation["valor_contratado_moeda"]) + SALDO_TOLERANCE:
            raise ValueError("Os vínculos não podem ultrapassar o valor contratado da operação.")
        if amount > financiamento_invoice_available(conn, invoice_id) + SALDO_TOLERANCE:
            raise ValueError("O vínculo não pode ultrapassar o saldo cambial disponível da Invoice.")
        cursor = conn.execute("""
            INSERT INTO operacoes_financeiras_invoices
                (operacao_financeira_id,invoice_id,moeda,valor_moeda,observacao)
            VALUES (?,?,?,?,?)
        """, (operacao_id, invoice_id, operation["moeda"], float(amount),
              (request.form.get("observacao") or "").strip() or None))
        refresh_invoice_status(conn, invoice_id)
        financiamento_auditar(conn, operacao_id, "INVOICE_VINCULADA", None,
                               {"id": cursor.lastrowid, "invoice_id": invoice_id, "valor_moeda": amount},
                               "operacao_financeira_invoice")
        conn.commit()
        flash("Invoice vinculada à Operação Financeira.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível vincular a Invoice.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


@app.route("/financiamento-exportacoes/<int:operacao_id>/invoices/<int:link_id>/editar", methods=["POST"])
def editar_invoice_financiamento(operacao_id, link_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        operation = financiamento_validar_operacao(conn, operacao_id)
        link = conn.execute(
            "SELECT * FROM operacoes_financeiras_invoices WHERE id=? AND operacao_financeira_id=?",
            (link_id, operacao_id),
        ).fetchone()
        if not link:
            raise ValueError("Vínculo com Invoice não encontrado.")
        amount = parse_money_decimal(request.form.get("valor_vinculado"), "O valor do vínculo")
        if amount <= 0:
            raise ValueError("O valor do vínculo deve ser maior que zero.")
        linked = financiamento_link_amount_for_operation(conn, "operacoes_financeiras_invoices", operacao_id, link_id)
        if linked + amount > decimal_value(operation["valor_contratado_moeda"]) + SALDO_TOLERANCE:
            raise ValueError("Os vínculos não podem ultrapassar o valor contratado da operação.")
        if amount > financiamento_invoice_available(conn, link["invoice_id"], operacao_id, link_id) + SALDO_TOLERANCE:
            raise ValueError("O vínculo não pode ultrapassar o saldo cambial disponível da Invoice.")
        conn.execute("""
            UPDATE operacoes_financeiras_invoices
               SET valor_moeda=?, observacao=? WHERE id=? AND operacao_financeira_id=?
        """, (float(amount), (request.form.get("observacao") or "").strip() or None, link_id, operacao_id))
        refresh_invoice_status(conn, link["invoice_id"])
        financiamento_auditar(conn, operacao_id, "INVOICE_VINCULO_EDITADO", dict(link),
                               {"id": link_id, "invoice_id": link["invoice_id"], "valor_moeda": amount},
                               "operacao_financeira_invoice")
        conn.commit()
        flash("Vínculo com Invoice atualizado.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível atualizar o vínculo.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


@app.route("/financiamento-exportacoes/<int:operacao_id>/invoices/<int:link_id>/excluir", methods=["POST"])
def excluir_invoice_financiamento(operacao_id, link_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        link = conn.execute(
            "SELECT * FROM operacoes_financeiras_invoices WHERE id=? AND operacao_financeira_id=?",
            (link_id, operacao_id),
        ).fetchone()
        if not link:
            raise ValueError("Vínculo com Invoice não encontrado.")
        conn.execute("DELETE FROM operacoes_financeiras_invoices WHERE id=?", (link_id,))
        refresh_invoice_status(conn, link["invoice_id"])
        financiamento_auditar(conn, operacao_id, "INVOICE_DESVINCULADA", dict(link), None, "operacao_financeira_invoice")
        conn.commit()
        flash("Invoice desvinculada da Operação Financeira.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível desvincular a Invoice.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


def financiamento_validar_link_due(conn, operation, due_id, amount, link_id=None):
    due = conn.execute("SELECT * FROM dues WHERE id=?", (due_id,)).fetchone()
    if not due:
        raise ValueError("DUE não encontrada.")
    if due["status_averbacao"] != STATUS_AVERBACAO_SIM:
        raise ValueError("A DUE não está averbada e não pode receber vínculos de saldo.")
    company = conn.execute("SELECT cnpj FROM empresas WHERE id=?", (operation["empresa_id"],)).fetchone()
    if not company or re.sub(r"\D", "", str(company["cnpj"] or "")) != re.sub(r"\D", "", str(due["cnpj"] or "")):
        raise ValueError("A DUE e a operação devem pertencer à mesma empresa.")
    if normalized_currency_code(due["moeda"]) != normalized_currency_code(operation["moeda"]):
        raise ValueError("A moeda da DUE deve ser igual à moeda da operação.")
    if amount <= 0:
        raise ValueError("O valor do vínculo deve ser maior que zero.")
    linked = financiamento_link_amount_for_operation(conn, "operacoes_financeiras_dues", operation["id"], link_id)
    if linked + amount > decimal_value(operation["valor_contratado_moeda"]) + SALDO_TOLERANCE:
        raise ValueError("A soma das liquidações e dos contratos vinculados não pode ultrapassar o valor contratado da operação.")
    if amount > financiamento_due_available(conn, due_id, link_id) + SALDO_TOLERANCE:
        raise ValueError("O vínculo não pode ultrapassar o saldo disponível da DUE.")
    return due


@app.route("/financiamento-exportacoes/<int:operacao_id>/dues", methods=["POST"])
def vincular_due_financiamento(operacao_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        operation = financiamento_validar_operacao(conn, operacao_id)
        due_id = form_record_id(request.form.get("due_id"))
        if conn.execute("SELECT 1 FROM operacoes_financeiras_dues WHERE operacao_financeira_id=? AND due_id=?", (operacao_id, due_id)).fetchone():
            raise ValueError("A DUE já está vinculada a esta operação.")
        amount = parse_money_decimal(request.form.get("valor_vinculado"), "O valor do vínculo")
        due = financiamento_validar_link_due(conn, operation, due_id, amount)
        cursor = conn.execute("""
            INSERT INTO operacoes_financeiras_dues
                (operacao_financeira_id,due_id,moeda,valor_vinculado,observacao)
            VALUES (?,?,?,?,?)
        """, (operacao_id, due_id, operation["moeda"], float(amount),
              (request.form.get("observacao") or "").strip() or None))
        financiamento_auditar(conn, operacao_id, "DUE_VINCULADA", None,
                               {"id": cursor.lastrowid, "due_id": due_id, "valor_vinculado": amount},
                               "operacao_financeira_due")
        conn.commit()
        flash("DUE vinculada à Operação Financeira.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível vincular a DUE.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


@app.route("/financiamento-exportacoes/<int:operacao_id>/dues/<int:link_id>/editar", methods=["POST"])
def editar_due_financiamento(operacao_id, link_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        operation = financiamento_validar_operacao(conn, operacao_id)
        link = conn.execute("SELECT * FROM operacoes_financeiras_dues WHERE id=? AND operacao_financeira_id=?", (link_id, operacao_id)).fetchone()
        if not link:
            raise ValueError("Vínculo com DUE não encontrado.")
        amount = parse_money_decimal(request.form.get("valor_vinculado"), "O valor do vínculo")
        financiamento_validar_link_due(conn, operation, link["due_id"], amount, link_id)
        conn.execute("UPDATE operacoes_financeiras_dues SET valor_vinculado=?,observacao=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (float(amount), (request.form.get("observacao") or "").strip() or None, link_id))
        financiamento_auditar(conn, operacao_id, "DUE_VINCULO_EDITADO", dict(link), {"id": link_id, "due_id": link["due_id"], "valor_vinculado": amount}, "operacao_financeira_due")
        conn.commit()
        flash("Vínculo com DUE atualizado.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível atualizar o vínculo.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


@app.route("/financiamento-exportacoes/<int:operacao_id>/dues/<int:link_id>/excluir", methods=["POST"])
def excluir_due_financiamento(operacao_id, link_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        link = conn.execute("SELECT * FROM operacoes_financeiras_dues WHERE id=? AND operacao_financeira_id=?", (link_id, operacao_id)).fetchone()
        if not link:
            raise ValueError("Vínculo com DUE não encontrado.")
        conn.execute("DELETE FROM operacoes_financeiras_dues WHERE id=?", (link_id,))
        financiamento_auditar(conn, operacao_id, "DUE_DESVINCULADA", dict(link), None, "operacao_financeira_due")
        conn.commit()
        flash("DUE desvinculada da Operação Financeira.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível desvincular a DUE.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


def financiamento_validar_link_contrato(conn, operation, contrato_id, amount, link_id=None):
    contrato = contract_summary(conn, contrato_id)
    if not contrato:
        raise ValueError("Contrato Câmbio não encontrado.")
    company = conn.execute("SELECT cnpj FROM empresas WHERE id=?", (operation["empresa_id"],)).fetchone()
    if not company or re.sub(r"\D", "", str(company["cnpj"] or "")) != re.sub(r"\D", "", str(contrato["cnpj"] or "")):
        raise ValueError("O Contrato Câmbio e a operação devem pertencer à mesma empresa.")
    if normalized_currency_code(contrato["moeda"]) != normalized_currency_code(operation["moeda"]):
        raise ValueError("A moeda do Contrato Câmbio deve ser igual à moeda da operação.")
    if contrato.get("categoria_cambio") == CATEGORIA_CAMBIO_FINANCEIRO:
        raise ValueError("Contratos de Câmbio Financeiro não podem ser vinculados.")
    if amount <= 0:
        raise ValueError("O valor do vínculo deve ser maior que zero.")
    linked = financiamento_link_amount_for_operation(conn, "operacoes_financeiras_contratos", operation["id"], link_id)
    liquidated, _ = financiamento_operation_total_liquidado(conn, operation["id"])
    if liquidated + linked + amount > decimal_value(operation["valor_contratado_moeda"]) + SALDO_TOLERANCE:
        raise ValueError("Os vínculos não podem ultrapassar o valor contratado da operação.")
    if amount > financiamento_contract_available(conn, contrato_id, link_id) + SALDO_TOLERANCE:
        raise ValueError("O vínculo não pode ultrapassar o saldo disponível do Contrato Câmbio.")
    return contrato


@app.route("/financiamento-exportacoes/<int:operacao_id>/contratos", methods=["POST"])
def vincular_contrato_financiamento(operacao_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        operation = financiamento_validar_operacao(conn, operacao_id)
        contrato_id = form_record_id(request.form.get("contrato_id"))
        if conn.execute("SELECT 1 FROM operacoes_financeiras_contratos WHERE operacao_financeira_id=? AND contrato_id=?", (operacao_id, contrato_id)).fetchone():
            raise ValueError("O Contrato Câmbio já está vinculado a esta operação.")
        amount = parse_money_decimal(request.form.get("valor_vinculado"), "O valor do vínculo")
        contrato = financiamento_validar_link_contrato(conn, operation, contrato_id, amount)
        cursor = conn.execute("""
            INSERT INTO operacoes_financeiras_contratos
                (operacao_financeira_id,contrato_id,moeda,valor_vinculado,observacao)
            VALUES (?,?,?,?,?)
        """, (operacao_id, contrato_id, operation["moeda"], float(amount),
              (request.form.get("observacao") or "").strip() or None))
        update_contract_status(conn, contrato_id)
        financiamento_auditar(conn, operacao_id, "CONTRATO_VINCULADO", None,
                               {"id": cursor.lastrowid, "contrato_id": contrato_id, "valor_vinculado": amount},
                               "operacao_financeira_contrato")
        conn.commit()
        flash("Contrato Câmbio vinculado à Operação Financeira.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível vincular o Contrato Câmbio.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


@app.route("/financiamento-exportacoes/<int:operacao_id>/contratos/<int:link_id>/editar", methods=["POST"])
def editar_contrato_financiamento(operacao_id, link_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        operation = financiamento_validar_operacao(conn, operacao_id)
        link = conn.execute("SELECT * FROM operacoes_financeiras_contratos WHERE id=? AND operacao_financeira_id=?", (link_id, operacao_id)).fetchone()
        if not link:
            raise ValueError("Vínculo com Contrato Câmbio não encontrado.")
        amount = parse_money_decimal(request.form.get("valor_vinculado"), "O valor do vínculo")
        financiamento_validar_link_contrato(conn, operation, link["contrato_id"], amount, link_id)
        conn.execute("UPDATE operacoes_financeiras_contratos SET valor_vinculado=?,observacao=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (float(amount), (request.form.get("observacao") or "").strip() or None, link_id))
        update_contract_status(conn, link["contrato_id"])
        financiamento_auditar(conn, operacao_id, "CONTRATO_VINCULO_EDITADO", dict(link), {"id": link_id, "contrato_id": link["contrato_id"], "valor_vinculado": amount}, "operacao_financeira_contrato")
        conn.commit()
        flash("Vínculo com Contrato Câmbio atualizado.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível atualizar o vínculo.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


@app.route("/financiamento-exportacoes/<int:operacao_id>/contratos/<int:link_id>/excluir", methods=["POST"])
def excluir_contrato_financiamento(operacao_id, link_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        link = conn.execute("SELECT * FROM operacoes_financeiras_contratos WHERE id=? AND operacao_financeira_id=?", (link_id, operacao_id)).fetchone()
        if not link:
            raise ValueError("Vínculo com Contrato Câmbio não encontrado.")
        conn.execute("DELETE FROM operacoes_financeiras_contratos WHERE id=?", (link_id,))
        update_contract_status(conn, link["contrato_id"])
        financiamento_auditar(conn, operacao_id, "CONTRATO_DESVINCULADO", dict(link), None, "operacao_financeira_contrato")
        conn.commit()
        flash("Contrato Câmbio desvinculado da Operação Financeira.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível desvincular o Contrato Câmbio.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_financiamento_exportacao", operacao_id=operacao_id))


@app.route("/financiamento-exportacoes/<int:operacao_id>/excluir", methods=["POST"])
def excluir_financiamento_exportacao(operacao_id):
    conn = db()
    invoice_ids = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        operation = financiamento_operation_detail(conn, operacao_id)
        if not operation:
            raise ValueError("Operação Financeira não encontrada.")
        linked_operations = conn.execute(
            "SELECT COUNT(*) FROM operacoes_financeiras "
            "WHERE financiamento_exportacao_id=?",
            (operacao_id,),
        ).fetchone()[0]
        if linked_operations:
            raise ValueError(
                "O cadastro possui Operações Financeiras vinculadas "
                "e não pode ser excluído."
            )
        invoice_ids = [row["invoice_id"] for row in operation["invoices"]]
        contract_ids = {row["contrato_id"] for row in operation["contratos"]}
        financiamento_auditar(
            conn, operacao_id, "EXCLUSAO", dict(operation), None,
        )
        conn.execute("DELETE FROM operacoes_financeiras WHERE id=?", (operacao_id,))
        for contrato_id in contract_ids:
            update_contract_status(conn, contrato_id)
        for invoice_id in invoice_ids:
            refresh_invoice_status(conn, invoice_id, force=True)
        conn.commit()
        flash("Operação Financeira excluída com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(
            str(exc) if isinstance(exc, ValueError)
            else "Não foi possível excluir a operação financeira.",
            "danger",
        )
    finally:
        conn.close()
    return redirect(url_for("lista_financiamento_exportacoes"))


@app.route("/invoices/fechamentos/<int:fechamento_id>")
def detalhe_fechamento_invoice(fechamento_id):
    conn = db()
    try:
        detail = central_closing_detail(conn, fechamento_id)
        if detail:
            contrapartes = contrapartes_for_form(conn)
            _, closing_sort, closing_direction, _ = central_closing_sorting(request.args)
            try:
                closing_filter_context = central_closing_filter_context(request.args)
                closing_query = closing_filter_context["query"]
            except ValueError:
                closing_query = {"_no_results": True}
            closing_navigation = central_closing_navigation(
                conn, fechamento_id, closing_query,
                closing_sort, closing_direction,
                g.global_context,
            )
    finally:
        conn.close()
    if not detail:
        return "Fechamento não encontrado", 404
    return render_template(
        "invoice_fechamento_detalhe.html",
        fechamento=detail,
        contrapartes=contrapartes,
        closing_navigation=closing_navigation,
        closing_context_args=central_closing_context_args(request.args),
    )


@app.route("/invoices/fechamentos/<int:fechamento_id>/editar", methods=["POST"])
def editar_fechamento_invoice(fechamento_id):
    conn = db()
    invoice_ids = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        detail = central_closing_detail(conn, fechamento_id)
        if not detail:
            raise ValueError("Fechamento não encontrado.")
        data_fechamento = parse_date(request.form.get("data_fechamento"))
        data_liquidacao = parse_date(request.form.get("data_liquidacao"))
        if not data_fechamento:
            raise ValueError("A Data de Fechamento é obrigatória.")
        if not data_liquidacao:
            raise ValueError("A Data de Liquidação é obrigatória.")
        if data_liquidacao < data_fechamento:
            raise ValueError("A Data de Liquidação não pode ser anterior à Data de Fechamento.")
        taxa_cambio = parse_exchange_rate(request.form.get("taxa_cambio"))
        categoria_cambio = normalize_cambio_category(request.form.get("categoria_cambio"))
        previsao_embarque_dias = (
            parse_previsao_embarque_dias(
                request.form.get("previsao_embarque_dias"), required=True
            )
            if categoria_cambio == CATEGORIA_CAMBIO_EXPORTACAO
            else None
        )
        banco_liquidacao = resolve_counterparty(
            conn, request.form.get("banco_liquidacao_id"), required=True
        )
        regra_conversao_brl = normalize_conversion_rule(
            banco_liquidacao["regra_conversao_brl"]
        )
        financeiros_inalterados = (
            detail["banco_liquidacao_id"] == banco_liquidacao["id"]
            and detail["taxa_cambio"] is not None
            and decimal_value(detail["taxa_cambio"]) == decimal_value(taxa_cambio)
        )
        valor_brl = (
            decimal_value(detail["valor_brl"])
            if financeiros_inalterados and detail["valor_brl"] is not None
            else closing_brl_value(detail["valor_moeda"], taxa_cambio, regra_conversao_brl)
        )
        group = dict(detail)
        group.update({
            "data_fechamento": data_fechamento,
            "data_liquidacao": data_liquidacao,
            "taxa_cambio": taxa_cambio,
            "categoria_cambio": categoria_cambio,
            "previsao_embarque_dias": previsao_embarque_dias,
            "valor_brl": valor_brl,
            "banco_liquidacao_id": banco_liquidacao["id"],
            "banco_liquidacao_nome": banco_liquidacao["nome"],
            "regra_conversao_brl": regra_conversao_brl,
        })
        for item in detail["items"]:
            invoice_ids.append(item["invoice_id"])
        if not invoice_ids:
            raise ValueError("O Fechamento não possui Invoices vinculadas.")
        if detail["contrato_id"]:
            contrato_id = detail["contrato_id"]
            conn.execute("""
                UPDATE contratos SET banco_liquidacao_id=?, banco_liquidacao=?,
                    data_contrato=?, data_fechamento=?, data_liquidacao=?,
                    taxa_cambio=?, valor_reais=?, categoria_cambio=?
                WHERE id=?
            """, (banco_liquidacao["id"], banco_liquidacao["nome"], data_fechamento,
                  data_fechamento, data_liquidacao, float(taxa_cambio),
                  float(group["valor_brl"]), categoria_cambio, contrato_id))
        else:
            contrato_id = create_central_closing_contract(
                conn, group, request.form.get("numero_novo_contrato")
            )
            if contrato_id:
                conn.execute("UPDATE fechamentos SET contrato_id=? WHERE id=?", (contrato_id, fechamento_id))
        conn.execute("""
            UPDATE fechamentos
            SET data_fechamento=?, data_liquidacao=?, banco_liquidacao_id=?,
                taxa_cambio=?, valor_brl=?, categoria_cambio=?,
                previsao_embarque_dias=?
            WHERE id=?
        """, (data_fechamento, data_liquidacao, banco_liquidacao["id"],
              float(taxa_cambio), float(group["valor_brl"]), categoria_cambio,
              previsao_embarque_dias, fechamento_id))
        conn.execute("UPDATE fechamentos_cambio SET data_fechamento=? WHERE fechamento_id=?",
                     (data_fechamento, fechamento_id))
        if contrato_id:
            sync_contract_cache(conn, contrato_id)
        for invoice_id in invoice_ids:
            refresh_invoice_status_after_closing(conn, invoice_id)
        conn.commit()
        flash(f"Fechamento {fechamento_id} atualizado com sucesso.", "success")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("Não foi possível atualizar o Fechamento; verifique os dados informados.", "danger")
    except sqlite3.Error:
        conn.rollback()
        flash("Não foi possível atualizar o Fechamento; nenhuma alteração foi mantida.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_fechamento_invoice", fechamento_id=fechamento_id))


@app.route("/invoices/fechamentos/<int:fechamento_id>/excluir", methods=["POST"])
def excluir_fechamento_invoice(fechamento_id):
    conn = db()
    invoice_ids = []
    try:
        conn.execute("BEGIN IMMEDIATE")
        detail = central_closing_detail(conn, fechamento_id)
        if not detail:
            raise ValueError("Fechamento não encontrado.")
        invoice_ids = [item["invoice_id"] for item in detail["items"]]
        contrato_id = detail["contrato_id"]
        if contrato_id:
            blockers = []
            if conn.execute("SELECT 1 FROM invoice_contrato_cambio WHERE contrato_id=?", (contrato_id,)).fetchone():
                blockers.append("vínculo legado com Invoice")
            if conn.execute("SELECT 1 FROM fechamentos_cambio WHERE contrato_id=? AND fechamento_id IS NULL", (contrato_id,)).fetchone():
                blockers.append("fechamento legado")
            if conn.execute("SELECT 1 FROM due_contratos WHERE contrato_id=?", (contrato_id,)).fetchone():
                blockers.append("vínculo com DU-E")
            if conn.execute("SELECT 1 FROM due_movimentacoes WHERE contrato_id=?", (contrato_id,)).fetchone():
                blockers.append("movimentação de DU-E")
            if blockers:
                raise ValueError(
                    "O Contrato Câmbio não pode ser excluído automaticamente porque possui "
                    + ", ".join(blockers) + "."
                )
        conn.execute("DELETE FROM fechamentos WHERE id=?", (fechamento_id,))
        if contrato_id:
            conn.execute("DELETE FROM contratos WHERE id=?", (contrato_id,))
        for invoice_id in invoice_ids:
            refresh_invoice_status_after_closing(conn, invoice_id)
        conn.commit()
        flash(f"Fechamento {fechamento_id} excluído com sucesso.", "success")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    except sqlite3.Error:
        conn.rollback()
        flash("Não foi possível excluir o Fechamento; nenhuma alteração foi mantida.", "danger")
    finally:
        conn.close()
    return redirect(url_for("gestao_fechamentos_invoices"))

@app.route("/invoices/excluir-lote", methods=["POST"])
def excluir_invoices_lote():
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        invoice_ids = selected_record_ids(request.form)
        ensure_existing_record_ids(conn, "invoices", invoice_ids, "Invoices")

        deleted = []
        blocked = []
        for invoice_id in invoice_deletion_order(conn, invoice_ids):
            result = delete_invoice_if_unlinked(conn, invoice_id)
            if result["deleted"]:
                deleted.append(result["invoice"])
            else:
                blocked.append(result)

        conn.commit()
        if deleted:
            labels = ", ".join(invoice_deletion_label(invoice) for invoice in deleted)
            flash(f"Invoice(s) excluída(s) com sucesso: {labels}.", "success")
        if blocked:
            details = " | ".join(invoice_deletion_blocked_message(result) for result in blocked)
            flash(f"Invoice(s) não excluída(s): {details}", "danger")
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    except (sqlite3.Error, OverflowError):
        conn.rollback()
        flash("Não foi possível concluir a exclusão das Invoices.", "danger")
    except Exception:
        conn.rollback()
        flash("Não foi possível concluir a exclusão das Invoices.", "danger")
    finally:
        conn.close()
    return redirect_batch_result("lista_invoices")


@app.route("/invoices/relatorios")
def relatorios_invoices():
    return render_template("invoice_relatorios.html", **build_invoice_report_context())


def _render_invoice_report_print(variant):
    context = build_invoice_report_context()
    table = next((item for item in context["tables"] if item["variant"] == variant), None)
    if not table:
        return "Categoria de relatório inválida.", 404
    return render_template("invoice_relatorios_impressao.html", table=table, print_mode=True)


@app.route("/invoices/relatorios/imprimir")
def relatorios_invoices_imprimir():
    return _render_invoice_report_print("exchange")


@app.route("/invoices/relatorios/imprimir/<variant>")
def relatorios_invoices_imprimir_categoria(variant):
    return _render_invoice_report_print(variant)


@app.route("/invoices/exportar")
def exportar_invoices():
    import pandas as pd
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter

    conn = db()
    for row in conn.execute("SELECT id FROM invoices").fetchall():
        refresh_invoice_status(conn, row["id"])
    conn.commit()

    clause, params = invoice_filter_query(request.args)
    sort_fields, sort, direction, _ = invoice_sorting(request.args)
    order_sql = (
        f"{sort_sql_term(sort_fields[sort][0], direction, sort_fields[sort][1])}, "
        f"{empresa_order_sql('e')}, i.id {direction}"
        if request.args.get("sort") in sort_fields
        else f"{empresa_order_sql('e')}, i.data_emissao {direction}, i.id DESC"
    )
    rows = conn.execute(f"""
        SELECT i.id
        FROM invoices i
        LEFT JOIN empresas e ON e.id=i.empresa_id
        {clause}
        ORDER BY {order_sql}
    """, params).fetchall()
    invoice_ids = [row["id"] for row in rows]
    invoices = [invoice_summary(conn, invoice_id) for invoice_id in invoice_ids]
    invoices = [invoice for invoice in invoices if invoice]
    invoice_by_id = {invoice["id"]: invoice for invoice in invoices}

    receipts = []
    changes = []
    due_links = []
    financial_operations = []
    if invoice_ids:
        placeholders = ",".join("?" for _ in invoice_ids)
        receipts = conn.execute(f"""
            SELECT r.id AS recebimento_id,
                   COALESCE(a.invoice_id, r.invoice_id) AS invoice_id,
                   r.invoice_id AS recebimento_invoice_id,
                   r.banco_credito_id, r.data_credito, r.moeda,
                   COALESCE(a.valor_moeda, r.valor_moeda) AS valor_moeda,
                   r.valor_moeda AS valor_recebimento, a.id AS recebimento_alocacao_id,
                   CASE WHEN a.id IS NOT NULL AND EXISTS (
                       SELECT 1
                       FROM invoice_recebimento_alocacoes a_shared
                       WHERE a_shared.recebimento_id=a.recebimento_id
                         AND a_shared.invoice_id<>a.invoice_id
                   ) THEN 1 ELSE 0 END AS recebimento_compartilhado,
                   r.documento,
                   r.observacao, r.created_at AS recebimento_criado_em,
                   i.numero_invoice, i.tipo_documento, i.data_emissao,
                   i.moeda AS invoice_moeda, i.valor_moeda AS invoice_valor_moeda,
                   e.id AS empresa_id, e.cnpj AS empresa_cnpj,
                   e.razao_social AS empresa_razao_social, e.apelido AS empresa_apelido,
                   cl.id AS cliente_id, cl.nome AS cliente_nome, cl.pais AS cliente_pais,
                   cp.nome AS banco_credito_nome
            FROM recebimentos_invoice r
            LEFT JOIN invoice_recebimento_alocacoes a ON a.recebimento_id=r.id
            JOIN invoices i ON i.id=COALESCE(a.invoice_id, r.invoice_id)
            JOIN empresas e ON e.id=i.empresa_id
            LEFT JOIN clientes cl ON cl.id=i.cliente_id
            LEFT JOIN contrapartes cp ON cp.id=r.banco_credito_id
            WHERE a.invoice_id IN ({placeholders})
               OR (a.id IS NULL AND r.invoice_id IN ({placeholders}))
            ORDER BY """ + empresa_order_sql("e") + """, i.numero_invoice, r.data_credito, r.id
        """, invoice_ids + invoice_ids).fetchall()
        changes = conn.execute(f"""
            SELECT v.id AS vinculo_id, v.invoice_id, v.contrato_id,
                   v.valor_alocado, v.observacao AS vinculo_observacao,
                   v.created_at AS vinculo_criado_em,
                   i.numero_invoice, i.tipo_documento, i.data_emissao,
                   i.moeda AS invoice_moeda, i.valor_moeda AS invoice_valor_moeda,
                   e.id AS empresa_id, e.cnpj AS empresa_cnpj,
                   e.razao_social AS empresa_razao_social, e.apelido AS empresa_apelido,
                   cl.id AS cliente_id, cl.nome AS cliente_nome, cl.pais AS cliente_pais,
                   c.id AS contrato_registro_id, c.numero_contrato, c.banco_liquidacao_id,
                   c.banco, c.banco_id, c.banco_credito, c.banco_liquidacao,
                   c.data_contrato, c.data_recebimento, c.data_fechamento,
                   c.data_liquidacao, c.cnpj AS contrato_cnpj,
                   c.cliente AS contrato_cliente, c.cliente_id AS contrato_cliente_id,
                   c.moeda AS contrato_moeda, c.valor_moeda AS contrato_valor_moeda,
                   c.taxa_cambio AS contrato_taxa_cambio, c.valor_reais AS contrato_valor_reais,
                   c.categoria_cambio,
                   c.status AS contrato_status, c.saldo_zerado_manual,
                   c.observacao AS contrato_observacao, c.competencia_id AS contrato_competencia_id,
                   c.created_at AS contrato_criado_em,
                   COALESCE((SELECT SUM(x.valor_alocado)
                             FROM invoice_contrato_cambio x
                             WHERE x.contrato_id=c.id), 0) AS contrato_total_alocado
            FROM invoice_contrato_cambio v
            JOIN invoices i ON i.id=v.invoice_id
            JOIN empresas e ON e.id=i.empresa_id
            LEFT JOIN clientes cl ON cl.id=i.cliente_id
            JOIN contratos c ON c.id=v.contrato_id
            WHERE v.invoice_id IN ({placeholders})
            ORDER BY """ + empresa_order_sql("e") + """, i.numero_invoice, c.numero_contrato, v.id
        """, invoice_ids).fetchall()
        new_changes = conn.execute(f"""
            SELECT f.id AS vinculo_id, f.invoice_id, COALESCE(h.contrato_id, f.contrato_id) AS contrato_id,
                   h.id AS fechamento_id,
                   f.valor_moeda AS valor_alocado, f.observacao AS vinculo_observacao,
                   f.created_at AS vinculo_criado_em, 'Fechamento' AS tipo_registro,
                   i.numero_invoice, i.tipo_documento, i.data_emissao,
                   i.moeda AS invoice_moeda, i.valor_moeda AS invoice_valor_moeda,
                   e.id AS empresa_id, e.cnpj AS empresa_cnpj,
                   e.razao_social AS empresa_razao_social, e.apelido AS empresa_apelido,
                   cl.id AS cliente_id, cl.nome AS cliente_nome, cl.pais AS cliente_pais,
                   c.id AS contrato_registro_id, c.numero_contrato, c.banco_liquidacao_id,
                   c.banco, c.banco_id, c.banco_credito, c.banco_liquidacao,
                   c.data_contrato, c.data_recebimento,
                   COALESCE(h.data_fechamento, f.data_fechamento) AS data_fechamento,
                   COALESCE(h.data_liquidacao, c.data_liquidacao) AS data_liquidacao,
                   h.banco_credito_id AS fechamento_banco_credito_id,
                   bc.nome AS fechamento_banco_credito,
                   h.banco_liquidacao_id AS fechamento_banco_liquidacao_id,
                   bl.nome AS fechamento_banco_liquidacao,
                   c.cnpj AS contrato_cnpj,
                   c.cliente AS contrato_cliente, c.cliente_id AS contrato_cliente_id,
                   c.moeda AS contrato_moeda, c.valor_moeda AS contrato_valor_moeda,
                   c.taxa_cambio AS contrato_taxa_cambio, c.valor_reais AS contrato_valor_reais,
                   h.taxa_cambio AS fechamento_taxa_cambio,
                   h.valor_brl AS fechamento_valor_brl,
                   COALESCE(h.categoria_cambio, c.categoria_cambio) AS categoria_cambio,
                   c.status AS contrato_status, c.saldo_zerado_manual,
                   c.observacao AS contrato_observacao, c.competencia_id AS contrato_competencia_id,
                   c.created_at AS contrato_criado_em,
                   {contract_total_sql("c")} AS contrato_total_alocado
            FROM fechamentos_cambio f
            JOIN invoices i ON i.id=f.invoice_id
            JOIN empresas e ON e.id=i.empresa_id
            LEFT JOIN clientes cl ON cl.id=i.cliente_id
            LEFT JOIN fechamentos h ON h.id=f.fechamento_id
            LEFT JOIN contrapartes bc ON bc.id=h.banco_credito_id
            LEFT JOIN contrapartes bl ON bl.id=h.banco_liquidacao_id
            LEFT JOIN contratos c ON c.id=COALESCE(h.contrato_id, f.contrato_id)
            WHERE f.invoice_id IN ({placeholders})
            ORDER BY """ + empresa_order_sql("e") + """, i.numero_invoice, f.data_fechamento, f.id
        """, invoice_ids).fetchall()
        changes = list(changes) + list(new_changes)
        due_links = conn.execute(f"""
            SELECT di.id AS vinculo_id, di.invoice_id, di.due_id,
                   di.valor_vinculado, di.observacao AS vinculo_observacao,
                   di.created_at AS vinculo_criado_em,
                   i.numero_invoice, i.tipo_documento, i.data_emissao,
                   i.moeda AS invoice_moeda, i.valor_moeda AS invoice_valor_moeda,
                   e.id AS empresa_id, e.cnpj AS empresa_cnpj,
                   e.razao_social AS empresa_razao_social, e.apelido AS empresa_apelido,
                   cl.id AS cliente_id, cl.nome AS cliente_nome, cl.pais AS cliente_pais,
                   d.numero_due, d.chave_acesso, d.data_due,
                   d.cnpj AS due_cnpj, d.cliente AS due_cliente,
                   d.moeda AS due_moeda, d.valor_original AS due_valor_original,
                   d.status AS due_status, d.observacao AS due_observacao,
                   d.created_at AS due_criado_em, d.competencia_id AS due_competencia_id,
                   comp.descricao AS due_competencia_descricao
            FROM due_invoice di
            JOIN invoices i ON i.id=di.invoice_id
            JOIN empresas e ON e.id=i.empresa_id
            LEFT JOIN clientes cl ON cl.id=i.cliente_id
            JOIN dues d ON d.id=di.due_id
            LEFT JOIN competencias comp ON comp.id=d.competencia_id
            WHERE di.invoice_id IN ({placeholders})
                   ORDER BY """ + empresa_order_sql("e") + """, i.numero_invoice, d.numero_due, di.id
        """, invoice_ids).fetchall()
        due_usage = {
            row["due_id"]: decimal_value(due_effect(conn, row["due_id"]))
            for row in due_links
        }
        financial_operations = conn.execute(f"""
            SELECT o.*, cl.nome AS cliente_nome,
                   bc.nome AS banco_credito_nome,
                   bl.nome AS banco_liquidacao_nome,
                   COALESCE(SUM(oi.valor_moeda), 0) AS valor_moeda,
                   GROUP_CONCAT(DISTINCT i.numero_invoice) AS invoices_numeros
            FROM operacoes_financeiras o
            JOIN clientes cl ON cl.id=o.cliente_id
            JOIN contrapartes bc ON bc.id=o.banco_credito_id
            JOIN contrapartes bl ON bl.id=o.banco_liquidacao_id
            LEFT JOIN operacoes_financeiras_invoices oi
                   ON oi.operacao_financeira_id=o.id
            LEFT JOIN invoices i ON i.id=oi.invoice_id
            WHERE EXISTS (
                SELECT 1
                FROM operacoes_financeiras_invoices oi_filter
                WHERE oi_filter.operacao_financeira_id=o.id
                  AND oi_filter.invoice_id IN ({placeholders})
            )
            GROUP BY o.id
            ORDER BY o.data_fechamento DESC, o.id DESC
        """, invoice_ids).fetchall()
        financial_operations = [
            financial_operation_breakdown(row) for row in financial_operations
        ]
        for operation in financial_operations:
            linked_invoices = conn.execute("""
                SELECT oi.invoice_id
                FROM operacoes_financeiras_invoices oi
                WHERE oi.operacao_financeira_id=?
            """, (operation["id"],)).fetchall()
            transfer_rows = []
            for linked in linked_invoices:
                transfer_rows.extend(invoice_transfer_metadata(conn, linked["invoice_id"])["transferencias_historico"])
            operation["transferencias_ids"] = sorted({row["transferencia_id"] for row in transfer_rows})
            operation["empresas_origem_transferencias"] = sorted({
                row["origem_empresa_nome"] for row in transfer_rows if row.get("origem_empresa_nome")
            })
    else:
        due_usage = {}
    conn.close()

    date_fields = {
        "data_emissao", "data_credito", "competencia_data_inicial", "competencia_data_final",
        "created_at", "recebimento_criado_em", "vinculo_criado_em", "contrato_criado_em",
        "data_contrato", "data_recebimento", "data_fechamento", "data_liquidacao",
        "due_data_due", "due_criado_em",
    }
    date_list_fields = {"datas_credito", "datas_fechamento", "datas_liquidacao"}

    def excel_value(value, field=None):
        if value is None:
            return None
        if field in date_fields:
            return date_br(value)
        if field in date_list_fields:
            return "; ".join(date_br(item) for item in value if date_br(item))
        if isinstance(value, (list, tuple, set)):
            return "; ".join(str(item) for item in value if item)
        if isinstance(value, Decimal):
            return float(value)
        if isinstance(value, bool):
            return "Sim" if value else "Nao"
        return value

    def mapped_row(item, fields):
        data = dict(item)
        return {label: excel_value(data.get(key), key) for key, label in fields}

    invoice_fields = [
        ("id", "ID"), ("empresa_id", "Empresa ID"), ("empresa_cnpj", "Empresa - CNPJ"),
        ("empresa_razao_social", "Empresa - Razao social"), ("empresa_apelido", "Empresa - Apelido"),
        ("transferida", "Invoice transferida"), ("transferencia_id", "Transferencia ID"),
        ("transferencia_data", "Data da transferencia"),
        ("empresa_origem_transferencia", "Empresa de origem da transferencia"),
        ("empresa_origem_transferencia_cnpj", "CNPJ da origem da transferencia"),
        ("numero_invoice", "Numero da Invoice"), ("tipo_documento", "Tipo"),
        ("contrato_comercial", "Contrato comercial"),
        ("contrato_comercial_id", "Contrato comercial ID"), ("competencia_id", "Competencia ID"),
        ("competencia_descricao", "Competencia"), ("competencia_data_inicial", "Competencia - inicio"),
        ("competencia_data_final", "Competencia - fim"), ("cliente_id", "Cliente ID"),
        ("cliente_nome", "Cliente"), ("cliente_pais", "Pais do cliente"),
        ("invoice_raiz_id", "Invoice raiz ID"), ("invoice_anterior_id", "Invoice anterior ID"),
        ("invoice_numero_base", "Numero base da Invoice"), ("invoice_parcela", "Parcela"),
        ("banco_referenciado_id", "Banco referenciado ID"),
        ("banco_referenciado_nome", "Banco referenciado"),
        ("data_emissao", "Data de emissao"), ("data_credito", "Data de credito"),
        ("moeda", "Moeda"), ("valor_moeda", "Valor da Invoice"), ("total_recebido", "Total recebido"),
        ("total_baixado", "Total baixado manualmente"),
        ("saldo_recebimento", "Saldo de recebimento"), ("total_cambio_legado", "Total de cambio legado"),
        ("total_cambio", "Total de cambio efetivo"), ("total_fechamentos", "Total de fechamentos"),
        ("total_fechamentos_vinculados", "Fechamentos vinculados"),
        ("total_fechamentos_pendentes", "Fechamentos pendentes"),
        ("saldo_fechamentos", "Saldo disponivel para fechamentos"),
        ("saldo_cambio", "Saldo sem cambio"), ("taxa_cambio_media", "Taxa media de cambio"),
        ("valor_brl", "Valor BRL"), ("status", "Status"), ("status_manual", "Status manual"),
        ("bancos_credito", "Bancos de credito"), ("bancos_liquidacao", "Bancos de liquidacao"),
        ("contratos_numeros", "Contratos de cambio"), ("datas_credito", "Datas de credito"),
        ("datas_fechamento", "Datas de fechamento"), ("datas_liquidacao", "Datas de liquidacao"),
        ("observacao", "Observacao"), ("created_at", "Criado em"),
    ]
    invoice_data = []
    for invoice in invoices:
        item = dict(invoice)
        if item.get("transferida"):
            item["empresa_apelido"] = item.get("empresa_nome_original") or item.get("empresa_apelido")
        item["tipo_documento"] = invoice_type_label(item["tipo_documento"])
        item["status"] = INVOICE_STATUS_LABELS.get(item["status"], item["status"])
        item["status_manual"] = bool(item["status_manual"])
        invoice_data.append(mapped_row(item, invoice_fields))

    receipt_fields = [
        ("recebimento_id", "Recebimento ID"), ("recebimento_alocacao_id", "Alocacao recebimento ID"),
        ("recebimento_compartilhado", "Recebimento compartilhado"),
        ("recebimento_invoice_id", "Invoice fisica do recebimento"), ("invoice_id", "Invoice ID"),
        ("numero_invoice", "Numero da Invoice"), ("tipo_documento", "Tipo"),
        ("empresa_id", "Empresa ID"), ("empresa_cnpj", "Empresa - CNPJ"),
        ("empresa_razao_social", "Empresa - Razao social"), ("empresa_apelido", "Empresa - Apelido"),
        ("transferida", "Invoice transferida"), ("transferencia_id", "Transferencia ID"),
        ("transferencia_data", "Data da transferencia"),
        ("empresa_origem_transferencia", "Empresa de origem da transferencia"),
        ("cliente_id", "Cliente ID"), ("cliente_nome", "Cliente"), ("cliente_pais", "Pais do cliente"),
        ("data_emissao", "Data de emissao"), ("invoice_moeda", "Moeda da Invoice"),
        ("invoice_valor_moeda", "Valor da Invoice"), ("banco_credito_id", "Banco credito ID"),
        ("banco_credito_nome", "Banco de credito"), ("data_credito", "Data de credito"),
        ("moeda", "Moeda do recebimento"), ("valor_moeda", "Valor alocado na parcela"),
        ("valor_recebimento", "Valor fisico recebido"),
        ("documento", "Documento"), ("observacao", "Observacao"),
        ("recebimento_criado_em", "Recebimento criado em"), ("invoice_status", "Status da Invoice"),
    ]
    receipt_data = []
    for row in receipts:
        item = dict(row)
        invoice = invoice_by_id.get(item["invoice_id"])
        if invoice:
            item.update({key: invoice.get(key) for key in (
                "transferida", "transferencia_id", "transferencia_data",
                "empresa_origem_transferencia",
            )})
            item["empresa_apelido"] = invoice.get("empresa_nome_original") or item.get("empresa_apelido")
        item["tipo_documento"] = invoice_type_label(item["tipo_documento"])
        item["invoice_status"] = INVOICE_STATUS_LABELS.get(invoice["status"]) if invoice else None
        receipt_data.append(mapped_row(item, receipt_fields))

    change_fields = [
        ("vinculo_id", "Vinculo ID"), ("tipo_registro", "Tipo de registro"), ("invoice_id", "Invoice ID"),
        ("numero_invoice", "Numero da Invoice"), ("tipo_documento", "Tipo"),
        ("empresa_id", "Empresa ID"), ("empresa_cnpj", "Empresa - CNPJ"),
        ("empresa_razao_social", "Empresa - Razao social"), ("empresa_apelido", "Empresa - Apelido"),
        ("transferida", "Invoice transferida"), ("transferencia_id", "Transferencia ID"),
        ("transferencia_data", "Data da transferencia"),
        ("empresa_origem_transferencia", "Empresa de origem da transferencia"),
        ("cliente_id", "Cliente ID"), ("cliente_nome", "Cliente"), ("cliente_pais", "Pais do cliente"),
        ("data_emissao", "Data de emissao"), ("invoice_moeda", "Moeda da Invoice"),
        ("invoice_valor_moeda", "Valor da Invoice"), ("fechamento_id", "ID de fechamento"),
        ("contrato_id", "Contrato ID"),
        ("numero_contrato", "Numero do Contrato Cambio"), ("banco_liquidacao_id", "Banco liquidacao ID"),
        ("banco", "Banco legado"), ("banco_id", "Banco credito ID"),
        ("banco_credito", "Banco de credito"), ("banco_liquidacao", "Banco de liquidacao"),
        ("data_contrato", "Data do contrato"), ("data_recebimento", "Data de recebimento"),
        ("data_fechamento", "Data de fechamento"), ("data_liquidacao", "Data de liquidacao"),
        ("fechamento_taxa_cambio", "Taxa do fechamento"),
        ("fechamento_valor_brl", "BRL do fechamento"),
        ("contrato_cnpj", "Contrato - CNPJ"), ("contrato_cliente", "Contrato - Cliente"),
        ("contrato_cliente_id", "Contrato - Cliente ID"), ("contrato_moeda", "Moeda do contrato"),
        ("contrato_valor_moeda", "Valor do contrato"), ("contrato_taxa_cambio", "Taxa de cambio"),
        ("contrato_valor_reais", "Valor do contrato em reais"), ("valor_alocado", "Valor alocado"),
        ("contrato_total_alocado", "Total alocado no contrato"), ("contrato_saldo", "Saldo do contrato"),
        ("categoria_cambio", "Categoria Câmbio"),
        ("contrato_status", "Status do contrato"), ("saldo_zerado_manual", "Saldo zerado manualmente"),
        ("contrato_competencia_id", "Contrato - Competencia ID"),
        ("vinculo_observacao", "Observacao do vinculo"), ("contrato_observacao", "Observacao do contrato"),
        ("vinculo_criado_em", "Vinculo criado em"), ("contrato_criado_em", "Contrato criado em"),
        ("invoice_status", "Status da Invoice"),
    ]
    change_data = []
    for row in changes:
        item = dict(row)
        invoice = invoice_by_id.get(item.get("invoice_id"))
        if invoice:
            item.update({key: invoice.get(key) for key in (
                "transferida", "transferencia_id", "transferencia_data",
                "empresa_origem_transferencia",
            )})
            item["empresa_apelido"] = invoice.get("empresa_nome_original") or item.get("empresa_apelido")
        item["tipo_registro"] = item.get("tipo_registro") or "Alocação legada"
        invoice = invoice_by_id.get(item["invoice_id"])
        item["tipo_documento"] = invoice_type_label(item["tipo_documento"])
        item["invoice_status"] = INVOICE_STATUS_LABELS.get(invoice["status"]) if invoice else None
        item["categoria_cambio"] = normalize_cambio_category(
            item.get("categoria_cambio"), required=False
        )
        financeiro = item["categoria_cambio"] == CATEGORIA_CAMBIO_FINANCEIRO
        item["contrato_saldo"] = (
            Decimal("0") if item["saldo_zerado_manual"] or financeiro
            else contract_balance(item["contrato_valor_moeda"], item["contrato_total_alocado"])
        )
        item["contrato_status"] = (
            STATUS_CONCLUIDO if financeiro else (item["contrato_status"] or "")
        )
        item["saldo_zerado_manual"] = bool(item["saldo_zerado_manual"])
        change_data.append(mapped_row(item, change_fields))

    due_fields = [
        ("vinculo_id", "Vinculo ID"), ("invoice_id", "Invoice ID"), ("due_id", "DU-E ID"),
        ("numero_invoice", "Numero da Invoice"), ("tipo_documento", "Tipo"),
        ("empresa_id", "Empresa ID"), ("empresa_cnpj", "Empresa - CNPJ"),
        ("empresa_razao_social", "Empresa - Razao social"), ("empresa_apelido", "Empresa - Apelido"),
        ("transferida", "Invoice transferida"), ("transferencia_id", "Transferencia ID"),
        ("transferencia_data", "Data da transferencia"),
        ("empresa_origem_transferencia", "Empresa de origem da transferencia"),
        ("cliente_id", "Cliente ID"), ("cliente_nome", "Cliente"), ("cliente_pais", "Pais do cliente"),
        ("data_emissao", "Data de emissao"), ("invoice_moeda", "Moeda da Invoice"),
        ("invoice_valor_moeda", "Valor da Invoice"), ("numero_due", "Numero da DU-E"),
        ("chave_acesso", "Chave de acesso"), ("due_data_due", "Data da DU-E"),
        ("due_cnpj", "DU-E - CNPJ"), ("due_cliente", "DU-E - Cliente"),
        ("due_moeda", "Moeda da DU-E"), ("due_valor_original", "Valor original da DU-E"),
        ("due_utilizado", "Total utilizado na DU-E"), ("due_saldo", "Saldo da DU-E"),
        ("due_status", "Status da DU-E"), ("due_competencia_id", "DU-E - Competencia ID"),
        ("due_competencia_descricao", "DU-E - Competencia"), ("valor_vinculado", "Valor vinculado"),
        ("vinculo_observacao", "Observacao do vinculo"), ("due_observacao", "Observacao da DU-E"),
        ("vinculo_criado_em", "Vinculo criado em"), ("due_criado_em", "DU-E criada em"),
        ("invoice_status", "Status da Invoice"),
    ]
    due_data = []
    for row in due_links:
        item = dict(row)
        invoice = invoice_by_id.get(item["invoice_id"])
        if invoice:
            item.update({key: invoice.get(key) for key in (
                "transferida", "transferencia_id", "transferencia_data",
                "empresa_origem_transferencia",
            )})
            item["empresa_apelido"] = invoice.get("empresa_nome_original") or item.get("empresa_apelido")
        item["tipo_documento"] = invoice_type_label(item["tipo_documento"])
        item["invoice_status"] = INVOICE_STATUS_LABELS.get(invoice["status"]) if invoice else None
        item["due_utilizado"] = due_usage.get(item["due_id"], Decimal("0"))
        item["due_saldo"] = due_balance(item["due_valor_original"], item["due_utilizado"])
        due_data.append(mapped_row(item, due_fields))

    operation_fields = [
        ("id", "Operacao ID"), ("numero_operacao", "Numero da Operacao"),
        ("categoria_operacao", "Categoria"), ("cliente_nome", "Cliente"),
        ("banco_credito_nome", "Banco de credito"),
        ("banco_liquidacao_nome", "Banco de liquidacao"),
        ("moeda", "Moeda"), ("operacao_valor_moeda", "Valor total"),
        ("amortizacao_principal_usd", "Amortizacao principal USD"),
        ("despesas_banco_intermediario_usd", "Despesas banco intermediario USD"),
        ("amortizacao_principal_brl", "Amortizacao principal BRL"),
        ("despesas_banco_intermediario_brl", "Despesas banco intermediario BRL"),
        ("valor_brl", "Valor total BRL"), ("taxa_cambio", "Taxa liquidacao"),
        ("data_fechamento", "Data de fechamento"),
        ("data_liquidacao", "Data de liquidacao"),
        ("invoices_numeros", "Invoices"),
        ("transferencias_ids", "Transferencias relacionadas"),
        ("empresas_origem_transferencias", "Empresas de origem das transferencias"),
        ("created_at", "Criado em"),
    ]
    operation_data = [mapped_row(row, operation_fields) for row in financial_operations]

    invoice_columns = [label for _, label in invoice_fields]
    receipt_columns = [label for _, label in receipt_fields]
    change_columns = [label for _, label in change_fields]
    due_columns = [label for _, label in due_fields]
    operation_columns = [label for _, label in operation_fields]
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        sheets = [
            ("Invoices", invoice_data, invoice_columns),
            ("Recebimentos", receipt_data, receipt_columns),
            ("Cambios", change_data, change_columns),
            ("DU-Es", due_data, due_columns),
            ("Operacoes Financeiras", operation_data, operation_columns),
        ]
        for sheet_name, data, columns in sheets:
            pd.DataFrame(data, columns=columns).to_excel(writer, index=False, sheet_name=sheet_name)
        for worksheet in writer.book.worksheets:
            worksheet.freeze_panes = "A2"
            worksheet.auto_filter.ref = worksheet.dimensions
            for cell in worksheet[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="1769AA")
                cell.alignment = Alignment(horizontal="center")
            for column in worksheet.columns:
                letter = get_column_letter(column[0].column)
                width = min(max(max(len(str(cell.value or "")) for cell in column) + 2, 12), 45)
                worksheet.column_dimensions[letter].width = width
    output.seek(0)
    return send_file(output, as_attachment=True, download_name="invoices_exportacao.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

@app.route("/invoice/ultima")
def ultima_invoice():
    raw_empresa_id = request.args.get("empresa_id")
    empresa_id = form_record_id(raw_empresa_id)
    if raw_empresa_id not in (None, "") and not empresa_id:
        return jsonify({"error": "A empresa selecionada é inválida."}), 400

    conn = db()
    try:
        where = ""
        params = []
        if empresa_id:
            if not conn.execute("SELECT id FROM empresas WHERE id=?", (empresa_id,)).fetchone():
                return jsonify({"error": "A empresa selecionada não foi encontrada."}), 400
            where = "WHERE empresa_id=?"
            params.append(empresa_id)
        invoice = conn.execute(f"""
            SELECT empresa_id, numero_invoice, cliente_id, contrato_comercial_id,
                   tipo_documento, competencia_id, banco_referenciado_id,
                   data_emissao, moeda, valor_moeda, status, data_credito,
                   observacao
            FROM invoices
            {where}
            ORDER BY id DESC
            LIMIT 1
        """, params).fetchone()
    finally:
        conn.close()

    if not invoice:
        return jsonify({"error": "Nenhuma Invoice encontrada."}), 404
    return jsonify({
        "empresa_id": invoice["empresa_id"],
        "numero_invoice": invoice["numero_invoice"] or "",
        "cliente_id": invoice["cliente_id"],
        "contrato_comercial_id": invoice["contrato_comercial_id"],
        "tipo_documento": invoice["tipo_documento"] or "",
        "competencia_id": invoice["competencia_id"],
        "banco_referenciado_id": invoice["banco_referenciado_id"],
        "data_emissao": date_br(invoice["data_emissao"]),
        "moeda": invoice["moeda"] or "",
        "valor_moeda": money(invoice["valor_moeda"]),
        "status": invoice["status"] or "",
        "data_credito": invoice["data_credito"] or "",
        "observacao": invoice["observacao"] or "",
    })


@app.route("/invoice/nova", methods=["GET", "POST"])
def nova_invoice():
    conn = db()
    if request.method == "POST":
        try:
            data = invoice_form_data(request.form, conn)
            conn.execute("""
                INSERT INTO invoices
                    (empresa_id,numero_invoice,tipo_documento,competencia_id,cliente_id,banco_referenciado_id,
                     data_emissao,moeda,valor_moeda,contrato_comercial,contrato_comercial_id,status,status_manual,
                     desdobramento_habilitado,data_credito,observacao)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (data["empresa_id"], data["numero_invoice"], data["tipo_documento"], data["competencia_id"], data["cliente_id"],
                  data["banco_referenciado_id"], data["data_emissao"], data["moeda"], data["valor_moeda"],
                  data["contrato_comercial"], data["contrato_comercial_id"], data["status"], data["status_manual"], 1,
                  data["data_credito"], data["observacao"]))
            invoice_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
            conn.commit(); conn.close()
            flash("Invoice cadastrada com sucesso.", "success")
            return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))
        except sqlite3.IntegrityError:
            conn.rollback(); flash("Já existe uma Invoice com essa empresa, número e tipo documental.", "danger")
        except ValueError as exc:
            conn.rollback(); flash(str(exc), "danger")
    empresas = conn.execute("SELECT id,razao_social,apelido,cnpj,prioridade FROM empresas ORDER BY " + empresa_order_sql()).fetchall()
    clientes = clientes_for_form(conn)
    selected_cliente_id = (
        form_record_id(request.form.get("cliente_id"))
        if request.method == "POST"
        else None
    )
    contratos_comerciais = invoice_commercial_contracts_for_form(
        conn, selected_cliente_id
    )
    competencias = competencias_for_empresa(conn, None)
    contrapartes = contrapartes_for_form(conn)
    padroes_por_empresa = configuracoes_padrao_por_empresa(conn)
    empresa_id = form_record_id(request.form.get("empresa_id")) if request.method == "POST" else None
    competencia_id = form_record_id(request.form.get("competencia_id")) if request.method == "POST" else None
    if not competencia_id and empresa_id:
        sugerida = sugerir_competencia(
            conn, empresa_id, request.form.get("data_emissao") or date.today().isoformat()
        )
        competencia_id = sugerida["id"] if sugerida else None
    banco_referenciado_id = (
        form_record_id(request.form.get("banco_referenciado_id"))
        if request.method == "POST" and "banco_referenciado_id" in request.form
        else None
    )
    conn.close()
    return render_template("invoice_form.html", invoice=None, empresas=empresas, empresa_id=empresa_id,
                           competencia_id=competencia_id, clientes=clientes,
                           contratos_comerciais=contratos_comerciais,
                           competencias=competencias,
                           contrapartes=contrapartes,
                           padroes_por_empresa=padroes_por_empresa,
                           banco_referenciado_id=banco_referenciado_id,
                           invoice_types=INVOICE_STATUS_TYPES,
                           invoice_statuses=INVOICE_STATUS_LABELS)

@app.route("/invoice/<int:invoice_id>")
def detalhe_invoice(invoice_id):
    conn = db(); data = invoice_detail_data(conn, invoice_id)
    if not data:
        conn.close()
        return "Invoice não encontrada", 404
    invoice, empresas, clientes, contrapartes, dues, contratos = data
    padroes = configuracoes_padrao_for_empresa(conn, invoice["empresa_id"])
    conn.close()
    return render_template("invoice_detail.html", invoice=invoice, empresas=empresas, clientes=clientes,
                           contrapartes=contrapartes, dues=dues, contratos=contratos,
                           padroes=padroes,
                           invoice_types=INVOICE_STATUS_TYPES)

@app.route("/invoice/<int:invoice_id>/editar", methods=["GET", "POST"])
def editar_invoice(invoice_id):
    conn = db(); current = conn.execute("SELECT * FROM invoices WHERE id=?", (invoice_id,)).fetchone()
    if not current:
        conn.close(); return "Invoice não encontrada", 404
    if request.method == "POST":
        try:
            data = invoice_form_data(request.form, conn, current=current)
            summary = invoice_summary(conn, invoice_id)
            if data["empresa_id"] != current["empresa_id"] and conn.execute("""
                SELECT 1
                FROM transferencias_empresas_itens ti
                JOIN transferencias_empresas t ON t.id=ti.transferencia_id
                WHERE t.status='ATIVA'
                  AND (ti.invoice_origem_id=? OR ti.invoice_destino_id=?)
                LIMIT 1
            """, (invoice_id, invoice_id)).fetchone():
                raise ValueError(
                    "A empresa de uma Invoice com transferência ativa só pode ser alterada pelo módulo de Transferências entre empresas."
                )
            if summary["linhagem"].get("numero_parcela") and (
                data["empresa_id"] != current["empresa_id"]
                or data["numero_invoice"] != current["numero_invoice"]
                or data["tipo_documento"] != current["tipo_documento"]
                or data["moeda"] != current["moeda"]
                or decimal_value(data["valor_moeda"]) != decimal_value(current["valor_moeda"])
            ):
                raise ValueError(
                    "Empresa, número, tipo, moeda e valor de uma Invoice desdobrada não podem ser alterados."
                )
            if decimal_value(data["valor_moeda"]) < (
                summary["total_recebido"] + summary["total_baixado"]
            ):
                raise ValueError(
                    "O valor da Invoice não pode ficar abaixo do total recebido e do saldo baixado."
                )
            if decimal_value(data["valor_moeda"]) < (
                summary["total_cambio_legado"]
                + summary["total_fechamentos"]
                + summary.get("total_operacoes_financeiras", 0)
            ):
                raise ValueError("O valor da Invoice não pode ficar abaixo do total de câmbio.")
            if data["moeda"] != current["moeda"] and (
                summary["total_recebido"] > SALDO_TOLERANCE or
                summary["total_baixado"] > SALDO_TOLERANCE or
                summary["total_cambio"] > SALDO_TOLERANCE or
                summary["total_fechamentos"] > SALDO_TOLERANCE or
                summary.get("total_operacoes_financeiras", 0) > SALDO_TOLERANCE
            ):
                raise ValueError("Não é possível alterar a moeda de uma Invoice com recebimento ou câmbio vinculado.")
            central_header = conn.execute("""
                SELECT h.cliente_id, h.moeda
                FROM fechamentos_cambio f JOIN fechamentos h ON h.id=f.fechamento_id
                WHERE f.invoice_id=? LIMIT 1
            """, (invoice_id,)).fetchone()
            if central_header and (
                central_header["cliente_id"] != data["cliente_id"]
                or central_header["moeda"] != data["moeda"]
            ):
                raise ValueError("Cliente e moeda não podem ser alterados enquanto a Invoice pertence a um Fechamento centralizado.")
            conn.execute("""
                UPDATE invoices SET empresa_id=?,numero_invoice=?,tipo_documento=?,competencia_id=?,cliente_id=?,data_emissao=?,
                    banco_referenciado_id=?,moeda=?,valor_moeda=?,contrato_comercial=?,contrato_comercial_id=?,status=?,status_manual=?,data_credito=?,observacao=? WHERE id=?
            """, (data["empresa_id"], data["numero_invoice"], data["tipo_documento"], data["competencia_id"], data["cliente_id"],
                  data["data_emissao"], data["banco_referenciado_id"], data["moeda"], data["valor_moeda"], data["contrato_comercial"], data["contrato_comercial_id"],
                  data["status"], data["status_manual"], data["data_credito"], data["observacao"], invoice_id))
            sync_contracts_for_invoice(conn, invoice_id)
            refresh_invoice_status(conn, invoice_id)
            conn.commit(); conn.close()
            flash("Invoice atualizada com sucesso.", "success")
            return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))
        except sqlite3.IntegrityError:
            conn.rollback(); flash("Já existe uma Invoice com essa empresa, número e tipo documental.", "danger")
        except ValueError as exc:
            conn.rollback(); flash(str(exc), "danger")
    empresas = conn.execute("SELECT id,razao_social,apelido,cnpj,prioridade FROM empresas ORDER BY " + empresa_order_sql()).fetchall()
    clientes = clientes_for_form(conn)
    selected_cliente_id = (
        form_record_id(request.form.get("cliente_id"))
        if request.method == "POST" and "cliente_id" in request.form
        else current["cliente_id"]
    )
    contratos_comerciais = invoice_commercial_contracts_for_form(
        conn, selected_cliente_id
    )
    competencias = competencias_for_empresa(conn, None)
    contrapartes = contrapartes_for_form(conn)
    padroes_por_empresa = configuracoes_padrao_por_empresa(conn)
    empresa_id = current["empresa_id"]
    competencia_id = current["competencia_id"]
    banco_referenciado_id = (
        form_record_id(request.form.get("banco_referenciado_id"))
        if request.method == "POST" and "banco_referenciado_id" in request.form
        else current["banco_referenciado_id"]
    )
    editing_lineage = invoice_lineage(conn, invoice_id)
    conn.close()
    return render_template("invoice_form.html", invoice=current, empresas=empresas, empresa_id=empresa_id,
                           competencia_id=competencia_id, clientes=clientes,
                           contratos_comerciais=contratos_comerciais,
                           competencias=competencias,
                           contrapartes=contrapartes,
                           padroes_por_empresa=padroes_por_empresa,
                           banco_referenciado_id=banco_referenciado_id,
                           invoice_lineage=editing_lineage,
                           invoice_types=INVOICE_STATUS_TYPES,
                           invoice_statuses=INVOICE_STATUS_LABELS)

@app.route("/invoice/<int:invoice_id>/excluir", methods=["POST"])
def excluir_invoice(invoice_id):
    conn = db()
    redirect_target = url_for("lista_invoices")
    try:
        conn.execute("BEGIN IMMEDIATE")
        result = delete_invoice_if_unlinked(conn, invoice_id)
        if not result["deleted"]:
            conn.rollback()
            redirect_target = url_for("detalhe_invoice", invoice_id=invoice_id)
            flash(invoice_deletion_blocked_message(result), "danger")
        else:
            conn.commit()
            flash(
                f"{invoice_deletion_label(result['invoice'])} excluída com sucesso.",
                "success",
            )
    except ValueError as exc:
        conn.rollback()
        flash(str(exc), "danger")
    except (sqlite3.Error, OverflowError):
        conn.rollback()
        flash("Não foi possível concluir a exclusão da Invoice.", "danger")
    except Exception:
        conn.rollback()
        flash("Não foi possível concluir a exclusão da Invoice.", "danger")
    finally:
        conn.close()
    return redirect(redirect_target)

@app.route("/invoice/<int:invoice_id>/recebimentos", methods=["POST"])
def adicionar_recebimento_invoice(invoice_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        amount = parse_number(request.form.get("valor_moeda"))
        receipt = prepare_invoice_receipt(
            conn, invoice_id, amount, request.form.get("banco_credito_id"),
            request.form.get("data_credito"),
        )
        insert_invoice_receipt(
            conn, receipt, request.form.get("documento"), request.form.get("observacao")
        )
        refresh_invoice_status_after_receipt(conn, invoice_id); sync_contracts_for_invoice(conn, invoice_id); conn.commit()
        flash("Recebimento registrado com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback(); flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível registrar o recebimento.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))


@app.route("/invoices/recebimentos", methods=["POST"])
def registrar_recebimentos_lote():
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        invoice_ids = selected_record_ids(request.form, "registrar recebimentos")
        ensure_existing_record_ids(conn, "invoices", invoice_ids, "Invoices")

        receipts = []
        for invoice_id in invoice_ids:
            summary = invoice_summary(conn, invoice_id)
            if not summary:
                raise ValueError("Invoice não encontrada.")
            amount = summary["saldo_recebimento"]
            if amount <= SALDO_TOLERANCE:
                raise ValueError(
                    f"A Invoice {summary['numero_invoice']} não possui saldo de recebimento."
                )
            receipts.append(prepare_invoice_receipt(
                conn, invoice_id, amount, request.form.get("banco_credito_id"),
                request.form.get("data_credito"), require_bank=True,
            ))

        for receipt in receipts:
            insert_invoice_receipt(conn, receipt)
        for invoice_id in invoice_ids:
            refresh_invoice_status_after_receipt(conn, invoice_id)
            sync_contracts_for_invoice(conn, invoice_id)

        conn.commit()
        flash(f"{len(receipts)} recebimento(s) registrado(s) com sucesso.", "success")
    except (ValueError, sqlite3.Error, OverflowError) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível registrar os recebimentos.", "danger")
    finally:
        conn.close()
    return redirect_batch_result(
        "lista_invoices", excluded_keys={"banco_credito_id", "data_credito"}
    )


@app.route("/invoice/<int:invoice_id>/recebimentos/<int:receipt_id>/editar", methods=["POST"])
def editar_recebimento_invoice(invoice_id, receipt_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        summary = invoice_summary(conn, invoice_id)
        receipt = conn.execute("SELECT * FROM recebimentos_invoice WHERE id=? AND invoice_id=?", (receipt_id, invoice_id)).fetchone()
        if not summary or not receipt:
            raise ValueError("Recebimento não encontrado.")
        if receipt_is_shared(conn, receipt_id):
            raise ValueError("Este recebimento é compartilhado entre parcelas e não pode ser editado.")
        amount = parse_number(request.form.get("valor_moeda"))
        if decimal_value(amount) <= 0:
            raise ValueError("O valor do recebimento deve ser maior que zero.")
        new_received = summary["total_recebido"] - decimal_value(receipt["valor_moeda"]) + decimal_value(amount)
        validate_invoice_balances(summary, replacement_recebido=new_received)
        central_header = conn.execute("""
            SELECT h.banco_credito_id FROM fechamentos_cambio f
            JOIN fechamentos h ON h.id=f.fechamento_id
            WHERE f.invoice_id=? LIMIT 1
        """, (invoice_id,)).fetchone()
        bank = resolve_counterparty(
            conn, request.form.get("banco_credito_id"), required=bool(central_header)
        )
        if central_header and bank["id"] != central_header["banco_credito_id"]:
            raise ValueError("O Banco de Crédito deve permanecer igual ao do Fechamento centralizado.")
        data_credito = parse_date(request.form.get("data_credito")) or receipt["data_credito"] or date.today().isoformat()
        if not data_credito:
            raise ValueError("A data de crédito é obrigatória.")
        conn.execute("""
            UPDATE recebimentos_invoice SET banco_credito_id=?,data_credito=?,valor_moeda=?,documento=?,observacao=?
            WHERE id=? AND invoice_id=?
        """, (bank["id"] if bank else None, data_credito, amount,
              (request.form.get("documento") or "").strip() or None,
              (request.form.get("observacao") or "").strip() or None, receipt_id, invoice_id))
        refresh_invoice_status_after_receipt(conn, invoice_id); sync_contracts_for_invoice(conn, invoice_id); conn.commit(); flash("Recebimento atualizado com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback(); flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível atualizar o recebimento.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))

@app.route("/invoice/<int:invoice_id>/recebimentos/<int:receipt_id>/excluir", methods=["POST"])
def excluir_recebimento_invoice(invoice_id, receipt_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        summary = invoice_summary(conn, invoice_id)
        receipt = conn.execute("SELECT valor_moeda FROM recebimentos_invoice WHERE id=? AND invoice_id=?", (receipt_id, invoice_id)).fetchone()
        if not summary or not receipt:
            raise ValueError("Recebimento não encontrado.")
        if receipt_is_shared(conn, receipt_id):
            raise ValueError("Este recebimento é compartilhado entre parcelas e não pode ser excluído.")
        new_received = summary["total_recebido"] - decimal_value(receipt["valor_moeda"])
        validate_invoice_balances(summary, replacement_recebido=new_received)
        central_header = conn.execute("""
            SELECT h.banco_credito_id FROM fechamentos_cambio f
            JOIN fechamentos h ON h.id=f.fechamento_id
            WHERE f.invoice_id=? LIMIT 1
        """, (invoice_id,)).fetchone()
        if central_header:
            remaining = conn.execute("""
                SELECT DISTINCT banco_credito_id FROM recebimentos_invoice
                WHERE invoice_id=? AND id<>?
            """, (invoice_id, receipt_id)).fetchall()
            remaining_ids = {row[0] for row in remaining}
            if not remaining or None in remaining_ids or remaining_ids != {central_header["banco_credito_id"]}:
                raise ValueError("Não é possível remover o último recebimento ou alterar os Bancos de Crédito de um Fechamento centralizado.")
        conn.execute("DELETE FROM recebimentos_invoice WHERE id=? AND invoice_id=?", (receipt_id, invoice_id))
        refresh_invoice_status(conn, invoice_id); sync_contracts_for_invoice(conn, invoice_id); conn.commit(); flash("Recebimento excluído com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback(); flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível excluir o recebimento.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))


@app.route("/invoice/<int:invoice_id>/baixa", methods=["POST"])
def baixar_saldo_invoice(invoice_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        summary = invoice_summary(conn, invoice_id)
        if not summary:
            raise ValueError("Invoice não encontrada.")

        justificativa = (request.form.get("justificativa_baixa") or "").strip().upper()
        if not justificativa:
            raise ValueError("A justificativa de baixa é obrigatória.")

        valor_baixa = decimal_value(summary["saldo_recebimento"])
        if valor_baixa <= SALDO_TOLERANCE:
            raise ValueError("Esta Invoice não possui saldo de recebimento para baixar.")

        data_baixa = parse_date(request.form.get("data_baixa")) or date.today().isoformat()
        conn.execute("""
            INSERT INTO invoice_baixas
                (invoice_id,moeda,valor_moeda,justificativa_baixa,data_baixa)
            VALUES (?,?,?,?,?)
        """, (invoice_id, summary["moeda"], float(valor_baixa), justificativa, data_baixa))
        refresh_invoice_status(conn, invoice_id)
        conn.commit()
        flash("Saldo residual baixado com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível baixar o saldo residual.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))


@app.route("/invoice/<int:invoice_id>/baixas/<int:baixa_id>/excluir", methods=["POST"])
def excluir_baixa_invoice(invoice_id, baixa_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        baixa = conn.execute(
            "SELECT id FROM invoice_baixas WHERE id=? AND invoice_id=?",
            (baixa_id, invoice_id),
        ).fetchone()
        if not baixa:
            raise ValueError("Baixa manual não encontrada.")
        conn.execute(
            "DELETE FROM invoice_baixas WHERE id=? AND invoice_id=?",
            (baixa_id, invoice_id),
        )
        refresh_invoice_status(conn, invoice_id)
        conn.commit()
        flash("Baixa manual excluída; o saldo residual voltou a ser considerado.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível excluir a baixa manual.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))


@app.route("/invoice/<int:invoice_id>/cambio", methods=["POST"])
def adicionar_cambio_invoice(invoice_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        summary = invoice_summary(conn, invoice_id)
        if not summary:
            raise ValueError("Invoice não encontrada.")
        amount = parse_number(request.form.get("valor_alocado"))
        if decimal_value(amount) <= 0:
            raise ValueError("O valor de câmbio deve ser maior que zero.")
        validate_invoice_balances(summary, extra_cambio=amount)
        metadata = contract_metadata_from_form(request.form, conn)
        metadata["contrato_id"] = request.form.get("contrato_id")
        contract_id = contract_for_invoice(conn, summary, metadata)
        link = conn.execute("SELECT id FROM invoice_contrato_cambio WHERE invoice_id=? AND contrato_id=?", (invoice_id, contract_id)).fetchone()
        if link:
            conn.execute("UPDATE invoice_contrato_cambio SET valor_alocado=valor_alocado+?,observacao=? WHERE id=?",
                         (amount, metadata.get("observacao"), link["id"]))
        else:
            conn.execute("INSERT INTO invoice_contrato_cambio(invoice_id,contrato_id,valor_alocado,observacao) VALUES (?,?,?,?)",
                         (invoice_id, contract_id, amount, metadata.get("observacao")))
        sync_contract_cache(conn, contract_id); refresh_invoice_status(conn, invoice_id)
        conn.commit(); flash("Câmbio vinculado à Invoice com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback(); flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível vincular o câmbio.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))

@app.route("/invoice/<int:invoice_id>/cambio/<int:link_id>/editar", methods=["POST"])
def editar_cambio_invoice(invoice_id, link_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        summary = invoice_summary(conn, invoice_id)
        link = conn.execute("SELECT * FROM invoice_contrato_cambio WHERE id=? AND invoice_id=?", (link_id, invoice_id)).fetchone()
        if not summary or not link:
            raise ValueError("Vínculo de câmbio não encontrado.")
        amount = parse_number(request.form.get("valor_alocado"))
        if decimal_value(amount) <= 0:
            raise ValueError("O valor de câmbio deve ser maior que zero.")
        new_total = summary["total_cambio"] - decimal_value(link["valor_alocado"]) + decimal_value(amount)
        validate_invoice_balances(summary, replacement_cambio=new_total)
        conn.execute("UPDATE invoice_contrato_cambio SET valor_alocado=?,observacao=? WHERE id=?",
                     (amount, (request.form.get("observacao") or "").strip() or None, link_id))
        sync_contract_cache(conn, link["contrato_id"]); refresh_invoice_status(conn, invoice_id)
        conn.commit(); flash("Alocação de câmbio atualizada com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback(); flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível atualizar o câmbio.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))

@app.route("/invoice/<int:invoice_id>/cambio/<int:link_id>/excluir", methods=["POST"])
def excluir_cambio_invoice(invoice_id, link_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        link = conn.execute("SELECT * FROM invoice_contrato_cambio WHERE id=? AND invoice_id=?", (link_id, invoice_id)).fetchone()
        if not link:
            raise ValueError("Vínculo de câmbio não encontrado.")
        conn.execute("DELETE FROM invoice_contrato_cambio WHERE id=?", (link_id,))
        sync_contract_cache(conn, link["contrato_id"])
        if not conn.execute("""SELECT 1 FROM invoice_contrato_cambio WHERE contrato_id=?
                              UNION ALL
                              SELECT 1 FROM fechamentos_cambio WHERE contrato_id=?
                              UNION ALL
                              SELECT 1 FROM fechamentos WHERE contrato_id=?
                              LIMIT 1""", (link["contrato_id"], link["contrato_id"], link["contrato_id"])).fetchone():
            if conn.execute("SELECT 1 FROM due_contratos WHERE contrato_id=?", (link["contrato_id"],)).fetchone():
                raise ValueError("O Contrato Câmbio possui vínculo direto com DU-E e não pode ficar sem Invoice.")
            conn.execute("DELETE FROM contratos WHERE id=?", (link["contrato_id"],))
        refresh_invoice_status(conn, invoice_id); conn.commit(); flash("Vínculo de câmbio excluído com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback(); flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível excluir o câmbio.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))

@app.route("/invoice/<int:invoice_id>/fechamentos", methods=["POST"])
def adicionar_fechamento_cambio(invoice_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        summary = invoice_summary(conn, invoice_id)
        if not summary:
            raise ValueError("Invoice não encontrada.")
        if summary["fechamentos_ids"]:
            raise ValueError("Esta Invoice já pertence a um Fechamento centralizado; use a Gestão de Fechamentos para registrar outro grupo.")
        amount = parse_number(request.form.get("valor_moeda"))
        if decimal_value(amount) <= 0:
            raise ValueError("O valor do fechamento deve ser maior que zero.")
        data_fechamento = parse_date(request.form.get("data_fechamento")) or date.today().isoformat()
        validate_invoice_closing_total(summary, summary["total_fechamentos"] + decimal_value(amount))
        contrato_id = contract_for_fechamento(conn, summary, request.form, data_fechamento)
        child_id = split_invoice_for_closing(conn, summary, amount)
        conn.execute("""
            INSERT INTO fechamentos_cambio
                (invoice_id,contrato_id,moeda,valor_moeda,data_fechamento,observacao)
            VALUES (?,?,?,?,?,?)
        """, (
            invoice_id, contrato_id, summary["moeda"], amount, data_fechamento,
            (request.form.get("observacao") or "").strip() or None,
        ))
        if contrato_id:
            sync_contract_cache(conn, contrato_id)
        if child_id:
            refresh_invoice_status(conn, invoice_id, force=True)
            refresh_invoice_status(conn, child_id, force=True)
        else:
            refresh_invoice_status_after_closing(conn, invoice_id)
        conn.commit()
        flash("Fechamento de câmbio registrado com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível registrar o fechamento.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))

@app.route("/invoice/<int:invoice_id>/fechamentos/<int:fechamento_id>/editar", methods=["POST"])
def editar_fechamento_cambio(invoice_id, fechamento_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        summary = invoice_summary(conn, invoice_id)
        fechamento = conn.execute(
            "SELECT * FROM fechamentos_cambio WHERE id=? AND invoice_id=?",
            (fechamento_id, invoice_id),
        ).fetchone()
        if not summary or not fechamento:
            raise ValueError("Fechamento de câmbio não encontrado.")
        if fechamento["fechamento_id"]:
            raise ValueError("Este item pertence a um grupo centralizado; edite o Fechamento pela Gestão de Fechamentos.")
        amount = parse_number(request.form.get("valor_moeda"))
        if decimal_value(amount) <= 0:
            raise ValueError("O valor do fechamento deve ser maior que zero.")
        if summary["linhagem"].get("numero_parcela") and decimal_value(amount) != decimal_value(fechamento["valor_moeda"]):
            raise ValueError("O valor do fechamento de uma parcela gerada não pode ser alterado manualmente.")
        total_fechamentos = (
            summary["total_fechamentos"]
            - decimal_value(fechamento["valor_moeda"])
            + decimal_value(amount)
        )
        validate_invoice_closing_total(summary, total_fechamentos)
        data_fechamento = parse_date(request.form.get("data_fechamento")) or fechamento["data_fechamento"]
        old_contract_id = fechamento["contrato_id"]
        contrato_id = contract_for_fechamento(conn, summary, request.form, data_fechamento)
        conn.execute("""
            UPDATE fechamentos_cambio
            SET contrato_id=?,moeda=?,valor_moeda=?,data_fechamento=?,observacao=?
            WHERE id=? AND invoice_id=?
        """, (
            contrato_id, summary["moeda"], amount, data_fechamento,
            (request.form.get("observacao") or "").strip() or None,
            fechamento_id, invoice_id,
        ))
        for contract_id in {old_contract_id, contrato_id} - {None}:
            sync_contract_cache(conn, contract_id)
        refresh_invoice_status_after_closing(conn, invoice_id)
        conn.commit()
        flash("Fechamento de câmbio atualizado com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível atualizar o fechamento.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))

@app.route("/invoice/<int:invoice_id>/fechamentos/<int:fechamento_id>/excluir", methods=["POST"])
def excluir_fechamento_cambio(invoice_id, fechamento_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        fechamento = conn.execute(
            "SELECT contrato_id, fechamento_id FROM fechamentos_cambio WHERE id=? AND invoice_id=?",
            (fechamento_id, invoice_id),
        ).fetchone()
        if not fechamento:
            raise ValueError("Fechamento de câmbio não encontrado.")
        if fechamento["fechamento_id"]:
            raise ValueError("Este item pertence a um grupo centralizado; exclua o grupo pela Gestão de Fechamentos.")
        conn.execute("DELETE FROM fechamentos_cambio WHERE id=? AND invoice_id=?", (fechamento_id, invoice_id))
        if fechamento["contrato_id"]:
            sync_contract_cache(conn, fechamento["contrato_id"])
        refresh_invoice_status_after_closing(conn, invoice_id)
        conn.commit()
        flash("Fechamento de câmbio excluído com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível excluir o fechamento.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))

@app.route("/contrato/<int:contrato_id>/fechamentos/vincular", methods=["POST"])
def vincular_fechamento_contrato(contrato_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        contrato = conn.execute("SELECT * FROM contratos WHERE id=?", (contrato_id,)).fetchone()
        fechamento_id = form_record_id(request.form.get("fechamento_id"))
        fechamento = conn.execute(
            "SELECT * FROM fechamentos_cambio WHERE id=? AND contrato_id IS NULL",
            (fechamento_id,),
        ).fetchone() if fechamento_id else None
        invoice = conn.execute("SELECT * FROM invoices WHERE id=?", (fechamento["invoice_id"],)).fetchone() if fechamento else None
        if not contrato or not fechamento or not invoice:
            raise ValueError("Contrato ou fechamento de câmbio não encontrado.")
        if fechamento["fechamento_id"]:
            raise ValueError("Itens de um Fechamento centralizado devem ser geridos pela Gestão de Fechamentos.")
        if (contrato["cliente_id"] and invoice["cliente_id"]
                and contrato["cliente_id"] != invoice["cliente_id"]):
            raise ValueError("O Cliente do fechamento deve ser o mesmo Cliente do Contrato Câmbio.")
        if contrato["moeda"] != invoice["moeda"] and contract_has_exchange_links(conn, contrato_id):
            raise ValueError("A moeda do Contrato Câmbio deve ser igual à moeda da Invoice.")
        if contrato["moeda"] != invoice["moeda"]:
            conn.execute("UPDATE contratos SET moeda=? WHERE id=?", (invoice["moeda"], contrato_id))
        conn.execute("UPDATE fechamentos_cambio SET contrato_id=? WHERE id=?", (contrato_id, fechamento_id))
        sync_contract_cache(conn, contrato_id)
        refresh_invoice_status_after_closing(conn, invoice["id"])
        conn.commit()
        flash("Fechamento de câmbio vinculado ao Contrato com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback()
        flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível vincular o fechamento.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_contrato", contrato_id=contrato_id))

@app.route("/invoice/<int:invoice_id>/due", methods=["POST"])
def adicionar_due_invoice(invoice_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        summary = invoice_summary(conn, invoice_id)
        due_id = form_record_id(request.form.get("due_id"))
        due = conn.execute("SELECT * FROM dues WHERE id=?", (due_id,)).fetchone() if due_id else None
        if not summary or not due:
            raise ValueError("Invoice ou DU-E não encontrada.")
        if due["moeda"] != summary["moeda"]:
            raise ValueError("A moeda da DU-E deve ser igual à moeda da Invoice.")
        amount = parse_number(request.form.get("valor_vinculado"))
        if decimal_value(amount) <= 0:
            raise ValueError("O valor do vínculo deve ser maior que zero.")
        current = conn.execute("SELECT valor_vinculado FROM due_invoice WHERE due_id=? AND invoice_id=?", (due_id, invoice_id)).fetchone()
        existing = decimal_value(current["valor_vinculado"]) if current else Decimal("0")
        total_due_invoice = decimal_value(conn.execute("SELECT COALESCE(SUM(valor_vinculado),0) FROM due_invoice WHERE invoice_id=?", (invoice_id,)).fetchone()[0])
        if current:
            total_due_invoice -= existing
        ensure_non_negative_balance(summary["total_cambio"] - total_due_invoice - decimal_value(amount),
                                    "O vínculo com DU-E não pode ultrapassar o total de câmbio da Invoice.")
        conn.execute("""
            INSERT INTO due_invoice(due_id,invoice_id,valor_vinculado,observacao) VALUES (?,?,?,?)
            ON CONFLICT(due_id,invoice_id) DO UPDATE SET valor_vinculado=excluded.valor_vinculado,
                observacao=excluded.observacao
        """, (due_id, invoice_id, amount, (request.form.get("observacao") or "").strip() or None))
        conn.commit(); flash("Invoice vinculada à DU-E para rastreabilidade.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback(); flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível vincular a DU-E.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))

@app.route("/invoice/<int:invoice_id>/due/<int:link_id>/excluir", methods=["POST"])
def excluir_due_invoice(invoice_id, link_id):
    conn = db()
    try:
        conn.execute("DELETE FROM due_invoice WHERE id=? AND invoice_id=?", (link_id, invoice_id)); conn.commit()
        flash("Vínculo Invoice↔DU-E excluído com sucesso.", "success")
    except sqlite3.Error:
        conn.rollback(); flash("Não foi possível excluir o vínculo com a DU-E.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))

@app.route("/invoice/<int:invoice_id>/due/<int:link_id>/editar", methods=["POST"])
def editar_due_invoice(invoice_id, link_id):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        summary = invoice_summary(conn, invoice_id)
        link = conn.execute("SELECT * FROM due_invoice WHERE id=? AND invoice_id=?", (link_id, invoice_id)).fetchone()
        if not summary or not link:
            raise ValueError("Vínculo Invoice↔DU-E não encontrado.")
        amount = parse_number(request.form.get("valor_vinculado"))
        if decimal_value(amount) <= 0:
            raise ValueError("O valor do vínculo deve ser maior que zero.")
        linked = decimal_value(conn.execute("SELECT COALESCE(SUM(valor_vinculado),0) FROM due_invoice WHERE invoice_id=?", (invoice_id,)).fetchone()[0])
        linked = linked - decimal_value(link["valor_vinculado"]) + decimal_value(amount)
        ensure_non_negative_balance(summary["total_cambio"] - linked,
                                    "O vínculo com DU-E não pode ultrapassar o total de câmbio da Invoice.")
        conn.execute("UPDATE due_invoice SET valor_vinculado=?,observacao=? WHERE id=?",
                     (amount, (request.form.get("observacao") or "").strip() or None, link_id))
        conn.commit(); flash("Vínculo Invoice↔DU-E atualizado com sucesso.", "success")
    except (ValueError, sqlite3.Error) as exc:
        conn.rollback(); flash(str(exc) if isinstance(exc, ValueError) else "Não foi possível atualizar o vínculo.", "danger")
    finally:
        conn.close()
    return redirect(url_for("detalhe_invoice", invoice_id=invoice_id))

@app.route("/invoices/<int:invoice_id>/saldo")
def saldo_invoice(invoice_id):
    conn = db(); summary = invoice_summary(conn, invoice_id); conn.close()
    if not summary:
        return jsonify({"error": "Invoice não encontrada."}), 404
    return jsonify({
        "id": summary["id"], "numero_invoice": summary["numero_invoice"], "moeda": summary["moeda"],
        "valor_invoice": float(summary["valor_moeda"]), "total_recebido": float(summary["total_recebido"]),
        "total_baixado": float(summary["total_baixado"]),
        "saldo_recebimento": float(summary["saldo_recebimento"]),
        "total_cambio_legado": float(summary["total_cambio_legado"]),
        "total_cambio": float(summary["total_cambio"]),
        "total_fechamentos": float(summary["total_fechamentos"]),
        "total_fechamentos_vinculados": float(summary["total_fechamentos_vinculados"]),
        "total_fechamentos_pendentes": float(summary["total_fechamentos_pendentes"]),
        "total_operacoes_financeiras": float(summary["total_operacoes_financeiras"]),
        "saldo_fechamentos": float(summary["saldo_fechamentos"]),
        "saldo_cambio": float(summary["saldo_cambio"]), "status": summary["status"],
        "status_label": INVOICE_STATUS_LABELS[summary["status"]],
        "baixas": [
            {
                "id": row["id"], "valor_moeda": float(row["valor_moeda"]),
                "moeda": row["moeda"], "justificativa_baixa": row["justificativa_baixa"],
                "data_baixa": row["data_baixa"], "created_at": row["created_at"],
            }
            for row in summary["baixas"]
        ],
    })

def invoice_import_preview_context(payload):
    groups = {}
    for row in payload["rows"]:
        groups.setdefault((row["cnpj"], row["numero_invoice"], row["tipo_documento"]), []).append(row)
    return [{"group_id": f"g{index}", "key": key, "rows": rows,
             "existing": payload.get("existing_by_key", {}).get("|".join(map(str, key)))}
            for index, (key, rows) in enumerate(groups.items())]

def revalidate_invoice_import_stage(conn, payload):
    expected = payload.get("existing_by_key", {})
    current = invoice_identity_rows(conn, payload.get("rows", []))
    for key, snapshot in expected.items():
        if invoice_import_snapshot(current.get(tuple(key.split("|")))) != snapshot:
            raise ValueError("Uma Invoice foi alterada desde a prévia. Analise a planilha novamente.")

@app.route("/invoices/importar", methods=["POST"])
def importar_invoices():
    conn = None
    try:
        import pandas as pd
        arquivo = request.files.get("arquivo")
        if not arquivo or not arquivo.filename:
            flash("Selecione um arquivo Excel de Invoices.", "danger")
            return redirect(url_for("lista_invoices"))
        df = pd.read_excel(arquivo)
        df.columns = normalize_invoice_import_columns(df.columns)
        rows = prepare_invoice_import_rows(df, pd)
        conn = db()
        resolve_invoice_import_companies(conn, rows)
        bank_suggestions = resolve_invoice_import_banks(conn, rows)
        client_suggestions = resolve_invoice_import_clients(conn, rows)
        competencia_suggestions = resolve_invoice_import_competencies(conn, rows)
        existing = invoice_identity_rows(conn, rows)
        snapshots = {}
        for key, item in existing.items():
            snapshots["|".join(map(str, key))] = invoice_import_snapshot(item)
        payload = {"version": 1, "rows": rows, "existing_by_key": snapshots,
                   "bank_suggestions": bank_suggestions,
                   "client_suggestions": client_suggestions,
                   "competencia_suggestions": competencia_suggestions}
        save_invoice_stage(payload)
        return render_template("invoice_import_preview.html", groups=invoice_import_preview_context(payload),
                               client_suggestions=client_suggestions, countries=CLIENTE_PAISES_ORDENADOS,
                               clientes=clientes_for_form(conn),
                               bank_suggestions=bank_suggestions, contrapartes=contrapartes_for_form(conn),
                               competencia_suggestions=competencia_suggestions,
                               total_rows=len(rows), stage_token=session.get("invoice_import_stage"), error=None)
    except ValueError as exc:
        flash(str(exc), "danger")
    except Exception as exc:
        flash(f"Erro na análise da importação: {exc}", "danger")
    finally:
        if conn is not None:
            conn.close()
    return redirect(url_for("lista_invoices"))

@app.route("/invoices/importar/confirmar", methods=["POST"])
def confirmar_importacao_invoices():
    payload = None; conn = None
    try:
        payload = load_invoice_stage(request.form.get("stage_token"))
        conn = db(); conn.execute("BEGIN IMMEDIATE")
        revalidate_invoice_import_stage(conn, payload)
        existing_keys = {key for key, value in payload.get("existing_by_key", {}).items() if value}
        selected_rows = []
        groups = invoice_import_preview_context(payload)
        for group in groups:
            key = "|".join(map(str, group["key"]))
            if key in existing_keys and request.form.get(f"existing_action_{group['group_id']}") == "discard":
                continue
            selected_rows.extend(group["rows"])
        country_overrides = {}
        client_overrides = {}
        bank_overrides = {}
        selected_bank_keys = {
            invoice_import_bank_key(field, row.get(field))
            for row in selected_rows
            for field in ("banco_credito", "banco_referenciado", "banco_liquidacao")
            if row.get(field)
        }
        for suggestion in payload.get("bank_suggestions", []):
            if suggestion["key"] not in selected_bank_keys:
                continue
            selected_bank_id = request.form.get(f"banco_existente_{suggestion['suggestion_id']}")
            if not selected_bank_id:
                raise ValueError(
                    f"Selecione um banco cadastrado para {suggestion['nome']} ({suggestion['tipo']})."
                )
            bank_overrides[suggestion["key"]] = selected_bank_id
            suggestion["contraparte_id"] = selected_bank_id
        selected_client_keys = {row.get("cliente_import_key") for row in selected_rows}
        for suggestion in payload.get("client_suggestions", []):
            if suggestion["key"] not in selected_client_keys:
                continue
            selected_client_id = request.form.get(f"cliente_existente_{suggestion['suggestion_id']}")
            if selected_client_id:
                client_overrides[suggestion["key"]] = selected_client_id
                suggestion["cliente_existente_id"] = selected_client_id
                continue
            country = normalize_import_client_country(
                request.form.get(f"cliente_novo_pais_{suggestion['suggestion_id']}") or suggestion.get("pais")
            )
            if not country:
                raise ValueError(
                    f"Informe o País para o novo cliente sugerido {suggestion['nome']}."
                )
            country_overrides[suggestion["key"]] = country
            suggestion["cliente_novo_pais"] = country
        competency_overrides = {}
        selected_competency_keys = {row.get("competencia_import_key") for row in selected_rows}
        for suggestion in payload.get("competencia_suggestions", []):
            if suggestion["key"] not in selected_competency_keys:
                continue
            if request.form.get(f"competencia_nova_confirmar_{suggestion['suggestion_id']}") != "1":
                raise ValueError(
                    f"Confirme o cadastro da competência {suggestion['descricao']} "
                    f"para a empresa {suggestion.get('empresa_apelido') or suggestion.get('empresa_nome')}."
                )
            competency_overrides[suggestion["key"]] = {
                "descricao": request.form.get(f"competencia_nova_descricao_{suggestion['suggestion_id']}"),
                "data_inicial": request.form.get(f"competencia_nova_data_inicial_{suggestion['suggestion_id']}"),
                "data_final": request.form.get(f"competencia_nova_data_final_{suggestion['suggestion_id']}"),
            }
        result = apply_invoice_import_rows(
            conn, selected_rows, country_overrides=country_overrides,
            client_overrides=client_overrides,
            competency_overrides=competency_overrides, bank_overrides=bank_overrides,
        )
        conn.commit(); remove_invoice_stage(request.form.get("stage_token"))
        flash(f"Importação concluída: {result['inserted']} Invoice(s) inserida(s) e {result['updated']} atualizada(s).", "success")
        return redirect(url_for("lista_invoices"))
    except (ValueError, sqlite3.Error) as exc:
        if conn is not None: conn.rollback()
        message = str(exc) if isinstance(exc, ValueError) else "Não foi possível concluir a importação."
        if payload is not None:
            return render_template("invoice_import_preview.html", groups=invoice_import_preview_context(payload),
                                   client_suggestions=payload.get("client_suggestions", []),
                                   clientes=clientes_for_form(conn),
                                   bank_suggestions=payload.get("bank_suggestions", []),
                                   contrapartes=contrapartes_for_form(conn),
                                   competencia_suggestions=payload.get("competencia_suggestions", []),
                                   countries=CLIENTE_PAISES_ORDENADOS, total_rows=len(payload["rows"]),
                                   stage_token=session.get("invoice_import_stage"), error=message), 400
        flash(message, "danger")
    finally:
        if conn is not None: conn.close()
    return redirect(url_for("lista_invoices"))

@app.route("/invoices/importar/cancelar", methods=["POST"])
def cancelar_importacao_invoices():
    remove_invoice_stage(request.form.get("stage_token")); flash("Importação cancelada.", "success")
    return redirect(url_for("lista_invoices"))

@app.route("/invoices/modelo")
def modelo_invoices():
    import pandas as pd
    columns = ["empresa", "invoice", "contrato_comercial", "competencia", "tipo",
               "banco_referenciado", "banco_credito", "banco_liquidacao", "contrato_cambio", "cliente", "emissao",
               "data_credito", "data_fechamento", "data_liquidacao", "moeda", "valor_moeda",
               "taxa_cambio", "valor_brl", "status"]
    output = io.BytesIO()
    conn = db()
    try:
        with pd.ExcelWriter(output, engine="openpyxl") as writer:
            pd.DataFrame(columns=columns).to_excel(writer, index=False, sheet_name="Invoices")
            write_excel_model_orientations(writer, conn, pd, include_invoice_contracts=True)
    finally:
        conn.close()
    output.seek(0)
    return send_file(output, as_attachment=True, download_name="modelo_invoices.xlsx",
                     mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

if __name__ == "__main__":
    app.run(debug=True, host="127.0.0.1", port=5000)
