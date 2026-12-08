# Diretrizes de Engenharia Assistida por IA e Revisão de Código (OpsGuard)

Este guia estabelece os padrões obrigatórios para uso de agentes LLM no fluxo de engenharia do **OpsGuard**, garantindo qualidade estática, conformidade LGPD, idempotência transacional e segurança operacional.

---

## 1. Fluxo Disciplinado com Agentes de Código

1. **Geração de Casos de Teste (`tests/unit/` e `tests/integration/`):**
   - Utilize agentes para gerar cenários de borda nos validadores **Pydantic v2** (CPFs/CNPJs inválidos, formatos monetários BR/US, datas fora do padrão ISO-8601, espaços em branco e strings vazias).
   - Cubra respostas simuladas de LLM (alta confiança, baixa confiança, campos obrigatórios ausentes/vazios, categoria inexistente e JSON inválido) e falhas de rede/HTTP (`429`, `502`, `503`, `504`, timeouts).
   - Simule quedas no meio do lote (*checkpoint*) e falhas de commit no SQL Server após envio bem-sucedido à API externa para validar compensação e *dead-letter*.
2. **Validação Local Obrigatória Antes do Commit:**
   - **Nunca** faça commit de código gerado por agente sem executar localmente a bateria completa:
     ```bash
     ruff check .
     ruff format --check .
     mypy src
     pytest tests/unit --cov=src
     pytest tests/integration -v
     ```

---

## 2. Checklist Obrigatório de Revisão de PR (PR Review)

Todo *Pull Request* (revisado por humanos ou por agente revisor) deve validar explicitamente os quatro eixos abaixo:

### A. Segurança e Conformidade LGPD (Zero Vazamento de PII)
- [ ] Nenhum CPF, CNPJ, e-mail, telefone, dado bancário (agência, conta, PIX, IBAN) ou segredo/token aparece em texto claro em logs, mensagens de exceção, `audit_events` ou `manual_review_queue`.
- [ ] Todos os logs passam pelo pipeline `structlog` configurado em `src/config/logging.py` e carregam `correlation_id` e `stage`.
- [ ] Payloads enviados ao prompt da LLM utilizam minimização e `redact_free_text(...)`.
- [ ] Credenciais e URLs sensíveis usam `SecretStr` e variáveis de ambiente (`src/config/settings.py`), nunca valores fixos no código.

### B. Idempotência, Checkpoint e Rollback Transacional
- [ ] Toda escrita externa ou persistência final verifica a `idempotency_key` determinística (`SHA-256` em `src/persistence/idempotency.py`).
- [ ] Registros já concluídos (`COMMITTED` ou `MANUAL_REVIEW`) são ignorados na reexecução sem chamar novamente a LLM ou a API de destino.
- [ ] Alterações no banco ocorrem em sessões transacionais explícitas (`session_scope`).
- [ ] Falha de persistência após envio bem-sucedido à API externa aciona `destination_client.compensate(...)`, registra `ROLLED_BACK` em `audit_events` e encaminha falhas de compensação para `compensation_dead_letters`.
- [ ] Erros de linha ou registro individual são isolados sem derrubar o lote inteiro (exceto falhas críticas de infraestrutura).

### C. Regras de Negócio Externalizadas (`config/rules.yaml`)
- [ ] Limites monetários (`auto_approve_limit`, `max_amount`), categorias permitidas, campos extraídos obrigatórios e `min_confidence_threshold` residem exclusivamente em `config/rules.yaml`.
- [ ] Nenhum limite ou categoria operacional está *hardcoded* em `src/ai/`, `src/pipeline/` ou `src/domain/`.
- [ ] A camada `src/domain/` não importa módulos de `persistence/`, `ingestion/`, `ai/` ou `pipeline/`.

### D. Tipagem Estática e Padrões de Código
- [ ] Todas as funções e métodos em `src/` possuem anotações completas de parâmetros e retorno, aprovadas por `mypy src` (`strict = true`).
- [ ] Ausência de `Any` injustificado e preferência pela sintaxe nativa Python 3.11+ (`X | None`, `list[...]`, `dict[str, object]`).
- [ ] Nenhum `except Exception: pass` silencioso.
- [ ] Código formatado e aprovado por `ruff check .` e `ruff format --check .`.

---

## 3. Prompt Padrão para Agente Revisor de PR

Use o prompt abaixo ao acionar um agente LLM para revisar diffs antes do merge:

```text
Você é um engenheiro sênior revisando um Pull Request no repositório OpsGuard.
Analise o diff fornecido e reporte exclusivamente achados concretos com arquivo e linha, verificando:
1. Vazamento de PII (CPF, CNPJ, e-mail, dados bancários, tokens) em logs, exceções, prompts da LLM, `audit_events` ou `manual_review_queue`.
2. Quebras de idempotência (`idempotency_key` SHA-256), falhas na retomada de checkpoint (`COMMITTED` / `MANUAL_REVIEW`) ou ausência de compensação/rollback (`ROLLED_BACK` / dead-letter) após escrita externa.
3. Regras de negócio (limites de valor, alçadas, categorias, limiar de confiança) hardcoded em Python fora de `config/rules.yaml`, ou violações de fronteira na camada `src/domain/`.
4. Violações de tipagem estrita (`mypy --strict` em `src/`), uso indevido de `Any`, blocos `except` silenciosos ou regras de lint (`ruff`).

Classifique cada achado por severidade (CRITICAL, HIGH, MEDIUM, LOW) e proponha a correção mínima necessária. Se não houver problemas, confirme explicitamente que todos os critérios passaram.
```

---

## 4. Proteção de Branch no GitHub

Para impedir merges com falhas de qualidade, tipagem ou integração na branch `main`:

1. Acesse **Settings → Branches → Branch protection rules** (ou **Rulesets**) no repositório GitHub.
2. Selecione a branch padrão `main`.
3. Habilite **Require a pull request before merging** e **Require status checks to pass before merging**.
4. Marque como obrigatórios os checks do workflow [`.github/workflows/ci.yml`](../.github/workflows/ci.yml):
   - `Lint, Typecheck & Unit Tests` (`quality-and-unit-tests`)
   - `Integration Tests (SQL Server 2022)` (`integration-tests`)
5. Habilite **Require branches to be up to date before merging**.
