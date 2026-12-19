"""A model as the agent's policy: ask an OpenAI-compatible chat endpoint what to change next.

This is where a fine-tuned chipflow model plugs in. Serve the LoRA (merged or as an adapter) with any server
that speaks the OpenAI chat API, such as Ollama, vLLM, llama.cpp's server or LM Studio, then run
``chipflow agent PROJECT --model-url http://localhost:11434/v1 --model chipflow-qwen``. The prompt is exactly
the training format of ``chipflow dataset export`` (same system message, same state), so a model trained on
that data sees what it was trained on.

The model only proposes. chipflow checks every answer and falls back to the rule policy when the reply is not
one valid JSON answer, edits anything outside the implementation, grows the die without
``--allow-floorplan``, repeats a change already tried, or says ``done`` while a check still fails. Every
fallback is logged, so a weak model costs attempts, never a wrong chip.
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable
import urllib.request

from chipflow.dataset import SYSTEM, _parse_answer, check_example

from .policy import Action, Stop


class ModelError(ValueError):
    pass


def _post(url: str, body: dict, headers: dict, timeout: float) -> dict:
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 (http/https checked below)
        return json.loads(response.read().decode("utf-8"))


class ModelPolicy:
    def __init__(self, url: str, model: str, timeout: float = 120.0, api_key: str | None = None,
                 post: Callable[[str, dict, dict, float], dict] = _post):
        if not url.startswith(("http://", "https://")):
            raise ModelError("--model-url must start with http:// or https://")
        self.url = url.rstrip("/") + "/chat/completions"
        self.model = model
        self.timeout = timeout
        self.api_key = api_key if api_key is not None else os.environ.get("CHIPFLOW_MODEL_API_KEY")
        self.post = post

    def ask(self, state: dict) -> tuple[dict, str]:
        """The model's answer (a dict) and its raw reply; raises ModelError when there is no usable answer."""
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        body = {"model": self.model, "temperature": 0, "max_tokens": 400,
                "messages": [{"role": "system", "content": SYSTEM},
                             {"role": "user", "content": json.dumps(state, sort_keys=True)}]}
        try:
            reply = self.post(self.url, body, headers, self.timeout)
            text = reply["choices"][0]["message"]["content"] or ""
        except Exception as error:  # network, HTTP or shape errors all mean: use the rules this time
            raise ModelError(f"no reply from the model: {type(error).__name__}: {error}")
        answer = _parse_answer(text)
        if answer is None:
            raise ModelError("the reply is not a JSON object")
        problems = check_example({"messages": [{"role": "system", "content": SYSTEM},
                                               {"role": "user", "content": "{}"},
                                               {"role": "assistant", "content": json.dumps(answer)}]})
        if problems:
            raise ModelError("the answer breaks the format: " + problems[0])
        return answer, text


def to_decision(answer: dict, summary: dict, tried: set[str], allow_floorplan: bool) -> Action | Stop:
    """Turn a checked model answer into the loop's Action or Stop, or raise ModelError if it may not be used."""
    passed = summary.get("exit_code") == 0
    if "stop" in answer:
        if answer["stop"] == "done" and not passed:
            raise ModelError("the model said done, but a required check still fails")
        return Stop(answer["stop"], f"model: {answer['reason']}")
    if passed:
        raise ModelError("every check passed; there is nothing to change")
    name = str(answer["action"])
    if name in tried:
        raise ModelError(f"the model repeated a change already tried: {name}")
    librelane: dict[str, Any] = {}
    floorplan: dict[str, Any] = {}
    for key, value in answer["edits"].items():
        section, _, field = key.partition(".")
        if section == "librelane":
            if not field.isidentifier() or not field.isupper():
                raise ModelError(f"not a LibreLane variable: {field}")
            librelane[field] = value
        elif field == "die_um" and isinstance(value, list) and len(value) == 2 and all(isinstance(v, (int, float)) for v in value):
            floorplan["die_um"] = [float(v) for v in value]
        elif field == "core_utilization_pct" and isinstance(value, (int, float)) and 5 <= value <= 90:
            floorplan["core_utilization_pct"] = float(value)
        else:
            raise ModelError(f"cannot apply edit {key} = {value!r}")
    if floorplan and not allow_floorplan:
        raise ModelError("the model changed the floorplan, which needs --allow-floorplan")
    if not librelane and not floorplan:
        raise ModelError("the model proposed no edits")
    return Action(name, f"model: {answer['reason']}", librelane, None, floorplan or None)
