# Regras Gerais, Stack e Padrões de Engenharia do Projeto

Este documento define as diretrizes arquiteturais, convenções de código, stack tecnológica, gerenciamento de dependências e critérios de qualidade obrigatórios para o desenvolvimento do **Pipeline de Automação Resiliente com Triagem por IA**.

---

## 1. Stack Tecnológica e Ferramentas

| Categoria | Tecnologia / Ferramenta | Versão Alvo | Finalidade |
| :--- | :--- | :--- | :--- |
| **Linguagem** | Python | `3.11+` | Runtime principal com suporte moderno a tipagem e `asyncio` |
| **Gerenciador de Pacotes** | `uv` ou `pip` + `pyproject.toml` | PEP 621 | Gerenciamento determinístico de dependências e ambientes virtuais |
| **Validação e Contratos** | Pydantic | `v2.x` | Validação de entrada, configurações e *Structured Outputs* |
| **Cliente HTTP** | HTTPX | `0.27+` | Requisições externas com timeouts, retries e suporte assíncrono |
| **Manipulação de Dados** | Pandas / OpenPyXL | Estável | Leitura e escrita em lotes de arquivos CSV e Excel (`.xlsx`) |
| **Banco de Dados** | SQL Server | `2022` (Docker) | Persistência transacional, controle de idempotência e auditoria |
| **ORM e Migrações** | SQLAlchemy + Alembic | `2.0+` / `1.13+` | Mapeamento relacional assíncrono/síncrono e versionamento de schema |
| **Observabilidade** | Structlog | `24.x` | Logs estruturados em JSON com processador de mascaramento LGPD |
| **Qualidade Estática** | Ruff + Mypy | Estável | Linting, formatação automática e checagem de tipos estritos |
| **Testes** | Pytest + pytest-asyncio + respx | `8.x` | Testes unitários, integração e mock de chamadas HTTPX |
| **CI/CD** | GitHub Actions | N/A | Esteira automatizada de validação em PRs e pushes |

---

## 2. Dependências do Projeto (`pyproject.toml`)

### Dependências de Produção (`dependencies`)
- `pydantic>=2.7.0,<3.0.0`
- `pydantic-settings>=2.2.0,<3.0.0`
- `httpx>=0.27.0,<1.0.0`
- `sqlalchemy>=2.0.30,<3.0.0`
- `alembic>=1.13.0,<2.0.0`
- `pyodbc>=5.1.0` *(driver de conexão para SQL Server)*
- `structlog>=24.1.0,<25.0.0`
- `pyyaml>=6.0.1,<7.0.0`
- `pandas>=2.2.0,<3.0.0`
- `openpyxl>=3.1.0,<4.0.0`
- `tenacity>=8.2.0,<9.0.0` *(políticas de retry e backoff exponencial)*

### Dependências de Desenvolvimento (`[project.optional-dependencies.dev]`)
- `pytest>=8.2.0`
- `pytest-cov>=5.0.0`
- `pytest-asyncio>=0.23.0`
- `respx>=0.21.0` *(mock nativo para HTTPX)*
- `ruff>=0.4.0`
- `mypy>=1.10.0`
- `types-PyYAML`
- `pandas-stubs`

---

## 3. Padronização e Estilo de Código

### Convenções Gerais
- **Idioma:**
  - Código-fonte (nomes de variáveis, funções, classes, módulos, commits e logs técnicos): **Inglês** (`idempotency_key`, `TriageService`, `audit_events`).
  - Documentação de negócio, regras YAML de domínio e mensagens voltadas ao operador: **Português (PT-BR)** ou padronizado conforme o domínio.
- **Formatação:**
  - Comprimento máximo de linha: **100 caracteres**.
  - Indentação: **4 espaços** (sem tabs).
  - Aspas duplas (`"`) como padrão (gerenciado pelo `ruff format`).
  - Imports ordenados automaticamente pelo `ruff` (padrão `isort`: stdlib, third-party, local).

### Tipagem Estática (`Mypy Strict`)
- Todas as funções e métodos em `src/` devem possuir **anotações de tipo completas** nos parâmetros e no retorno (`-> None`, `-> TriageResultSchema`, etc.).
- O uso de `Any` é proibido, exceto em fronteiras de serialização externa onde deve ser imediatamente validado pelo Pydantic v2.
- Preferir sintaxe nativa do Python 3.11+ (`list[str]`, `dict[str, object]`, `X | None` em vez de `Optional[X]`).

### Configuração Base do Ruff e Mypy
- **Ruff:** Habilitar regras `E` (pycodestyle), `F` (pyflakes), `I` (isort), `B` (flake8-bugbear), `UP` (pyupgrade), `ASYNC` (flake8-async) e `S` (flake8-bandit para segurança básica).
- **Mypy:** Executar com `--strict` em `src/`.

---

## 4. Regras Arquiteturais e de Design

1. **Separação de Responsabilidades (Clean Boundaries):**
   - A camada `domain/` **não pode importar** nada de `persistence/`, `ingestion/` ou `ai/`.
   - Regras de negócio (limites de valor, categorias, alçadas, limiar de confiança) **nunca** devem ser escritas diretamente no código Python (*hardcoded*); devem residir em `config/rules.yaml` e ser validadas na inicialização.

2. **Tratamento de Erros e Exceções:**
   - Nunca usar `except Exception: pass` silencioso.
   - Criar exceções de domínio explícitas (`ValidationDomainError`, `LowConfidenceTriageError`, `ExternalIntegrationError`, `CompensationFailedError`).
   - Falhas em um registro individual de um lote **não devem abortar** o lote inteiro, exceto falhas críticas de infraestrutura (ex.: banco de dados inacessível ou arquivo de regras corrompido).

3. **Segurança e Conformidade LGPD (PII):**
   - É terminantemente proibido logar CPF, CNPJ, e-mail, telefone, dados bancários ou tokens em texto claro.
   - Todo log deve passar pelo pipeline configurado do `structlog` contendo o processador de mascaramento (*redaction*).
   - Segredos (chaves de API de LLM, connection strings) devem vir exclusivamente de variáveis de ambiente.

4. **Idempotência e Transacionalidade:**
   - Toda operação de escrita externa ou persistência final deve ser precedida pela verificação da `idempotency_key` (`SHA-256`).
   - Toda mudança de estado relevante de um registro deve gerar um evento correspondente na tabela `audit_events`.

---

## 5. Git, Commits e Esteira de Qualidade (CI)

### Padrão de Commits (Conventional Commits)
- `feat:` nova funcionalidade (ex.: `feat(ai): add structured output triage service`)
- `fix:` correção de bug (ex.: `fix(logging): mask unformatted cpf in nested dicts`)
- `refactor:` refatoração sem mudança de comportamento
- `test:` adição ou ajuste de testes
- `chore:` configurações de build, CI ou dependências
- `docs:` atualização de documentação

### Checklist Obrigatório Antes de Cada PR / Merge
Nenhum código deve ser integrado à branch principal sem passar localmente e no GitHub Actions por:
1. `ruff check .` (zero avisos ou erros de lint)
2. `ruff format --check .` (código 100% formatado)
3. `mypy src` (zero erros de tipagem estrita)
4. `pytest --cov=src` (todos os testes unitários e de integração aprovados)