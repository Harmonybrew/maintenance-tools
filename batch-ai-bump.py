#!/usr/bin/env python3
import os
import sys
import requests
from urllib.parse import quote

# ==================== 配置区域 ====================
OWNER = "Harmonybrew"  # 根据实际仓库所有者修改
REPO = "homebrew-core"  # 根据实际仓库名修改
REQUIRED_LABELS = {"bump-formula-pr", "ci-failed"}  # 必须恰好是这两个标签
ADD_LABEL = "request-ai-bump"  # 触发 ai_bump 流水线的标签
MAX_PROCESS_LIMIT = 1000  # 每次最多处理的 PR 数量上限
UPSTREAM_FORMULA_API = "https://formulae.brew.sh/api/formula/{name}.json"
# ==================================================

# 检查环境变量
ATOMGIT_TOKEN = os.getenv("ATOMGIT_TOKEN")
if not ATOMGIT_TOKEN:
    sys.exit("Error: Environment variable ATOMGIT_TOKEN is missing.")


def get_open_prs(per_page=100):
    """分页获取所有开启状态的 PR；任一页失败都抛出异常，避免只处理部分数据。"""
    prs = []
    page = 1
    while True:
        url = f"https://api.atomgit.com/api/v5/repos/{OWNER}/{REPO}/pulls"
        params = {
            "access_token": ATOMGIT_TOKEN,
            "state": "open",
            "per_page": per_page,
            "page": page,
        }
        response = requests.get(url, params=params, timeout=30)
        response.raise_for_status()
        batch = response.json()
        if not isinstance(batch, list):
            raise ValueError(f"Unexpected PR list response on page {page}")
        prs.extend(batch)
        if len(batch) < per_page:
            return prs
        page += 1


def labels_of(pr):
    return {label.get("name") for label in pr.get("labels", []) if label.get("name")}


def parse_pr_target(pr):
    """从 PR 标题解析 formula 和版本；标题信息不足时回退到 head 分支名。"""
    title = (pr.get("title") or "").strip()
    parts = title.split()
    if not parts:
        return None, None

    raw_formula = parts[0]
    formula = raw_formula.rstrip(":")
    version = None
    if len(parts) >= 2 and not raw_formula.endswith(":"):
        version = parts[1].rstrip(":")

    ref = (pr.get("head") or {}).get("ref", "")
    prefix = f"bump-{formula}-"
    if not version and ref.startswith(prefix):
        version = ref[len(prefix) :]

    if not formula or not version:
        return None, None
    return formula, version


def get_upstream_formula(formula):
    """获取上游 Homebrew 的公式信息；上游不存在时返回 None。"""
    url = UPSTREAM_FORMULA_API.format(name=quote(formula, safe=""))
    response = requests.get(url, timeout=30)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return response.json()


def upstream_matches(formula_info, target_version):
    """判断上游当前 stable 版本是否就是 PR 的目标版本。"""
    stable = (formula_info.get("versions") or {}).get("stable")
    if not stable:
        return False, None
    if target_version == stable:
        return True, stable

    revision = formula_info.get("revision") or 0
    if revision and target_version == f"{stable}_{revision}":
        return True, stable

    return False, stable


def add_label_to_pr(number, labels):
    """给 PR 添加标签"""
    url = f"https://api.atomgit.com/api/v5/repos/{OWNER}/{REPO}/pulls/{number}/labels"
    params = {"access_token": ATOMGIT_TOKEN}
    try:
        response = requests.post(url, params=params, json=labels, timeout=15)
        response.raise_for_status()
        print(f"[SUCCESS] Successfully added label to PR #{number}")
        return True
    except requests.exceptions.RequestException as e:
        print(f"[ERROR] Failed to add label to PR #{number}: {e}")
        return False


def main():
    print(f"[*] Starting batch AI bump for {OWNER}/{REPO} (Using requests)...")
    print(f"[*] Target condition: PR has EXACTLY labels {sorted(REQUIRED_LABELS)}")
    print(f"[*] Require upstream Homebrew stable version to match the PR target")
    print(f"[*] Max process limit set to: {MAX_PROCESS_LIMIT}")
    print("--------------------------------------------------")

    try:
        prs = get_open_prs()
    except (requests.RequestException, ValueError) as e:
        print(f"[ERROR] Failed to load PRs: {e}")
        print("[ERROR] Refusing to add any label this run.")
        return 1

    candidates = [pr for pr in prs if labels_of(pr) == REQUIRED_LABELS]
    candidates.sort(key=lambda pr: pr.get("number", 0))

    print(f"[*] Open PRs: {len(prs)}")
    print(f"[*] Candidate PRs: {len(candidates)}")
    print("--------------------------------------------------")

    processed_count = 0
    skipped_count = 0

    for pr in candidates:
        if processed_count >= MAX_PROCESS_LIMIT:
            print(
                f"\n[!] Reached the maximum process limit of {MAX_PROCESS_LIMIT}. Stopping."
            )
            break

        number = pr.get("number")
        formula, target_version = parse_pr_target(pr)
        if not formula or not target_version:
            print(f"[SKIP] PR #{number}: cannot parse formula/version from '{pr.get('title')}'")
            skipped_count += 1
            continue

        try:
            formula_info = get_upstream_formula(formula)
        except (requests.exceptions.RequestException, ValueError) as e:
            print(f"[SKIP] PR #{number} ({formula} {target_version}): upstream query failed: {e}")
            skipped_count += 1
            continue

        if formula_info is None:
            print(f"[SKIP] PR #{number} ({formula} {target_version}): not found in upstream Homebrew")
            skipped_count += 1
            continue

        matched, stable = upstream_matches(formula_info, target_version)
        if not matched:
            print(
                f"[SKIP] PR #{number} ({formula} {target_version}): "
                f"upstream stable is {stable}, not {target_version}"
            )
            skipped_count += 1
            continue

        print(
            f"[+ ] PR #{number} ({formula} {target_version}) matches upstream, "
            f"adding '{ADD_LABEL}'"
        )
        if add_label_to_pr(number, [ADD_LABEL]):
            processed_count += 1
            print(f"    -> Progress: {processed_count}/{MAX_PROCESS_LIMIT}")

    print(
        f"\n[OK] Scan finished. Labeled {processed_count} PR(s), skipped {skipped_count}."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
