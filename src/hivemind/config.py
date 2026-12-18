from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .util import norm_agent, norm_project
from .pathio import io_path

MEMORY_TYPES = ("fact", "decision", "preference", "gotcha", "episode", "summary", "reference")

DEFAULT_HALF_LIFE = {
    "episode": 14, "handoff": 30, "fact": 180, "gotcha": 365,
    "decision": 0, "preference": 0, "summary": 0, "reference": 0,
}
DEFAULT_ROLES = {
    "scribe": "claude-haiku-5-5",    # cheap/fast: chunk context, rerank, query expansion, extraction
    "advisor": "claude-sonnet-5-5",  # fresh-context critique
    "planner": "claude-opus-5-5",    # planning + reasoning
}
DEFAULT_FEATURES = {"contextualize_chunks": False, "rerank": False, "query_expansion": False}
DEFAULT_NIGHTLY = {
    "time": "03:30",            # local time; a run missed while the laptop sleeps starts on wake
    "report_after_hour": 20,    # runs at/after this hour report today; earlier runs report yesterday
    "rows": "fill-gaps",        # fill-gaps | all | none: extra per-agent rows besides the report row
    "report_project": "Other",
    "report_assistant": "",     # blank = leave "Assistant / Account" empty on the report row
    "maintainer_timeout": 1800,
    "maintainer_commands": {},  # e.g. opencode = ["/full/path/opencode", "run", "--agent", "hivemind-maintainer", "Go."] (prompt on stdin)
}
DEFAULT_BACKUP = {
    "enabled": False,
    "targets": ["auto"],        # auto = OneDrive + Google Drive folders found on this machine; or explicit paths
    "local_dir": "~/HivemindBackups",  # snapshots on this laptop (outside the live data folder)
    "folder_name": "Hivemind Backups",
    "keep_daily": 30,           # daily zips kept this many days
    "keep_monthly": 0,          # 0 = keep monthly zips forever
    "local_mirror": False,
}
DEFAULT_EMAIL = {  # nightly recap email, sent by the laptop through Gmail (no Notion AI credits)
    "enabled": False,
    "from": "",                 # Gmail address that sends (and, by default, receives) the recap
    "to": "",                   # blank = same as from
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,           # STARTTLS; 465 = implicit TLS
    "writer": "none",         # 2–5 line short version: claude (Haiku, secondary account) | codex | opencode | none
    "writer_timeout": 180,
    "writer_commands": {},      # override a built-in writer command (instructions + data arrive on stdin)
    "writer_env": {},           # extra env per writer, e.g. {claude = {CLAUDE_CONFIG_DIR = "~/.claude-secondary"}}
    "skip_quiet_days": False,   # True = no email when nothing happened and nothing needs the operator
}
DEFAULT_REMOTE = {  # path-token remote MCP server (Tailscale Funnel)
    "read_only": True,          # False = allow scoped writes (memory_write, handoff_create/claim/update; no archive/delete)
}
DEFAULT_AGENTS = {
    "claude": {"label": "Claude"}, "chatgpt": {"label": "ChatGPT"}, "codex": {"label": "Codex"},
    "opencode": {"label": "OpenCode"}, "antigravity": {"label": "Antigravity"},
    "owner": {"label": "the operator"}, "adk": {"label": "ADK"},
}


def _truthy(v: str | None) -> bool:
    return str(v or "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Source:
    name: str
    path: Path
    project: str
    glob: str = "**/*.md"


@dataclass
class Config:
    home: Path
    embedder: str = "hash"
    embed_model: str = ""
    rrf_k: int = 60
    top_k: int = 8
    half_life: dict = field(default_factory=lambda: dict(DEFAULT_HALF_LIFE))
    dedupe_threshold: float = 0.92
    related_threshold: float | None = None  # None = embedder's calibrated default
    min_similarity: float | None = None  # None = embedder's calibrated default
    chunk_chars: int = 1400
    chunk_overlap: int = 200
    sync_interval: float = 15.0
    timezone: str = "America/New_York"
    llm_enabled: bool = False
    roles: dict = field(default_factory=lambda: dict(DEFAULT_ROLES))
    features: dict = field(default_factory=lambda: dict(DEFAULT_FEATURES))
    sources: list = field(default_factory=list)
    agents: dict = field(default_factory=lambda: dict(DEFAULT_AGENTS))
    projects: dict = field(default_factory=dict)
    notion: dict = field(default_factory=dict)
    nightly: dict = field(default_factory=lambda: dict(DEFAULT_NIGHTLY))
    backup: dict = field(default_factory=lambda: dict(DEFAULT_BACKUP))
    email: dict = field(default_factory=lambda: dict(DEFAULT_EMAIL))
    remote: dict = field(default_factory=lambda: dict(DEFAULT_REMOTE))
    read_only: bool = False
    default_agent: str = "unknown"
    strict_agents: bool = True
    strict_projects: bool = False

    # ---- layout -------------------------------------------------------
    @property
    def memory_dir(self) -> Path:
        return self.home / "memory"

    @property
    def handoff_dir(self) -> Path:
        return self.home / "handoffs"

    @property
    def inbox_dir(self) -> Path:
        return self.home / "handoffs" / "inbox"

    @property
    def proposals_dir(self) -> Path:
        return self.home / "proposals"

    @property
    def log_path(self) -> Path:
        return self.home / "log" / "events.jsonl"

    @property
    def db_path(self) -> Path:
        return self.home / "index" / "hivemind.db"

    # ---- lookups ------------------------------------------------------
    def agent_label(self, agent: str | None) -> str:
        a = norm_agent(agent)
        if a in self.agents:
            return self.agents[a].get("label", a)
        for key in sorted(self.agents, key=len, reverse=True):
            if a.startswith(key):
                return self.agents[key].get("label", key)
        return a

    def known_agent(self, agent: str | None) -> bool:
        """Agent ids are audit labels (self-asserted), so we only check they belong to a configured family."""
        a = norm_agent(agent)
        return a in self.agents or any(a.startswith(k + "-") or a.startswith(k + ":") for k in self.agents)

    def known_project(self, project: str | None) -> bool:
        p = norm_project(project)
        return p == "_global" or p in self.projects or not self.strict_projects

    def maintainer(self, project: str) -> str | None:
        m = self.projects.get(norm_project(project), {}).get("maintainer")
        return norm_agent(m) if m else None

    def notion_project(self, project: str) -> str:
        pc = self.projects.get(norm_project(project), {})
        return pc.get("notion_project") or self.notion.get("default_project", "Other")

    def project_for_path(self, cwd: str | os.PathLike | None) -> str | None:
        if not cwd:
            return None
        try:
            here = Path(cwd).expanduser().resolve()
        except OSError:
            return None
        best, best_len = None, -1
        for name, pc in self.projects.items():
            for p in pc.get("paths", []):
                root = Path(p).expanduser().resolve()
                if here == root or root in here.parents:
                    if len(str(root)) > best_len:
                        best, best_len = name, len(str(root))
        if best:
            return best
        # Fallback: a folder *name* anywhere in the path (repo location differs per machine).
        parts = [x.lower() for x in here.parts]
        best_pos = -1
        for name, pc in self.projects.items():
            for n in pc.get("names", []):
                n = str(n).lower()
                if n in parts:
                    pos = len(parts) - 1 - parts[::-1].index(n)
                    if pos > best_pos:
                        best, best_pos = name, pos
        return best


def load_config(home: str | os.PathLike | None = None) -> Config:
    home_path = Path(home or os.environ.get("HIVEMIND_HOME") or (Path.home() / ".hivemind")).expanduser()
    data: dict = {}
    cfg_file = home_path / "hivemind.toml"
    if io_path(cfg_file).exists():
        data = tomllib.loads(io_path(cfg_file).read_text(encoding="utf-8"))

    r = data.get("retrieval", {})
    llm = data.get("llm", {})
    cfg = Config(
        home=home_path,
        embedder=r.get("embedder", "hash"),
        embed_model=r.get("embed_model", ""),
        rrf_k=int(r.get("rrf_k", 60)),
        top_k=int(r.get("top_k", 8)),
        dedupe_threshold=float(r.get("dedupe_threshold", 0.92)),
        related_threshold=float(r["related_threshold"]) if "related_threshold" in r else None,
        min_similarity=float(r["min_similarity"]) if "min_similarity" in r else None,
        chunk_chars=int(r.get("chunk_chars", 1400)),
        chunk_overlap=int(r.get("chunk_overlap", 200)),
        sync_interval=float(r.get("sync_interval", 15)),
        timezone=data.get("timezone", "America/New_York"),
        llm_enabled=bool(llm.get("enabled", False)),
        notion=data.get("notion", {}),
        nightly={**DEFAULT_NIGHTLY, **data.get("nightly", {})},
        backup={**DEFAULT_BACKUP, **data.get("backup", {})},
        email={**DEFAULT_EMAIL, **data.get("email", {})},
        remote={**DEFAULT_REMOTE, **data.get("remote", {})},
        strict_agents=bool(data.get("strict_agents", True)),
        strict_projects=bool(data.get("strict_projects", False)),
    )
    cfg.chunk_overlap = min(cfg.chunk_overlap, cfg.chunk_chars // 3)
    cfg.half_life.update(r.get("half_life_days", {}))
    cfg.roles.update(llm.get("roles", {}))
    cfg.features.update(llm.get("features", {}))
    cfg.agents.update({norm_agent(k): v for k, v in data.get("agents", {}).items()})
    cfg.projects = {norm_project(k): v for k, v in data.get("projects", {}).items()}
    cfg.sources = [
        Source(
            name=s["name"],
            path=Path(s["path"]).expanduser(),
            project=norm_project(s.get("project")),
            glob=s.get("glob", "**/*.md"),
        )
        for s in data.get("sources", [])
    ]

    # environment overrides (per-client settings live in each client's MCP config)
    env = os.environ
    cfg.embedder = env.get("HIVEMIND_EMBEDDER", cfg.embedder)
    cfg.embed_model = env.get("HIVEMIND_EMBED_MODEL", cfg.embed_model)
    if "HIVEMIND_LLM" in env:
        cfg.llm_enabled = _truthy(env["HIVEMIND_LLM"])
    cfg.read_only = _truthy(env.get("HIVEMIND_READ_ONLY")) or bool(data.get("read_only", False))
    cfg.default_agent = norm_agent(env.get("HIVEMIND_AGENT") or "unknown")
    return cfg
