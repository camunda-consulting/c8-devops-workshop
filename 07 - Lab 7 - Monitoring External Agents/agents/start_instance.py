"""
start_instance.py - start process instances of the lab process from the command line.

Examples:
  python start_instance.py happy-path                    # one instance
  python start_instance.py happy-path --count 5          # five at once (scenario D1)
  python start_instance.py idle-wait --var reviewRequired=true
  python start_instance.py happy-path --process agentic-monitoring-lab-no-marker

--var takes key=value; the value is read as JSON when possible (true, 5, "text"), else as text.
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


def main():
    parser = argparse.ArgumentParser(description="Start lab process instances")
    parser.add_argument("scenario", help="value of the process variable `scenario`")
    parser.add_argument("--count", type=int, default=1, help="how many instances to start")
    parser.add_argument("--process", default="agentic-monitoring-lab", help="BPMN process id")
    parser.add_argument("--var", action="append", default=[], metavar="KEY=VALUE",
                        help="extra process variable (repeatable)")
    args = parser.parse_args()

    variables = {"scenario": args.scenario}
    variables.update(parse_var(item) for item in args.var)

    for _ in range(args.count):
        response = httpx.post(f"{r.API}/process-instances", timeout=30.0, json={
            "processDefinitionId": args.process, "variables": variables})
        response.raise_for_status()
        print(f"started {args.process} scenario={args.scenario} "
              f"processInstanceKey={response.json()['processInstanceKey']}")


if __name__ == "__main__":
    main()
