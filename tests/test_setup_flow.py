"""Network-free checks of the username setup flow."""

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
async def test_username_form(existing: dict[str, str]) -> None:
    """Collect a required username, prefilling any previously stored value."""
    session = SimpleNamespace(
        context=SimpleNamespace(setup_data=existing),
        form=AsyncMock(return_value={CONF_USERNAME: "synthetic-user"}),
        finish=AsyncMock(),
    )

    await run_setup(cast("SetupSession", session))

    session.form.assert_awaited_once()
    (entry,) = session.form.call_args.args[0]
    assert entry.key == CONF_USERNAME
    assert entry.type == ConfigEntryType.STRING
    assert entry.required is True
    assert entry.value == existing.get(CONF_USERNAME)
    assert session.form.call_args.kwargs["last_step"] is True
    session.finish.assert_awaited_once_with({CONF_USERNAME: "synthetic-user"})
    assert existing == ({} if not existing else {CONF_USERNAME: "synthetic-existing-user"})


async def test_finish_error_allows_retry() -> None:
    """Keep the entered username and localized finish error when setup must retry."""
    error = SetupFlowError("Synthetic setup failure", translation_key="setup_failed")
    session = SimpleNamespace(
        context=SimpleNamespace(setup_data={}),
        form=AsyncMock(
            side_effect=[
                {CONF_USERNAME: "synthetic-first-user"},
                {CONF_USERNAME: "synthetic-corrected-user"},
            ]
        ),
        finish=AsyncMock(side_effect=[error, None]),
    )

    await run_setup(cast("SetupSession", session))

    retry = session.form.call_args_list[1]
    assert retry.args[0][0].value == "synthetic-first-user"
    assert retry.kwargs["errors"] == {"base": error}
    assert session.finish.await_count == 2
    session.finish.assert_awaited_with({CONF_USERNAME: "synthetic-corrected-user"})


@pytest.mark.parametrize("value", [None, "", "   ", 123])
async def test_username_must_be_nonempty_text(value: str | int | None) -> None:
    """Use the form entry's validation to reject blank or non-string usernames locally."""
    session = SimpleNamespace(
        context=SimpleNamespace(setup_data={}),
        form=AsyncMock(return_value={CONF_USERNAME: "synthetic-user"}),
        finish=AsyncMock(),
    )
    await run_setup(cast("SetupSession", session))
    (entry,) = session.form.call_args.args[0]

    with pytest.raises(InvalidConfigValueError):
        entry.parse_value(value, allow_none=False)
