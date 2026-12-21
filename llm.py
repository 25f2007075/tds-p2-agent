import logging
import time
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AsyncOpenAI,
    BadRequestError,
    RateLimitError,
)
from config import (
    API_KEYS,
    COOLDOWN_SECONDS,
    FALLBACK_MODELS,
    LLM_BASE_URL,
    LLM_MODEL,
    LLM_TIMEOUT,
    TOOLS,
    TRIAGE_TIMEOUT,
)
from state import StateStore

log = logging.getLogger("tds-agent")

TRIAGE_PROMPT = (
    "You are a message filter for an autonomous Telegram agent receiving messages from @tdsiitmbot.\n"
    "Reply ONLY 'YES' if the message asks the agent to solve a task/question or directly prompts "
    "the agent for a reply.\n"
    "Reply ONLY 'NO' if it is a menu, button prompt for a human, welcome/help text, scoreboard, "
    "grade ('Correct.'/'Incorrect.'), or passive broadcast not expecting an agent reply."
)


def sanitize_messages(messages: list[dict]) -> list[dict]:
    clean = []
    for m in messages:
        if m.get("role") == "assistant":
            entry: dict = {"role": "assistant", "content": m.get("content") or ""}
            if m.get("tool_calls"):
                entry["tool_calls"] = [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["function"]["name"],
                            "arguments": tc["function"]["arguments"],
                        },
                    }
                    for tc in m["tool_calls"]
                ]
            clean.append(entry)
        else:
            clean.append(m)
    return clean


class LLMRouter:
    def __init__(self, store: StateStore) -> None:
        self.store = store
        self.clients = [
            AsyncOpenAI(api_key=k, base_url=LLM_BASE_URL, max_retries=0, timeout=LLM_TIMEOUT)
            for k in API_KEYS
        ]
        self.no_reasoning_models: set[str] = set()

    async def complete(
        self,
        messages: list[dict],
        use_tools: bool = True,
        reasoning_effort: str = "high",
        timeout: float | None = None,
        prefer_fast: bool = False,
        tools: list[dict] | None = None,
    ) -> tuple[object, str]:
        cooldowns = self.store.get_cooldowns()
        now = time.time()
        models = list(reversed(FALLBACK_MODELS)) if prefer_fast else FALLBACK_MODELS
        all_pairs = [(ki, m) for m in models for ki in range(len(self.clients))]
        candidates = [pair for pair in all_pairs if now >= cooldowns.get(pair, 0)]
        if not candidates:
            candidates = sorted(all_pairs, key=lambda pair: cooldowns.get(pair, 0))

        last_err: Exception | None = None
        active_messages = messages

        for ki, model in candidates:
            llm_client = self.clients[ki]
            kwargs: dict = {"model": model, "messages": active_messages}
            if timeout is not None:
                kwargs["timeout"] = timeout
            if use_tools:
                kwargs["tools"] = tools if tools is not None else TOOLS
                kwargs["tool_choice"] = "auto"
            if model not in self.no_reasoning_models:
                kwargs["reasoning_effort"] = reasoning_effort

            try:
                resp = await llm_client.chat.completions.create(**kwargs)
                if model != LLM_MODEL or ki != 0:
                    log.info(f"[fallback] Succeeded using {model} (key #{ki + 1})")
                return resp, model

            except BadRequestError as e:
                if "reasoning" in str(e).lower() and "reasoning_effort" in kwargs:
                    self.no_reasoning_models.add(model)
                    kwargs.pop("reasoning_effort", None)
                    try:
                        resp = await llm_client.chat.completions.create(**kwargs)
                        return resp, model
                    except Exception as e2:
                        last_err = e2
                        continue

                if active_messages is messages:
                    log.warning(f"[{model}] HTTP 400, retrying with sanitized message history...")
                    active_messages = sanitize_messages(messages)
                    kwargs["messages"] = active_messages
                    try:
                        resp = await llm_client.chat.completions.create(**kwargs)
                        return resp, model
                    except Exception as e2:
                        last_err = e2
                        continue
                last_err = e
                continue

            except (RateLimitError, APITimeoutError, APIConnectionError, APIStatusError) as e:
                last_err = e
                status = getattr(e, "status_code", None)
                retryable = (
                    isinstance(e, (RateLimitError, APITimeoutError, APIConnectionError))
                    or status in (429, 500, 502, 503, 504)
                )
                if retryable:
                    self.store.set_cooldown(ki, model, time.time() + COOLDOWN_SECONDS)
                    reason = f"HTTP {status}" if status else type(e).__name__
                    log.warning(f"[{model} key#{ki + 1}] {reason}, cooling down {COOLDOWN_SECONDS}s...")
                    continue
                raise

        raise last_err or RuntimeError("All fallback models failed.")

    async def triage_bot_message(self, text: str, has_media: bool) -> bool:
        if has_media:
            return True
        if not text:
            return False
        try:
            resp, _ = await self.complete(
                [
                    {"role": "system", "content": TRIAGE_PROMPT},
                    {"role": "user", "content": text[:1500]},
                ],
                use_tools=False,
                reasoning_effort="low",
                timeout=TRIAGE_TIMEOUT,
                prefer_fast=True,
            )
            verdict = (resp.choices[0].message.content or "").strip().upper()
            return not verdict.startswith("NO")
        except Exception as e:
            log.warning(f"[triage] Failed ({e}), defaulting to REPLY")
            return True
