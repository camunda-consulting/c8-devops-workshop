"""
langgraph_agent.py - a REAL external agent: a LangGraph graph that talks to a local LLM (Ollama)
and reports everything it does to Camunda 8.10, so it is visible in Operate.

Unlike simulator.py, nothing here is scripted: the model decides which tool to call, the tokens
and durations are what the model really used, and the answer is generated.

How it fits together
  Camunda job (type lab7-langgraph-agent)
      -> this worker activates it WITH a lease
      -> creates the agent instance in Camunda          (reporting.py)
      -> runs the LangGraph graph:   model -> tools -> model -> ... -> answer
         (every step is reported: state, tokens, tool calls, tool results)
      -> completes the job (or throws a BPMN error / fails it)

Scenarios (process variable `scenario`; default llm-happy):
  llm-happy        a normal run with the real model and tools
  llm-limit        the agent allows itself only 1 model call, so it hits its own limit and throws
                   BPMN error AGENT_ERROR (the boundary event catches it)
  llm-ollama-down  pretends Ollama is unreachable -> the job fails -> incident in Operate

Other process variables:
  task             the question to answer (default below)
  reviewRequired   true -> the agent reports IDLE and a human reviews the answer

Needs Ollama running with the model pulled:  ollama serve   /   ollama pull llama3.2:3b
Run:  python langgraph_agent.py
"""

import json
import os
import re
import time
import traceback
from typing import Annotated, TypedDict

import httpx
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import tool
from langchain_ollama import ChatOllama
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages

import reporting as r

JOB_TYPE = "lab7-langgraph-agent"
WORKER_NAME = "lab7-langgraph"

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://localhost:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
# Ollama's default context window is large (32k) and uses a lot of memory. This lab needs little.
NUM_CTX = int(os.environ.get("OLLAMA_NUM_CTX", "4096"))

LIMITS = {"maxModelCalls": 8, "maxToolCalls": 8, "maxTokens": 20_000}

SYSTEM_PROMPT = (
    "You are a documentation assistant for Camunda 8.10. Always call the search_docs tool to look "
    "facts up before you answer, and answer only from the tool results. If the first search does not "
    "contain what you need, search again with a different topic. Keep the final answer short."
)
DEFAULT_TASK = ("What do the agent states THINKING and IDLE mean in Camunda 8.10, "
                "and how are usage metrics tracked for an external agent?")

# ----------------------------------------------------------------------------------
# The tools. A tiny knowledge base about Camunda 8.10 agents, searched by keyword.
# ----------------------------------------------------------------------------------
KNOWLEDGE_BASE = {
    "agent states": (
        "An agent instance has a state: Initializing (set by Camunda when the instance is created), "
        "Tool discovery (the agent resolves its tools), Thinking (the agent reasons with the model to "
        "decide its next step), Tool calling (the agent calls one or more tools), Idle (the process "
        "instance has moved away from the agent element, so the agent is not working; it resumes when "
        "the element is activated again) and Completed (set by Camunda when the process instance "
        "completes or terminates). An external agent reports TOOL_DISCOVERY, THINKING, TOOL_CALLING "
        "and IDLE itself; Camunda sets INITIALIZING and COMPLETED."),
    "usage metrics": (
        "Camunda tracks token consumption, tool call count and model call count for every agent "
        "instance. It can only record what the agent runtime reports, so for an external agent the "
        "runtime sends inputTokens, outputTokens and durationMs with each assistant message. Camunda "
        "adds them up. Operate shows model calls, tokens and tool calls against the configured limits. "
        "For authoritative costs always use the LLM provider's own usage reporting."),
    "external agent": (
        "An external agent runs its agent loop in its own runtime, for example LangGraph or CrewAI, "
        "instead of Camunda's engine. To make it visible, mark the BPMN element with "
        "zeebe:agentDefinition agentType external, then create an agent instance through the Agent "
        "Instance API and report state, usage, tools and conversation history while the agent runs."),
    "job lease": (
        "A job lease is an opaque token returned when a job is activated with withLease true. It "
        "identifies one activation of the job. Commands that carry a stale token are rejected, and "
        "history items reported under a superseded lease are marked DISCARDED instead of COMMITTED."),
    "conversation history": (
        "The conversation history is the decision trail Operate shows: user prompts, assistant "
        "messages, the tools the agent selected, and tool results, grouped by loop iteration. Items "
        "are PENDING until the job completes successfully, then COMMITTED."),
    "limits": (
        "An agent can report limits for model calls, tool calls and tokens. Camunda does not enforce "
        "them for an external agent, the runtime has to. Operate shows usage against these limits so an "
        "operator can see an agent approaching its limit."),
}


def _words(text: str) -> set:
    return {w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}


@tool
def search_docs(topic: str) -> dict:
    """Search the Camunda 8.10 documentation snippets for a topic and return the best matches."""
    wanted = _words(topic)
    scored = sorted(((len(wanted & _words(title + " " + text)), title, text)
                     for title, text in KNOWLEDGE_BASE.items()), reverse=True)
    hits = [{"title": title, "text": text} for score, title, text in scored if score > 0][:2]
    if not hits:
        return {"hits": [], "note": f"Nothing matches '{topic}'. Topics: {', '.join(KNOWLEDGE_BASE)}"}
    return {"hits": hits}


@tool
def list_topics() -> dict:
    """List the documentation topics that search_docs can find."""
    return {"topics": list(KNOWLEDGE_BASE)}


TOOLS = [search_docs, list_topics]
TOOLS_BY_NAME = {t.name: t for t in TOOLS}


# ----------------------------------------------------------------------------------
# Reporting to Camunda for ONE job attempt. The lease is held here and sent on every call.
# ----------------------------------------------------------------------------------
class Reporter:
    def __init__(self, job, limits):
        self.job = job
        self.job_key = job["jobKey"]
        self.element_key = job["elementInstanceKey"]
        self.lease = job["jobLeaseToken"]                 # identifies THIS attempt
        self.run_id = r.run_id_for(self.job_key, self.lease)
        self.limits = limits
        self.agent_key = None
        self.enabled = True

    def log(self, message):
        print(f"[job {self.job_key}] {message}", flush=True)

    def start(self):
        try:
            self.agent_key, created = r.create_or_resume_agent_instance(
                self.element_key, self.job_key, self.lease, model=OLLAMA_MODEL, provider="ollama",
                system_prompt=SYSTEM_PROMPT, limits=self.limits)
            self.log(f"agent instance {'created' if created else 'RESUMED after 409 (retry)'}: {self.agent_key}")
        except httpx.HTTPStatusError as error:
            self.enabled = False
            self.log(f"WARNING: Camunda refused the agent instance, reporting is OFF. {error}")
            return
        tools = [{"name": t.name, "description": t.description, "elementId": None} for t in TOOLS]
        self.update(status="TOOL_DISCOVERY", history=[r.tools_item(self.run_id, tools)])

    def update(self, status=None, history=None):
        if not self.enabled:
            return
        r.update_agent_instance(self.agent_key, self.element_key, self.job_key, self.lease,
                                status=status, history=history)
        self.log(f"reported status={status} history_items={len(history or [])}")


# ----------------------------------------------------------------------------------
# The LangGraph graph:   START -> model -> (tools -> model)* -> END
# ----------------------------------------------------------------------------------
class AgentState(TypedDict):
    messages: Annotated[list, add_messages]
    model_calls: int
    tool_calls: int


def build_graph(rep: Reporter, llm, task: str):
    max_model_calls = rep.limits["maxModelCalls"]
    max_tool_calls = rep.limits["maxToolCalls"]

    def call_model(state: AgentState):
        number = state["model_calls"] + 1                 # loop iteration = model call number
        rep.update(status="THINKING")                     # the model is deciding what to do
        started = time.time()
        ai = llm.invoke(state["messages"])                # <-- the real LLM call (Ollama)
        duration_ms = int((time.time() - started) * 1000)
        usage = ai.usage_metadata or {}                   # real token counts from the model
        calls = [{"toolCallId": tc["id"], "toolName": tc["name"], "elementId": None,
                  "arguments": tc["args"]} for tc in ai.tool_calls]
        text = ai.content if isinstance(ai.content, str) else str(ai.content)
        history = []
        if number == 1:
            history.append(r.user_item(rep.run_id, 1, task))
        history.append(r.assistant_item(
            rep.run_id, number, text or f"Calling {', '.join(c['toolName'] for c in calls)}.",
            input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0),
            duration_ms=duration_ms, tool_calls=calls or None))
        rep.update(status="TOOL_CALLING" if calls else "THINKING", history=history)
        return {"messages": [ai], "model_calls": number}

    def run_tools(state: AgentState):
        number = state["model_calls"]
        ai = state["messages"][-1]
        messages, items = [], []
        for tc in ai.tool_calls:
            tool_fn = TOOLS_BY_NAME.get(tc["name"])
            result = tool_fn.invoke(tc["args"]) if tool_fn else {"error": f"unknown tool {tc['name']}"}
            messages.append(ToolMessage(content=json.dumps(result), tool_call_id=tc["id"], name=tc["name"]))
            items.append(r.tool_result_item(
                rep.run_id, number,
                {"toolCallId": tc["id"], "toolName": tc["name"], "arguments": tc["args"]}, result))
        rep.update(status="THINKING", history=items)
        return {"messages": messages, "tool_calls": state["tool_calls"] + len(ai.tool_calls)}

    def route(state: AgentState):
        last = state["messages"][-1]
        if not last.tool_calls:
            return "end"                                   # the model answered
        if (state["model_calls"] >= max_model_calls
                or state["tool_calls"] + len(last.tool_calls) > max_tool_calls):
            return "end"                                   # the model wants more but our limit is reached
        return "tools"

    graph = StateGraph(AgentState)
    graph.add_node("model", call_model)
    graph.add_node("tools", run_tools)
    graph.add_edge(START, "model")
    graph.add_conditional_edges("model", route, {"tools": "tools", "end": END})
    graph.add_edge("tools", "model")
    return graph.compile()


# ----------------------------------------------------------------------------------
# One Camunda job = one agent run
# ----------------------------------------------------------------------------------
def run_agent(job):
    variables = job.get("variables") or {}
    scenario = variables.get("scenario", "llm-happy")
    task = variables.get("task") or DEFAULT_TASK
    limits = dict(LIMITS)
    base_url = OLLAMA_URL
    if scenario == "llm-limit":
        limits["maxModelCalls"] = 1                        # forces the agent to hit its own limit
    if scenario == "llm-ollama-down":
        base_url = "http://localhost:1"                    # nothing listens here

    rep = Reporter(job, limits)
    rep.log(f"activated, scenario='{scenario}', model={OLLAMA_MODEL}, retries left={job['retries']}")
    rep.start()

    llm = ChatOllama(model=OLLAMA_MODEL, base_url=base_url, num_ctx=NUM_CTX, temperature=0
                     ).bind_tools(TOOLS)
    app = build_graph(rep, llm, task)
    final = app.invoke({"messages": [SystemMessage(SYSTEM_PROMPT), HumanMessage(task)],
                        "model_calls": 0, "tool_calls": 0})

    last = final["messages"][-1]
    if last.tool_calls:                                    # stopped because a limit was reached
        rep.log(f"limit reached after {final['model_calls']} model call(s): throwing BPMN error AGENT_ERROR")
        r.throw_error(rep.job_key, rep.lease, "AGENT_ERROR", "The agent reached its configured limits",
                      {"agentError": "limit reached"})
        return

    answer = last.content if isinstance(last.content, str) else str(last.content)
    review = variables.get("reviewRequired") is True
    if review:
        rep.update(status="IDLE")                          # we hand over to a human: report IDLE first
    r.complete_job(rep.job_key, rep.lease, {"response": answer, "reviewRequired": review})
    rep.log(f"job completed, {final['model_calls']} model call(s), {final['tool_calls']} tool call(s)")


def handle(job):
    job_key, lease = job["jobKey"], job["jobLeaseToken"]
    try:
        run_agent(job)
    except httpx.HTTPStatusError as error:
        if error.response.status_code in (404, 409):
            print(f"[job {job_key}] STOPPING: the job is no longer valid (cancelled or superseded). {error}",
                  flush=True)
            return
        traceback.print_exc()
        r.fail_job(job_key, lease, f"Agent crashed: {error}", retries=max(job["retries"] - 1, 0))
    except Exception as error:
        traceback.print_exc()
        reason = (f"Cannot reach Ollama ({type(error).__name__}). Is `ollama serve` running and is the "
                  f"model pulled?" if "connect" in type(error).__name__.lower() or "connect" in str(error).lower()
                  else f"Agent crashed: {type(error).__name__}: {error}")
        try:
            r.fail_job(job_key, lease, reason, retries=max(job["retries"] - 1, 0))
            print(f"[job {job_key}] failed: {reason} (retries left now {max(job['retries'] - 1, 0)})", flush=True)
        except Exception:
            traceback.print_exc()


def main():
    print(f"LangGraph agent started. Camunda: {r.CAMUNDA_URL}  job type: {JOB_TYPE}  "
          f"model: {OLLAMA_MODEL} @ {OLLAMA_URL}", flush=True)
    while True:
        try:
            for job in r.activate_jobs(JOB_TYPE, WORKER_NAME):
                handle(job)                                # one job at a time: the local LLM is the bottleneck
        except KeyboardInterrupt:
            print("Stopped.")
            return
        except Exception as error:
            print(f"Polling error: {error}. Retrying in 5 s...", flush=True)
            time.sleep(5)


if __name__ == "__main__":
    main()
