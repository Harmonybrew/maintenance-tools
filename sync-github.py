#!/usr/bin/env python3
import os
import shutil
import subprocess
import sys
import tempfile

# ==================== 配置区域 ====================
OWNER = "Harmonybrew"
REPOS = ("docs", "install", "brew", "homebrew-core")
ATOMGIT_BASE = f"https://atomgit.com/{OWNER}"
GITHUB_BASE = f"https://github.com/{OWNER}"
# 只保留 main 分支；通配 refspec 配合 --prune 会删除 GitHub 上的其余分支
PUSH_REFS = (
    "refs/heads/*:refs/heads/*",
    "refs/tags/*:refs/tags/*",
)
# ==================================================

SYNC_GITHUB_TOKEN = os.getenv("SYNC_GITHUB_TOKEN")
ATOMGIT_TOKEN = os.getenv("ATOMGIT_TOKEN", "")

if not SYNC_GITHUB_TOKEN:
    sys.exit("Error: Environment variable SYNC_GITHUB_TOKEN is missing.")

# 根据 Git 询问的 URL 选择对应平台的凭据，避免把 GitHub token 发给 AtomGit
ASKPASS_SCRIPT = """#!/bin/sh
prompt="$1"
case "$prompt" in
  *atomgit.com*)
    case "$prompt" in
      *sername*) printf '%s\\n' "oauth2" ;;
      *) printf '%s\\n' "$ATOMGIT_TOKEN" ;;
    esac
    ;;
  *github.com*)
    case "$prompt" in
      *sername*) printf '%s\\n' "x-access-token" ;;
      *) printf '%s\\n' "$SYNC_GITHUB_TOKEN" ;;
    esac
    ;;
esac
"""


def run(cmd, cwd=None, env=None):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True)


def main():
    print(f"[*] Syncing AtomGit -> GitHub for {OWNER}")
    print(f"[*] Repositories: {', '.join(REPOS)}")
    print("[*] Refs: main branch and tags (other branches pruned)")
    print("--------------------------------------------------")

    workdir = tempfile.mkdtemp(prefix="sync-github-")
    askpass = os.path.join(workdir, "askpass.sh")
    with open(askpass, "w") as f:
        f.write(ASKPASS_SCRIPT)
    os.chmod(askpass, 0o700)

    env = {
        **os.environ,
        "GIT_ASKPASS": askpass,
        "GIT_TERMINAL_PROMPT": "0",
    }

    failures = []
    try:
        for repo in REPOS:
            mirror = os.path.join(workdir, repo + ".git")
            source = f"{ATOMGIT_BASE}/{repo}.git"
            target = f"{GITHUB_BASE}/{repo}.git"

            print(f"\n[SYNC] {repo}: {source} -> {target}", flush=True)
            try:
                # partial clone：只拉取提交/树对象，blob 在推送需要时再按需获取
                run(
                    [
                        "git",
                        "clone",
                        "--bare",
                        "--single-branch",
                        "--branch",
                        "main",
                        "--filter=blob:none",
                        source,
                        mirror,
                    ],
                    env=env,
                )
                run(["git", "remote", "add", "github", target], cwd=mirror, env=env)
                run(
                    ["git", "push", "--force", "--prune", "github", *PUSH_REFS],
                    cwd=mirror,
                    env=env,
                )
                print(f"[OK] {repo} synced", flush=True)
            except subprocess.CalledProcessError as e:
                failures.append(repo)
                print(f"[ERROR] {repo} sync failed (exit {e.returncode})", flush=True)
            finally:
                shutil.rmtree(mirror, ignore_errors=True)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    print("\n--------------------------------------------------")
    if failures:
        print(f"[FAIL] {len(failures)} repo(s) failed: {', '.join(failures)}")
        return 1
    print(f"[DONE] {len(REPOS)} repo(s) synced successfully")
    return 0


if __name__ == "__main__":
    sys.exit(main())
