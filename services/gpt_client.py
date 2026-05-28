"""
Shared OpenAI / GPT call helper.

Replaces the `for attempt_model in (model, fallback_model): try ... except`
pattern that was duplicated 5 times across ai_validator.py, translation.py,
and collect_homebrew_updates.py.

Centralizes:
- new-generation model detection (gpt-5 / o1 / o3 / o4 use max_completion_tokens)
- fallback-model behaviour on errors
- access to the shared openai_client

Returns the raw `content` string from the assistant message, or `None` if both
the primary and fallback models failed. Callers decide how to interpret
`None` (return original text, return False, etc.).
"""
from __future__ import annotations

import logging
from typing import List, Optional

logger = logging.getLogger(__name__)

_NEW_PARAM_PREFIXES = ("gpt-5", "o1", "o3", "o4")
DEFAULT_FALLBACK_MODEL = "gpt-4o-mini"


def _is_new_param_model(model: str) -> bool:
    """New-generation OpenAI models require `max_completion_tokens` instead of `max_tokens`."""
    return model.startswith(_NEW_PARAM_PREFIXES)


async def gpt_complete(
    prompt: str,
    *,
    model: str,
    max_tokens: int,
    temperature: Optional[float] = None,
    fallback_model: Optional[str] = DEFAULT_FALLBACK_MODEL,
) -> Optional[str]:
    """
    Send a single-user-message chat completion request, with one fallback model.

    Args:
        prompt: The user message content.
        model: Primary model name.
        max_tokens: Token budget (mapped to max_tokens / max_completion_tokens automatically).
        temperature: Optional sampling temperature. Omitted from the request when None.
        fallback_model: Tried if the primary model raises. Pass None to disable fallback.

    Returns:
        The assistant message content (stripped), or None if all attempts failed.
    """
    # Lazy import to avoid cycles with settings_loader
    from core.settings_loader import openai_client

    if not openai_client:
        logger.warning("OpenAI client unavailable for GPT request.")
        return None

    models_to_try: List[str] = [model]
    if fallback_model and fallback_model != model:
        models_to_try.append(fallback_model)

    for attempt_model in models_to_try:
        try:
            token_key = "max_completion_tokens" if _is_new_param_model(attempt_model) else "max_tokens"
            kwargs = {token_key: max_tokens}
            if temperature is not None:
                kwargs["temperature"] = temperature

            response = await openai_client.chat.completions.create(
                model=attempt_model,
                messages=[{"role": "user", "content": prompt}],
                **kwargs,
            )

            if attempt_model != model:
                logger.info(f"GPT: used fallback model {attempt_model}.")

            content = response.choices[0].message.content
            return content.strip() if content else ""

        except Exception as e:
            logger.error(f"GPT request error ({attempt_model}): {e}")
            # Continue to fallback if available; otherwise return None below.

    return None
