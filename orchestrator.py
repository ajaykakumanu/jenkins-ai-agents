from __future__ import annotations

import json
from typing import Any

from agent_1_build_status_collector import run as run_agent_1
from agent_2_failure_investigator import run as run_agent_2
from agent_3_action_recommender import run as run_agent_3
from bootstrap import bootstrap


def run() -> dict[str, Any]:
    context = bootstrap()
    builds = run_agent_1(context)
    investigations = run_agent_2(context, builds)
    recommendation = run_agent_3(context, builds, investigations)
    return {
        "context": json.loads(context.to_json()),
        "builds": builds,
        "investigations": investigations,
        "recommendation": recommendation,
    }


if __name__ == "__main__":
    print(json.dumps(run(), indent=2))