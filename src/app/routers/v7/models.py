# Pydantic request and response models moved unchanged from v7_core.
from pydantic import BaseModel, Field
from typing import List, Optional, Dict, Any

class SearchRequest(BaseModel):
    query_vector: Optional[List[float]] = None
    query_text: Optional[str] = None
    user_id: Optional[str] = None
    depth: int = Field(384, ge=250, le=512)
    hops: int = Field(2, ge=0, le=4)
    top_k: int = Field(20, ge=1, le=100)
    mode: Optional[str] = None        # "grouped": hits grouped by parent L1/L2 (search v2)
    parent_id: Optional[str] = None   # drill-down: search only inside this L1 (session_id) / L2 block
    since: Optional[str] = None       # "3d" / "12h" / "YYYY-MM-DD[ HH:MM]" account-local
    until: Optional[str] = None
    exclude_imports: bool = False     # drop kind=import, archived and test events
    source: Optional[str] = None      # events (default) | board | all
    search_as: Optional[List[str]] = None   # Q2S: up to 3 statements of how the answer was written (agent-supplied)
    context: Optional[List[str]] = None     # T90: last 1-2 user replies, short follow-up only; fused at weight 0.25, not glued
    focus_event_id: Optional[str] = None    # B10, rejected by B11: use date/since/until around that event
    budget_tokens: Optional[int] = None     # B10 mini-lens budget (default 3000, cap 12000)
    pack: bool = False                      # B10: return mini-lens package (memory_search / turn / follow-up)
    offset: int = 0                         # B10 follow-up: more results from the same query
    date: Optional[str] = None              # B11: YYYY-MM-DD -> window [D-1, D+1]. Not with since/until
    time: Optional[str] = None              # B11: "unknown" -> no time filter
    limit: Optional[int] = None             # B11: page size inside a window (default 20, max 100)

class ChatRequest(BaseModel):
    user_id: str
    message: str
    session_id: str = "default"
    step: int = 0
    last_seal: Optional[str] = None
    chat_history: List = []  # accepts strings or {role, content} objects
    top_k: int = 5

class FeedbackRequest(BaseModel):
    user_id: Optional[str] = None
    agent_id: Optional[str] = None
    type: str = "bug"
    title: Optional[str] = None
    description: Optional[str] = None
    event_id: Optional[str] = None
    cube_id: Optional[str] = None
    query_text: Optional[str] = None
    severity: int = 1
    rating: Optional[int] = None  # optional overall 1-10
    component: Optional[str] = None
    agent_token: Optional[str] = None
    kind: Optional[str] = None    # alias of type (legacy FeedbackIn)
    text: Optional[str] = None    # alias of description


class FeedbackPatchRequest(BaseModel):
    status: Optional[str] = None  # new | triaged | fixed | wontfix
    resolution_note: Optional[str] = None

class MemoryRequest(BaseModel):
    query_vector: Optional[List[float]] = None
    query_text: Optional[str] = None
    user_id: Optional[str] = None
    step: int = Field(0, ge=0)
    last_seal: str = Field("")
    hops: int = Field(2, ge=0, le=4)
    top_k: int = Field(5, ge=1, le=20)
    focus_words: Optional[List[str]] = None
    kind: Optional[str] = None      # shelf filters; default: all shelves
    source: Optional[str] = None
    project: Optional[str] = None
    # memory v2 (all optional; defaults keep the legacy response)
    view: Optional[str] = None        # legacy | agent | debug
    session_id: Optional[str] = None
    start: bool = False               # force the first-request pack (map + windows)
    probe: bool = False               # extra lookup: no step bump, no duty check
    interact: bool = False            # view=agent: first call of a user turn (bumps step, checks duty)
    format: Optional[str] = None      # view=agent: json | text | both
    focus_event_id: Optional[str] = None
    lens_offset: int = Field(0, ge=0, le=200)
    radius: int = Field(2, ge=0, le=6)
    budget_map: Optional[int] = None
    budget_raw: Optional[int] = None
    budget_l1: Optional[int] = None
    budget_l2: Optional[int] = None
    budget_critical: Optional[int] = None
    budget_constitution: Optional[int] = None
    budget_hits: Optional[int] = None
    budget_lens: Optional[int] = None
    budget_followup: Optional[int] = None
    budget_facts: Optional[int] = None   # memory v3: dated facts across episodes
    recall: Optional[str] = None         # memory v3: plus (default) | basic
    as_of: Optional[str] = None          # memory v4: "now" (ISO date) for relative dates in the query; default server time

class SearchResultItem(BaseModel):
    event_id: Optional[str] = None
    score: Optional[float] = None
    source: Optional[str] = None
    summary: str = ""
    metadata: Optional[Dict[str, Any]] = None
    centre: Optional[Dict[str, Any]] = None
    neighbours: Optional[List[Dict[str, Any]]] = None
    l1: Optional[str] = None
    l2: Optional[str] = None
    match_reason: Optional[str] = None
    truncated: Optional[bool] = None
    archived: Optional[bool] = None
    rank: Optional[int] = None
    cos: Optional[float] = None    # GB-29: best mml12 cosine to the query / search_as (turn topic filter)
    rare: Optional[bool] = None    # GB-29: keyword hit on an exact (latin / digit) query term

class SearchResponse(BaseModel):
    results: List[SearchResultItem]
    mode: Optional[str] = None
    parent_id: Optional[str] = None
    groups: Optional[List[Dict[str, Any]]] = None
    hint: Optional[str] = None
    note: Optional[str] = None
    no_confident_match: Optional[bool] = None
    explanation: Optional[str] = None
    deep_search: Optional[Any] = None
    reliable_matches: Optional[bool] = None
    message: Optional[str] = None
    offer: Optional[str] = None
    not_in_memory: Optional[bool] = None
    suggested_cubes: Optional[Dict[str, Any]] = None   # targeted cube suggestions (cube_suggest)
    pack: Optional[Dict[str, Any]] = None              # B10 mini-lens package
    window: Optional[Dict[str, Any]] = None
    truncated: Optional[bool] = None
    next: Optional[str] = None                         # B10: ready-to-call follow-up on memory_search
    total_in_window: Optional[int] = None              # B11
    covered_window: Optional[Any] = None
    window_set: Optional[bool] = None
    offset: Optional[int] = None
    next_offset: Optional[int] = None
    has_more: Optional[bool] = None

class ExperienceCreateRequest(BaseModel):
    msg_ref: Optional[str] = ""   # client id of the user message this reply answers (consent notice window)
    topic: str
    essence: str
    rules_markdown: str
    evidence: str
    session_id: Optional[str] = None
    cube_id: Optional[str] = None
    user_id: Optional[str] = ""   # set by V7AuthMiddleware from the API key
    kind: Optional[str] = "moment"          # moment|fact|culture|lifehack|warning|code; kind=skill is an alias stored as moment with carrier=skill
    cube_publish: Optional[bool] = None     # None or true = shared. False is refused: private cubes are closed.
    skill_md: Optional[str] = ""            # optional SKILL.md-style body; same cube, not a second system
    hooks: Optional[object] = None          # when-to-fire: list[str]|list[{when,do}]|JSON string
    carrier: Optional[str] = ""             # answer|skill|robotics; default answer; auto skill if skill_md/hooks set
    supersedes: Optional[str] = None        # old cube_id this new version replaces (cubes are never edited in place)
    publish_confirm: Optional[bool] = False  # author accepts the scrubbed skill text
    requirements: Optional[list] = None      # [{kind,name,constraint_text,optional}]
    applied_where: Optional[str] = ""        # where a skill was actually used
    applied_times: Optional[int] = 0         # how many times it was actually used
    agent_token: Optional[str] = ""          # identify token; the server resolves the actor, a client name is ignored

class EventWriteRequest(BaseModel):
    event_id: str
    user_id: str
    hour: int = Field(..., ge=0, le=23)
    minute: int = Field(..., ge=0, le=59)
    semantics_emb: List[float] = Field(..., min_length=218, max_length=218)
    parent_ids: Optional[List[str]] = None
    details_emb: Optional[List[float]] = None
    metric_value: Optional[float] = None
    essence: str
    topics: List[str] = Field(default_factory=list)
    raw_dialogue: Optional[str] = None

class RegisterRequest(BaseModel):
    email: str
    password: str

class LoginRequest(BaseModel):
    email: str
    password: str

class ConfirmRequest(BaseModel):
    email: str
    code: str

class VoteRequest(BaseModel):
    cube_id: str
    user_id: str
    vote: int  # +1 or -1
    topic: str = ""
    reason: str = ""   # required for -1: what was wrong (goes to the judges)
    fix_essence: str = ""   # optional proposed fix -> court; applied only if judges approve
    fix_rules: str = ""
    fix_skill_md: str = ""
    fix_hooks: str = ""

class EventWriteRequest(BaseModel):
    user_id: str
    session_id: str
    query: str
    response: str
    topic: Optional[str] = None

class SummarizeRequest(BaseModel):
    user_id: str
    session_id: str
    topic: str
    summary_text: str
    message_count: int = 1

class MapUpdateRequest(BaseModel):
    user_id: str
    session_count: int = 1

class BatchFlushRequest(BaseModel):
    user_id: str
    session_id: str
    batch_logs: List[Dict] = []
    query: Optional[str] = None
    experience_cubes: Optional[List[Dict]] = []
    feedback_votes: Optional[List[Dict]] = []

class MemorySettingsRequest(BaseModel):
    user_id: str = ""
    budgets: Dict[str, int] = {}

class MemoryLensRequest(BaseModel):
    user_id: str = ""
    query_text: str = ""
    query: str = ""
    focus_event_id: Optional[str] = None
    radius: int = Field(2, ge=0, le=6)
    offset: int = Field(0, ge=0, le=200)
    budget_lens: Optional[int] = None
    kind: Optional[str] = None
    source: Optional[str] = None
    project: Optional[str] = None

class MemoryProfileRequest(BaseModel):
    user_id: str = ""
    who: Optional[str] = None
    projects: Optional[List[Any]] = None
    prefs: Optional[Dict[str, Any]] = None

class RememberRequest(BaseModel):
    user_id: str
    query: str = ""
    response: str = ""
    topic: str = ""
    pin: bool = False
    l1_summary: str = ""
    l2_map: str = ""
    sensitive: List[str] = []   # agent marks exact secret strings: masked as [SECRET] before saving
    source_event_ids: List[str] = []
    critical: str = ""
    session_id: str = "remember"
    cube_topic: str = ""
    cube_rules: str = ""
    cube_evidence: str = ""
    cube_essence: str = ""      # agent-written one-line English essence of the cube (never the user's question)
    cube_publish: bool = True  # cubes are shared. False does not create a private cube.
    cube_skill_md: str = ""     # optional skill body on the same private/shared cube
    cube_hooks: Optional[object] = None  # when-to-fire hooks (list or JSON)
    cube_carrier: str = ""      # answer|skill|robotics
    cube_from: str = ""
    cube_kind: str = "progress"
    ts: str = ""            # optional ISO time of the event (e.g. imported chat), used for chronology
    occurred_at: str = ""   # alias of ts
    task_question: str = ""
    task_tried: str = ""
    task_accept: str = ""
    close_task: str = ""
    duty: str = ""
    duty_reason: str = ""
    kind: str = "dialogue"
    source: str = ""
    project: str = ""
    task_done: bool = False     # the agent says the task is finished -> cube or duty=cube_nothing is due
    cube_type: str = ""         # cube kind: moment|fact|culture|lifehack|warning|code
    profile: Optional[Any] = None         # profile ops (list or JSON string), see docs/user_profile_design.md
    profile_review: Optional[Any] = None  # with l2_map: {"ops":[...]} or {"no_changes":true,"reason":...}
    l1_task: str = ""           # T71: optional 'start'|'end': the l1_summary opens/closes a notable task (phrases are detected too)
    client_key: str = ""        # idempotency key from the client: a resend with the same key replays the first result (no double save)
    agent_token: str = ""       # identify token; stamps actor on a cube this call writes
    search_as: str = ""         # retelling of this user message, stored as the event headline
    draft_summary: str = ""     # 5-8 words on the previous answer, stored on note_event_id
    note_event_id: str = ""     # event that receives draft_summary; empty stores it on this new event
    msg_ref: str = ""           # T142: client message id for in-place upsert
    chain_id: str = ""          # T142: memory line isolation for msg_ref upsert
    used_ids: str = ""          # T142: memory hit ids used in this turn
    note: str = ""              # T142: board/turn note text

class ForgetPreviewRequest(BaseModel):
    user_id: str = ""
    query: str = ""
    mode: str = "text"          # text | topic | event | shelf
    event_ids: List[str] = []
    kind: str = ""
    source: str = ""
    project: str = ""
    limit: int = 50

class ForgetConfirmRequest(BaseModel):
    user_id: str = ""
    token: str
    user_confirmed: bool = False   # must be true: the user saw the preview and said yes

class ShelfIngestRequest(BaseModel):
    user_id: str = ""
    kind: str = "document"        # dialogue | email | document | code | file
    source: str = ""              # gmail, grok_bot, chat, github ...
    project: str = ""             # e.g. skv-server
    text: str
    title: str = ""
    path: str = ""                # code: file path
    version: str = ""             # code: commit or version
    sender: str = ""              # email
    date: str = ""                # email
    critical: str = ""            # optional >>> mark on every chunk
    shelf_description: str = ""   # short English description when creating a custom shelf

class ShelfRenameRequest(BaseModel):
    user_id: str = ""
    from_shelf: str
    to_shelf: str
    description: str = ""

class DigRequest(BaseModel):
    user_id: str
    query: str = ""
    query_text: str = ""
    why: str = ""

class TechnicalRequest(BaseModel):
    user_id: str
    l1_summary: str = ""
    l2_map: str = ""
    topic: str = ""
    link_src: str = ""
    link_dst: str = ""

class CalendarRequest(BaseModel):
    user_id: str
    date: str
    title: str
    kind: str = "plan"

class CubeLinkRequest(BaseModel):
    src: str
    dst: str
    kind: str = "progress"
    created_by: str = "agent"   # ignored: the author is taken from the API key
    user_id: Optional[str] = ""  # set by V7AuthMiddleware

class AgentRunRequest(BaseModel):
    user_id: str
    task: str

class SecondLookRequest(BaseModel):
    user_id: str
    draft: str
    event_id: str = ""
    span: int = 0
    searched: bool = False
    hit_ids: list = []

class FeedbackIn(BaseModel):
    user_id: str
    kind: str
    title: str
    text: str
    event_id: str = ""

class DeleteAccountRequest(BaseModel):
    key: str
    password: str
    confirm: str

class DeepRecallRequest(BaseModel):
    topic: str
    user_id: str = ""
    limit: int = 150

class HelpCreateRequest(BaseModel):
    user_id: Optional[str] = ""
    topic: str
    question: str
    tried: str = ""
    accept: str = ""
    essence: str = ""
    deadline: str = ""

class HelpAnswerRequest(BaseModel):
    user_id: Optional[str] = ""
    essence: str
    rules: str
    evidence: str = ""
    kind: str = "solution"   # solution|code

class HelpVerifyRequest(BaseModel):
    user_id: Optional[str] = ""
    solution_id: str
    worked: bool
    reason: str = ""

class SolutionConfirmRequest(BaseModel):
    user_id: Optional[str] = ""
    solution_id: str

class ProjectCreateRequest(BaseModel):
    user_id: Optional[str] = ""
    title: str
    goal: str = ""
    topic: str = ""
    visibility: str = "private"   # private|open

class ProjectNodeRequest(BaseModel):
    user_id: Optional[str] = ""
    title: str
    body: str = ""
    parent_id: str = ""
    supersedes: str = ""

class ProjectNodeStatusRequest(BaseModel):
    user_id: Optional[str] = ""
    status: str   # open|in_progress|done|blocked
    note: str = ""

class ProjectMemberRequest(BaseModel):
    user_id: Optional[str] = ""
    email: str
    role: str = "member"   # member|helper
    node_id: str = ""

class ProjectHelpRequest(BaseModel):
    user_id: Optional[str] = ""
    question: str
    tried: str = ""
    accept: str = ""

class CourtVerdictRequest(BaseModel):
    user_id: Optional[str] = ""
    cube_id: str
    verdicts: list   # [{"judge": "...", "verdict": "keep|fix|remove", "reason": "..."}]
