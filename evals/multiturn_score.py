"""Offline, evidence-based OpenJudge assertions for multi-turn runs."""
from openjudge.graders.function_grader import FunctionGrader
from openjudge.graders.schema import GraderScore
from openjudge.runner.grading_runner import GradingRunner, GraderConfig


def compare(observed, expected):
    state = "missing_evidence" if observed is None else "passed" if observed == expected else "failed"
    return GraderScore(name="checkpoint", score=float(state=="passed"), reason=state)


def evaluate(rows):
    runner = GradingRunner(grader_configs={"checkpoint": GraderConfig(
        grader=FunctionGrader(name="checkpoint", func=compare),
        mapper={"observed":"observed","expected":"expected"})}, show_progress=False)
    return [value.reason for value in runner.run(rows)["checkpoint"]]


if __name__ == "__main__":
    rows = [{"observed": "obsolete-hash", "expected": "master-hash"},
            {"observed": None, "expected": "rejected"},
            {"observed": None, "expected": "compaction_completed"},
            {"observed": "master-hash", "expected": "master-hash"}]
    actual = evaluate(rows)
    print(actual)
    assert actual == ["failed","missing_evidence","missing_evidence","passed"]
