"""Opt-in Reddit search and thread reader for product research. Stdlib only.

Reads Reddit as the user's own logged-in account, and only if they said yes once. The answer
and the login are kept in ~/.config/product-research/reddit.json (readable by the user only),
outside the skill folder, so updating the skill keeps them. Without a working login no search
or thread is requested. The session method follows mvanhorn/last30days-skill (MIT).

  python reddit.py status                         what to do about Reddit in this run
  python reddit.py choose yes|no                  save the user's answer; "no" also deletes the login
  python reddit.py login                          run by the user in their own terminal
  python reddit.py search "all-clad d3" --sub cookware --time year --sort top
  python reddit.py thread 1abcd2e --top 25        (id or thread URL)
  python reddit.py selftest
"""
import argparse
import contextlib
import getpass
import html
import http.client
import io
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
REDDIT = "https://www.reddit.com"
CONFIG = Path.home() / ".config" / "product-research" / "reddit.json"
PAUSE = 2  # seconds before each request, so the account never sends a burst

TRACKER = re.compile(r'<search-telemetry-tracker\b[^>]*?\bdata-faceplate-tracking-context="([^"]*)"')
HREF = re.compile(r'<a\b[^>]*?data-testid="post-title"[^>]*?\bhref="([^"]*)"'
                  r'|<a\b[^>]*?\bhref="([^"]*)"[^>]*?data-testid="post-title"')
TIMEAGO = re.compile(r'<faceplate-timeago\b[^>]*?\bts="([^"]+)"')
COUNTER = re.compile(r'<faceplate-number\b[^>]*?\bnumber="(\d+)"[^>]*>\s*</faceplate-number>\s*(vote|comment)')
NEXT = re.compile(r'<faceplate-partial\b[^>]*?\bsrc="([^"]*/svc/shreddit/[^"]*search/[^"]*)"')
# a page served to a logged-in account carries one of these (new and old Reddit)
LOGGED_IN = re.compile(r'\buser-logged-in\b(?!="false")|class="[^"]*\bloggedin\b[^"]*"')
PUBLIC = ("public", "restricted", "archived")  # subreddit types anyone can read

# the command as the user types it; double quotes work in PowerShell, macOS and Linux shells
LOGIN = f'{"python" if os.name == "nt" else "python3"} "{Path(__file__).resolve()}" login'
TERMINAL = {"darwin": "press Cmd+Space, type Terminal and press Enter",
            "win32": "open the Start menu, type PowerShell and press Enter"}.get(sys.platform, "open your terminal app")
WALKTHROUGH = f"""Pass these steps on to the user, with the command in a code block of its own:
1. In your usual browser, make sure you are logged in to reddit.com.
2. Open a terminal on this computer: {TERMINAL}.
3. Paste this command there and press Enter:
{LOGIN}
4. It then shows how to copy your Reddit login from the browser. Paste that into the terminal, not into this chat.
5. When it says "logged in", come back here and say so."""

STATUS = {
    "ask": "The user has never been asked. Ask the question in SKILL.md once, then save the answer with: choose yes|no",
    "off": "The user said no. Skip Reddit and don't ask about it.",
    "ready": "Logged in. Read reddit.md (next to SKILL.md) and use Reddit in this run.",
    "not-logged-in": "The user said yes, but the login is missing or has expired. Skip Reddit and don't ask again. Say in "
                     "one line of the answer that it was skipped, and that running this in their own terminal turns it "
                     "back on (if they want help with it, choose yes prints the full steps again):\n" + LOGIN,
    "unreachable": "Reddit can't be reached from here or isn't answering. Skip it in this run and don't ask about it.",
}


class NotLoggedIn(Exception):
    """There is no login, or Reddit no longer honours it."""


class Unreachable(Exception):
    """The network, or Reddit itself, did not give a usable answer."""


class StayOnReddit(urllib.request.HTTPRedirectHandler):
    """urllib resends the Cookie header wherever a redirect points, so refuse any other host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urllib.parse.urlsplit(newurl)
        host = u.hostname or ""
        if u.scheme != "https" or not (host == "reddit.com" or host.endswith(".reddit.com")):
            raise Unreachable(f"Reddit redirected to another host ({host})")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def load():
    try:
        saved = json.loads(CONFIG.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:  # never treat a damaged file as "not asked yet"
        sys.exit(f"could not read {CONFIG}: {type(e).__name__}. Skip Reddit in this run and tell the user.")
    return saved if isinstance(saved, dict) else {}


def save(settings):
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=CONFIG.parent)  # created readable by the user only
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(settings, f)
    os.replace(tmp, CONFIG)


def get(url, accept, cookie, retries=1):
    """Body of one page, read as the logged-in user."""
    time.sleep(PAUSE)
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept": accept, "Accept-Language": "en-US,en;q=0.9", "Cookie": f"reddit_session={cookie}"})
    try:
        with urllib.request.build_opener(StayOnReddit).open(req, timeout=25) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 429 and retries:
            time.sleep(20)
            return get(url, accept, cookie, retries - 1)
        if e.code == 403:
            try:  # a private subreddit answers 403 with a JSON reason; a refused login answers with a page
                reason = json.loads(e.read()).get("reason")
            except (ValueError, AttributeError):
                reason = None
            if reason:
                sys.exit(f"Reddit won't show this one ({reason}): {url}")
        if e.code in (401, 403):
            raise NotLoggedIn(f"HTTP {e.code}")
        if e.code == 404:
            sys.exit(f"not found on Reddit: {url}")
        raise Unreachable(f"HTTP {e.code}")
    except (OSError, http.client.HTTPException) as e:  # URLError, timeouts and dropped connections
        raise Unreachable(str(getattr(e, "reason", e)))


def login_cookie():
    settings = load()
    if not settings.get("use"):
        word = "off" if "use" in settings else "ask"
        sys.exit(f"{word}: {STATUS[word]}")
    if not settings.get("cookie"):
        raise NotLoggedIn("no login saved")
    return settings["cookie"]


def search_page(cookie, query, sub=None, when="all", sort="relevance", cursor=None):
    """One page of Reddit's own post search, checked to be a logged-in page."""
    path = f"/svc/shreddit/r/{urllib.parse.quote(sub, safe='')}/search/" if sub else "/svc/shreddit/search/"
    params = [("q", query), ("type", "posts"), ("t", when), ("sort", sort)] + ([("cursor", cursor)] if cursor else [])
    text = get(f"{REDDIT}{path}?{urllib.parse.urlencode(params)}", "text/html", cookie)
    if not LOGGED_IN.search(text):
        raise NotLoggedIn("Reddit served a logged-out page")
    return text


def reachable():
    """Whether this network lets anything through to Reddit. Any HTTP answer counts, even a refusal."""
    try:
        urllib.request.urlopen(urllib.request.Request(f"{REDDIT}/robots.txt", method="HEAD", headers={"User-Agent": UA}),
                               timeout=15).close()
    except urllib.error.HTTPError:
        return True
    except OSError:
        return False
    return True


def status():
    settings = load()
    if "use" not in settings:
        return "ask" if reachable() else "unreachable"
    if not settings["use"]:
        return "off"
    if not settings.get("cookie"):
        return "not-logged-in"
    try:
        search_page(settings["cookie"], "review")
    except NotLoggedIn:
        return "not-logged-in"
    except Unreachable:
        return "unreachable"
    return "ready"


def choose(answer):
    settings = load()
    save({**settings, "use": True} if answer == "yes" else {"use": False})
    print("saved: Reddit on, once the user has logged in\n" + WALKTHROUGH if answer == "yes" else
          "saved: Reddit off, and any saved login deleted")


def login():
    if not sys.stdin.isatty():
        sys.exit("login needs the user's own terminal: give them this command to run, and never take the cookie in chat")
    print("Copy your Reddit login from the browser where you are logged in:\n"
          "1. Open https://www.reddit.com and press F12 (on a Mac, Cmd+Option+I). A panel opens.\n"
          "2. At the top of the panel choose Application (Chrome, Edge, Brave) or Storage (Firefox, Safari).\n"
          "   If you don't see it, it is behind the >> arrow.\n"
          "3. On the left, open Cookies and click https://www.reddit.com.\n"
          "4. Find the row named reddit_session, double-click its Value and copy it.\n"
          "5. Paste it below and press Enter. Nothing shows as you paste. In PowerShell, right-click pastes.\n"
          f"It works like a password: it is saved only in {CONFIG} and sent only to Reddit.\n")
    cookie = getpass.getpass("reddit_session: ").strip().removeprefix("reddit_session=").rstrip(";")
    if not re.fullmatch(r"[\x21-\x3a\x3c-\x7e]+", cookie):  # one printable token: nothing that could split the header
        sys.exit("that doesn't look like the reddit_session value; nothing saved. Copy it again and rerun the command.")
    try:
        search_page(cookie, "review")
    except NotLoggedIn as e:
        sys.exit(f"Reddit did not accept that login ({e}); nothing saved. Check you are logged in to reddit.com in that "
                 "browser, copy the value again and rerun the command.")
    except Unreachable as e:
        sys.exit(f"could not check the login with Reddit ({e}); nothing saved")
    save({"use": True, "cookie": cookie})
    print("logged in: product research will use Reddit from now on. You can close this window.")


def day(ts):
    try:
        if isinstance(ts, str) and not ts.isdigit():
            return ts[:10]
        return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return "?"


def parse_search(text):
    """One search fragment -> (posts, next-page cursor or None)."""
    units = []
    for m in TRACKER.finditer(text):
        try:
            ctx = json.loads(html.unescape(m.group(1)))
        except ValueError:
            continue
        post = ctx.get("post") if isinstance(ctx, dict) else None
        action = ctx.get("action_info") if isinstance(ctx, dict) else None
        if isinstance(post, dict) and post.get("id") and isinstance(action, dict) and action.get("type") == "post":
            units.append((m.start(), ctx))
    posts, seen = [], set()
    for i, (start, ctx) in enumerate(units):
        pid = ctx["post"]["id"]
        if pid in seen:
            continue
        seen.add(pid)
        # a post's markup runs until the first tracker that belongs to another post
        end = next((s for s, c in units[i + 1:] if c["post"]["id"] != pid), len(text))
        seg = text[start:end]
        href = HREF.search(seg)
        path = html.unescape((href.group(1) or href.group(2)) if href else "")
        counts = {}
        for n, kind in COUNTER.findall(seg):
            counts.setdefault(kind, int(n))
        ts = TIMEAGO.search(seg)
        sub = ctx.get("subreddit")
        posts.append({
            "id": pid.removeprefix("t3_"),
            "title": ctx["post"].get("title") or "",
            "sub": (sub.get("name") if isinstance(sub, dict) else "") or "",
            "score": counts.get("vote"),
            "comments": counts.get("comment"),
            "date": day(ts.group(1)) if ts else "?",
            "url": (REDDIT + path) if path.startswith("/") else path,
        })
    cursor = None
    for src in NEXT.findall(text):
        cursor = (urllib.parse.parse_qs(urllib.parse.urlsplit(html.unescape(src)).query).get("cursor") or [None])[0]
        if cursor:
            break
    return posts, cursor


def search(query, sub, when, sort, limit):
    cookie = login_cookie()
    posts, cursor, seen = [], None, set()
    while len(posts) < limit:
        page, cursor = parse_search(search_page(cookie, query, sub, when, sort, cursor))
        new = [p for p in page if p["id"] not in seen]
        seen.update(p["id"] for p in new)
        posts += new
        if not new or not cursor:
            break
    if not posts:
        print("no results (or Reddit served a page this script does not recognise)")
    for p in posts[:limit]:
        score = "?" if p["score"] is None else p["score"]
        comments = "?" if p["comments"] is None else p["comments"]
        print(f"{score:>6} pts {comments:>5} c  {p['date']}  r/{p['sub']}  {p['id']}  {p['title']}\n        {p['url']}")


def thread(ref, top, chars, replies, find):
    m = re.search(r"/comments/([a-z0-9]+)", ref)
    pid = (m.group(1) if m else ref).removeprefix("t3_")
    text = get(f"{REDDIT}/comments/{urllib.parse.quote(pid, safe='')}.json?limit=500&sort=top&raw_json=1",
               "application/json", login_cookie())
    try:
        listing, comments = json.loads(text)
        post, nodes = listing["data"]["children"][0]["data"], comments["data"]["children"]
    except (ValueError, KeyError, IndexError, TypeError):
        sys.exit("Reddit's answer was not a thread this script recognises")
    if post.get("subreddit_type") not in PUBLIC:
        sys.exit("skipped: this subreddit isn't public, so its threads don't belong in a report")
    print(f"{post.get('title')}\nr/{post.get('subreddit')} | {post.get('score', '?')} pts | "
          f"{post.get('num_comments', '?')} comments | {day(post.get('created_utc'))} | u/{post.get('author', '?')}\n"
          f"{REDDIT}/comments/{pid}\n")
    if post.get("selftext"):
        print(post["selftext"][:chars * 2].strip() + "\n")
    print("\n".join(comment_lines(nodes, top, chars, replies, find)))


def comment_lines(nodes, top, chars, replies, find):
    """A thread's comments as indented lines, every reply under the comment it answers.

    A flat list of the highest-scored comments hides the one-point reply that says "mine died in
    two years" under a recommendation, so replies are never ranked apart from their parent. With
    find, every comment matching the pattern is shown with all its replies, whatever its score.
    """
    groups, stack = [], [(n, 0) for n in reversed(nodes)]  # one group per top-level comment, in thread order
    held_back = 0  # comments Reddit counted in a "load more" stub instead of sending
    while stack:
        node, depth = stack.pop()
        if isinstance(node, dict) and node.get("kind") == "more":
            held_back += int((node.get("data") or {}).get("count") or 0)
        data = node.get("data") if isinstance(node, dict) and node.get("kind") == "t1" else None
        if not isinstance(data, dict):
            continue
        if depth == 0:
            groups.append([])
        groups[-1].append((depth, data))
        kids = data.get("replies")
        children = ((kids or {}).get("data") or {}).get("children") if isinstance(kids, dict) else None
        stack.extend((c, depth + 1) for c in reversed(children or []))

    def line(depth, d):
        body = " ".join((d.get("body") or "").split())
        return f"{'    ' * depth}[{int(d.get('score') or 0):>4}] u/{d.get('author')} ({day(d.get('created_utc'))}): {body[:chars]}"

    total, out = sum(len(g) for g in groups), []
    read = f"{total} comments read" + (f", {held_back} more not sent by Reddit" if held_back else "")
    if find:
        pattern = re.compile(find, re.IGNORECASE)
        for g in groups:
            base = None  # depth of the matching comment whose replies are being shown
            for depth, d in g:
                if base is not None and depth <= base:
                    base = None
                if base is None and pattern.search(d.get("body") or ""):
                    base = depth
                if base is not None:
                    out.append(line(depth - base, d))
        return [f"--- {len(out)} comments: each one matching /{find}/, with all its replies ({read})"] + out
    ranked = sorted(groups, key=lambda g: -int(g[0][1].get("score") or 0))[:top]
    for g in ranked:
        out += [line(depth, d) for depth, d in g[:replies + 1]]
        if len(g) > replies + 1:
            out.append(f"    (+{len(g) - replies - 1} more replies here: raise --replies, or use --find)")
    return [f"--- top {len(ranked)} of {len(groups)} top-level comments by score, each with its first {replies} replies "
            f"({read})"] + out


def selftest():
    global CONFIG, get, reachable
    real = CONFIG, get, reachable
    try:
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            CONFIG = Path(tmp) / "new" / "reddit.json"
            pages = []

            def get(url, accept, cookie, retries=1):
                pages.append(url)
                return '<div user-logged-in="true">' if cookie == "good" else "<div>"

            def reachable():
                return False
            assert status() == "unreachable"  # a network without Reddit never asks

            def reachable():
                return True
            assert status() == "ask"
            choose("no")
            assert status() == "off"
            choose("yes")
            assert status() == "not-logged-in"
            for call in (lambda: search("x", None, "all", "top", 5), lambda: thread("abc12", 5, 80, 8, None)):
                try:
                    call()
                    raise AssertionError("asked Reddit without a login")
                except NotLoggedIn:
                    pass
            assert not pages, "no search or thread request may be made without a login"
            save({"use": True, "cookie": "expired"})
            assert status() == "not-logged-in"
            save({"use": True, "cookie": "good"})
            assert status() == "ready"
            assert os.name == "nt" or CONFIG.stat().st_mode & 0o77 == 0, "the login must be readable by the user only"
            choose("no")
            assert "good" not in CONFIG.read_text(), "no must delete the login"
    finally:
        CONFIG, get, reachable = real

    ctx = html.escape(json.dumps({"action_info": {"type": "post"}, "post": {"id": "t3_abc12", "title": "D3 vs D5?"},
                                  "subreddit": {"name": "cookware"}}))
    unit = (f'<search-telemetry-tracker data-faceplate-tracking-context="{ctx}">'
            '<a data-testid="post-title" href="/r/cookware/comments/abc12/d3_vs_d5/">D3 vs D5?</a>'
            '<faceplate-timeago ts="2026-03-04T10:00:00.000Z"></faceplate-timeago>'
            '<faceplate-number number="41"></faceplate-number> votes'
            '<faceplate-number number="17"></faceplate-number> comments</search-telemetry-tracker>')
    more = '<faceplate-partial src="/svc/shreddit/r/cookware/search/?q=d3&amp;cursor=XYZ"></faceplate-partial>'
    posts, cursor = parse_search(unit + unit + more)  # duplicate tracker must not duplicate the post
    assert posts == [{"id": "abc12", "title": "D3 vs D5?", "sub": "cookware", "score": 41, "comments": 17,
                      "date": "2026-03-04", "url": REDDIT + "/r/cookware/comments/abc12/d3_vs_d5/"}], posts
    assert cursor == "XYZ", cursor
    assert parse_search("<html>challenge</html>") == ([], None)
    def c(author, score, body, *kids):
        return {"kind": "t1", "data": {"author": author, "score": score, "body": body, "created_utc": 1767225600,
                                       "replies": {"data": {"children": list(kids)}} if kids else ""}}
    tree = [c("fan", 3, "Get the Breville", c("owner", 1, "Mine died in two years", c("fan", 1, "Unlucky"))),
            c("other", 9, "Dualit")]
    top = comment_lines(tree, 5, 80, 8, None)
    assert [x.split(": ")[1] for x in top[1:]] == ["Dualit", "Get the Breville", "Mine died in two years", "Unlucky"], top
    assert top[3].startswith("    [") and top[4].startswith("        ["), top  # replies sit under their parent
    assert "+1 more replies" in comment_lines(tree, 5, 80, 1, None)[-1]
    found = comment_lines(tree, 5, 80, 8, "breville")
    assert [x.split(": ")[1] for x in found[1:]] == ["Get the Breville", "Mine died in two years", "Unlucky"], found
    assert comment_lines(tree, 5, 80, 8, "died")[1].startswith("[   1] u/owner"), "a matching reply is shown from its own depth"
    stub = {"kind": "more", "data": {"count": 7}}
    assert "7 more not sent by Reddit" in comment_lines(tree + [stub], 5, 80, 8, None)[0]
    print("selftest ok")


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    cmd = ap.add_subparsers(dest="cmd", required=True)
    cmd.add_parser("status", help="print what to do about Reddit in this run")
    cmd.add_parser("choose", help="save the user's answer").add_argument("answer", choices=["yes", "no"])
    cmd.add_parser("login", help="save a Reddit login (run by the user, in their own terminal)")
    s = cmd.add_parser("search")
    s.add_argument("query")
    s.add_argument("--sub", help="restrict to one subreddit, e.g. cookware")
    s.add_argument("--time", default="all", choices=["all", "year", "month", "week", "day"])
    s.add_argument("--sort", default="relevance", choices=["relevance", "top", "comments", "new", "hot"])
    s.add_argument("--limit", type=int, default=25)
    t = cmd.add_parser("thread")
    t.add_argument("ref", help="post id or thread URL")
    t.add_argument("--top", type=int, default=25, help="top-level comments to print, highest score first")
    t.add_argument("--chars", type=int, default=700, help="characters kept per comment")
    t.add_argument("--replies", type=int, default=8, help="replies printed under each top-level comment")
    t.add_argument("--find", metavar="REGEX", help='print every comment matching this (e.g. "breville|bit more"), '
                   "whatever its score, with all its replies")
    cmd.add_parser("selftest")
    a = ap.parse_args()
    try:
        if a.cmd == "status":
            word = status()
            print(f"{word}: {STATUS[word]}")
        elif a.cmd == "choose":
            choose(a.answer)
        elif a.cmd == "login":
            login()
        elif a.cmd == "search":
            search(a.query, a.sub, a.time, a.sort, a.limit)
        elif a.cmd == "thread":
            thread(a.ref, a.top, a.chars, a.replies, a.find)
        else:
            selftest()
    except NotLoggedIn as e:
        sys.exit(f"not-logged-in ({e}): {STATUS['not-logged-in']}")
    except Unreachable as e:
        sys.exit(f"unreachable ({e}): {STATUS['unreachable']}")
