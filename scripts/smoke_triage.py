import asyncio
import json
from pathlib import Path

from triage.llm import FixtureClassifier, classify_item
from triage.models import Action, CanonicalItem, RunMode
from triage.policy import decide, route
from triage.rules import RuleEngine
from triage.settings import Settings

ROOT = Path(__file__).resolve().parents[1]


async def main() -> None:
    item = CanonicalItem.model_validate_json(
        (ROOT / "data/sample/canonical_alert.json").read_bytes()
    )
    settings = Settings(
        _env_file=None, run_mode=RunMode.SHADOW, llm_mode="fake", enable_escalation_model=False
    )
    rules = RuleEngine.load(ROOT / "config/rules.yaml").evaluate(item)
    classifier = FixtureClassifier.load(ROOT / "data/sample/model_responses.json")
    outcome = await classify_item(item, (), classifier, settings)
    decision = decide(item, rules, outcome.result, (), settings)
    routing = route(decision, settings.run_mode, settings.run_mode)
    if outcome.result is None:
        raise SystemExit(f"Synthetic classification failed: {outcome.failure}")
    if decision.policy_action is not Action.CREATE:
        raise SystemExit(f"Unexpected synthetic decision: {decision.policy_action}")
    if routing.servicenow_action is not None or routing.send_review_email:
        raise SystemExit("Shadow routing proposed an external effect")
    print(
        json.dumps(
            {
                "item_id": str(item.item_id),
                "run_mode": settings.run_mode,
                **decision.model_dump(mode="json"),
                "proposed_short_description": outcome.result.proposed_short_description,
                "servicenow_action": routing.servicenow_action,
                "send_review_email": routing.send_review_email,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    asyncio.run(main())
