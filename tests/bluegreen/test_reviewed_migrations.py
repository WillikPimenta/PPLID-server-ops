import pytest

from deploy.bluegreen.reviewed_migrations import require_review


@pytest.mark.parametrize("pending", [[], ["app.0001", "app.0002"], ["app.0002"]])
def test_reviewed_plan_allows_retry_after_partial_application(pending):
    require_review(pending, ["app.0001", "app.0002"])


@pytest.mark.parametrize("pending", [["other.0001"], ["app.0002", "app.0001"]])
def test_reviewed_plan_rejects_unreviewed_or_reordered_migrations(pending):
    with pytest.raises(RuntimeError, match="differ from the reviewed plan"):
        require_review(pending, ["app.0001", "app.0002"])
