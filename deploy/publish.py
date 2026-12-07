#!/usr/bin/env python3
"""Publish this site's `deploy` branch: the filtered copy of the site that the web host serves.

    python3 deploy/publish.py            build, verify, update the local `deploy` branch
    python3 deploy/publish.py --push     the same, then push `deploy` to origin
    python3 deploy/publish.py --dry-run  build and verify only, change nothing

It always builds from the source branch as it is on GitHub (origin/<branch>), never from local or
uncommitted files, so it only deploys what has been pushed. The files that ship are listed in
deploy/deploy.toml. Each run adds one commit on top of origin/deploy (no force pushes, no rewritten
history), or does nothing if the served files haven't changed.

Managed by the webmaster (Trey's lead agent). Every site that uses a deploy branch has an
identical copy of this file. Don't edit it in a single repo: change deploy/deploy.toml, or ask for
the shared script to be updated.
"""
VERSION = "2"

import argparse, json, os, re, shutil, socket, subprocess, sys, tempfile, time, tomllib
import urllib.error, urllib.parse, urllib.request
from pathlib import Path

# Never publish these, whatever deploy.toml says. A match aborts the run.
BLOCKED_NAMES = {"agents.md", "claude.md", "gemini.md", "readme.md", "design.md", "product.md",
                 "editorial.md", "contributing.md", "package.json", "package-lock.json",
                 "composer.json", "composer.lock", ".gitignore", "deploy.toml", "publish.py"}
BLOCKED_DIRS = {".git", ".github", ".claude", ".codex", ".cursor", ".agents", ".impeccable",
                ".openai", ".githooks", ".work", ".notes", "node_modules", "tests", "backups", "deploy"}


def die(msg):
    print(f"deploy: error: {msg}", file=sys.stderr)
    sys.exit(1)


def git(*args, cwd=None, input=None, env=None):
    r = subprocess.run(["git", *args], cwd=cwd, input=input, env=env, capture_output=True, text=True)
    if r.returncode:
        die(f"git {' '.join(args)} failed:\n{r.stderr.strip()}")
    return r.stdout.strip()


def glob_regex(pattern):
    """Glob pattern for repo paths: * stays within one folder, ** crosses folders, a trailing / means the whole folder."""
    if pattern.endswith("/"):
        pattern += "**"
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile(out + r"\Z")


def blocked(path):
    parts = path.lower().split("/")
    name = parts[-1]
    return name in BLOCKED_NAMES or name.startswith(".env") or any(p in BLOCKED_DIRS for p in parts[:-1])


def select(paths, include, exclude):
    inc = [glob_regex(p) for p in include]
    exc = [glob_regex(p) for p in exclude]
    chosen = [p for p in paths if any(r.match(p) for r in inc) and not any(r.match(p) for r in exc)]
    for pattern, rx in zip(include, inc):
        if not any(rx.match(p) for p in paths):
            die(f"include pattern '{pattern}' matches no files. Fix deploy/deploy.toml.")
    bad = [p for p in chosen if blocked(p)]
    if bad:
        die("refusing to publish blocked files (docs, agent or tooling files):\n  " + "\n  ".join(bad))
    return chosen


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def verify(tree_dir, docroot, pages):
    """Serve the extracted deploy tree and check every page and the local assets it references."""
    root = tree_dir / docroot if docroot else tree_dir
    port = free_port()
    if shutil.which("php"):
        cmd = ["php", "-S", f"127.0.0.1:{port}", "-t", str(root)]
    else:
        cmd = [sys.executable, "-m", "http.server", str(port), "--bind", "127.0.0.1", "--directory", str(root)]
    server = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    base = f"http://127.0.0.1:{port}"
    problems, checked = [], set()
    try:
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)

        def fetch(url):
            try:
                with urllib.request.urlopen(url, timeout=20) as r:
                    return r.status, r.read().decode("utf-8", "ignore"), r.headers.get("content-type", "")
            except urllib.error.HTTPError as e:
                return e.code, "", ""
            except OSError as e:
                return str(e), "", ""

        def check(url, parse):
            if url in checked:
                return
            checked.add(url)
            status, body, ctype = fetch(url)
            if status != 200:
                problems.append(f"{status} {url[len(base):]}")
                return
            if "Fatal error" in body or "Warning</b>:" in body or "Parse error" in body:
                problems.append(f"PHP error on {url[len(base):]}")
            refs = []
            if parse and "html" in ctype:
                # Assets only: page links (<a href>) may rely on host rewrites the local server lacks.
                refs += re.findall(r'<(?:img|script|source|video|audio|iframe)\b[^>]*?\ssrc="([^"]+)"', body)
                refs += re.findall(r'<link\b[^>]*?\shref="([^"]+)"', body)
                for srcset in re.findall(r'srcset="([^"]+)"', body):
                    refs += [c.strip().split()[0] for c in srcset.split(",") if c.strip()]
            if "css" in ctype:
                refs += re.findall(r'url\(\s*["\']?([^)"\'\s]+)', body)
            if "manifest" in ctype or url.endswith((".webmanifest", "manifest.json")):
                try:
                    manifest = json.loads(body)
                    refs += [i["src"] for key in ("icons", "screenshots") for i in manifest.get(key, []) if "src" in i]
                except (ValueError, AttributeError, TypeError):
                    problems.append(f"invalid manifest {url[len(base):]}")
            for ref in refs:
                ref = ref.replace("&amp;", "&")
                # Skip inline data, in-page fragments (also %23-encoded ones inside SVG data URIs) and non-file links.
                if ref.startswith(("data:", "#", "%23", "mailto:", "tel:")):
                    continue
                full = urllib.parse.urljoin(url, ref).split("#")[0]
                if full.startswith(base):
                    check(full, parse=False)

        for page in pages:
            check(base + page, parse=True)
    finally:
        server.terminate()
        server.wait()
    return checked, problems


def main():
    ap = argparse.ArgumentParser(description="Build, verify and publish the deploy branch.")
    ap.add_argument("--push", action="store_true", help="push the deploy branch to origin after verifying")
    ap.add_argument("--dry-run", action="store_true", help="build and verify only, change nothing")
    ap.add_argument("--keep", action="store_true", help="keep the temporary build folder for inspection")
    args = ap.parse_args()
    if args.push and args.dry_run:
        die("use either --push or --dry-run")

    repo = Path(git("rev-parse", "--show-toplevel"))
    config_file = repo / "deploy" / "deploy.toml"
    if not config_file.exists():
        die(f"{config_file} not found")
    cfg = tomllib.loads(config_file.read_text())
    include, exclude = cfg.get("include", []), cfg.get("exclude", [])
    if not include:
        die("deploy.toml has no include list")

    git("fetch", "-q", "origin", cwd=repo)
    branch = cfg.get("source_branch") or git("symbolic-ref", "--short", "refs/remotes/origin/HEAD", cwd=repo).split("/", 1)[1]
    source = git("rev-parse", f"origin/{branch}", cwd=repo)
    short = source[:7]
    local = subprocess.run(["git", "rev-parse", "-q", "--verify", branch], cwd=repo, capture_output=True, text=True).stdout.strip()
    if local and local != source:
        print(f"deploy: note: local {branch} differs from origin/{branch}. Publishing origin/{branch} ({short}); push first to include local commits.")

    tmp = Path(tempfile.mkdtemp(prefix="deploy-"))
    index = tmp / "index"
    env = {**os.environ, "GIT_INDEX_FILE": str(index)}
    worktree = None
    try:
        if cfg.get("build"):
            # Build in a throwaway worktree of the source commit, then publish files from build_dir.
            worktree = tmp / "build"
            git("worktree", "add", "-q", "--detach", str(worktree), source, cwd=repo)
            print(f"deploy: building with: {cfg['build']}")
            if subprocess.run(cfg["build"], shell=True, cwd=worktree).returncode:
                die("build failed")
            out = worktree / cfg.get("build_dir", ".")
            files = sorted(str(p.relative_to(out)) for p in out.rglob("*") if p.is_file() or p.is_symlink())
            chosen = select(files, include, exclude)
            entries = []
            for f in chosen:
                p = out / f
                if p.is_symlink():
                    sha = git("hash-object", "-w", "--stdin", cwd=repo, input=os.readlink(p))
                    mode = "120000"
                else:
                    sha = git("hash-object", "-w", str(p), cwd=repo)
                    mode = "100755" if os.access(p, os.X_OK) else "100644"
                entries.append(f"{mode} {sha}\t{f}")
        else:
            listing = git("ls-tree", "-r", "--full-tree", source, cwd=repo).splitlines()
            by_path = {line.split("\t", 1)[1]: line for line in listing if " blob " in line}
            chosen = select(sorted(by_path), include, exclude)
            entries = []
            for f in chosen:
                mode, _, sha = by_path[f].split("\t")[0].split()
                entries.append(f"{mode} {sha}\t{f}")

        git("read-tree", "--empty", cwd=repo, env=env)
        git("update-index", "--index-info", cwd=repo, env=env, input="\n".join(entries) + "\n")
        tree = git("write-tree", cwd=repo, env=env)

        # Verify before anything is committed.
        extract = tmp / "verify"
        extract.mkdir()
        archive = subprocess.run(["git", "archive", tree], cwd=repo, capture_output=True, check=True).stdout
        subprocess.run(["tar", "-x", "-C", str(extract)], input=archive, check=True)
        checked, problems = verify(extract, cfg.get("docroot", ""), cfg.get("check_pages", ["/"]))
        print(f"deploy: {len(chosen)} files, {len(checked)} URLs checked locally")
        if problems:
            die("verification failed:\n  " + "\n  ".join(problems))

        has_remote = subprocess.run(["git", "rev-parse", "-q", "--verify", "origin/deploy"], cwd=repo,
                                    capture_output=True, text=True).returncode == 0
        parent = git("rev-parse", "origin/deploy", cwd=repo) if has_remote else None
        if parent and git("rev-parse", f"{parent}^{{tree}}", cwd=repo) == tree:
            print("deploy: served files are unchanged; nothing to publish.")
            if not args.dry_run:
                git("update-ref", "refs/heads/deploy", parent, cwd=repo)
            return
        if parent:
            print(git("diff", "--stat", parent, tree, cwd=repo))
        else:
            print("deploy: no deploy branch on origin yet; creating its first commit.")

        if args.dry_run:
            print("deploy: dry run, nothing changed.")
            return
        message = f"Deploy: site files only, built from {branch} {short}"
        commit = git("commit-tree", tree, *(["-p", parent] if parent else []), "-m", message, cwd=repo)
        git("update-ref", "refs/heads/deploy", commit, cwd=repo)
        print(f"deploy: local deploy branch is now {commit[:7]} ({message})")
        if args.push:
            git("push", "-q", "origin", f"{commit}:refs/heads/deploy", cwd=repo)
            print("deploy: pushed to origin/deploy. The host may need a manual redeploy before it goes live.")
        else:
            print("deploy: not pushed. Run again with --push, or: git push origin deploy")
    finally:
        if worktree and worktree.exists():
            subprocess.run(["git", "worktree", "remove", "--force", str(worktree)], cwd=repo, capture_output=True)
        if args.keep:
            print(f"deploy: kept {tmp}")
        else:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
