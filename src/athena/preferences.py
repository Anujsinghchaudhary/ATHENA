"""Per-user console preferences, validated by the API and stored in PostgreSQL."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

RefreshSeconds = Literal[0, 5, 15, 30]
RunsView = Literal["all", "review", "active"]
PageSize = Literal[10, 20, 50]
TimeFormat = Literal["relative", "absolute"]
ProviderChoice = Literal["server", "openai", "anthropic"]


class UserPreferences(BaseModel):
    model_config = ConfigDict(extra="forbid")

    refresh_seconds: RefreshSeconds = 15
    default_view: RunsView = "all"
    page_size: PageSize = 20
    time_format: TimeFormat = "relative"
    confirm_decisions: bool = True
    default_provider: ProviderChoice = "server"
