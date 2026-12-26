"""Token setup flow with hidden legacy username support for ListenBrainz Playlists."""

from __future__ import annotations

from typing import TYPE_CHECKING

from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.constants import CONF_USERNAME
from music_assistant.models.setup_flow import SetupFlowError

from .const import CONF_USER_TOKEN

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession


async def run_setup(session: SetupSession) -> None:
    """Collect a token, validating it when the provider loads."""
    setup_data = dict(session.context.setup_data)
    errors: dict[str, str | SetupFlowError] | None = None
    show_username = False
    while True:
        submitted = await session.form(
            [
                ConfigEntry(
                    key=CONF_USERNAME,
                    type=ConfigEntryType.STRING,
                    required=False,
                    hidden=not show_username,
                    value=setup_data.get(CONF_USERNAME),
                    validate=lambda value: value is None or isinstance(value, str),
                ),
                ConfigEntry(
                    key=CONF_USER_TOKEN,
                    type=ConfigEntryType.SECURE_STRING,
                    required=True,
                    value=setup_data.get(CONF_USER_TOKEN),
                    validate=lambda value: isinstance(value, str) and bool(value.strip()),
                ),
            ],
            step_id="user",
            errors=errors,
            last_step=True,
        )
        setup_data.update(submitted)
        try:
            await session.finish(setup_data)
        except SetupFlowError as err:
            errors = {"base": err}
            if err.translation_key == "username_mismatch":
                show_username = True
        else:
            return
