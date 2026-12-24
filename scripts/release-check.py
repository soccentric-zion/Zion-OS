#!/usr/bin/env python3
"""Check that a release can be rebuilt from what is public, and pin its inputs.

Called by `make release`. Refuses when
  - this checkout, or the local meta-zion checkout, has uncommitted changes;
  - this checkout's commit, the meta-zion commit or a component revision in
    meta-zion's conf/zion-release-revisions.inc is not on its remote master;
  - an upstream layer in kas/repos/ is not pinned to a commit.

Writes kas/release.yaml, a kas overlay with the meta-zion commit and
ZION_RELEASE = "1", which `make release` adds to every kas call.
"""
import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REVISIONS = "conf/zion-release-revisions.inc"
HEX = re.compile(r"[0-9a-f]{40}")


class Refused(Exception):
    pass


def git(*args, cwd=None):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        raise Refused(f"git {args[0]} failed: {(r.stderr.strip() or 'no output').splitlines()[-1]}")
    return r.stdout.strip()


def refuse_dirty(path, name):
    dirty = git("status", "--porcelain", cwd=path).splitlines()
    if dirty:
        raise Refused(f"{name} has uncommitted changes: " + ", ".join(l[3:] for l in dirty[:5]))


class Remote:
    """A blob-less clone, to see whether commits were pushed to master."""

    def __init__(self, url, tmp):
        self.url = url
        self.dir = Path(tempfile.mkdtemp(dir=tmp))
        git("clone", "-q", "--bare", "--single-branch", "--branch", "master", "--filter=blob:none", url, str(self.dir))
        self.tip = git("rev-parse", "master", cwd=self.dir)

    def require(self, rev, what):
        r = subprocess.run(["git", "merge-base", "--is-ancestor", rev, "master"], cwd=self.dir, capture_output=True)
        if r.returncode:
            raise Refused(f"{what} {rev[:12]} is not on master of {self.url}: push it first")


def parse_revisions(text):
    """{repository: commit}; every setting must be preceded by '# <repository>'."""
    revs, repo = {}, None
    for line in text.splitlines():
        if m := re.fullmatch(r"# ([\w.-]+)", line.strip()):
            repo = m[1]
        elif line.strip() and not line.startswith("#"):
            m = re.fullmatch(r'(\w+)\s*=\s*"([^"]*)"', line.strip())
            if not m or not repo:
                raise Refused(f"{REVISIONS}: cannot read '{line.strip()}'")
            if not HEX.fullmatch(m[2]):
                raise Refused(f"{REVISIONS}: {m[1]} is '{m[2]}', not a commit")
            revs[repo], repo = m[2], None
    if not revs:
        raise Refused(f"{REVISIONS} pins nothing")
    return revs


def check(root, base, meta_rev=None):
    """Returns (this repository's commit, meta-zion commit, {component: commit})."""
    refuse_dirty(root, "Zion-OS")
    for f in sorted((root / "kas/repos").glob("*.yaml")):
        text = f.read_text()
        if f.stem != "meta-zion" and "url:" in text and not re.search(r"^ *commit: *[0-9a-f]{40}\s*$", text, re.M):
            raise Refused(f"{f.relative_to(root)} is not pinned to a commit")
    local = root / "meta/meta-zion"
    if (local / ".git").exists():
        refuse_dirty(local, "meta/meta-zion")
    with tempfile.TemporaryDirectory(prefix="zion-release-") as tmp:
        head = git("rev-parse", "HEAD", cwd=root)
        Remote(f"{base}/Zion-OS.git", tmp).require(head, "Zion-OS commit")
        meta = Remote(f"{base}/meta-zion.git", tmp)
        rev = meta_rev or meta.tip
        if not HEX.fullmatch(rev):
            raise Refused(f"META_ZION_REV must be a full commit, not '{rev}'")
        meta.require(rev, "meta-zion commit")
        revs = parse_revisions(git("show", f"{rev}:{REVISIONS}", cwd=meta.dir))
        for repo, r in sorted(revs.items()):
            Remote(f"{base}/{repo}.git", tmp).require(r, f"{repo} revision")
    return head, rev, revs


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--root", type=Path, default=ROOT, help=argparse.SUPPRESS)
    p.add_argument("--git-base", default="https://github.com/soccentric-zion")
    p.add_argument("--meta-rev", help="meta-zion commit to release (default: tip of master)")
    args = p.parse_args()
    head, meta, revs = check(args.root, args.git_base, args.meta_rev)
    (args.root / "kas/release.yaml").write_text(f"""\
# Written by scripts/release-check.py for `make release`. Not tracked.
header:
  version: 14

repos:
  meta-zion:
    commit: {meta}

local_conf_header:
  zion-release: |
    ZION_RELEASE = "1"
""")
    print(f"zion-os={head}\nmeta-zion={meta}")
    for repo, rev in sorted(revs.items()):
        print(f"{repo.lower()}={rev}")


if __name__ == "__main__":
    try:
        main()
    except Refused as e:
        print(f"ERROR: release refused: {e}", file=sys.stderr)
        sys.exit(1)
