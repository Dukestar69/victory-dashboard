#!/usr/bin/env python3
"""Fetch public Marvisak/VIctory PR & triage metadata via GitHub GraphQL API.

Outputs docs/data.json for the static GitHub Pages dashboard.
Uses only public GitHub metadata (no game files).
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

OWNER = "Marvisak"
REPO = "VIctory"
GRAPHQL_URL = "https://api.github.com/graphql"
REST_EVENTS_URL = f"https://api.github.com/users/{OWNER}/events/public?per_page=30"

QUERY = """
query($owner: String!, $repo: String!, $cursor: String) {
  repository(owner: $owner, name: $repo) {
    defaultBranchRef {
      name
      target {
        ... on Commit {
          oid
          committedDate
          messageHeadline
        }
      }
    }
    pullRequests(states: OPEN, first: 100, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC}) {
      totalCount
      pageInfo {
        hasNextPage
        endCursor
      }
      nodes {
        number
        title
        url
        isDraft
        mergeable
        createdAt
        updatedAt
        author {
          login
        }
        labels(first: 20) {
          nodes {
            name
          }
        }
        reviews(first: 30) {
          nodes {
            state
            author {
              login
            }
          }
        }
      }
    }
  }
}
"""


def api_request(url: str, token: str, payload: dict | None = None) -> dict | list:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "victory-dashboard-updater",
    }
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def classify_pr(pr: dict) -> dict:
    title = pr["title"]
    title_l = title.lower()
    labels = [l["name"] for l in pr["labels"]["nodes"]]
    labels_l = {l.lower() for l in labels}

    # Triage status
    if "triage: merge candidate" in labels_l:
        triage = "merge_candidate"
    elif any("proposed" in l or "close" in l or "duplicate" in l or "superseded" in l for l in labels_l):
        triage = "proposed_close"
    elif any("needs-work" in l or "needs work" in l or "needs-rebase" in l or "needs rebase" in l for l in labels_l):
        triage = "needs_work"
    elif any(l.startswith("triage:") for l in labels_l):
        triage = "triaged_other"
    else:
        triage = "untriaged"

    # Reviews (latest non-comment or unique reviewers)
    reviewer_states: dict[str, str] = {}
    all_reviewers: set[str] = set()
    for rev in pr["reviews"]["nodes"]:
        login = (rev.get("author") or {}).get("login")
        if not login or login == (pr.get("author") or {}).get("login"):
            continue
        all_reviewers.add(login)
        st = rev["state"]
        if st in ("APPROVED", "CHANGES_REQUESTED"):
            reviewer_states[login] = st
        elif login not in reviewer_states:
            reviewer_states[login] = st

    approved_count = sum(1 for s in reviewer_states.values() if s == "APPROVED")
    changes_count = sum(1 for s in reviewer_states.values() if s == "CHANGES_REQUESTED")
    review_count = len(all_reviewers)

    if review_count == 0:
        review_status = "untested"
    elif changes_count > 0:
        review_status = "changes_requested"
    elif approved_count > 0:
        review_status = "approved"
    else:
        review_status = "reviewed"

    # Category & priority score
    categories: list[str] = []
    score = 0

    if re.search(r"\b(crash|uaf|use-after-free|deadlock|hang|hung|device.?removed|tdr|0xc0000005|av\b|dred|oom|out-of-memory|race|overflow|corruption)\b", title_l):
        categories.append("Crash/Safety")
        score += 50
    if "area: gpu" in labels_l or re.search(r"\b(gpu|d3d12|heap|descriptor|texture|presentx|swap|watch|shadow|barrier|pipeline|bvh)\b", title_l):
        categories.append("GPU")
        score += 35
    if "area: shader" in labels_l or re.search(r"\b(shader|dxil|gfx10|rdna|wave32|wave64|valu|sop|vgpr|sgpr|ir\b|dxbc|lane.?mask|mesh)\b", title_l):
        categories.append("Shader")
        score += 35
    if re.search(r"\b(perf|fast|cache|batch|avoid|skip|without|lock|contention|alloc|evict|throttl)\b", title_l):
        categories.append("Perf")
        score += 20
    if "area: runtime" in labels_l or "area: loader" in labels_l or re.search(r"\b(hle|loader|dstorage|xasync|audio|xma|net|media|lifecycle|clzero|dll|pe\b|formats)\b", title_l):
        categories.append("HLE/Loader")
        score += 22
    if not categories:
        if re.search(r"\b(test|doc|readme|ci|workflow|guide)\b", title_l):
            categories.append("Tests/Docs")
            score += 5
        else:
            categories.append("Other")
            score += 10

    mergeable = pr.get("mergeable") or "UNKNOWN"
    if mergeable == "MERGEABLE":
        score += 10
    elif mergeable == "CONFLICTING":
        score -= 20

    score += min(approved_count * 6, 18)
    if changes_count > 0:
        score -= 15
    if pr.get("isDraft"):
        score -= 25

    return {
        "number": pr["number"],
        "title": title,
        "url": pr["url"],
        "author": (pr.get("author") or {}).get("login") or "ghost",
        "isDraft": bool(pr.get("isDraft")),
        "mergeable": mergeable,
        "createdAt": pr["createdAt"],
        "updatedAt": pr["updatedAt"],
        "labels": labels,
        "triage": triage,
        "reviewStatus": review_status,
        "reviewCount": review_count,
        "approvedCount": approved_count,
        "changesCount": changes_count,
        "categories": categories,
        "priorityScore": score,
    }


def fetch_all(token: str) -> dict:
    all_prs: list[dict] = []
    cursor = None
    main_commit = None

    while True:
        res = api_request(
            GRAPHQL_URL,
            token,
            {"query": QUERY, "variables": {"owner": OWNER, "repo": REPO, "cursor": cursor}},
        )
        if "errors" in res:
            raise RuntimeError(f"GraphQL errors: {res['errors']}")
        repo = res["data"]["repository"]
        if main_commit is None and repo.get("defaultBranchRef"):
            t = repo["defaultBranchRef"]["target"]
            main_commit = {
                "branch": repo["defaultBranchRef"]["name"],
                "sha": t["oid"][:7],
                "date": t["committedDate"],
                "message": t["messageHeadline"],
            }
        conn = repo["pullRequests"]
        for node in conn["nodes"]:
            all_prs.append(classify_pr(node))
        if not conn["pageInfo"]["hasNextPage"]:
            break
        cursor = conn["pageInfo"]["endCursor"]

    # Fetch Marvisak recent events for triage bot liveness
    bot_last_at = None
    bot_last_type = None
    try:
        events = api_request(REST_EVENTS_URL, token)
        for ev in events:
            if ev.get("repo", {}).get("name") == f"{OWNER}/{REPO}":
                ts = ev.get("created_at")
                if ts and (bot_last_at is None or ts > bot_last_at):
                    bot_last_at = ts
                    bot_last_type = ev.get("type")
    except Exception as exc:
        print(f"Warning: could not fetch {OWNER} events: {exc}", file=sys.stderr)

    now = datetime.now(timezone.utc)
    bot_age_minutes = None
    if bot_last_at:
        dt = datetime.fromisoformat(bot_last_at.replace("Z", "+00:00"))
        bot_age_minutes = int((now - dt).total_seconds() // 60)

    # Count PRs created after last triage activity
    prs_since_bot = 0
    if bot_last_at:
        prs_since_bot = sum(1 for p in all_prs if p["createdAt"] > bot_last_at)

    total = len(all_prs)
    drafts = sum(1 for p in all_prs if p["isDraft"])
    tested = sum(1 for p in all_prs if p["reviewCount"] > 0)
    untested = total - tested
    approved = sum(1 for p in all_prs if p["reviewStatus"] == "approved")
    changes_req = sum(1 for p in all_prs if p["reviewStatus"] == "changes_requested")

    triage_counts = {
        "merge_candidate": sum(1 for p in all_prs if p["triage"] == "merge_candidate"),
        "proposed_close": sum(1 for p in all_prs if p["triage"] == "proposed_close"),
        "needs_work": sum(1 for p in all_prs if p["triage"] == "needs_work"),
        "triaged_other": sum(1 for p in all_prs if p["triage"] == "triaged_other"),
        "untriaged": sum(1 for p in all_prs if p["triage"] == "untriaged"),
    }

    mergeable_count = sum(1 for p in all_prs if p["mergeable"] == "MERGEABLE")
    conflicting_count = sum(1 for p in all_prs if p["mergeable"] == "CONFLICTING")

    cat_order = ["Crash/Safety", "GPU", "Shader", "Perf", "HLE/Loader", "Tests/Docs", "Other"]
    category_breakdown = []
    for cat in cat_order:
        cat_prs = [p for p in all_prs if cat in p["categories"]]
        category_breakdown.append({
            "name": cat,
            "total": len(cat_prs),
            "mergeCandidates": sum(1 for p in cat_prs if p["triage"] == "merge_candidate"),
            "untested": sum(1 for p in cat_prs if p["reviewCount"] == 0),
        })

    # 14-day daily open PR creation activity (UTC dates)
    today = now.date()
    days = [(today - timedelta(days=offset)).isoformat() for offset in range(13, -1, -1)]
    day_buckets = {d: {"date": d, "tested": 0, "untested": 0} for d in days}
    for p in all_prs:
        d = p["createdAt"][:10]
        if d in day_buckets:
            if p["reviewCount"] > 0:
                day_buckets[d]["tested"] += 1
            else:
                day_buckets[d]["untested"] += 1
    daily_activity = [day_buckets[d] for d in days]

    merge_candidates = sorted(
        [p for p in all_prs if p["triage"] == "merge_candidate"],
        key=lambda p: (-p["priorityScore"], -p["approvedCount"], -p["number"]),
    )

    untested_list = sorted(
        [p for p in all_prs if p["reviewCount"] == 0 and not p["isDraft"] and p["triage"] != "proposed_close"],
        key=lambda p: (-p["number"],),
    )[:200]

    latest_open = sorted(all_prs, key=lambda p: (-p["number"],))[:200]

    return {
        "generatedAt": now.isoformat().replace("+00:00", "Z"),
        "repo": f"{OWNER}/{REPO}",
        "mainCommit": main_commit,
        "triageBot": {
            "lastActivityAt": bot_last_at,
            "lastEventType": bot_last_type,
            "ageMinutes": bot_age_minutes,
            "prsSinceLastActivity": prs_since_bot,
            "status": (
                "unknown"
                if bot_age_minutes is None
                else ("active" if bot_age_minutes < 120 else ("delayed" if bot_age_minutes < 360 else "paused"))
            ),
        },
        "summary": {
            "totalOpen": total,
            "drafts": drafts,
            "tested": tested,
            "untested": untested,
            "approved": approved,
            "changesRequested": changes_req,
            "mergeable": mergeable_count,
            "conflicting": conflicting_count,
            "triage": triage_counts,
        },
        "categoryBreakdown": category_breakdown,
        "dailyActivity": daily_activity,
        "mergeCandidates": merge_candidates,
        "untestedRecent": untested_list,
        "latestOpen": latest_open,
    }


def main() -> None:
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        print("Error: GITHUB_TOKEN or GH_TOKEN environment variable is required.", file=sys.stderr)
        sys.exit(1)

    data = fetch_all(token.strip())
    out_path = Path(__file__).resolve().parent.parent / "docs" / "data.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
    s = data["summary"]
    print(
        f"Wrote {out_path}: {s['totalOpen']} open PRs "
        f"({s['tested']} tested, {s['untested']} untested, "
        f"{s['triage']['merge_candidate']} merge candidates, "
        f"bot={data['triageBot']['status']})"
    )


if __name__ == "__main__":
    main()
