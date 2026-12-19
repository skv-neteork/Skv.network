"""Initial two-way memory sync for a new agent on an existing SKV line.

One constant. REST and MCP step_zero import it. Keep it short: page 1 budgets
(REST JSON ~14 KB, MCP local page-1 ~7300 chars, pack text 11 KB).
"""

MEMORY_SYNC = (
    "INITIAL MEMORY SYNC:\n"
    "Read SKV first (step_zero + first turn) before writing your own memory. Avoid duplicates.\n"
    "Reconcile in 3 buckets: (a) only in your memory (lasting facts, rules, open tasks) -> save to SKV "
    "(profile, critical, board, or memory_import_text for past chats); (b) only in SKV -> adopt it; "
    "(c) conflicts -> newer dated fact wins when dates are clear, else ask the user; never overwrite silently.\n"
    "Secrets (passwords, keys, tokens) -> vault only ([vault:name]); never plain memory, notes, or profile.\n"
    "Ongoing: SKV is the shared source of truth on this line; your built-in memory is a local mirror.\n"
)

# Soft cap so the block stays on page 1 and does not bloat light packs if reused.
MEMORY_SYNC_MAX_CHARS = 900
