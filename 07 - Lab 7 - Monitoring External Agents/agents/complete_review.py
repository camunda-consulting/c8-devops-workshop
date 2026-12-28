"""
complete_review.py - complete the user task "Review agent result" of a process instance.

While this task is open the process has moved away from the agent, so a well-behaved agent shows
IDLE in Operate. Completing the task with rerun=true sends the process back to the agent
(scenario `reentry`); without it the process ends.

Examples:
  python complete_review.py                              # list the open review tasks
  python complete_review.py 2251799813687096             # complete the task of this process instance
  python complete_review.py 2251799813687096 --var rerun=true
  python complete_review.py --all                        # complete every open review task

(You can also complete the task in Tasklist at http://localhost:8080/tasklist.)
"""

import argparse
import json

import httpx

import reporting as r


def parse_var(text: str):
    key, _, value = text.partition("=")
    try:
        return key, json.loads(value)
    except json.JSONDecodeError:
        return key, value


def open_tasks():
    response = httpx.post(f"{r.API}/user-tasks/search", timeout=30.0, json={
        "filter": {"state": "CREATED", "elementId": "Review_Result"},
        "sort": [{"field": "creationDate", "order": "DESC"}],
    })
    response.raise_for_status()
    return response.json()["items"]


def main():
    parser = argparse.ArgumentParser(description="Complete the 'Review agent result' user task")
    parser.add_argument("process_instance", nargs="?", help="process instance key (omit to list open tasks)")
    parser.add_argument("--all", action="store_true", help="complete every open review task")
    parser.add_argument("--var", action="append", default=[], metavar="KEY=VALUE",
                        help="variable to set when completing, e.g. rerun=true (repeatable)")
    args = parser.parse_args()

    variables = dict(parse_var(item) for item in args.var)
    tasks = open_tasks()
    if not args.process_instance and not args.all:
        if not tasks:
            print("No open review tasks.")
        for task in tasks:
            print(f"processInstanceKey={task['processInstanceKey']}  userTaskKey={task['userTaskKey']}")
        return

    chosen = [t for t in tasks if args.all or t["processInstanceKey"] == args.process_instance]
    if not chosen:
        print("No matching open review task. (Has the agent finished and reached the user task yet?)")
        return
    for task in chosen:
        response = httpx.post(f"{r.API}/user-tasks/{task['userTaskKey']}/completion", timeout=30.0,
                              json={"variables": variables})
        response.raise_for_status()
        print(f"completed review task of process instance {task['processInstanceKey']} "
              f"with variables {variables or '{}'}")


if __name__ == "__main__":
    main()
