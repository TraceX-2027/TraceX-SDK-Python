from __future__ import annotations

from typing import Any, Dict

import tracex
from tracex.client import Hub
from tracex.scrubber import PIIScrubber, REDACTED


def test_scrubber_masks_bearer_passwords_json_tracex_keys_and_cards() -> None:
    scrubber = PIIScrubber()
    raw_text = (
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig "
        '{"password": "my secret with spaces"} '
        "pwd=QuickPass99 "
        "bare_key=sk_live_9876543210abcdef "
        "standalone_pk=pk_test_abcdef1234567890 "
        "key=tracex_live_abc123XYZ "
        "card=4532-0151-1283-0366"
    )
    cleaned = scrubber.scrub_text(raw_text)
    assert "eyJhbGciOiJIUzI1NiJ9" not in cleaned
    assert f"Bearer {REDACTED}" in cleaned
    assert "my secret with spaces" not in cleaned
    assert "QuickPass99" not in cleaned
    assert "sk_live_9876543210abcdef" not in cleaned
    assert "pk_test_abcdef1234567890" not in cleaned
    assert "tracex_live_abc123XYZ" not in cleaned
    assert "4532-0151-1283-0366" not in cleaned
    assert cleaned.count(REDACTED) == 7


def test_scrubber_preserves_query_string_ampersands_and_masks_bare_keys() -> None:
    scrubber = PIIScrubber()
    qs = "token=secret_val&user=alice&pwd=hidden123&page=2"
    cleaned_qs = scrubber.scrub_text(qs)
    assert cleaned_qs == f"token={REDACTED}&user=alice&pwd={REDACTED}&page=2"

    err_msg = "Stripe failed with sk_live_9876543210abcdef on charge"
    cleaned_err = scrubber.scrub_text(err_msg)
    assert cleaned_err == f"Stripe failed with {REDACTED} on charge"


def test_scrubber_masks_hyphenated_headers_and_handles_cycles() -> None:
    scrubber = PIIScrubber()
    cyclic: Dict[str, Any] = {
        "x-api-key": "secret_header_key",
        "x-tracex-key": "tracex_test_secret",
        "cookie": "sessionid=xyz987",
        "set-cookie": "csrftoken=abc123",
        "pwd": "inline_pwd_value",
    }
    cyclic["self_ref"] = cyclic

    cleaned = scrubber.scrub_dict(cyclic)
    assert cleaned["x-api-key"] == REDACTED
    assert cleaned["x-tracex-key"] == REDACTED
    assert cleaned["cookie"] == REDACTED
    assert cleaned["set-cookie"] == REDACTED
    assert cleaned["pwd"] == REDACTED
    assert cleaned["self_ref"] == "[CYCLIC_REF]"


def test_capture_payload_redacts_breadcrumbs_and_error_message() -> None:
    Hub.current().reset()
    tracex.init(project_key="proj_pii", install_hooks=False)
    tracex.add_breadcrumb(
        message="GET /login password=MySecretPass",
        category="network.http",
        action="GET",
        target="/login",
        data={"authorization": "Bearer secret_token_xyz", "card_number": "4111222233334444"},
    )
    payload = tracex.capture_exception(ValueError("Failed with sk_test_1234567890abcd"))
    assert payload is not None
    assert "sk_test_1234567890abcd" not in payload["error_message"]
    assert REDACTED in payload["error_message"]

    crumb = payload["breadcrumbs"][0]
    assert "MySecretPass" not in crumb["data"]["message"]
    assert crumb["data"]["authorization"] == f"Bearer {REDACTED}"
    assert crumb["data"]["card_number"] == REDACTED
    Hub.current().reset()