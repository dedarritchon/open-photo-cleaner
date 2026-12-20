from pathlib import Path

from phone_photo_cleaner.review import ReviewState


def test_review_opens_without_prior_analysis(tmp_path: Path):
    state = ReviewState(tmp_path)
    payload = state.payload()
    assert payload["photo_count"] == 0
    assert payload["groups"] == []
    assert "device" in payload
