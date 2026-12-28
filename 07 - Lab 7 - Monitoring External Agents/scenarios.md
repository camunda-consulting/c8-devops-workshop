# Lab 7 - Scenario Coverage Matrix

Goal: every state, outcome and edge case that Operate (8.10) can show for an external agent
can be triggered on demand and checked.

The agent picks its behaviour from the process variable `scenario`.
The "Observed in Operate" column is **empty on purpose**: it is filled in only after the
scenario has been run against a real Camunda 8.10 (c8run). Nothing is documented that was not observed.

Agents:
- `simulator` = plain Python, scripted and deterministic (no LLM needed)
- `langgraph` = LangGraph + Ollama (optional, real LLM)

Agent instance states
- Reported by the agent: `TOOL_DISCOVERY`, `THINKING`, `TOOL_CALLING`, `IDLE`
- Set by Camunda itself: `INITIALIZING`, `COMPLETED`
- Also in the API enum: `UNKNOWN`

## A. Normal agent loop and states

| ID | Scenario | Agent | What it does | Expected in Operate | Observed in Operate |
|----|----------|-------|--------------|---------------------|---------------------|
| A1 | `happy-path` | simulator | 3 loop iterations, 2 tools, final answer | States walk through INITIALIZING, TOOL_DISCOVERY, THINKING, TOOL_CALLING, THINKING, COMPLETED. Usage and history populated | Final view confirmed in Operate (8.10.9): status Completed, final assistant message, usage "3 model calls, 2,545 tokens", sections for conversation history, system prompt, tools, model. API shows 3 model calls, 2 tool calls, history items COMMITTED. Intermediate states (THINKING/TOOL_CALLING) not yet captured live in the UI. |
| A2 | `idle-wait` | simulator | Agent finishes, process waits on a user task | State IDLE while process moves away from the agent element | Operate shows `Status: Idle` while the process waits at "Review agent result". **The agent must report IDLE itself before completing the job.** Without it, Camunda leaves the agent at THINKING (verified by probe). |
| A3 | `reasoning` | simulator | History includes readable reasoning | "Thinking" entry in conversation history | "Thinking" entry shown before each assistant message. Needs an `OBJECT` content block `{"camunda.agenticai.content.type": "reasoning", "text": "..."}`. A nested `metadata` marker shows as raw JSON; a marker inside a `TEXT` block is rejected (HTTP 400). |
| A4 | `tools-mixed` | simulator | One tool with `elementId` (BPMN), one with `null` | Linked vs unlinked tools on the diagram | |
| A5 | `llm-happy` | langgraph | Real Ollama model, real tool loop | Same visibility as A1 with real tokens | |

## B. Job outcomes (what happens to the process)

| ID | Scenario | Agent | What it does | Expected in Operate | Observed in Operate |
|----|----------|-------|--------------|---------------------|---------------------|
| B1 | `fail-retry` | simulator | Fails job, retries left | Job retried, history of failed attempt handled | Process completed. Two attempts (2 leases). Attempt 1's 4 history items are `DISCARDED`, attempt 2's items are `COMMITTED` (via history search with `commitStatus` filter; the default search returns only COMMITTED). Usage counts include the discarded attempt (4 model calls, not 3). The instance-creating configuration item stays COMMITTED. Not yet checked visually in Operate. |
| B2 | `fail-incident` | simulator | Fails job with retries = 0 | Incident on the agent element, error message visible | Incident `JOB_NO_RETRIES` with our message; Operate header "1 incident", Incidents tab 1, retries left 0. The agent is shown as **Thinking** (diagram badge "Thinking...") with "The agent has not produced a message yet": it stays at its last reported state, and its history items stay `PENDING` (only the creating config item is COMMITTED). |
| B3 | `bpmn-error` | simulator | Throws BPMN error | Boundary error event path taken | Process ends on "Agent error handled", no incident. Agent instance becomes COMPLETED (process ended). The attempt's 4 history items are `DISCARDED` because the job did not complete successfully. Verified via API; not yet checked visually in Operate. |
| B4 | `job-timeout` | simulator | Stops working, lease expires | Job re-activated by another attempt, earlier items DISCARDED | Attempt 1 shortens its job timeout (`PATCH /v2/jobs/{key}`, here 15 s) and goes silent. Camunda re-activates the job with a **new lease**; attempt 2 gets 409 on create, resumes the same agent instance and finishes. Attempt 1's 4 items are `DISCARDED`, its late appended item too, attempt 2's items `COMMITTED`. **When attempt 1 wakes up while attempt 2 still holds the job:** completing the job is rejected with `409 INVALID_STATE` ("the supplied lease token does not match. The job may have been re-activated by another worker."), but **its status update and its history append are both accepted (HTTP 200)**: the history item is stored as `DISCARDED`, the status update is not fenced. If it wakes up after the process already finished, everything is rejected with `404 NOT_FOUND`. **In Operate** only the committed conversation is shown (3 iterations, the late message is not visible), but usage still counts the discarded calls: "5 model calls, 3,035 tokens" next to 3 visible assistant messages. Tested with `STEP_DELAY=1 TIMEOUT_DEMO_SECONDS=15 STALE_WAKE_SECONDS=21`; the new defaults (20 s / 30 s with a 2 s step delay) follow the same logic but were not run. |
| B5 | `retry-409` | simulator | Retried job tries to create instance again | 409 handled, continues on the existing agent instance | Covered by B1: the retry's create call gets 409, a search by `elementInstanceKeys` finds the existing instance, and reporting continues on it. |
| B6 | `cancel` | simulator | Process instance cancelled mid-loop | Agent instance reaches COMPLETED (terminated process) | Cancelled with `POST /v2/process-instances/{key}/cancellation` after about 25 s. Process instance state `TERMINATED`, element `TERMINATED`, agent instance set to `COMPLETED` by Camunda. The agent's next report is rejected with `404 NOT_FOUND` ("no such agent instance was found") and it stops quietly. Of the 7 reported history items only the creating configuration item is `COMMITTED`, the other 6 are `DISCARDED`. **In Operate:** cancelled icon on the process, agent panel "Status: Completed", "The agent has not produced a message yet.", yet usage still shows "2 model calls, 1,200 tokens": a cancelled agent looks completed and empty. |

## C. Off-rail behaviour (what an operator should be able to spot)

| ID | Scenario | Agent | What it does | Expected in Operate | Observed in Operate |
|----|----------|-------|--------------|---------------------|---------------------|
| C1 | `loop-same-tool` | simulator | Calls the same tool with the same input repeatedly | Tool call count climbs, identical calls in history | Agent instance: 7 model calls, 6 tool calls, the same `search_docs` call with identical input repeated 6 times, input tokens rising (420 to 1,500). Then it gives up and completes normally. Verified via API; not yet viewed in the Operate UI. |
| C2 | `stuck-thinking` | simulator | Sets THINKING and never moves on | State unchanged for a long time | Verified live in Operate: diagram badge "Thinking...", `Status: Thinking`, model calls stuck at 1, "Execution Duration" counting up (50 seconds and running). **Operate shows no "stuck" warning:** the operator has to notice that nothing changes. Control the duration with `STUCK_SECONDS` (default 120). |
| C3 | `near-limit` | simulator | Model calls approach `maxModelCalls` | Usage shown against limit | Operate (Usage section, expanded): model calls "4 of 5 limit", tokens "4,770 of 5,200 limit" (input 4,500, output 270), tools called "3 of 4 limit", each with a meter. The Usage section is collapsed by default. Camunda does not enforce the limits for an external agent, it only displays them. |
| C4 | `token-growth` | simulator | Context grows each iteration | Token count rising per iteration | Input tokens per model call: 400, 900, 1,600, 2,500, 3,600, 4,800 (14,140 tokens total, 6 model calls, 5 tool calls). Verified via API (per-call metrics); not yet viewed in the Operate UI. |
| C5 | `slow-model` | simulator | One model call with a very high `durationMs` | Outlier model call duration in history | In the Operate conversation history each assistant entry shows its duration: **95.00s** for iteration 2 against 400ms for the others. Nothing is really slow, the agent just reports the number. |

## D. Edge cases

| ID | Scenario | Agent | What it does | Expected in Operate | Observed in Operate |
|----|----------|-------|--------------|---------------------|---------------------|
| D1 | `parallel-instances` | simulator | Several process instances at once | Separate agent instance per element instance | Five instances started at once with `start_instance.py happy-path --count 5` gave 5 distinct agent instances, each with its own element instance, all created before the first one completed (true overlap), each 3 model calls. Command: `python start_instance.py happy-path --count 5`. Verified via API. |
| D2 | `no-reporting` | simulator | Runs but never calls the Agent Instance API | Process works, no agent data shown | Process completed normally, 0 agent instances. In Operate the agent element's Details tab shows only the generic "Element Instance" data (key, duration, retries, job type, worker): **no Agent Instance section**. The marker alone is not enough, the agent has to report. |
| D3 | `no-marker` | simulator | Element without `zeebe:agentDefinition` | Agent invisible even though it reports | Uses process `agentic-monitoring-lab-no-marker` (identical model, no `zeebe:agentDefinition`; 0 agent definitions after deploy). Camunda **rejects the create call with HTTP 400 `INVALID_ARGUMENT`**: "element 'external-agent' has no agent definition. Mark the element with 'zeebe:agentDefinition' at deploy time." The simulator warns, switches reporting off and the job completes, so the process works. In Operate: no Agent Instance section (same as D2). Note: the gear icon on the task is the normal service-task icon and appears with or without the marker. |
| D4 | `reentry` | simulator | Same agent element activated twice | Agent instance reused (IDLE then THINKING) | First pass ends `IDLE` at the user task. Completing the task with `rerun=true` activates the agent element again (new element instance, new job). The agent finds its instance by `processInstanceKey` + `elementId`, and Camunda shows **one** agent instance with **two** element instance keys, status THINKING again, and loop iterations continuing at 4 and 5 (history grouped under the second element instance). Final: 5 model calls, 3 tool calls, COMPLETED. Verified via API. If the agent called "create" again instead of reusing, it would get a second agent instance. |
| D5 | `reentry-new-context` | simulator | Same agent element activated twice, but the agent starts a **new** conversation (like a built-in agent whose context was reset) | Two agent instances for one element of one process instance | First pass ends `IDLE` at the user task. After `rerun=true` the second activation calls create again: new element instance, so **no 409**, and Camunda registers a **second agent instance**. Verified via API: 2 agent instances for the one process instance, each with its own element instance key, each with its own history (8 items, iterations 1 to 3, 3 assistant messages), both `COMPLETED` once the process ended. **In Operate** the Agent Instance field in the task's Details tab is a drop-down listing both instances ("…188 - Completed", "…238 - Completed"); picking one shows its own usage and history (screenshot `images/08-two-agent-instances.jpg`). Not observed: how the first instance looks while the review task is open (the agent had reported `IDLE`, as in A2). |

## E. Real LLM agent (LangGraph + Ollama, `agents/langgraph_agent.py`)

Process `agentic-monitoring-lab-langgraph` (same model as the main one, job type `lab7-langgraph-agent`, task "Run LangGraph agent").
Nothing is scripted: the model chooses tools, tokens and durations are the real ones, the answer is generated.

| ID | Scenario | What it does | Observed |
|----|----------|--------------|----------|
| E1 | `llm-happy` | Real model, real tools (`search_docs`, `list_topics`) over a built-in knowledge base | Model `llama3.2:3b` chose `search_docs` itself with sensible arguments. 2 model calls (284 in / 28 out in 568 ms, then 421 in / 135 out in 1,731 ms), 1 tool call, answer generated from the tool result. Operate shows provider `ollama`, model `llama3.2:3b`, usage "2 model calls, 868 tokens", the generated answer, job type `lab7-langgraph-agent`. |
| E2 | `llm-happy` + `reviewRequired=true` | Same, then reports IDLE and waits for a human | Process waits at "Review agent result", agent `IDLE`. |
| E3 | `llm-limit` | Agent allows itself only 1 model call; the model wants a tool, so it hits its own limit and throws BPMN error `AGENT_ERROR` | Process ends on "Agent error handled", limits shown as 1, usage 1 of 1 model calls. (Relies on the model asking for a tool on its first call, which it did.) |
| E4 | `llm-ollama-down` | Points the model at an unreachable URL | Job fails 3 times, then incident `JOB_NO_RETRIES`: "Cannot reach Ollama (ConnectError). Is `ollama serve` running and is the model pulled?". Retries resume the same agent instance (409 then search). |

Measured on this machine (Apple M4 Pro, 48 GB): Ollama 0.40.16 install 64 MB (+ mlx-c 1.1 MB), model `llama3.2:3b` 1.9 GB on disk; memory while loaded **2.6 GB with `num_ctx=4096`**, but **6.0 GB with Ollama's default 32k context**, so the agent sets `num_ctx` to 4096. Python packages (langgraph, langchain-ollama and dependencies) 62 MB in the venv. A 3B tool-calling model answered in about 2 s per call.

**Bug found by this agent:** a very fast retry (the `llm-ollama-down` job fails and is re-activated within milliseconds) got 409 on create, but the search for the existing agent instance returned nothing yet because the search is **eventually consistent**. `reporting.py` now retries that search for up to 10 s. Without it the incident showed a misleading error instead of the real cause.

## Open questions to verify during the lab build

- ~~Does c8run 8.10 require authentication for the `/v2` REST API?~~ **Answered (c8run 8.10.9, 2026-11-17):** no. `/v2` is open on `localhost:8080` without credentials, and `POST /v2/agent-instances/search` returns 200. Operate login is `demo` / `demo`.
- ~~Exactly when does an external agent reach IDLE?~~ **Answered:** only when the agent reports `IDLE` itself (while its job is still active). Camunda does not set it for external agents.
- ~~How are DISCARDED history items shown?~~ **Partly answered:** via the history search API with `commitStatus: DISCARDED`. How the Operate UI displays them is still to be checked.
- ~~What does the process do when the agent never reports (D2)?~~ **Answered:** it runs normally, there is just no agent data in Operate (see D2).

## Still to do

- All scenarios in the matrix are now implemented and observed (some only via API, as noted per row). The LangGraph + Ollama agent (section E) and the customer `Instructions.md` are done. Remaining: the author's private notes.
- **Accidental finding, seen twice:** stopping the worker while it has a job request in flight can strand a job. Camunda activated a job into the dead request, and it stayed reserved (state CREATED, no worker shown, direct activation returned nothing) until its deadline. Shortening it with `PATCH /v2/jobs/{key}` and `{"changeset":{"timeout":1000}}` released it immediately. Tell customers to stop the worker with Ctrl+C when no instance is waiting, and to expect a delay of up to the job timeout otherwise.
