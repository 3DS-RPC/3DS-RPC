"""User-Agent substrings rejected before routing (matched case-insensitively).

Each entry maps a User-Agent substring to the abuse reason returned to the
client and used to explain the block in one place.
"""

BLOCKED_USER_AGENTS: dict[str, str] = {
    'Bytespider': 'repeated invalid friend code requests and status alert spam, acting as a denial-of-service',
}
