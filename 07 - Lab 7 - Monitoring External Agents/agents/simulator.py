"""
simulator.py - scripted external agent (no LLM needed).

It is a normal Camunda job worker for the job type `lab7-external-agent`. For every job it:
  1. reads the process variable `scenario` to decide how to behave,
  2. registers itself in Operate (create agent instance),
  3. walks through a scripted agent loop, reporting state + history at each step,
  4. completes, fails, or throws an error on the job - always with the job's lease token.

Every job runs in its own thread, so a slow or "stuck" scenario does not block the others.

Scenarios (set the process variable `scenario`; default is happy-path):
  happy-path       A1  3 loop iterations, 2 tools, final answer
  idle-wait        A2  like happy-path, then reports IDLE and asks for a human review
  reasoning        A3  like happy-path, with readable reasoning ("Thinking") per model call
  fail-retry       B1  fails the first attempt (retries left), succeeds on the second
  fail-incident    B2  fails with 0 retries left -> incident
  job-timeout      B4  attempt 1 goes silent, its timeout expires, attempt 2 takes over
  bpmn-error       B3  throws BPMN error AGENT_ERROR -> boundary event
  cancel           B6  long run, cancel the process instance in Operate while it runs
  loop-same-tool   C1  calls the same tool with the same input 6 times
  stuck-thinking   C2  reports THINKING and then does nothing for STUCK_SECONDS
  near-limit       C3  ends close to its configured model-call / tool-call / token limits
  token-growth     C4  token use grows with every loop iteration
  slow-model       C5  one model call reports a very long duration
  no-reporting     D2  does its work but never reports to the Agent Instance API
  reentry          D4  process loops back to the agent: the agent instance is reused
  reentry-new-context  D5  process loops back to the agent: it starts a NEW agent instance instead

(D1 "parallel instances" needs no special scenario: start several instances with start_instance.py.
 D3 "no marker" uses a second process without zeebe:agentDefinition, see ../process/.)

Run:  python simulator.py
"""

import os
import time
import traceback
from concurrent.futures import ThreadPoolExecutor

import httpx

import reporting as r

JOB_TYPE = "lab7-external-agent"
WORKER_NAME = "lab7-simulator"
STEP_DELAY = float(os.environ.get("STEP_DELAY", "2"))        # seconds per step, so states are visible in Operate
STUCK_SECONDS = float(os.environ.get("STUCK_SECONDS", "120"))  # how long `stuck-thinking` stays stuck
MAX_PARALLEL_JOBS = int(os.environ.get("MAX_PARALLEL_JOBS", "8"))
TIMEOUT_DEMO_SECONDS = float(os.environ.get("TIMEOUT_DEMO_SECONDS", "20"))  # job-timeout: attempt 1 may hold the job this long
STALE_WAKE_SECONDS = float(os.environ.get("STALE_WAKE_SECONDS", "30"))      # job-timeout: attempt 1 wakes up after this long
# (must be a bit LONGER than TIMEOUT_DEMO_SECONDS but SHORTER than TIMEOUT + the length of attempt 2,
#  so attempt 1 wakes up while attempt 2 still holds the job: then the lease is really "stale")
FIRST_ATTEMPT_RETRIES = 3                                    # must match retries="3" in the BPMN

MODEL = "simulator-1"
PROVIDER = "lab7-simulator"
SYSTEM_PROMPT = "You are a simulated research assistant. Use the tools, then answer."
LIMITS = {"maxModelCalls": 10, "maxToolCalls": 10, "maxTokens": 50_000}

TOOLS = [
    {"name": "search_docs", "description": "Search the documentation for a topic.", "elementId": None},
    {"name": "summarize", "description": "Summarize search hits into bullet points.", "elementId": None},
]

TASK = "Summarize what Camunda 8.10 offers for monitoring external agents."
FINAL_TEXT = ("Camunda 8.10 shows an external agent's state, usage and conversation history "
              "in Operate when it reports through the Agent Instance API.")


def pause():
    time.sleep(STEP_DELAY)


# ----------------------------------------------------------------------------------
# Scripted conversations. Tokens are made-up numbers: Camunda only adds up what we report.
# A step is one loop iteration: the model picks a tool, the tool runs, the result comes back.
# ----------------------------------------------------------------------------------

def make_steps(tokens, *, same_tool=False, slow_iteration=None):
    """Build one step per entry in `tokens` (a list of (input_tokens, output_tokens)).

    same_tool=True        -> every step calls search_docs with identical input (an agent going in circles)
    slow_iteration=N      -> the model call of iteration N reports a 95 s duration
    """
    steps = []
    for number, (tokens_in, tokens_out) in enumerate(tokens, start=1):
        if same_tool or number == 1:
            call = {"toolName": "search_docs", "arguments": {"topic": "external agent monitoring"}}
            result = {"hits": 3}
        else:
            call = {"toolName": "summarize", "arguments": {"hits": 3}}
            result = {"summary": "Agent Instance API reports state, usage and history to Operate."}
        call = {"toolCallId": f"call_{number}", **call}
        steps.append({
            "text": ("I still need more information. Searching the docs again." if same_tool and number > 1
                     else f"Step {number}: calling {call['toolName']}."),
            "reasoning": (f"Iteration {number}: I am not convinced the last result answers the question, "
                          f"so I will call {call['toolName']} again." if same_tool and number > 1
                          else f"Iteration {number}: the next useful action is {call['toolName']}."),
            "tool_call": call,
            "tool_result": result,
            "tokens": (tokens_in, tokens_out),
            "duration_ms": 95_000 if slow_iteration == number else None,
        })
    return steps


DEFAULT_STEPS = make_steps([(420, 55), (810, 70)])
DEFAULT_FINAL = {"text": FINAL_TEXT, "reasoning": "I have the summary, so no more tools are needed. "
                                                  "Writing the final answer.", "tokens": (1100, 90)}


class AgentRun:
    """One attempt at one job. Holds the job key, element key and LEASE, and reports to Camunda."""

    def __init__(self, job):
        self.job = job
        self.job_key = job["jobKey"]
        self.element_key = job["elementInstanceKey"]
        self.lease = job["jobLeaseToken"]               # identifies THIS attempt
        self.run_id = r.run_id_for(self.job_key, self.lease)
        self.agent_key = None
        self.reporting = True                           # False if Camunda refuses to track this agent
        self.delay_factor = 1                           # >1 makes this run slower (see the cancel scenario)

    def pause(self):
        time.sleep(STEP_DELAY * self.delay_factor)

    def log(self, message):
        print(f"[job {self.job_key}] {message}", flush=True)

    # -- reporting -------------------------------------------------------------
    def start(self, limits=None):
        """Register (or, on a retry, resume) the agent instance.
        Returns True if created, False if resumed after a 409 (a retry), None if reporting is off.

        If Camunda refuses (for example HTTP 400 because the BPMN element has no
        zeebe:agentDefinition marker), reporting must not break the business process: we warn
        loudly, switch reporting off and let the agent keep working."""
        try:
            self.agent_key, created = r.create_or_resume_agent_instance(
                self.element_key, self.job_key, self.lease,
                model=MODEL, provider=PROVIDER, system_prompt=SYSTEM_PROMPT, limits=limits or LIMITS)
            self.log(f"agent instance {'created' if created else 'RESUMED after 409 (retry)'}: {self.agent_key}")
        except httpx.HTTPStatusError as error:
            self.reporting = False
            self.log(f"WARNING: Camunda refused the agent instance, reporting is OFF for this job. {error}")
            self.pause()
            return None
        self.pause()
        return created

    def update(self, status=None, history=None):
        if not self.reporting:
            return
        r.update_agent_instance(self.agent_key, self.element_key, self.job_key, self.lease,
                                status=status, history=history)
        self.log(f"reported status={status} history_items={len(history or [])}")

    # -- building blocks of an agent loop --------------------------------------
    def discover_tools(self):
        self.update(status="TOOL_DISCOVERY", history=[r.tools_item(self.run_id, TOOLS)])
        self.pause()

    def iteration(self, number, step, with_reasoning=False, user_text=None):
        """One loop iteration: think -> model picks a tool -> tool runs -> result back.
        The first iteration starts with the user's task; later ones only if `user_text` is given."""
        tokens_in, tokens_out = step["tokens"]
        self.update(status="THINKING")                  # the model is deciding what to do
        self.pause()
        history = []
        if user_text is None and number == 1:
            user_text = TASK
        if user_text:
            history.append(r.user_item(self.run_id, number, user_text))
        history.append(r.assistant_item(
            self.run_id, number, step["text"], input_tokens=tokens_in, output_tokens=tokens_out,
            duration_ms=step.get("duration_ms") or int(STEP_DELAY * 1000), tool_calls=[step["tool_call"]],
            reasoning=step["reasoning"] if with_reasoning else None))
        self.update(status="TOOL_CALLING", history=history)   # model chose a tool
        self.pause()
        self.update(status="THINKING", history=[
            r.tool_result_item(self.run_id, number, step["tool_call"], step["tool_result"])])

    def final_answer(self, number, final, with_reasoning=False):
        """Last model call: answers without a tool call, which ends the loop."""
        self.pause()
        self.update(status="THINKING", history=[r.assistant_item(
            self.run_id, number, final["text"], input_tokens=final["tokens"][0],
            output_tokens=final["tokens"][1], duration_ms=int(STEP_DELAY * 1000),
            reasoning=final["reasoning"] if with_reasoning else None)])
        return final["text"]

    def loop(self, steps, final, *, limits=None, with_reasoning=False, start=True):
        """The whole agent: register, discover tools, run every step, produce the answer.
        Pass start=False if start() was already called by the scenario."""
        if start:
            self.start(limits)
        self.discover_tools()
        for number, step in enumerate(steps, start=1):
            self.iteration(number, step, with_reasoning)
        return self.final_answer(len(steps) + 1, final, with_reasoning)

    def complete(self, variables):
        r.complete_job(self.job_key, self.lease, variables)
        self.log("job completed")


# ----------------------------------------------------------------------------------
# Scenarios
# ----------------------------------------------------------------------------------

def happy_path(run, with_reasoning=False):
    """A1. Expected Operate states: INITIALIZING (Camunda) -> TOOL_DISCOVERY -> THINKING ->
    TOOL_CALLING -> THINKING -> TOOL_CALLING -> THINKING -> COMPLETED (Camunda)."""
    answer = run.loop(DEFAULT_STEPS, DEFAULT_FINAL, with_reasoning=with_reasoning)
    run.complete({"response": answer})


def reasoning(run):
    """A3. Same as happy-path, but every model call carries readable reasoning ("Thinking")."""
    happy_path(run, with_reasoning=True)


def idle_wait(run):
    """A2. The agent finishes and asks for a human review. The process then waits at the user task,
    so the agent is no longer working. Camunda does NOT set IDLE for an external agent: we must
    report it ourselves BEFORE completing the job (the job's lease is not valid afterwards)."""
    answer = run.loop(DEFAULT_STEPS, DEFAULT_FINAL)
    pause()
    run.update(status="IDLE")
    run.complete({"response": answer, "reviewRequired": True})


def fail_retry(run):
    """B1. First attempt fails after some work (retries left -> Camunda retries the job).
    Second attempt gets a NEW lease, hits 409 on create, resumes the same agent instance and
    finishes. Expected: attempt 1's history items DISCARDED, attempt 2's COMMITTED."""
    first_attempt = run.job["retries"] >= FIRST_ATTEMPT_RETRIES
    if not first_attempt:
        answer = run.loop(DEFAULT_STEPS, DEFAULT_FINAL)
        run.complete({"response": answer})
        return
    run.start()
    run.discover_tools()
    run.iteration(1, DEFAULT_STEPS[0])
    run.log("simulating a transient failure on the first attempt")
    r.fail_job(run.job_key, run.lease, "Simulated transient failure (attempt 1)",
               retries=run.job["retries"] - 1)


def fail_incident(run):
    """B2. The agent does some work, then fails with no retries left -> incident in Operate."""
    run.start()
    run.discover_tools()
    run.iteration(1, DEFAULT_STEPS[0])
    run.log("failing with retries=0 -> incident")
    r.fail_job(run.job_key, run.lease, "Simulated unrecoverable agent failure", retries=0)


def bpmn_error(run):
    """B3. The agent does some work, then throws BPMN error AGENT_ERROR. The boundary event on
    the agent task catches it, so the process ends on 'Agent error handled' (no incident)."""
    run.start()
    run.discover_tools()
    run.iteration(1, DEFAULT_STEPS[0])
    run.log("throwing BPMN error AGENT_ERROR")
    r.throw_error(run.job_key, run.lease, "AGENT_ERROR", "Simulated business error in the agent",
                  {"agentError": "Source system rejected the request"})


def loop_same_tool(run):
    """C1. The agent calls the same tool with identical input six times. Tool-call count climbs
    and the conversation history shows identical calls, but it never converges until it gives up."""
    steps = make_steps([(420, 55), (600, 55), (780, 55), (960, 55), (1140, 55), (1320, 55)], same_tool=True)
    final = {"text": "I could not find a better answer than the first search. Giving up.",
             "reasoning": "Searching again does not help. I will answer with what I have.",
             "tokens": (1500, 60)}
    answer = run.loop(steps, final)
    run.complete({"response": answer})


def stuck_thinking(run):
    """C2. The agent reports THINKING and then does nothing for STUCK_SECONDS. In Operate the state
    never changes and no usage grows. (It finishes afterwards so the demo cleans itself up.)"""
    run.start()
    run.discover_tools()
    run.iteration(1, DEFAULT_STEPS[0])
    run.update(status="THINKING")
    run.log(f"stuck: reporting nothing for {STUCK_SECONDS:.0f} s")
    waited = 0.0
    while waited < STUCK_SECONDS:
        time.sleep(min(15, STUCK_SECONDS - waited))
        waited += 15
        run.log(f"still stuck ({min(waited, STUCK_SECONDS):.0f}/{STUCK_SECONDS:.0f} s)")
    answer = run.final_answer(2, DEFAULT_FINAL)
    run.complete({"response": answer})


def near_limit(run):
    """C3. The agent configures small limits and ends close to all of them:
    4 of 5 model calls, 3 of 4 tool calls, about 4,800 of 5,200 tokens."""
    limits = {"maxModelCalls": 5, "maxToolCalls": 4, "maxTokens": 5_200}
    steps = make_steps([(700, 50), (1000, 60), (1300, 70)])
    final = {"text": FINAL_TEXT, "reasoning": "Out of budget soon, answering now.", "tokens": (1500, 90)}
    answer = run.loop(steps, final, limits=limits)
    run.complete({"response": answer})


def token_growth(run):
    """C4. Every loop iteration sends the whole conversation again, so input tokens climb."""
    steps = make_steps([(400, 50), (900, 50), (1600, 50), (2500, 50), (3600, 50)])
    final = {"text": FINAL_TEXT, "reasoning": "Enough context collected.", "tokens": (4800, 90)}
    answer = run.loop(steps, final)
    run.complete({"response": answer})


def slow_model(run):
    """C5. Iteration 2's model call reports a duration of 95 seconds (the others about a second).
    Nothing is really slow: we report the number, and Operate shows it in the history."""
    steps = make_steps([(420, 55), (810, 70), (1200, 60)], slow_iteration=2)
    answer = run.loop(steps, DEFAULT_FINAL)
    run.complete({"response": answer})


def no_reporting(run):
    """D2. The agent does its work but never calls the Agent Instance API. The process runs fine,
    but there is nothing for Operate to show: Camunda can only surface what the agent reports."""
    run.log("working silently, no Agent Instance API calls")
    pause()
    pause()
    run.complete({"response": "Done, but nobody can see how."})


def reentry(run):
    """D4. The process loops back to the agent (the user task is completed with rerun=true).
    First activation: like idle-wait. Second activation: a NEW element instance, so a NEW job,
    but the agent REUSES its existing agent instance and continues the conversation, numbering
    its loop iterations from where it stopped. Expected states: ... IDLE -> THINKING -> ..."""
    existing = r.find_agent_instance(run.job["processInstanceKey"], run.job["elementId"])
    if existing is None:
        idle_wait(run)                                   # first pass, ends IDLE at the user task
        return
    run.agent_key = existing["agentInstanceKey"]
    base = r.last_loop_iteration(run.agent_key)
    run.log(f"re-entry: reusing agent instance {run.agent_key}, continuing after iteration {base}")
    follow_up = {"text": "The reviewer wants more detail. Searching once more.",
                 "reasoning": "The first answer was too short. One more search should give detail.",
                 "tool_call": {"toolCallId": "call_followup", "toolName": "search_docs",
                               "arguments": {"topic": "agent usage metrics"}},
                 "tool_result": {"hits": 2}, "tokens": (1400, 60)}
    run.iteration(base + 1, follow_up, with_reasoning=True,
                  user_text="Please add more detail about the usage metrics.")
    answer = run.final_answer(base + 2, {"text": FINAL_TEXT + " Usage metrics include tokens, model calls and tool calls.",
                                         "reasoning": "Enough detail now.", "tokens": (1800, 110)})
    run.complete({"response": answer, "reviewRequired": False})


def reentry_new_context(run):
    """D5. Same loop as D4, but on the second activation the agent does NOT continue the old
    conversation: it starts a fresh one (like an agent whose context was reset). It calls "create"
    again. The second activation is a new element instance, so there is no 409 and Camunda
    registers a SECOND agent instance for the same BPMN element of the same process instance.
    Expected: two agent instances, each with its own history and usage, iterations restart at 1."""
    existing = r.find_agent_instance(run.job["processInstanceKey"], run.job["elementId"])
    if existing is None:
        idle_wait(run)                                   # first pass, ends IDLE at the user task
        return
    run.log(f"re-entry with a NEW context: leaving agent instance {existing['agentInstanceKey']} "
            f"as it is and creating another one")
    answer = run.loop(DEFAULT_STEPS, DEFAULT_FINAL)      # loop() calls start() = create
    run.complete({"response": answer, "reviewRequired": False})


def job_timeout(run):
    """B4. Attempt 1 works for a while, shortens its own job timeout, then goes silent (a hung
    worker). Camunda hands the job to attempt 2 with a NEW lease. Attempt 2 resumes the same agent
    instance (409 on create) and finishes. When attempt 1 finally wakes up, its lease is stale:
    Camunda rejects its reports and its completion. Expected: attempt 1's history DISCARDED,
    attempt 2's COMMITTED."""
    created = run.start()
    if created is False:
        run.log("SECOND ATTEMPT: the first one went silent and its timeout expired. Doing the work again.")
        answer = run.loop(DEFAULT_STEPS, DEFAULT_FINAL, start=False)
        run.complete({"response": answer})
        return
    run.discover_tools()
    run.iteration(1, DEFAULT_STEPS[0])
    r.set_job_timeout(run.job_key, run.lease, int(TIMEOUT_DEMO_SECONDS * 1000))
    run.log(f"FIRST ATTEMPT: going silent. Job timeout is now {TIMEOUT_DEMO_SECONDS:.0f} s, "
            f"waking up after {STALE_WAKE_SECONDS:.0f} s.")
    time.sleep(STALE_WAKE_SECONDS)
    run.log("FIRST ATTEMPT woke up. Its lease is stale. Trying to report and complete anyway...")
    for label, action in (
        ("report status THINKING", lambda: run.update(status="THINKING")),
        ("append a history item", lambda: run.update(history=[r.assistant_item(
            run.run_id, 9, "Late message from the stale first attempt.",
            input_tokens=10, output_tokens=5, duration_ms=1)])),
        ("complete the job", lambda: run.complete({"response": "late answer from the first attempt"})),
    ):
        try:
            action()
            run.log(f"stale attempt: '{label}' was ACCEPTED (unexpected)")
        except httpx.HTTPStatusError as error:
            run.log(f"stale attempt: '{label}' REJECTED as expected: {error}")


def cancel(run):
    """B6. A long agent run (8 loop iterations, each 4x slower). Cancel the process instance in
    Operate while it runs. The agent's next report is rejected because the job no longer exists;
    it stops quietly instead of failing the job."""
    run.delay_factor = 4
    steps = make_steps([(400, 50), (700, 50), (1000, 50), (1300, 50), (1600, 50), (1900, 50),
                        (2200, 50), (2500, 50)])
    answer = run.loop(steps, DEFAULT_FINAL)
    run.complete({"response": answer})


SCENARIOS = {
    "job-timeout": job_timeout,
    "cancel": cancel,
    "no-reporting": no_reporting,
    "reentry": reentry,
    "reentry-new-context": reentry_new_context,
    "happy-path": happy_path,
    "idle-wait": idle_wait,
    "reasoning": reasoning,
    "fail-retry": fail_retry,
    "fail-incident": fail_incident,
    "bpmn-error": bpmn_error,
    "loop-same-tool": loop_same_tool,
    "stuck-thinking": stuck_thinking,
    "near-limit": near_limit,
    "token-growth": token_growth,
    "slow-model": slow_model,
}


def handle(job):
    run = AgentRun(job)
    scenario = (job.get("variables") or {}).get("scenario", "happy-path")
    run.log(f"activated, scenario='{scenario}', retries left={job['retries']}")

    handler = SCENARIOS.get(scenario)
    try:
        if handler is None:
            # Unknown scenario: fail with retries=0 so it is visible as an incident.
            r.fail_job(run.job_key, run.lease, f"Scenario '{scenario}' is not implemented. "
                       f"Available: {', '.join(SCENARIOS)}", retries=0)
            run.log("failed (unknown scenario) -> incident")
            return
        handler(run)
    except httpx.HTTPStatusError as error:
        if error.response.status_code in (404, 409):
            # The job (or its process instance) is gone, e.g. the process instance was cancelled,
            # or our lease went stale. Failing the job would be rejected too, so stop quietly.
            run.log(f"STOPPING: the job is no longer valid (cancelled or superseded). {error}")
            return
        traceback.print_exc()
        try:
            r.fail_job(run.job_key, run.lease, f"Agent crashed: {error}",
                       retries=max(job["retries"] - 1, 0))
        except Exception:
            traceback.print_exc()
    except Exception as error:                        # any unexpected problem -> fail the job
        traceback.print_exc()
        try:
            r.fail_job(run.job_key, run.lease, f"Agent crashed: {error}",
                       retries=max(job["retries"] - 1, 0))
        except Exception:
            traceback.print_exc()


def main():
    print(f"Simulator started. Camunda: {r.CAMUNDA_URL}  job type: {JOB_TYPE}  "
          f"parallel jobs: {MAX_PARALLEL_JOBS}", flush=True)
    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_JOBS) as pool:
        while True:
            try:
                for job in r.activate_jobs(JOB_TYPE, WORKER_NAME):
                    pool.submit(handle, job)          # each job in its own thread
            except KeyboardInterrupt:
                print("Stopped.")
                return
            except Exception as error:                # e.g. Camunda not reachable yet
                print(f"Polling error: {error}. Retrying in 5 s...", flush=True)
                time.sleep(5)


if __name__ == "__main__":
    main()
