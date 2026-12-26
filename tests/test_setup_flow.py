"""Network-free checks of the username and token setup flow."""

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest
from music_assistant_models.enums import ConfigEntryType
from music_assistant_models.errors import InvalidConfigValueError

from listenbrainz_playlists.setup_flow import run_setup
from music_assistant.constants import CONF_USERNAME
from music_assistant.models.setup_flow import SetupFlowError, SetupSession


@pytest.mark.parametrize("existing", [{}, {CONF_USERNAME: "synthetic-existing-user"}])
async def test_token_form(existing: dict[str, str]) -> None:
    """Require a token while keeping previously stored usernames hidden."""
    session = SimpleNamespace(
        context=SimpleNamespace(setup_data=existing),
        form=AsyncMock(return_value={"user_token": "synthetic-token"}),
        finish=AsyncMock(),
    )

    await run_setup(cast("SetupSession", session))

    session.form.assert_awaited_once()
    entry, token_entry = session.form.call_args.args[0]
    assert entry.key == CONF_USERNAME
    assert entry.type == ConfigEntryType.STRING
    assert entry.required is False
    assert entry.hidden is True
    assert entry.value == existing.get(CONF_USERNAME)
    assert token_entry.key == "user_token"
    assert token_entry.type == ConfigEntryType.SECURE_STRING
    assert token_entry.required is True
    assert token_entry.hidden is False
    assert session.form.call_args.kwargs["last_step"] is True
    session.finish.assert_awaited_once_with({**existing, "user_token": "synthetic-token"})
    assert existing == ({} if not existing else {CONF_USERNAME: "synthetic-existing-user"})


@pytest.mark.parametrize("translation_key", ["setup_failed", "username_mismatch"])
async def test_finish_error_allows_retry(translation_key: str) -> None:
    """Reveal the legacy username only for an account mismatch and allow explicitly clearing it."""
    error = SetupFlowError("Synthetic setup failure", translation_key=translation_key)
    legacy_username = "synthetic-existing-user"
    corrected = {
        "user_token": "synthetic-corrected-token",
        CONF_USERNAME: None if translation_key == "username_mismatch" else legacy_username,
    }
    session = SimpleNamespace(
        context=SimpleNamespace(setup_data={CONF_USERNAME: legacy_username}),
        form=AsyncMock(
            side_effect=[
                {"user_token": "synthetic-first-token"},
                corrected,
            ]
        ),
        finish=AsyncMock(side_effect=[error, None]),
    )

    await run_setup(cast("SetupSession", session))

    assert session.form.call_args_list[0].args[0][0].hidden is True
    retry = session.form.call_args_list[1]
    assert retry.args[0][0].hidden is (translation_key != "username_mismatch")
    assert retry.args[0][0].value == legacy_username
    assert retry.args[0][1].value == "synthetic-first-token"
    assert retry.kwargs["errors"] == {"base": error}
    assert session.finish.await_count == 2
    session.finish.assert_awaited_with(corrected)


@pytest.mark.parametrize("value", [None, "", "   ", 123])
async def test_token_must_be_nonempty_text(value: str | int | None) -> None:
    """Reject absent, blank or non-string tokens while allowing a missing legacy username."""
    session = SimpleNamespace(
        context=SimpleNamespace(setup_data={}),
        form=AsyncMock(return_value={"user_token": "synthetic-token"}),
        finish=AsyncMock(),
    )
    await run_setup(cast("SetupSession", session))
    entry, token_entry = session.form.call_args.args[0]

    with pytest.raises(InvalidConfigValueError):
        token_entry.parse_value(value, allow_none=False)
    assert entry.parse_value(None, allow_none=False) is None
