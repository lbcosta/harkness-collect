#!/usr/bin/env python3
"""Coleta comentários e reviews de issues/PRs públicos listados em targets.tsv.

Roda no GitHub Actions com o GITHUB_TOKEN do próprio repositório (só lê dados
públicos). Grava um JSONL por repositório em data/ e faz commit a cada repo,
para que uma execução interrompida possa ser retomada sem perder o que já veio.

Somente biblioteca padrão. Tenta GraphQL; se o token não puder usar GraphQL em
repositórios de terceiros, cai para a API REST.
"""
import calendar, csv, json, os, subprocess, sys, time, urllib.request, urllib.error

TOKEN = os.environ.get("GITHUB_TOKEN", "")
API = "https://api.github.com"
MAX_COMMENT_PAGES = 5          # até 500 comentários por item
COMMIT_EVERY_REPO = os.environ.get("NO_COMMIT") != "1"
DATA = "data"
os.makedirs(DATA, exist_ok=True)

def _req(url, body=None, accept="application/vnd.github+json"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method="POST" if data else "GET")
    req.add_header("Authorization", f"Bearer {TOKEN}")
    req.add_header("Accept", accept)
    req.add_header("User-Agent", "harkness-collect")
    for attempt in range(6):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode()), dict(r.headers)
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:300]
            if e.code in (403, 429) and ("rate limit" in msg.lower() or "secondary" in msg.lower()):
                reset = int(e.headers.get("x-ratelimit-reset", time.time() + 60))
                wait = max(60, reset - int(time.time()) + 5) if "secondary" not in msg.lower() else 120
                print(f"  rate limited, sleeping {wait}s", flush=True); time.sleep(min(wait, 3700)); continue
            if e.code in (502, 503, 504):
                time.sleep(10 * (attempt + 1)); continue
            raise RuntimeError(f"HTTP {e.code} {url}: {msg}")
        except urllib.error.URLError:
            time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"giving up on {url}")

GQL = """
query($owner:String!,$name:String!,$n:Int!,$after:String){
  rateLimit{ remaining resetAt cost }
  repository(owner:$owner,name:$name){
    issueOrPullRequest(number:$n){
      __typename
      ... on Issue { number title url state stateReason createdAt closedAt body
        author{login} authorAssociation labels(first:20){nodes{name}}
        reactionGroups{content reactors{totalCount}}
        comments(first:100,after:$after){ totalCount pageInfo{hasNextPage endCursor}
          nodes{ author{login} authorAssociation createdAt body reactionGroups{content reactors{totalCount}} } } }
      ... on PullRequest { number title url state merged mergedAt createdAt closedAt body
        additions deletions changedFiles author{login} authorAssociation labels(first:20){nodes{name}}
        reactionGroups{content reactors{totalCount}}
        comments(first:100,after:$after){ totalCount pageInfo{hasNextPage endCursor}
          nodes{ author{login} authorAssociation createdAt body reactionGroups{content reactors{totalCount}} } }
        reviews(first:50){ totalCount nodes{ author{login} authorAssociation state submittedAt body
          comments(first:30){ nodes{ path body createdAt author{login} } } } } }
    }
  }
}"""

def via_graphql(owner, name, n):
    item, comments, after = None, [], None
    for _ in range(MAX_COMMENT_PAGES):
        res, _h = _req(f"{API}/graphql", {"query": GQL, "variables": {"owner": owner, "name": name, "n": n, "after": after}})
        if res.get("errors"):
            raise RuntimeError("GQL " + json.dumps(res["errors"])[:300])
        rl = res["data"]["rateLimit"]
        if rl["remaining"] < 30:
            reset = calendar.timegm(time.strptime(rl["resetAt"], "%Y-%m-%dT%H:%M:%SZ"))
            wait = max(30, int(reset - time.time()) + 10)
            print(f"  graphql budget low ({rl['remaining']}), sleeping {wait}s", flush=True); time.sleep(min(wait, 3700))
        node = res["data"]["repository"]["issueOrPullRequest"]
        if node is None:
            return None
        if item is None:
            item = node
        comments += node["comments"]["nodes"]
        pi = node["comments"]["pageInfo"]
        if not pi["hasNextPage"]:
            break
        after = pi["endCursor"]
        time.sleep(0.5)
    item["comments"] = {"totalCount": item["comments"]["totalCount"], "nodes": comments}
    item["_source"] = "graphql"
    return item

GQL_DISC = """
query($q:String!,$after:String){
  rateLimit{ remaining resetAt cost }
  search(query:$q, type:DISCUSSION, first:20, after:$after){
    discussionCount pageInfo{hasNextPage endCursor}
    nodes{ ... on Discussion { number title url createdAt body upvoteCount
      author{login} authorAssociation category{name} answer{ author{login} body }
      comments(first:40){ totalCount nodes{ author{login} authorAssociation createdAt body upvoteCount
        replies(first:10){ nodes{ author{login} authorAssociation createdAt body } } } } } }
  }
}"""

def discussions(query, pages=3):
    """Busca discussões (GitHub Discussions) por consulta; tenta ordenar por comentários."""
    out = []
    for q in (f"{query} sort:comments-desc", query):
        try:
            after = None
            for _ in range(pages):
                res, _h = _req(f"{API}/graphql", {"query": GQL_DISC, "variables": {"q": q, "after": after}})
                if res.get("errors"):
                    raise RuntimeError("GQL " + json.dumps(res["errors"])[:300])
                s = res["data"]["search"]
                out += [dict(n, __typename="Discussion", _query=q) for n in s["nodes"] if n]
                if not s["pageInfo"]["hasNextPage"]:
                    break
                after = s["pageInfo"]["endCursor"]
                time.sleep(1)
            return out
        except RuntimeError as e:
            print(f"  discussions query failed ({str(e)[:120]}); retrying without sort", flush=True)
            out = []
    return out

def via_rest(owner, name, n):
    base = f"{API}/repos/{owner}/{name}"
    issue, _ = _req(f"{base}/issues/{n}")
    comments = []
    for page in range(1, MAX_COMMENT_PAGES + 1):
        batch, _ = _req(f"{base}/issues/{n}/comments?per_page=100&page={page}")
        comments += batch
        if len(batch) < 100:
            break
    item = {"__typename": "PullRequest" if issue.get("pull_request") else "Issue", "number": n,
            "title": issue["title"], "url": issue["html_url"], "state": issue["state"],
            "stateReason": issue.get("state_reason"), "createdAt": issue["created_at"], "closedAt": issue["closed_at"],
            "body": issue.get("body"), "author": {"login": (issue.get("user") or {}).get("login")},
            "authorAssociation": issue.get("author_association"),
            "labels": {"nodes": [{"name": l["name"]} for l in issue.get("labels", [])]},
            "reactions": issue.get("reactions"),
            "comments": {"totalCount": issue.get("comments"), "nodes": [
                {"author": {"login": (c.get("user") or {}).get("login")}, "authorAssociation": c.get("author_association"),
                 "createdAt": c["created_at"], "body": c.get("body"), "reactions": c.get("reactions")} for c in comments]},
            "_source": "rest"}
    if issue.get("pull_request"):
        pr, _ = _req(f"{base}/pulls/{n}")
        item.update({"merged": pr.get("merged"), "mergedAt": pr.get("merged_at"), "additions": pr.get("additions"),
                     "deletions": pr.get("deletions"), "changedFiles": pr.get("changed_files")})
        reviews, _ = _req(f"{base}/pulls/{n}/reviews?per_page=100")
        rcomments, _ = _req(f"{base}/pulls/{n}/comments?per_page=100")
        item["reviews"] = {"nodes": [{"author": {"login": (r.get("user") or {}).get("login")}, "authorAssociation": r.get("author_association"),
                                      "state": r.get("state"), "submittedAt": r.get("submitted_at"), "body": r.get("body")} for r in reviews]}
        item["reviewComments"] = [{"path": c.get("path"), "body": c.get("body"), "createdAt": c.get("created_at"),
                                   "author": {"login": (c.get("user") or {}).get("login")}} for c in rcomments]
    return item

def git(*args):
    subprocess.run(["git", *args], check=False)

def commit(msg):
    if not COMMIT_EVERY_REPO:
        return
    git("add", DATA)
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        return
    git("-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-q", "-m", msg)
    branch = os.environ.get("GITHUB_REF_NAME", "HEAD")
    for _ in range(3):
        if subprocess.run(["git", "push", "-q", "origin", f"HEAD:{branch}"]).returncode == 0:
            return
        git("pull", "-q", "--rebase", "origin", branch)

def main():
    with open("targets.tsv") as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    by_repo, disc = {}, {}
    for r in rows:
        if r["type"] == "discussions":
            disc.setdefault(r["repo"], []).append((r["number"], r["title"]))
        else:
            by_repo.setdefault(r["repo"], []).append(int(r["number"]))
    mode = "graphql"
    status = {}
    for repo, queries in disc.items():
        owner, name = repo.split("/")
        out = os.path.join(DATA, f"{owner}__{name}.discussions.jsonl")
        if os.path.exists(out):
            continue
        items, seen = [], set()
        for _key, q in queries:
            for d in discussions(q):
                if d["number"] not in seen:
                    seen.add(d["number"]); d["_repo"] = repo; items.append(d)
        with open(out, "w") as f:
            for d in items:
                f.write(json.dumps(d, ensure_ascii=False) + "\n")
        status[repo + " (discussions)"] = {"fetched_now": len(items)}
        commit(f"data: {repo} discussions ({len(items)})")
    for repo, numbers in by_repo.items():
        owner, name = repo.split("/")
        out = os.path.join(DATA, f"{owner}__{name}.jsonl")
        done = set()
        if os.path.exists(out):
            with open(out) as f:
                for line in f:
                    try: done.add(json.loads(line)["number"])
                    except Exception: pass
        todo = [n for n in numbers if n not in done]
        print(f"{repo}: {len(todo)} to fetch ({len(done)} already)", flush=True)
        ok = err = 0
        with open(out, "a") as f:
            for n in todo:
                try:
                    try:
                        item = via_graphql(owner, name, n) if mode == "graphql" else via_rest(owner, name, n)
                    except RuntimeError as e:
                        if mode == "graphql" and ("GQL" in str(e) or "HTTP 40" in str(e)):
                            print(f"  graphql failed ({str(e)[:120]}); switching to REST", flush=True)
                            mode = "rest"
                            item = via_rest(owner, name, n)
                        else:
                            raise
                    if item is None:
                        err += 1; continue
                    item["_repo"] = repo
                    f.write(json.dumps(item, ensure_ascii=False) + "\n"); f.flush()
                    ok += 1
                except Exception as e:
                    err += 1
                    print(f"  {repo}#{n}: {str(e)[:200]}", flush=True)
                time.sleep(0.8)
        status[repo] = {"fetched_now": ok, "errors": err, "already": len(done), "mode": mode}
        with open(os.path.join(DATA, "_status.json"), "w") as sf:
            json.dump(status, sf, indent=1)
        commit(f"data: {repo} ({ok} itens, {err} erros)")
    print(json.dumps(status, indent=1))

if __name__ == "__main__":
    main()
