# Lab 7 - Monitoring External AI Agents in Operate (Camunda 8.10)

This lab is about monitoring **external agents**: AI agents that run **outside** Camunda, for example built with
LangGraph, CrewAI or plain code. Camunda calls them from a process as a normal job, and Camunda 8.10 shows their
state, token usage, tools and the full conversation in **Operate**, as long as the agent reports it.

(This is different from Camunda's built-in AI Agent connector, where Camunda itself runs the model calls.)

In this lab you will:

1. run Camunda 8 Run 8.10 locally,
2. run **external agents** (small Python programs, outside Camunda) that Camunda calls from a process,
3. trigger every state and outcome an agent can have, **on demand**, and see each one in **Operate**.

There are two agents:

| Agent | Needs an LLM? | Use it to |
|---|---|---|
| **Simulator** (`agents/simulator.py`) | No | Produce every situation on demand (success, failure, stuck, over the limit, cancelled, ...). Fully reproducible. |
| **LangGraph + Ollama** (`agents/langgraph_agent.py`) | Yes, a free local model | See a *real* agent: a real model picks tools and the real token counts show up in Operate. **Optional.** |

All commands are for macOS or Linux (a POSIX shell). Run them from this lab's folder unless stated otherwise.

## Contents

1. [How it works in 2 minutes](#1-how-it-works-in-2-minutes)
2. [Prerequisites](#2-prerequisites)
3. [Start Camunda 8 Run](#3-start-camunda-8-run)
4. [Deploy the processes](#4-deploy-the-processes)
5. [Set up Python and start the simulator](#5-set-up-python-and-start-the-simulator)
6. [Your first agent run](#6-your-first-agent-run)
7. [All scenarios](#7-all-scenarios)
8. [Optional: a real LLM agent (LangGraph + Ollama)](#8-optional-a-real-llm-agent-langgraph--ollama)
9. [What to remember when you build your own agent](#9-what-to-remember-when-you-build-your-own-agent)

---

## 1. How it works in 2 minutes

The flow diagram is in [process/README.md](process/README.md). The process in `process/agentic-monitoring-lab.bpmn` has one task, **Run external agent**. Camunda does
not run the agent. It creates a *job*, and your Python program picks it up like any job worker.
Camunda can only show what the agent **reports back**.

```
Camunda process                      Your Python agent
-----------------                    -----------------
Run external agent  --- job --->     1. activate the job WITH a lease
(zeebe:agentDefinition)              2. create the agent instance          POST  /v2/agent-instances
                                     3. report state + history, repeatedly PATCH /v2/agent-instances/{key}
                    <--- result ---  4. complete (or fail / throw error)   POST  /v2/jobs/{key}/completion
        |
        v
      Operate: Details tab of the task shows the Agent Instance
```

Three ideas to know:

- **The marker.** The BPMN task contains `<zeebe:agentDefinition agentType="external" />`. Without it,
  Camunda refuses to track the agent (you will try this in scenario D3). Today this marker can only be
  added in the BPMN XML, the Modeler's properties panel has no field for it.
- **The agent instance.** One record per agent run: its state, usage, tools and conversation history.
  The agent creates it and keeps it up to date.
- **The lease.** When the agent activates the job it receives a `jobLeaseToken`, which identifies *this
  attempt*. It must be sent on every call. If a newer attempt takes over the job, the old attempt's lease
  becomes stale and Camunda discards its history instead of mixing it with the new attempt's.

Folder contents:

| Path | What it is |
|---|---|
| `process/agentic-monitoring-lab.bpmn` | Main process (marker present). Job type `lab7-external-agent`. |
| `process/agentic-monitoring-lab-no-marker.bpmn` | Same process **without** the marker (scenario D3). |
| `process/agentic-monitoring-lab-langgraph.bpmn` | Same process for the LangGraph agent. Job type `lab7-langgraph-agent`. |
| `agents/reporting.py` | One function per Camunda REST call. Start reading here. |
| `agents/simulator.py` | The scripted agent with all scenarios. |
| `agents/langgraph_agent.py` | The real LLM agent. |
| `agents/start_instance.py` | Starts process instances. |
| `agents/complete_review.py` | Completes the "Review agent result" user task. |
| `scenarios.md` | Test matrix with what was observed for every scenario. |

## 2. Prerequisites

| Needed | Notes |
|---|---|
| Camunda 8 Run **8.10** | Started in step 3. It bundles its own Java runtime, so you do not need to install Java. |
| Python **3.10 or newer** | Tested with 3.13. |
| `curl` | Used for deploying. |
| Port **8080** free | Camunda 8 Run uses it. If something else holds it (for example a Kubernetes port-forward), free it first. |
| Optional, for section 8: Ollama | About **2 GB** of disk for the model and about **2.6 GB** of memory while it runs (measured on an Apple M4 Pro). On top of Camunda 8 Run's own memory use. |

Operate login for Camunda 8 Run: **demo / demo**. The REST API on `localhost:8080` needs **no credentials**
in Camunda 8 Run, so the agents do not authenticate. (A production cluster does need an authenticated client
with the `READ_PROCESS_INSTANCE` and `UPDATE_PROCESS_INSTANCE` authorizations.)

## 3. Start Camunda 8 Run

With the Camunda CLI (`c8ctl`):

```shell
c8ctl cluster start 8.10
```

Or download Camunda 8 Run 8.10 from the [Camunda docs](https://docs.camunda.io/docs/self-managed/quickstart/developer-quickstart/c8run/install-start/)
and run `./start.sh`.

Check that it is up:

```shell
curl -s http://localhost:8080/v2/topology
```

You should see JSON with `"version":"8.10..."`. Open Operate at <http://localhost:8080/operate> (demo / demo).

## 4. Deploy the processes

```shell
curl -s -X POST http://localhost:8080/v2/deployments -F "resources=@process/agentic-monitoring-lab.bpmn" -F "resources=@process/agentic-monitoring-lab-no-marker.bpmn" -F "resources=@process/agentic-monitoring-lab-langgraph.bpmn"
```

Camunda creates one **agent definition** for each process that carries the marker. Wait a few seconds
(the search index needs a moment), then check:

```shell
curl -s -X POST http://localhost:8080/v2/agent-definitions/search -H 'Content-Type: application/json' -d '{}'
```

You should see two definitions of type `EXTERNAL_AGENT` (the main process and the LangGraph one). The
`no-marker` process has none, on purpose.

## 5. Set up Python and start the simulator

```shell
cd agents
```

```shell
python3 -m venv .venv
```

```shell
source .venv/bin/activate
```

```shell
pip install -r requirements.txt
```

Start the simulator. **Leave this terminal open**, it prints every call it makes. Open a second terminal for
the commands below (activate the virtual environment there too).

```shell
python simulator.py
```

You should see `Simulator started. Camunda: http://localhost:8080 ...`.

Settings (environment variables, set them before `python simulator.py`):

| Variable | Default | Meaning |
|---|---|---|
| `STEP_DELAY` | `2` | Seconds per step. Raise it to watch the states change in Operate. |
| `CAMUNDA_URL` | `http://localhost:8080` | Where Camunda runs. |
| `STUCK_SECONDS` | `120` | How long the `stuck-thinking` scenario stays stuck. |
| `TIMEOUT_DEMO_SECONDS`, `STALE_WAKE_SECONDS` | `20`, `30` | Used by `job-timeout`, see scenario B4. |

> **Stopping the simulator:** press Ctrl+C when no instance is waiting for it. A job request that is "in
> flight" at that moment can swallow the next job until it times out (5 minutes).

## 6. Your first agent run

In the second terminal:

```shell
python start_instance.py happy-path
```

It prints `processInstanceKey=...`. Open it in Operate (replace the key):

```
http://localhost:8080/operate/processes/<processInstanceKey>
```

(The page can take a few seconds to load. If you see an empty page or errors, sign in again.)

1. Click the task **Run external agent** in the diagram.
2. Stay on the **Details** tab. At the top is the **Agent Instance** with its key.
3. Refresh a few times while the simulator works (about 15 seconds). The diagram badge and the **Status**
   change: `Thinking`, `Tool calling`, `Thinking`, ..., `Completed`.
4. When it has finished, expand **Usage** (it is collapsed by default) and **Conversation history**.

What you should see for `happy-path`:

| Where | Expected |
|---|---|
| Status | `Completed` (Camunda sets this itself when the process ends) |
| Usage | **3 model calls**, **2,545 tokens** (2,330 in, 215 out), **2 tools called**, shown against the limits "of 10", "of 10" and "of 50,000" |
| Conversation history | 3 iterations: the user's question, then the tools `search_docs` and `summarize` with their results, then the final answer |
| Available tools, System prompt, Model & Agent definition | `search_docs`, `summarize`; the simulator's system prompt; provider `lab7-simulator`, model `simulator-1` |

![First run: agent completed](images/01-first-run-completed.jpg)

*The task is selected in the diagram; the Details tab shows the agent instance, its status and a usage summary.*

> **The numbers are made up.** The simulator has no LLM. Camunda does not measure tokens, it adds up
> what the agent reports. The simulator reports fixed numbers so the results are reproducible. (With the real
> agent in section 8 the numbers are real.)

## 7. All scenarios

Start every scenario with `python start_instance.py <scenario>` and open the printed instance in Operate.
The **Observed** column was verified against Camunda 8 Run 8.10.9. `scenarios.md` has more detail.

### A. Normal runs

| Scenario | Command | What to see in Operate |
|---|---|---|
| **A1** `happy-path` | `python start_instance.py happy-path` | See [step 6](#6-your-first-agent-run). |
| **A2** `idle-wait` | `python start_instance.py idle-wait` | Agent finishes, the process waits at the user task **Review agent result**. The agent shows **`Idle`**. |
| **A3** `reasoning` | `python start_instance.py reasoning` | Like A1, but every assistant message has a **Thinking** entry in the conversation history. |

A2 is the scenario to understand: **Camunda never sets `IDLE` for an external agent.** The agent has to report
it itself *before* it completes the job. If it does not, Operate keeps showing `Thinking` while the process
waits for a human.

![A2: agent Idle while the review task is waiting](images/04-idle.jpg)

*A2: the agent shows `Status: Idle` while the user task is marked **Waiting**.*

![A3: Thinking entry](images/03-reasoning-thinking.jpg)

*A3: the assistant message carries a **Thinking** entry (in italics) above the answer.*

To finish A2, complete the review task:

```shell
python complete_review.py
```

lists the open tasks, then:

```shell
python complete_review.py <processInstanceKey>
```

### B. Job outcomes

| Scenario | Command | What to see in Operate |
|---|---|---|
| **B1** `fail-retry` | `python start_instance.py fail-retry` | The first attempt fails, the job is retried and finishes. **4 model calls** (the failed attempt counts). The simulator log shows `RESUMED after 409 (retry)`. |
| **B2** `fail-incident` | `python start_instance.py fail-incident` | Header **"1 incident"**, error `JOB_NO_RETRIES`: "Simulated unrecoverable agent failure", retries left 0. **The agent still shows `Thinking`** ("The agent has not produced a message yet"): it stays at its last reported state. The incident is the real signal. |
| **B3** `bpmn-error` | `python start_instance.py bpmn-error` | No incident. The boundary event catches `AGENT_ERROR` and the process ends on **Agent error handled**. |
| **B4** `job-timeout` | see below | Attempt 1 goes silent, its job timeout expires, attempt 2 takes over with a **new lease**. |
| **B6** `cancel` | see below | A cancelled agent looks `Completed` and empty. |

![B2: incident while the agent still shows Thinking](images/05-incident-thinking.jpg)

*B2: the diagram badge still says **Thinking...** next to the red incident marker. The Incidents tab lists "Job: No retries left."*

**Why B1 hits "409":** only one agent instance can exist per element instance. When the job is retried,
creating it again returns `409`. The agent then searches for the existing instance and keeps reporting on it.

**B4 `job-timeout`.** Stop the simulator (Ctrl+C) and restart it with shorter timings so you do not wait long:

```shell
STEP_DELAY=1 TIMEOUT_DEMO_SECONDS=15 STALE_WAKE_SECONDS=21 python simulator.py
```

Wait about 15 seconds (the old long-poll expires), then:

```shell
python start_instance.py job-timeout
```

Watch the **simulator terminal** (about 40 seconds). You will see `FIRST ATTEMPT: going silent`, then `SECOND ATTEMPT`,
then `FIRST ATTEMPT woke up`. The stale first attempt then tries three things:

| Stale attempt tries to... | Result |
|---|---|
| complete the job | **Rejected**: `409 INVALID_STATE`, "the supplied lease token does not match" |
| append a history item | Accepted (HTTP 200) but stored as **`DISCARDED`** |
| report a status | Accepted (HTTP 200). **The status is not protected by the lease.** |

In Operate you see only the committed conversation (3 iterations). Usage, however, says **5 model calls**: discarded
calls still count. To see the discarded items, use the agent instance key shown in Operate:

```shell
curl -s -X POST http://localhost:8080/v2/agent-instances/<agentInstanceKey>/history/search -H 'Content-Type: application/json' -d '{"filter":{"commitStatus":"DISCARDED"}}'
```

(A history search without a filter returns only `COMMITTED` items.)

**B6 `cancel`.** Start it, and cancel the instance while the agent is still working (this scenario runs
about 2.5 minutes at the default `STEP_DELAY`):

```shell
python start_instance.py cancel
```

Cancel in Operate (the **Actions** menu on the instance page) or with:

```shell
curl -s -X POST http://localhost:8080/v2/process-instances/<processInstanceKey>/cancellation -H 'Content-Type: application/json' -d '{}'
```

The process instance is `TERMINATED`. The agent's next report is rejected with `404 NOT_FOUND` and it stops quietly
(see the simulator terminal). In Operate the agent says **Status: Completed** and "The agent has not produced a message
yet", yet usage still shows the model calls it made.

### C. Off-rail behaviour: what an operator should notice

| Scenario | Command | What to see in Operate |
|---|---|---|
| **C1** `loop-same-tool` | `python start_instance.py loop-same-tool` | **7 model calls, 6 tool calls**: the same `search_docs` call with identical input six times, input tokens rising (420 to 1,500), then it gives up. |
| **C2** `stuck-thinking` | `python start_instance.py stuck-thinking` | `Thinking` badge, model calls fixed at 1, the element's **Execution Duration** counting up. **Operate shows no "stuck" warning**: you notice that nothing changes. Ends by itself after `STUCK_SECONDS`. |
| **C3** `near-limit` | `python start_instance.py near-limit` | Expand **Usage**: model calls **4 of 5**, tokens **4,770 of 5,200**, tools **3 of 4**, each with a meter. |
| **C4** `token-growth` | `python start_instance.py token-growth` | Input tokens grow with every iteration: 400, 900, 1,600, 2,500, 3,600, 4,800 (14,140 in total). |
| **C5** `slow-model` | `python start_instance.py slow-model` | In the conversation history one model call shows **95.00s**, the others about a second or two. |

![C3: usage against the limits](images/02-usage-limits.jpg)

*C3: with the **Usage** section expanded, each meter shows usage against its limit (4 of 5 model calls, 4,770 of 5,200 tokens, 3 of 4 tools).*

Camunda **does not enforce** the limits for an external agent. It only displays them, so the agent must stop itself.

### D. Edge cases

| Scenario | Command | What to see in Operate |
|---|---|---|
| **D1** parallel | `python start_instance.py happy-path --count 5` | Five instances, five **separate** agent instances, running at the same time. |
| **D2** `no-reporting` | `python start_instance.py no-reporting` | The process completes normally but the task's Details tab has **no Agent Instance section**, only generic element data. The marker alone is not enough, the agent has to report. |
| **D3** no marker | `python start_instance.py happy-path --process agentic-monitoring-lab-no-marker` | Same: no Agent Instance section. The simulator log shows Camunda's reason: `INVALID_ARGUMENT` "element 'external-agent' has no agent definition. Mark the element with 'zeebe:agentDefinition' at deploy time." The simulator warns and carries on, so the process still completes. |
| **D4** `reentry` | `python start_instance.py reentry` | See below. |
| **D5** `reentry-new-context` | `python start_instance.py reentry-new-context` | See below. |

![D2 and D3: no Agent Instance section](images/06-no-agent-section.jpg)

*D2 and D3: the process completed, but the Details tab shows only generic element data and no Agent Instance section (this screenshot is from D3).*

**D4 `reentry`.** The agent runs, reports `Idle`, and the process waits at the review task. Complete it and send the process back to the agent:

```shell
python complete_review.py <processInstanceKey> --var rerun=true
```

The agent element runs again, but Camunda shows **one** agent instance with **two** element instances. The status goes
`Idle` to `Thinking`, and the loop iterations continue at 4 and 5. The agent reuses its instance by looking it
up by process instance and element id.

**D5 `reentry-new-context`.** The same loop, but the agent starts a **fresh conversation** on the second pass, like an agent
whose context was reset. Run it and complete the review task the same way:

```shell
python start_instance.py reentry-new-context
python complete_review.py <processInstanceKey> --var rerun=true
```

This time there are **two** agent instances for the one task of this process instance. In Operate, select the
**Run external agent** task: the **Agent Instance** field at the top of the Details tab is a **drop-down** that lists
both instances (with their status). Pick one to see its own usage and conversation history.

![D5: the Agent Instance drop-down lists two agent instances](images/08-two-agent-instances.jpg)

*D5: one task, two agent instances in the drop-down. Each has its own usage and history, and loop iterations start again
at 1. Both end `Completed`.*

Choose per agent: reuse the instance to continue a conversation (D4), or create a new one to start over (D5).
(Replace `<processInstanceKey>` with the real number, without the angle brackets. Run `python complete_review.py`
without arguments to list it.)

## 8. Optional: a real LLM agent (LangGraph + Ollama)

Here nothing is scripted. A [LangGraph](https://www.langchain.com/langgraph) graph calls a free local model through
[Ollama](https://ollama.com). The model decides which tool to call, and the tokens, timings and answer are real.
It uses its own process (`agentic-monitoring-lab-langgraph`) and job type, so it does not compete with the simulator.

**1. Install Ollama** (macOS shown, other systems: <https://ollama.com/download>):

```shell
brew install ollama
```

**2. Start the Ollama server** (leave it running in its own terminal, or use the Ollama app):

```shell
ollama serve
```

**3. Download the model.** About 2 GB of disk. Only `llama3.2:3b` was tested; another Ollama model that supports tool
calling should work (`OLLAMA_MODEL`).

```shell
ollama pull llama3.2:3b
```

**4. Install the extra Python packages** (in the activated virtual environment, from `agents/`):

```shell
pip install -r requirements-langgraph.txt
```

**5. Start the agent** (own terminal, leave it open):

```shell
python langgraph_agent.py
```

**6. Run it:**

```shell
python start_instance.py llm-happy --process agentic-monitoring-lab-langgraph
```

Open the instance in Operate and select **Run LangGraph agent**. Compare with the simulator:

| Look at | What you see |
|---|---|
| Model & Agent definition | Provider `ollama`, model `llama3.2:3b` |
| Conversation history | The model's own tool choice and arguments, the tool results, and a generated answer |
| Usage | Real token counts and real durations (in one test: 2 model calls, 868 tokens, 568 ms and 1,731 ms) |

![The real LangGraph agent in Operate](images/07-langgraph-agent.jpg)

*Model & Agent definition shows provider `ollama` and model `llama3.2:3b`; usage is "2 model calls, 868 tokens".*

Answers and tool choices **differ from run to run**, that is what a real model does. Ask your own question with
`--var task="..."`.

More scenarios for the real agent:

| Command | What to see |
|---|---|
| `python start_instance.py llm-happy --process agentic-monitoring-lab-langgraph --var reviewRequired=true` | The agent reports `Idle` and waits at the review task. |
| `python start_instance.py llm-limit --process agentic-monitoring-lab-langgraph` | The agent allows itself only 1 model call, reaches its own limit and throws the BPMN error: **Agent error handled**. (Depends on the model asking for a tool on its first call.) |
| `python start_instance.py llm-ollama-down --process agentic-monitoring-lab-langgraph` | The job fails 3 times, then an incident: "Cannot reach Ollama (ConnectError). Is `ollama serve` running and is the model pulled?". |

Settings: `OLLAMA_MODEL` (default `llama3.2:3b`), `OLLAMA_URL` (default `http://localhost:11434`), `OLLAMA_NUM_CTX` (default `4096`).
The context size matters for memory: Ollama's own default of 32k used **6.0 GB** for this model, **4,096 uses 2.6 GB**.

## 9. What to remember when you build your own agent

| | |
|---|---|
| **Mark the element** | Add `<zeebe:agentDefinition agentType="external" />` next to `<zeebe:taskDefinition type="..." />` on the service task, in the BPMN XML, and redeploy. Without it: HTTP 400 on create, invisible agent. |
| **Activate with a lease** | `withLease: true`, and send `jobLeaseToken` on every call. Complete/fail/error without the right token are rejected. |
| **Create the instance first** | Before the first model call, with a `CONFIGURATION` history item holding model, provider, system prompt and limits. Expect `409` on a retried job and look the instance up instead. The search is *eventually consistent*: retry it for a moment. |
| **Report states yourself** | `TOOL_DISCOVERY`, `THINKING`, `TOOL_CALLING`, `IDLE`. Camunda sets `INITIALIZING` and `COMPLETED`. **Report `IDLE` before completing the job** if a human takes over. |
| **Report usage yourself** | `inputTokens`, `outputTokens`, `durationMs` on each assistant item. Camunda only adds up what you send. Use the LLM provider's own numbers for real costs. |
| **Reasoning** | Shown as "Thinking" only if sent as an `OBJECT` content block `{"camunda.agenticai.content.type": "reasoning", "text": "..."}`. |
| **Enforce your own limits** | Camunda displays limits for an external agent but never enforces them. |
| **Reporting must not break the process** | If Camunda refuses to track the agent, log it and keep working (the simulator does this). |
| **Failures** | A failed or cancelled agent keeps its last state in Operate. Rely on incidents and the process state. |
| **Discarded work still counts** | Items from a superseded attempt are `DISCARDED` and hidden in Operate, but their tokens and calls are still in the usage. |
