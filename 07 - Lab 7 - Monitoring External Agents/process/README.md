# Process: agentic-monitoring-lab

File: `agentic-monitoring-lab.bpmn`

## Flow

```
Start -> (merge) -> [Run external agent] -> Review required? --no--> End (completed without review)
            ^              |                       |
            |        error |                      yes
            |              v                       v
            |   End (agent error handled)   [Review agent result] -> Run agent again? --no--> End (completed after review)
            |                                                              |
            +------------------------- yes (rerun=true) -------------------+
```

The merge gateway means the agent task has exactly one incoming flow (modelling best practice).

## Key modelling points

- The task `external-agent` carries `<zeebe:agentDefinition agentType="external" />`.
  Without it the agent would run but stay invisible in Operate.
- Job type: `lab7-external-agent` (retries: 3). The Python agent subscribes to this type with `withLease: true`.
- Boundary error event catches error code `AGENT_ERROR` (used by the `bpmn-error` scenario).
- The user task `Review agent result` keeps the process instance away from the agent element,
  which is how the agent reaches `IDLE`.
- Looping back from the user task re-activates the same agent element (scenarios `reentry` and `reentry-new-context`).

## Process variables

| Variable | Type | Set by | Purpose |
|----------|------|--------|---------|
| `scenario` | string | you, at start | Selects the agent behaviour (see `../scenarios.md`) |
| `reviewRequired` | boolean | you or the agent | `true` routes to the user task (agent shows IDLE) |
| `rerun` | boolean | you, on the user task | `true` sends the process back to the agent |

Variables not set default to `false` through the FEEL function `get or else(...)`.
(Note: `default(...)` is NOT a FEEL function. An unknown function does not raise an error here, the
condition silently evaluates to false and the default flow is taken.)

## Verified against c8run 8.10.9

- Deploys without errors.
- Camunda creates one agent definition: type `EXTERNAL_AGENT`, element `external-agent`.
  (It appears in `POST /v2/agent-definitions/search` after a few seconds of indexing.)
