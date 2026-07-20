"""Configuration via pydantic-settings + TOML."""

from __future__ import annotations

import os
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, field_validator

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib  # type: ignore[import-untyped]


# --- Sub-models ---


class VaultSettings(BaseModel):
    root: Path = Path("~/Documents/Obsidian_sinc")
    # 1차: 0.SYSTEM / 1.INPUT / 2.OUTPUT
    system_dir: str = "0.SYSTEM"
    inbox_dir: str = "1.INPUT/Inbox"
    meeting_dir: str = "1.INPUT/Meeting"
    article_dir: str = "1.INPUT/Article"
    book_dir: str = "1.INPUT/Book"
    class_dir: str = "1.INPUT/Class"
    media_dir: str = "1.INPUT/Media"
    term_dir: str = "1.INPUT/Term"
    quote_dir: str = "1.INPUT/Quote"
    people_dir: str = "1.INPUT/People"
    recording_dir: str = "1.INPUT/Recording"
    input_archive_dir: str = "1.INPUT/Archive"
    daily_dir: str = "2.OUTPUT/Daily"
    weekly_dir: str = "2.OUTPUT/Weekly"
    monthly_dir: str = "2.OUTPUT/Monthly"
    project_dir: str = "2.OUTPUT/Projects"
    explore_dir: str = "2.OUTPUT/Explore"
    think_dir: str = "2.OUTPUT/Think"
    questions_dir: str = "2.OUTPUT/Questions"
    output_people_dir: str = "2.OUTPUT/People"
    wiki_dir: str = "2.OUTPUT/Wiki"
    archive_dir: str = "0.SYSTEM/Archive"


class StateSettings(BaseModel):
    dir: Path = Path("~/.onlime")
    db_file: str = "onlime.db"
    backup_enabled: bool = True
    backup_relative_path: Path = Path("0.SYSTEM/LLM-Wiki/backups")
    backup_mirror_dir: Path | None = None
    backup_retention_days: int = Field(default=30, ge=1)

    @field_validator("backup_relative_path")
    @classmethod
    def _backup_path_must_be_relative(cls, value: Path) -> Path:
        if value.is_absolute() or ".." in value.parts:
            raise ValueError("state.backup_relative_path must stay inside the configured vault")
        return value

    @field_validator("backup_mirror_dir")
    @classmethod
    def _backup_mirror_must_be_absolute(cls, value: Path | None) -> Path | None:
        if value is not None and not value.expanduser().is_absolute():
            raise ValueError("state.backup_mirror_dir must be an absolute or ~-relative path")
        return value

    @property
    def db_path(self) -> Path:
        return self.dir.expanduser() / self.db_file

    def resolve_backup_dir(self, vault_root: Path) -> Path:
        """Resolve the configured relative backup directory under the vault."""
        return vault_root.expanduser() / self.backup_relative_path

    def resolve_backup_mirror_dir(self) -> Path | None:
        """Resolve the optional private off-device synchronization directory."""
        if self.backup_mirror_dir is None:
            return None
        return self.backup_mirror_dir.expanduser()


class GeneralSettings(BaseModel):
    timezone: str = "Asia/Seoul"
    log_level: str = "INFO"


class KakaoSettings(BaseModel):
    enabled: bool = True
    export_dir: str = ""  # .txt export folder to watch
    use_kakaocli: bool = True  # prefer kakaocli DB polling over .txt watcher
    poll_interval_minutes: int = 30
    sync_days_back: int = 7
    schedule_hours: int = 6
    nickname_to_name: dict[str, str] = Field(default_factory=dict)
    exclude_rooms: list[str] = Field(default_factory=list)


class SlackSettings(BaseModel):
    enabled: bool = False
    sync_channels: list[str] = Field(default_factory=list)  # empty = all joined
    sync_days_back: int = 7
    poll_interval_minutes: int = 30


class TelegramBotSettings(BaseModel):
    enabled: bool = True
    allowed_user_ids: list[int] = Field(default_factory=list)
    assistant_model: str = "claude"
    group_sync_enabled: bool = False
    allowed_group_ids: list[int] = Field(default_factory=list)
    group_digest_interval_minutes: int = 30


class GDriveSettings(BaseModel):
    enabled: bool = True
    watch_paths: list[str] = Field(default_factory=list)
    ignore_patterns: list[str] = Field(default_factory=lambda: [".DS_Store", "*.tmp", "~$*"])
    stability_delay_seconds: float = 2.0


class GCalSettings(BaseModel):
    enabled: bool = True
    calendar_ids: list[str] = Field(default_factory=lambda: ["primary"])
    calendar_labels: dict[str, str] = Field(default_factory=dict)
    project_keywords: dict[str, str] = Field(default_factory=dict)
    schedule_minutes: int = 15
    sync_days_forward: int = 1
    creds_file: str = "~/.onlime/credentials.json"
    token_file: str = "~/.onlime/token.json"


class AsideSettings(BaseModel):
    """Aside AI browser → daily digest of pages viewed + search terms."""
    enabled: bool = True
    history_path: str = "~/Library/Application Support/Aside/Default/History"
    interval_minutes: int = 30
    max_visits: int = 40  # cap meaningful visits per digest to avoid flooding
    ignore_hosts: list[str] = Field(default_factory=lambda: [
        "newtab", "localhost", "127.0.0.1", "accounts.google.com",
        "platform.tiro.ooo", "seetheeye-cdi.github.io", "checkout.stripe.com",
    ])
    section_title: str = "## 웹 활동"


class TiroSettings(BaseModel):
    """Tiro meeting-notes app → conversation transcripts ingested into vault."""
    enabled: bool = True
    api_base: str = "https://api.tiro.ooo/v1/external"
    api_key_account: str = "tiro-api-key"  # macOS Keychain account (service=onlime)
    interval_minutes: int = 20
    # Tiro is the single hub for all recordings → list a wide window so the
    # full history accumulates in the vault. The engine dedups, so re-listing
    # already-ingested notes is cheap (one API call, no paragraph fetches).
    # NOTE: list_notes has no pagination yet (size cap ~200); add cursor-based
    # pagination before the Tiro workspace exceeds ~150 notes.
    lookback_days: int = 365
    max_notes_per_cycle: int = 150
    request_timeout_seconds: float = 30.0


class NotionSettings(BaseModel):
    """Mirror Tiro conversation notes into a Notion 회의록 database."""
    enabled: bool = True
    api_key_account: str = "notion-api-key"  # macOS Keychain account (service=onlime)
    database_id: str = ""  # set after DB creation; falls back to database_id_file
    database_id_file: str = "~/.onlime/notion_db_id"
    parent_page_id: str = ""  # parent page the integration is shared with
    interval_minutes: int = 30
    request_timeout_seconds: float = 30.0


class LinearSettings(BaseModel):
    """Turn meeting action items into Linear issues."""
    enabled: bool = True
    api_key_account: str = "linear-api-key"  # macOS Keychain account (service=onlime)
    team_id: str = ""  # target Linear team id; or set team_key
    team_key: str = ""  # e.g. "ENG" — resolved to team_id at runtime
    interval_minutes: int = 30
    request_timeout_seconds: float = 30.0


class WebSettings(BaseModel):
    enabled: bool = True
    user_agent: str = "Mozilla/5.0 (Macintosh) Onlime/2.0"
    max_content_length: int = 500_000
    summary_model: str = "claude"
    youtube_prefer_transcript: bool = True
    firecrawl_timeout: float = 45.0
    firecrawl_wait_ms: int = 2000


class LLMProviderConfig(BaseModel):
    model: str = ""
    base_url: str = ""


class LLMSettings(BaseModel):
    providers: list[str] = Field(default_factory=lambda: ["claude", "ollama"])
    default_timeout: int = 30
    daily_token_limit: int = 1_200_000
    claude: LLMProviderConfig = LLMProviderConfig(model="claude-sonnet-4-6")
    openai_model: str = "gpt-4o"
    ollama: LLMProviderConfig = LLMProviderConfig(model="gemma2:9b", base_url="http://localhost:11434")


class SearchSettings(BaseModel):
    db_path: str = "~/.onlime/lancedb"
    embedding_model: str = "nomic-embed-text"
    ollama_url: str = "http://localhost:11434"
    use_semantic: bool = True
    search_top_k: int = 10


class RoutingSettings(BaseModel):
    routes: dict[str, str] = Field(default_factory=lambda: {
        "#aip": "2.OUTPUT/Projects/borromeo",
        "#borromeo": "2.OUTPUT/Projects/borromeo",
        "#boromeo": "2.OUTPUT/Projects/borromeo",
        "#chamchi": "2.OUTPUT/Projects/chamchi",
        "#thehackathon": "2.OUTPUT/Projects/hackathon",
        "#nextnobel": "2.OUTPUT/Projects/next_nobel",
        "#philosophy": "2.OUTPUT/Projects/philosophy",
    })


class SchedulerSettings(BaseModel):
    enabled: bool = True
    morning_brief_hour: int = 8
    daily_summary_hour: int = 23
    weekly_review_hour: int = 22   # 일요일 22:00
    monthly_review_hour: int = 7   # 매월 1일 07:00


class ServerSettings(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8000


class RemoteIngestSettings(BaseModel):
    enabled: bool = False
    endpoint_url: str = "http://127.0.0.1:8787/ingest/events"
    bind_host: str = "127.0.0.1"
    port: int = 8787
    spool_dir: str = "~/.onlime/remote-ingest-spool"
    request_timeout_seconds: float = 10.0


class RuntimeSettings(BaseModel):
    profile: str = "full"
    ingest_server_enabled: bool = False
    ingest_host: str = "127.0.0.1"
    ingest_port: int = 8765
    remote_ingest_url: str = ""
    spool_dir: str = "~/.onlime/spool"


class NamesSettings(BaseModel):
    known_contacts: list[str] = Field(default_factory=list)
    email_to_name: dict[str, str] = Field(default_factory=dict)
    aliases: dict[str, str] = Field(default_factory=dict)
    phone_to_name: dict[str, str] = Field(default_factory=dict)


class FeatureFlags(BaseModel):
    """Feature flags for quad-feature rollout. Flip in onlime.toml."""
    personal_context: bool = False
    people_crm:       bool = False
    action_lifecycle: bool = False
    synthesis:        bool = False


# --- Root Settings ---


class Settings(BaseModel):
    vault: VaultSettings = VaultSettings()
    state: StateSettings = StateSettings()
    general: GeneralSettings = GeneralSettings()
    kakao: KakaoSettings = KakaoSettings()
    slack: SlackSettings = SlackSettings()
    telegram_bot: TelegramBotSettings = TelegramBotSettings()
    gdrive: GDriveSettings = GDriveSettings()
    gcal: GCalSettings = GCalSettings()
    aside: AsideSettings = AsideSettings()
    tiro: TiroSettings = TiroSettings()
    notion: NotionSettings = NotionSettings()
    linear: LinearSettings = LinearSettings()
    web: WebSettings = WebSettings()
    llm: LLMSettings = LLMSettings()
    search: SearchSettings = SearchSettings()
    routing: RoutingSettings = RoutingSettings()
    scheduler: SchedulerSettings = SchedulerSettings()
    server: ServerSettings = ServerSettings()
    remote_ingest: RemoteIngestSettings = RemoteIngestSettings()
    runtime: RuntimeSettings = RuntimeSettings()
    names: NamesSettings = NamesSettings()
    feature_flags: FeatureFlags = FeatureFlags()


def _find_config_file() -> Path | None:
    candidates = [
        Path("onlime.toml"),
        Path.home() / ".onlime" / "onlime.toml",
        Path.home() / ".config" / "onlime" / "onlime.toml",
    ]
    for p in candidates:
        if p.exists():
            return p
    return None


def _load_toml(path: Path) -> dict[str, Any]:
    with open(path, "rb") as f:
        return tomllib.load(f)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    config_path = _find_config_file()
    if config_path:
        data = _load_toml(config_path)
        settings = Settings(**data)
    else:
        settings = Settings()

    runtime_profile = os.environ.get("ONLIME_RUNTIME_PROFILE", "").strip()
    if runtime_profile:
        settings.runtime.profile = runtime_profile
    return settings
