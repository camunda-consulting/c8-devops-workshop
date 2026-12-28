"""
reporting.py - thin wrapper around the Camunda 8.10 REST API for external agents.

It deliberately uses plain HTTP calls (no Camunda SDK) so you can see exactly what goes
over the wire. Every function maps to ONE REST call (except create_or_resume_agent_instance,
which is a create plus an optional search).

THE LEASE
---------
When a job is activated with `withLease: true`, Camunda returns a `jobLeaseToken`.
It identifies THIS attempt at the job. You must send it back on every call that belongs
to this attempt (create/update agent instance, complete/fail/error the job). If a newer
attempt takes over the job, the old token goes stale and Camunda marks the old attempt's
history items DISCARDED instead of mixing them with the new attempt's.

That is why `lease` is an explicit argument everywhere below - never hidden.

RUN ID
------
Every history item needs a `historyItemId`. We build ids from a `run_id`
(job key + first 8 characters of the lease token). A retried attempt therefore gets
different ids than the attempt before it, so both attempts' items are stored side by side
(one DISCARDED, one COMMITTED) and nothing is silently de-duplicated.
"""

import os
import time
from datetime import datetime, timezone

import httpx

CAMUNDA_URL = os.environ.get("CAMUNDA_URL", "http://localhost:8080").rstrip("/")
API = f"{CAMUNDA_URL}/v2"

# One shared HTTP client. Timeout must be longer than the long-poll below.
_http = httpx.Client(timeout=30.0, headers={"Accept": "application/json"})


def _check(response: httpx.Response):
    """Like response.raise_for_status(), but the error message includes Camunda's explanation
    (the response body), which is usually the only place the real reason is written."""
    if response.is_error:
        raise httpx.HTTPStatusError(
            f"HTTP {response.status_code} for {response.request.method} {response.request.url}: "
            f"{response.text[:500]}", request=response.request, response=response)


def now_iso() -> str:
    """Timestamp format the API expects for `producedAt`."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def run_id_for(job_key: str, lease: str) -> str:
    """Id prefix unique to one attempt (activation) of a job."""
    return f"{job_key}-{lease[:8]}"


# --------------------------------------------------------------------------- jobs

def activate_jobs(job_type: str, worker: str, timeout_ms: int = 300_000):
    """POST /v2/jobs/activation  - ask for jobs of our type, WITH a lease.

    Long-polls up to 10 s, so an empty list simply means "nothing to do yet".
    """
    response = _http.post(f"{API}/jobs/activation", json={
        "type": job_type,
        "worker": worker,
        "timeout": timeout_ms,          # how long we may work before Camunda hands the job to someone else
        "maxJobsToActivate": 1,
        "requestTimeout": 10_000,       # long polling
        "withLease": True,              # <-- the lease: required for agent reporting
    })
    _check(response)
    return response.json()["jobs"]


def complete_job(job_key: str, lease: str, variables: dict):
    """POST /v2/jobs/{key}/completion - finish the job.
    Completing with the right lease also turns this attempt's PENDING history into COMMITTED."""
    response = _http.post(f"{API}/jobs/{job_key}/completion", json={
        "jobLeaseToken": lease,
        "variables": variables,
    })
    _check(response)


def fail_job(job_key: str, lease: str, message: str, retries: int):
    """POST /v2/jobs/{key}/failure - report failure.
    retries > 0: Camunda hands the job out again (a NEW attempt with a NEW lease).
    retries = 0: an incident is raised in Operate."""
    response = _http.post(f"{API}/jobs/{job_key}/failure", json={
        "jobLeaseToken": lease,
        "errorMessage": message,
        "retries": retries,
    })
    _check(response)


def throw_error(job_key: str, lease: str, error_code: str, message: str, variables: dict | None = None):
    """POST /v2/jobs/{key}/error - throw a BPMN error.
    The process continues on the boundary error event whose error code matches (no incident)."""
    response = _http.post(f"{API}/jobs/{job_key}/error", json={
        "jobLeaseToken": lease,
        "errorCode": error_code,
        "errorMessage": message,
        "variables": variables or {},
    })
    _check(response)


def set_job_timeout(job_key: str, lease: str, timeout_ms: int):
    """PATCH /v2/jobs/{key} - change how long this attempt may keep the job before Camunda hands it
    to another worker (the job TIMEOUT). Used by the job-timeout scenario to make a timeout quick."""
    response = _http.patch(f"{API}/jobs/{job_key}", json={
        "changeset": {"timeout": timeout_ms},
        "jobLeaseToken": lease,
    })
    _check(response)


# ------------------------------------------------------------------ agent instance

def _config_item(run_id: str, *, model: str, provider: str, system_prompt: str, limits: dict) -> dict:
    return {
        "historyItemId": f"{run_id}-config",
        "loopIteration": 1,
        "role": "CONFIGURATION",
        "content": [],
        "model": model,
        "provider": provider,
        "systemPrompt": [{"contentType": "TEXT", "text": system_prompt}],
        "limits": limits,
        "producedAt": now_iso(),
    }


def create_or_resume_agent_instance(element_instance_key: str, job_key: str, lease: str, *,
                                    model: str, provider: str, system_prompt: str, limits: dict):
    """POST /v2/agent-instances - register the agent run so Operate can show it.

    Only ONE agent instance may exist per element instance. If this job is a retry, Camunda
    answers 409 Conflict. Then we look up the existing instance (search by element instance key)
    and keep reporting against it.

    Returns (agent_instance_key, created) where created is False when we resumed a retry.
    """
    run_id = run_id_for(job_key, lease)
    response = _http.post(f"{API}/agent-instances", json={
        "elementInstanceKey": element_instance_key,
        "jobKey": job_key,
        "jobLeaseToken": lease,
        "history": [_config_item(run_id, model=model, provider=provider,
                                 system_prompt=system_prompt, limits=limits)],
    })
    if response.status_code == 409:
        # The search is EVENTUALLY consistent: if the retry arrives within moments of the first
        # attempt, the instance created by that attempt may not be searchable yet. Wait for it.
        for _ in range(20):
            search = _http.post(f"{API}/agent-instances/search", json={
                "filter": {"elementInstanceKeys": [element_instance_key]},
            })
            _check(search)
            items = search.json()["items"]
            if items:
                return items[0]["agentInstanceKey"], False
            time.sleep(0.5)
        raise RuntimeError("409 on create, but no agent instance was found for this element instance "
                           "after waiting 10 s")
    _check(response)
    return response.json()["agentInstanceKey"], True


def find_agent_instance(process_instance_key: str, element_id: str):
    """POST /v2/agent-instances/search - the agent instance this process instance already has for
    this BPMN element, or None. Used when the process loops back to the agent: the docs allow ONE
    agent instance to be reused across several element instances (a multi-turn conversation)."""
    response = _http.post(f"{API}/agent-instances/search", json={
        "filter": {"processInstanceKey": process_instance_key, "elementId": element_id},
        "sort": [{"field": "creationDate", "order": "ASC"}],
    })
    _check(response)
    items = response.json()["items"]
    return items[0] if items else None


def last_loop_iteration(agent_instance_key: str) -> int:
    """POST /v2/agent-instances/{key}/history/search - highest loop iteration reported so far,
    so a returning agent can continue numbering instead of starting at 1 again."""
    response = _http.post(f"{API}/agent-instances/{agent_instance_key}/history/search", json={
        "sort": [{"field": "loopIteration", "order": "DESC"}],
        "page": {"limit": 1},
    })
    _check(response)
    items = response.json()["items"]
    return items[0]["loopIteration"] if items else 0


def update_agent_instance(agent_instance_key: str, element_instance_key: str, job_key: str,
                          lease: str, *, status: str | None = None, history: list | None = None):
    """PATCH /v2/agent-instances/{key} - report a state change and/or append history items.

    status can be TOOL_DISCOVERY, THINKING, TOOL_CALLING or IDLE.
    (INITIALIZING and COMPLETED are set by Camunda itself and cannot be sent.)
    """
    body = {
        "elementInstanceKey": element_instance_key,
        "jobKey": job_key,
        "jobLeaseToken": lease,
    }
    if status:
        body["status"] = status
    if history:
        body["history"] = history
    response = _http.patch(f"{API}/agent-instances/{agent_instance_key}", json=body)
    _check(response)
    return response.json()


# ------------------------------------------------------------- history item builders

def tools_item(run_id: str, tools: list[dict]) -> dict:
    """CONFIGURATION item that tells Operate which tools the agent has.
    elementId stays None for tools that live inside the agent (not a BPMN element)."""
    return {
        "historyItemId": f"{run_id}-tools",
        "loopIteration": 1,
        "role": "CONFIGURATION",
        "content": [],
        "tools": tools,
        "producedAt": now_iso(),
    }


def user_item(run_id: str, iteration: int, text: str) -> dict:
    return {
        "historyItemId": f"{run_id}-it{iteration}-user",
        "loopIteration": iteration,
        "role": "USER",
        "content": [{"contentType": "TEXT", "text": text}],
        "producedAt": now_iso(),
    }


def reasoning_block(text: str) -> dict:
    """Content block that Operate renders as a 'Thinking' entry.

    Verified on 8.10.9: it must be an OBJECT block with the marker key at the top level of
    `object`. (Putting the marker in a nested "metadata" object shows up as raw JSON instead,
    and adding the marker next to `text` in a TEXT block is rejected with HTTP 400.)
    """
    return {"contentType": "OBJECT",
            "object": {"camunda.agenticai.content.type": "reasoning", "text": text}}


def assistant_item(run_id: str, iteration: int, text: str, *, input_tokens: int,
                   output_tokens: int, duration_ms: int, tool_calls: list | None = None,
                   reasoning: str | None = None) -> dict:
    """One model call. Its metrics are added to the agent's running totals by Camunda."""
    content = []
    if reasoning:
        content.append(reasoning_block(reasoning))
    content.append({"contentType": "TEXT", "text": text})
    item = {
        "historyItemId": f"{run_id}-it{iteration}-assistant",
        "loopIteration": iteration,
        "role": "ASSISTANT",
        "content": content,
        "metrics": {"inputTokens": input_tokens, "outputTokens": output_tokens,
                    "durationMs": duration_ms},
        "producedAt": now_iso(),
    }
    if tool_calls:
        item["toolCalls"] = tool_calls
    return item


def tool_result_item(run_id: str, iteration: int, tool_call: dict, result: dict) -> dict:
    """Result of one tool call; points back to the call through toolCallId."""
    return {
        "historyItemId": f"{run_id}-it{iteration}-result-{tool_call['toolCallId']}",
        "loopIteration": iteration,
        "role": "TOOL_RESULT",
        "content": [{"contentType": "OBJECT", "object": result}],
        "toolCalls": [{"toolCallId": tool_call["toolCallId"], "toolName": tool_call["toolName"],
                       "elementId": None, "arguments": tool_call["arguments"]}],
        "producedAt": now_iso(),
    }
