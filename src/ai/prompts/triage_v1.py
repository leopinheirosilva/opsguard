"""Versioned triage prompt templates with LGPD PII minimization."""

from __future__ import annotations

import json

from src.config.logging import redact_free_text
from src.config.rules_loader import BusinessRulesConfig
from src.domain.schemas import NormalizedRequestSchema, TriageResultSchema

PROMPT_VERSION = "v1.0.0"


def build_triage_prompts(
    request: NormalizedRequestSchema,
    rules: BusinessRulesConfig,
) -> tuple[str, str]:
    """Build (system_prompt, user_prompt) without leaking unnecessary PII to the LLM."""
    categories_lines: list[str] = []
    for name, rule in rules.categories.items():
        fields_list = ", ".join(rule.required_extracted_fields) or "nenhum"
        categories_lines.append(
            f"- {name}: {rule.description} | campos_obrigatorios: [{fields_list}]"
        )

    schema_json = json.dumps(TriageResultSchema.model_json_schema(), ensure_ascii=False)
    system_prompt = (
        f"Você é um agente de triagem operacional (Prompt {PROMPT_VERSION}).\n"
        "Sua tarefa é classificar a solicitação em uma das categorias permitidas, "
        "extrair os campos obrigatórios para a categoria escolhida, informar um "
        "`confidence_score` honesto entre 0.0 e 1.0 e preencher `ambiguity_reason` "
        "sempre que houver dúvida, ambiguidade ou ausência de informação essencial.\n\n"
        "Categorias permitidas:\n" + "\n".join(categories_lines) + "\n\nRegras de saída:\n"
        "- Responda exclusivamente com um JSON válido aderente ao schema:\n"
        f"{schema_json}\n"
        "- Nunca invente valores ausentes; caso falte um campo obrigatório, "
        "reduza `confidence_score` e explique em `ambiguity_reason`.\n"
        "- Use exatamente um dos nomes de categoria permitidos em `request_type`."
    )

    sanitized_description = redact_free_text(request.description)
    payload_for_llm: dict[str, object] = {
        "request_type_hint": request.request_type,
        "description": sanitized_description,
        "amount": str(request.amount) if request.amount is not None else None,
        "currency": request.currency,
        "occurrence_date": request.occurrence_date.isoformat(),
    }
    user_prompt = (
        "Analise a solicitação operacional abaixo (dados pessoais omitidos por conformidade LGPD) "
        "e retorne o JSON de triagem:\n"
        f"{json.dumps(payload_for_llm, ensure_ascii=False)}"
    )
    return system_prompt, user_prompt
