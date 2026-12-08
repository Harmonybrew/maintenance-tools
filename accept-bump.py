#!/usr/bin/env python3
import json
import os
import sys
import requests

# ==================== 配置区域 ====================
OWNER = "Harmonybrew"  # 根据实际仓库所有者修改
REPO = "homebrew-core"  # 根据实际仓库名修改
REQUIRED_ONLY_LABEL = "bump-formula-pr"  # 有且仅有的目标标签
ADD_LABEL = "request-ci"  # 准备添加的标签
MAX_PROCESS_LIMIT = 1000  # 每次最多处理的 PR 数量上限
FORMULA_INDEX_URL = "https://harmonybrew.atomgit.com/api/formula.jws.json"
DEPENDENCY_FIELDS = (
    "dependencies",
    "build_dependencies",
    "optional_dependencies",
    "recommended_dependencies",
)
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


def get_formula_index():
    """获取 core 的 formula 索引，返回 formula 数组。"""
    response = requests.get(FORMULA_INDEX_URL, timeout=60)
    response.raise_for_status()
    payload = response.json().get("payload")
    if not isinstance(payload, str):
        raise ValueError("Formula index payload is missing or invalid")
    formulas = json.loads(payload)
    if not isinstance(formulas, list):
        raise ValueError("Formula index payload is not a list")
    return formulas


def build_formula_graph(formulas):
    """构建 formula -> 依赖列表的图，并建立 alias -> formula 的映射。"""
    graph = {}
    aliases = {}
    for formula in formulas:
        name = formula.get("name")
        if not name:
            continue
        deps = []
        for field in DEPENDENCY_FIELDS:
            for dep in formula.get(field) or []:
                if dep not in deps:
                    deps.append(dep)
        graph[name] = deps
        for alias in formula.get("aliases") or []:
            aliases[alias] = name
    return graph, aliases


def canonical_name(name, graph, aliases):
    if name in graph:
        return name
    return aliases.get(name)


def resolve_formula_name(pr, graph, aliases):
    """从 PR 标题或 head 分支名解析出 formula 名。"""
    title = (pr.get("title") or "").strip()
    if title:
        token = title.split()[0].rstrip(":")
        name = canonical_name(token, graph, aliases)
        if name:
            return name

    ref = (pr.get("head") or {}).get("ref", "")
    if ref.startswith("bump-"):
        rest = ref[len("bump-") :]
        # 分支名形如 bump-<formula>-<version>，从右往左取最长的已知 formula 前缀
        for i in range(len(rest) - 1, 0, -1):
            if rest[i] != "-":
                continue
            name = canonical_name(rest[:i], graph, aliases)
            if name:
                return name
    return None


def dependency_closure(name, graph, aliases):
    """返回 name 的全部传递依赖（不含 name 自身）。"""
    closure = set()
    stack = list(graph.get(name, []))
    while stack:
        dep = canonical_name(stack.pop(), graph, aliases)
        if not dep or dep == name or dep in closure:
            continue
        closure.add(dep)
        stack.extend(graph.get(dep, []))
    return closure


def labels_of(pr):
    return {label.get("name") for label in pr.get("labels", []) if label.get("name")}


def index_bump_prs(prs, graph, aliases):
    """拆分出所有打开的 bump PR 和本轮候选 PR。"""
    open_bump = {}
    candidates = []
    unresolved = []

    for pr in prs:
        labels = labels_of(pr)
        if REQUIRED_ONLY_LABEL not in labels:
            continue

        formula = resolve_formula_name(pr, graph, aliases)
        if formula is None:
            unresolved.append(pr)
            continue

        open_bump.setdefault(formula, []).append(pr)
        if labels == {REQUIRED_ONLY_LABEL}:
            candidates.append((formula, pr))

    return open_bump, candidates, unresolved


def pick_candidates(candidates):
    """同一 formula 只保留编号最大的 PR，避免重复触发 CI。"""
    selected = {}
    skipped = []
    for formula, pr in candidates:
        current = selected.get(formula)
        if current is None or pr.get("number", 0) > current.get("number", 0):
            if current is not None:
                skipped.append(current)
            selected[formula] = pr
        else:
            skipped.append(pr)
    return selected, skipped


def describe_blockers(blockers, open_bump):
    parts = []
    for name in blockers:
        prs = sorted(open_bump.get(name, []), key=lambda pr: pr.get("number", 0))
        refs = ",".join(
            f"#{pr.get('number')}({','.join(sorted(labels_of(pr)))})" for pr in prs
        )
        parts.append(f"{name} [{refs}]")
    return "; ".join(parts)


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
    print(f"[*] Starting scan for {OWNER}/{REPO} (Using requests)...")
    print(f"[*] Target condition: PR has SOLELY the label '{REQUIRED_ONLY_LABEL}'")
    print(f"[*] Approve only PRs whose dependencies have no open bump PR")
    print(f"[*] Max process limit set to: {MAX_PROCESS_LIMIT}")
    print("--------------------------------------------------")

    try:
        prs = get_open_prs()
        formulas = get_formula_index()
    except (requests.RequestException, ValueError, KeyError, json.JSONDecodeError) as e:
        print(f"[ERROR] Failed to load PRs or formula index: {e}")
        print("[ERROR] Refusing to approve any PR this run.")
        return 1

    graph, aliases = build_formula_graph(formulas)
    if not graph:
        print("[ERROR] Formula index is empty. Refusing to approve any PR this run.")
        return 1

    open_bump, candidates, unresolved = index_bump_prs(prs, graph, aliases)
    selected, skipped = pick_candidates(candidates)

    print(f"[*] Open PRs: {len(prs)}")
    print(f"[*] Open bump PRs: {sum(len(v) for v in open_bump.values())}")
    print(f"[*] Candidate PRs: {len(selected)}")
    print("--------------------------------------------------")

    for pr in unresolved:
        print(f"[!] Cannot resolve formula for PR #{pr.get('number')}: '{pr.get('title')}'")
    for pr in skipped:
        print(f"[!] Skipped duplicate candidate PR #{pr.get('number')}: '{pr.get('title')}'")

    ready = []
    blocked = []
    for formula, pr in selected.items():
        blockers = sorted(
            dep
            for dep in dependency_closure(formula, graph, aliases)
            if dep in open_bump and dep != formula
        )
        if blockers:
            blocked.append((formula, pr, blockers))
        else:
            ready.append((formula, pr))

    # 按 PR 编号排序，不按 formula 字母序决定处理顺序
    ready.sort(key=lambda item: item[1].get("number", 0))

    for formula, pr, blockers in blocked:
        print(
            f"[BLOCK] PR #{pr.get('number')} ({formula}) is waiting for: "
            f"{describe_blockers(blockers, open_bump)}"
        )

    processed_count = 0
    for formula, pr in ready:
        if processed_count >= MAX_PROCESS_LIMIT:
            print(
                f"\n[!] Reached the maximum process limit of {MAX_PROCESS_LIMIT}. Stopping."
            )
            break

        print(f"[+ ] Found ready PR #{pr.get('number')}: '{pr.get('title')}' ({formula})")
        if add_label_to_pr(pr.get("number"), [ADD_LABEL]):
            processed_count += 1
            print(f"    -> Progress: {processed_count}/{MAX_PROCESS_LIMIT}")

    print(
        f"\n[OK] Scan finished. Approved {processed_count} PR(s), "
        f"blocked {len(blocked)}, skipped {len(skipped)}, unresolved {len(unresolved)}."
    )
    if blocked:
        print("[*] Run again after the current batch finishes to approve the next level.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
