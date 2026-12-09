# OpsGuard

Pipeline resiliente de automação operacional com triagem inteligente por IA, conformidade com a LGPD e persistência transacional, desenvolvido em Python 3.12 com Pydantic v2, SQLAlchemy 2.0, Alembic, SQL Server, HTTPX, Structlog e integração com OpenAI e Google Gemini.

## Tech Stack

- **Linguagem:** Python 3.11+ (executado em Python 3.12 no CI)
- **Validação & Configuração:** Pydantic v2 (`pydantic`) e `pydantic-settings`
- **Banco de Dados & ORM:** SQL Server 2022 com SQLAlchemy 2.0 (`sqlalchemy`), migrações via Alembic (`alembic`) e driver `pyodbc` (ODBC Driver 18)
- **IA & Structured Outputs:** OpenAI (`openai`) e Google Gemini (`google-genai`) com respostas estruturadas via JSON Schema e fallback determinístico
- **Ingestão de Planilhas:** Pandas (`pandas`) e OpenPyXL (`openpyxl`) para leitura paginada de arquivos CSV e XLSX
- **Cliente HTTP & Resiliência:** HTTPX (`httpx`) com políticas de retry e *exponential backoff* via Tenacity (`tenacity`) e propagação de `X-Correlation-ID`
- **Regras de Negócio:** PyYAML (`pyyaml`) para configuração declarativa de categorias, limites e campos obrigatórios (`config/rules.yaml`)
- **Observabilidade & LGPD:** Structlog (`structlog`) com renderização `console`/`json` e redação automática de PII e segredos
- **Qualidade, Tipagem & Testes:** Pytest (`pytest`, `pytest-cov`, `pytest-asyncio`, `respx`), Ruff (`ruff`) e Mypy (`mypy` em modo `strict`)
- **Infraestrutura Local & CI:** Docker Compose (SQL Server 2022) e GitHub Actions

---

## Principais Features

- **Ingestão Paginada de Planilhas (`SpreadsheetReader`):**
  - Leitura em lotes de arquivos CSV e XLSX com suporte a aliases de colunas em português e inglês (ex.: `cpf`, `documento`, `valor_solicitado`, `protocolo`).
  - Validação e normalização rigorosa de entrada (`RawRequestSchema` -> `NormalizedRequestSchema`) com isolamento de erros por linha (`RowValidationError`), evitando que registros inválidos interrompam o lote.

- **Triagem Inteligente com IA e Guardrails (`TriageService` & `TriageGuardrails`):**
  - Classificação de solicitações operacionais via OpenAI ou Google Gemini utilizando *Structured Outputs* (`TriageResultSchema`) e prompts versionados (`PROMPT_VERSION`).
  - Validação pós-IA contra regras declarativas em `config/rules.yaml` (categorias `REEMBOLSO`, `AJUSTE_CADASTRAL`, `SINISTRO` e `CANCELAMENTO`), verificando limiar de confiança (`min_confidence_threshold`), limites de aprovação automática, valores máximos e campos extraídos obrigatórios.
  - Fallback determinístico por heurística de palavras-chave em caso de indisponibilidade ou erro do provedor de IA, encaminhando o item para revisão humana (`AI_TECHNICAL_FALLBACK`).

- **Orquestração Transacional, Idempotência e Compensação (`PipelineOrchestrator`):**
  - Geração de chave determinística de idempotência (`idempotency_key`) para evitar reprocessamento duplicado de solicitações.
  - Máquina de estados com checkpoints persistidos (`RECEIVED`, `VALIDATED`, `AI_CLASSIFIED`, `COMMITTED`, `ROLLED_BACK`, `MANUAL_REVIEW`).
  - Despacho resiliente para a API de destino (`DestinationClient`) com cabeçalhos de idempotência e `X-Correlation-ID`.
  - Mecanismo de compensação (cancelamento/estorno na API externa) em caso de falha após o envio, com registro em fila *dead-letter* (`CompensationDeadLetter`) caso a compensação também falhe.

- **Conformidade LGPD e Observabilidade (`logging.py`):**
  - Mascaramento automático de dados pessoais sensíveis (CPF, CNPJ, e-mail, telefone, dados bancários) e segredos (tokens, senhas, chaves de API) em logs e metadados de auditoria.
  - Logs estruturados via `structlog` (formato `console` em desenvolvimento e `json` em staging/produção) com rastreabilidade ponta a ponta por `correlation_id` e `batch_id`.

---

## Estrutura do Banco de Dados

O banco de dados relacional SQL Server é gerenciado pelo SQLAlchemy 2.0 e versionado pelo Alembic, contando com as seguintes tabelas:

- `processing_records` (`ProcessingRecord`): Checkpoint persistente e estado atual de processamento de cada requisição idempotente (`idempotency_key`, `batch_id`, `correlation_id`, `source_system`, `external_id`, `status`, `normalized_payload`, `triage_result`, `destination_reference`, `attempts`, erros e timestamps).
- `audit_events` (`AuditEvent`): Trilha de auditoria imutável (*append-only*) que registra cada transição de estado (`from_status`, `to_status`, `reason`, `event_metadata`) sem armazenar PII bruto.
- `manual_review_queue` (`ManualReviewItem`): Fila persistida de casos ambíguos, acima do limite de aprovação ou em fallback técnico aguardando análise humana (`request_type`, `confidence_score`, `review_reasons`, `missing_fields`, `fallback_used`, `review_status`, `reviewer_notes`).
- `compensation_dead_letters` (`CompensationDeadLetter`): Fila *dead-letter* para registrar falhas em ações de compensação junto à API externa (`destination_reference`, `failure_reason`, `error_details`, `status`).

---

## Instalação e Execução Local

### Pré-requisitos

- Python 3.11 ou superior (recomendado Python 3.12)
- Docker e Docker Compose (para executar o SQL Server 2022 localmente)
- Microsoft ODBC Driver 18 for SQL Server e `unixodbc-dev` (para conexão via `pyodbc`)
- Chave de API da OpenAI e/ou Google Gemini

### 1. Clonar o repositório

```bash
git clone https://github.com/seu-usuario/opsguard.git
cd opsguard
```

### 2. Criar o ambiente virtual e instalar as dependências

```bash
python -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

### 3. Configurar variáveis de ambiente

Crie um arquivo `.env` na raiz do projeto com base no arquivo `.env.example`:

```bash
cp .env.example .env
```

Preencha as variáveis de acordo com o seu ambiente:

```env
# Aplicação e Observabilidade
APP_NAME=opsguard
APP_ENV=development
LOG_LEVEL=INFO
LOG_FORMAT=auto
RULES_CONFIG_PATH=config/rules.yaml

# Persistência (SQL Server)
DATABASE_URL=mssql+pyodbc://sa:YourStrong!Passw0rd@localhost:1433/opsguard?driver=ODBC+Driver+18+for+SQL+Server&TrustServerCertificate=yes

# Provedor de IA / LLM
LLM_PROVIDER=openai
LLM_MODEL=gpt-4o-mini
OPENAI_API_KEY=replace-with-openai-api-key
GEMINI_API_KEY=replace-with-gemini-api-key
LLM_TIMEOUT_SECONDS=30.0
LLM_MAX_RETRIES=2

# Cliente HTTP e API de Destino
HTTP_TIMEOUT_CONNECT=5.0
HTTP_TIMEOUT_READ=30.0
HTTP_MAX_RETRIES=3
DESTINATION_API_BASE_URL=https://api.example.internal/v1
DESTINATION_API_KEY=replace-with-destination-api-key
```

### 4. Subir o SQL Server e aplicar as migrações

Inicie o container do SQL Server 2022 com Docker Compose (o serviço `sqlserver-init` cria automaticamente o banco `opsguard`) e aplique as migrações com o Alembic:

```bash
# Subir o SQL Server 2022 e inicializar o banco opsguard
docker compose up -d

# Aplicar as migrações no banco de dados
alembic upgrade head
```

### 5. Executar verificações de qualidade e testes

```bash
# Lint e verificação de formatação com Ruff
ruff check .
ruff format --check .

# Verificação estática de tipos com Mypy
mypy src

# Testes unitários com cobertura
pytest tests/unit --cov=src --cov-report=term-missing

# Testes de integração (requer SQL Server ativo e ODBC Driver 18)
pytest tests/integration -v
```

---

## Estrutura do Projeto

```
opsguard/
├── alembic/
│   ├── versions/          # Scripts de migração do banco de dados (initial schema)
│   ├── env.py             # Configuração de runtime e metadata do Alembic
│   └── script.py.mako     # Template para novas migrações
├── config/
│   └── rules.yaml         # Regras de negócio declarativas por categoria operacional
├── docs/
│   └── ai-engineering-guidelines.md # Diretrizes de engenharia e uso de IA no projeto
├── src/
│   ├── ai/                # Integração LLM, prompts versionados, guardrails e triagem
│   │   ├── prompts/       # Templates e versionamento de prompts (triage_v1.py)
│   │   ├── guardrails.py  # Validação pós-IA contra BusinessRulesConfig
│   │   ├── llm_client.py  # Abstração e clientes OpenAI / Google Gemini
│   │   └── triage_service.py # Orquestração de triagem e fallback determinístico
│   ├── config/            # Configurações tipadas, logger LGPD e loader de regras YAML
│   │   ├── logging.py     # Structlog com mascaramento automático de PII e segredos
│   │   ├── rules_loader.py# Carregamento e validação de config/rules.yaml
│   │   └── settings.py    # Settings via pydantic-settings (.env)
│   ├── domain/            # Modelos, enums e exceções de domínio
│   │   ├── enums.py       # Estados do ciclo de vida (ProcessingStatus)
│   │   ├── exceptions.py  # Exceções de domínio, integração e compensação
│   │   └── schemas.py     # Schemas Pydantic (RawRequest, NormalizedRequest, TriageResult)
│   ├── ingestion/         # Ingestão de dados e clientes HTTP resilientes
│   │   ├── http_client.py # Clientes HTTPX síncrono/assíncrono com Tenacity
│   │   └── spreadsheet_reader.py # Leitura paginada de CSV/XLSX com isolamento de erros
│   ├── persistence/       # Camada de banco de dados SQLAlchemy 2.0
│   │   ├── database.py    # Engine, sessionmaker e session_scope transacional
│   │   ├── idempotency.py # Geração de chaves determinísticas e sanitização
│   │   ├── models.py      # Modelos ORM (ProcessingRecord, AuditEvent, filas)
│   │   └── repositories.py# Repositórios para persistência, auditoria e filas
│   └── pipeline/          # Orquestração ponta a ponta e despacho externo
│       ├── destination_client.py # Cliente HTTP para API de destino e compensação
│       └── orchestrator.py       # Orquestrador transacional com checkpoints e DLQ
├── tasks/                 # Especificações e registro das etapas de implementação
├── tests/
│   ├── integration/       # Testes de integração (pipeline E2E, migrações e SQL Server)
│   ├── unit/              # Testes unitários espelhando a estrutura de src/
│   └── conftest.py        # Fixtures compartilhadas do Pytest
├── .env.example           # Modelo de variáveis de ambiente
├── alembic.ini            # Configuração do Alembic
├── docker-compose.yml     # Serviços SQL Server 2022 e inicialização do banco
├── pyproject.toml         # Metadados do projeto e configs (Ruff, Mypy, Pytest, Coverage)
└── requirements.txt       # Dependências de produção e desenvolvimento
```
