from __future__ import annotations

import pytest

from verdictwise.leakcheck import assert_no_secrets, find_secrets

# Built at runtime so this file itself doesn't contain key-shaped literals.
FAKE_KEYS = {
    "anthropic": "sk-" + "ant-api03-" + "A" * 40,
    "openai": "sk-" + "proj-" + "B" * 40,
    "github": "ghp_" + "C" * 36,
    "aws-access-key": "AKIA" + "D" * 16,
    "private-key": "-----BEGIN RSA " + "PRIVATE KEY-----",
}


@pytest.mark.parametrize(("kind", "key"), list(FAKE_KEYS.items()))
def test_key_like_strings_fail(kind: str, key: str) -> None:
    assert kind in find_secrets(f"verdict: error near {key} here")
    with pytest.raises(AssertionError) as info:
        assert_no_secrets(f"output {key}")
    assert key not in str(info.value)  # the helper never echoes the secret


def test_known_value_fails() -> None:
    with pytest.raises(AssertionError, match="known-secret-value"):
        assert_no_secrets("value=hunter2hunter2", known_values=["hunter2hunter2"])


def test_clean_text_passes() -> None:
    assert_no_secrets(
        "tests/test_cart.py::test_bulk_discount fails; sha 36300bab3f61b84e19f32b6bd26b7897f3c7e951"
    )
