"""robots.txt, read the way the internet's standard says to (RFC 9309). No network, no files.

A website's robots.txt says which of its pages robots may open. scrape.py downloads it and asks
`parse(text).can_fetch("FoodishBot", url)` before opening any page.

Until Dec 2026 this used Python's built-in reader, which is older than the standard:
  * it doesn't know `*` (anything) and `$` (end of the address), which most site builders use
    ("Disallow: /*?sort=", "Disallow: /*.pdf$"): those rules were ignored, so pages a site had asked
    robots not to open were opened;
  * it takes the first rule that fits, not the most specific one, so "Disallow: /" followed by
    "Allow: /specials" blocked the specials page;
  * it treated rules written for any robot whose name is part of ours ("bot") as ours;
  * a file saved from Windows Notepad starts with an invisible mark, which hid its first line, and
    with it the whole first set of rules.

The rules that matter here:
  * A file is groups: one or more "User-agent:" lines, then that group's "Allow:" / "Disallow:" lines.
  * We follow the groups that name us (FoodishBot, any letter case). If none does, the groups for "*".
    If there are none of those either, everything is allowed.
  * For an address, the rule with the longest matching pattern wins; if an Allow and a Disallow are
    equally long, Allow wins. An empty "Disallow:" allows everything. /robots.txt itself is always allowed.
  * In a pattern `*` stands for any run of characters and a `$` at the end means "the address ends here".
    Everything else must match from the start of the path (the part after the site's name, with its "?…").
"""
from __future__ import annotations

from urllib.parse import quote, unquote, urlsplit

MAX_RULES = 5000     # rules kept per group; a file is cut at 500,000 characters before it gets here
MAX_PATTERN = 2000   # a longer pattern than this is left out (no real address is that long)
_SAFE = "/*$?=&:@!+,;~'()[]-._"


def _same_spelling(text: str) -> str:
    """One spelling for an address or a pattern: 'caf%c3%a9', 'caf%C3%A9' and 'café' all become 'caf%C3%A9'."""
    return quote(unquote(text, errors="surrogateescape"), safe=_SAFE, errors="surrogateescape")


def _matches(pattern: str, path: str) -> bool:
    """Does `pattern` (with * and a closing $) fit the start of `path`? Straight left-to-right search, so a
    pattern with many stars can't make it slow."""
    ends_here = pattern.endswith("$")
    if ends_here:
        pattern = pattern[:-1]
    parts = pattern.split("*")
    if not path.startswith(parts[0]):
        return False
    at = len(parts[0])
    if len(parts) == 1:
        return at == len(path) if ends_here else True
    for part in parts[1:-1]:
        found = path.find(part, at)
        if found < 0:
            return False
        at = found + len(part)
    last = parts[-1]
    if ends_here:
        return len(path) - len(last) >= at and path.endswith(last)
    return path.find(last, at) >= 0


class Rules:
    """The rules of one robots.txt. `groups` maps a robot's name (lower case, or "*") to its (allow?, pattern) list."""

    def __init__(self, groups: dict[str, list[tuple[bool, str]]]):
        self.groups = groups

    def rules_for(self, agent: str) -> list[tuple[bool, str]]:
        return self.groups.get(agent.lower()) or self.groups.get("*") or []

    def can_fetch(self, agent: str, url: str) -> bool:
        try:
            p = urlsplit(url)
        except ValueError:
            return False
        path = _same_spelling((p.path or "/") + ("?" + p.query if p.query else ""))
        if path == "/robots.txt":
            return True
        best_len, verdict = -1, True
        for allow, pattern in self.rules_for(agent):
            if len(pattern) < best_len or (len(pattern) == best_len and not allow):
                continue  # a shorter rule can't win, and Allow wins a tie
            if _matches(pattern, path):
                best_len, verdict = len(pattern), allow
        return verdict


def parse(text: str) -> Rules:
    """The rules in a robots.txt's text. Lines that aren't rules (Sitemap, Crawl-delay, a stray web page) are
    skipped, so anything that isn't a robots.txt at all ends up allowing everything, as the standard says."""
    groups: dict[str, list[tuple[bool, str]]] = {}
    current: list[str] = []      # the robots the group being read is for
    naming = False               # the last rule-ish line was a User-agent line (so the next one joins it)
    for line in text.lstrip("\ufeff").removeprefix("ï»¿").splitlines():  # the Notepad mark, read either way
        line = line.split("#", 1)[0].strip()
        key, colon, value = line.partition(":")
        if not colon:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent":
            name = value.split("/")[0].strip().lower()  # "FoodishBot/1.0" names FoodishBot
            if not naming:
                current = []
            if name:
                current.append(name)
                groups.setdefault(name, [])
            naming = True
        elif key in ("allow", "disallow"):
            naming = False
            if not value or len(value) > MAX_PATTERN:
                continue  # an empty Disallow allows everything: no rule needed
            pattern = _same_spelling(value if value.startswith(("/", "*")) else "/" + value)
            while "**" in pattern:
                pattern = pattern.replace("**", "*")
            for name in current:
                if len(groups[name]) < MAX_RULES:
                    groups[name].append((key == "allow", pattern))
        # any other line (Sitemap, Crawl-delay, Host…) neither starts nor ends a group
    return Rules(groups)
