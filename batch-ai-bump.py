#!/usr/bin/env python3
from __future__ import annotations

import os
import re
import sys
from functools import total_ordering
from typing import Any, cast
from urllib.parse import quote

import requests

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


def get_open_prs(per_page: int = 100) -> list[dict[str, Any]]:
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


def labels_of(pr: dict[str, Any]) -> set[str]:
    return {label.get("name") for label in pr.get("labels", []) if label.get("name")}


def parse_pr_target(pr: dict[str, Any]) -> tuple[str | None, str | None]:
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


def get_upstream_formula(formula: str) -> dict[str, Any] | None:
    """获取上游 Homebrew 的公式信息；上游不存在时返回 None。"""
    url = UPSTREAM_FORMULA_API.format(name=quote(formula, safe=""))
    response = requests.get(url, timeout=30)
    if response.status_code == 404:
        return None
    response.raise_for_status()
    return cast(dict[str, Any], response.json())


# ---- brew 版本比较 ----
# 移植自 brew 的 Library/Homebrew/version.rb 与 pkg_version.rb。版本串按 brew 的
# token 规则切分（alpha/beta/pre/rc/p/post/numeric/string），逐 token 比较，缺失的
# token 视为 NULL；revision 后缀（如 1.2.3_1）由 PkgVersion 在版本相等时比较。
# 直接用字符串或浮点数比较会出错，例如 1.2.10 > 1.2.9、1.0 > 1.0-rc1、1.0 < 1.0p1。


def sign(number: int) -> int:
    return (number > 0) - (number < 0)


@total_ordering
class Token:
    """版本串中的一个 token（brew 的 Version::Token）。"""

    kind = "string"
    pattern = ""
    __slots__ = ("value",)

    def __init__(self, value: Any) -> None:
        self.value = value

    def _compare(self, other: Token) -> int:
        raise NotImplementedError

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Token):
            return NotImplemented
        return self._compare(other) == 0

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, Token):
            return NotImplemented
        return self._compare(other) < 0

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.value!r}>"


class NullToken(Token):
    """缺失 token 的占位（brew 的 Version::NullToken）。"""

    kind = "null"

    def __init__(self) -> None:
        super().__init__(None)

    def _compare(self, other: Token) -> int:
        if isinstance(other, NullToken):
            return 0
        if isinstance(other, NumericToken):
            return 0 if other.value == 0 else -1
        if isinstance(other, (AlphaToken, BetaToken, PreToken, RCToken)):
            return 1
        return -1


class NumericToken(Token):
    kind = "numeric"
    pattern = r"[0-9]+"

    def __init__(self, value: Any) -> None:
        super().__init__(int(value))

    def _compare(self, other: Token) -> int:
        if isinstance(other, NumericToken):
            return sign(self.value - other.value)
        if isinstance(other, StringToken):
            return 1
        if isinstance(other, NullToken):
            return 0 if self.value == 0 else 1
        raise TypeError(f"Cannot compare {type(self).__name__} with {type(other).__name__}")


class StringToken(Token):
    kind = "string"
    pattern = r"[a-z]+"

    def _compare(self, other: Token) -> int:
        if isinstance(other, StringToken):
            # 未带后缀的正式版本位于预发布与字母补丁之间
            if type(self) is not type(other):
                if self._compare(NULL_TOKEN) < 0:
                    return -1
                if other._compare(NULL_TOKEN) < 0:
                    return 1
            return sign((self.value > other.value) - (self.value < other.value))
        if isinstance(other, NumericToken):
            return -1
        if isinstance(other, NullToken):
            return -other._compare(self)
        raise TypeError(f"Cannot compare {type(self).__name__} with {type(other).__name__}")


class CompositeToken(StringToken):
    """字母 + 数字的 token（brew 的 Version::CompositeToken）。"""

    def rev(self) -> int:
        digits = re.search(r"[0-9]+", self.value)
        return int(digits.group()) if digits else 0


class AlphaToken(CompositeToken):
    kind = "alpha"
    pattern = r"alpha[0-9]*|a[0-9]+"

    def _compare(self, other: Token) -> int:
        if isinstance(other, AlphaToken):
            return sign(self.rev() - other.rev())
        if isinstance(other, (BetaToken, RCToken, PreToken, PatchToken, PostToken)):
            return -1
        return super()._compare(other)


class BetaToken(CompositeToken):
    kind = "beta"
    pattern = r"beta[0-9]*|b[0-9]+"

    def _compare(self, other: Token) -> int:
        if isinstance(other, BetaToken):
            return sign(self.rev() - other.rev())
        if isinstance(other, AlphaToken):
            return 1
        if isinstance(other, (PreToken, RCToken, PatchToken, PostToken)):
            return -1
        return super()._compare(other)


class PreToken(CompositeToken):
    kind = "pre"
    pattern = r"pre[0-9]*"

    def _compare(self, other: Token) -> int:
        if isinstance(other, PreToken):
            return sign(self.rev() - other.rev())
        if isinstance(other, (AlphaToken, BetaToken)):
            return 1
        if isinstance(other, (RCToken, PatchToken, PostToken)):
            return -1
        return super()._compare(other)


class RCToken(CompositeToken):
    kind = "rc"
    pattern = r"rc[0-9]*"

    def _compare(self, other: Token) -> int:
        if isinstance(other, RCToken):
            return sign(self.rev() - other.rev())
        if isinstance(other, (AlphaToken, BetaToken, PreToken)):
            return 1
        if isinstance(other, (PatchToken, PostToken)):
            return -1
        return super()._compare(other)


class PatchToken(CompositeToken):
    kind = "patch"
    pattern = r"p[0-9]*"

    def _compare(self, other: Token) -> int:
        if isinstance(other, PatchToken):
            return sign(self.rev() - other.rev())
        if isinstance(other, (AlphaToken, BetaToken, RCToken, PreToken)):
            return 1
        return super()._compare(other)


class PostToken(CompositeToken):
    kind = "post"
    pattern = r".post[0-9]+"

    def _compare(self, other: Token) -> int:
        if isinstance(other, PostToken):
            return sign(self.rev() - other.rev())
        if isinstance(other, (AlphaToken, BetaToken, RCToken, PreToken)):
            return 1
        return super()._compare(other)


@total_ordering
class Version:
    """brew 的 Version：支持用比较运算符比较，可直接与字符串比较。"""

    TOKEN_CLASSES = (
        AlphaToken,
        BetaToken,
        PreToken,
        RCToken,
        PatchToken,
        PostToken,
        NumericToken,
        StringToken,
    )
    SCAN_PATTERN = re.compile(
        "|".join(f"(?P<{cls.kind}>{cls.pattern})" for cls in TOKEN_CLASSES),
        re.IGNORECASE,
    )

    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        if not isinstance(value, str):
            value = str(value)
        if not value:
            raise ValueError("Version must not be empty")
        self.value = value

    @property
    def tokens(self) -> list[Token]:
        token_classes = {cls.kind: cls for cls in self.TOKEN_CLASSES}

        def parse(match: re.Match[str]) -> Token:
            assert match.lastgroup is not None
            return token_classes[match.lastgroup](match.group(0))

        return [parse(match) for match in self.SCAN_PATTERN.finditer(self.value)]

    def _compare(self, other: object) -> int:
        """等价于 brew 的 Version#<=>，返回 -1/0/1。"""
        if isinstance(other, str):
            other = type(self)(other)
        if not isinstance(other, Version):
            raise TypeError(f"Cannot compare {type(self).__name__} with {type(other).__name__}")
        if self.value == other.value:
            return 0

        left_tokens = self.tokens
        right_tokens = other.tokens
        total = max(len(left_tokens), len(right_tokens))
        i = j = 0
        while i < total or j < total:
            a = left_tokens[i] if i < len(left_tokens) else NULL_TOKEN
            b = right_tokens[j] if j < len(right_tokens) else NULL_TOKEN
            comparison = a._compare(b)
            if comparison == 0:
                i += 1
                j += 1
            elif a.kind == "numeric" and b.kind != "numeric":
                if a._compare(NULL_TOKEN) > 0:
                    return 1
                i += 1
            elif a.kind != "numeric" and b.kind == "numeric":
                if b._compare(NULL_TOKEN) > 0:
                    return -1
                j += 1
            else:
                return comparison
        return 0

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, (str, Version)):
            return NotImplemented
        return self._compare(other) == 0

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, (str, Version)):
            return NotImplemented
        return self._compare(other) < 0

    def __str__(self) -> str:
        return self.value

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.value}>"


PKG_VERSION_RE = re.compile(r"(.+?)(?:_([0-9]+))?\Z")


class PkgVersion(Version):
    """brew 的 PkgVersion：版本号 + revision（如 1.2.3_2）。"""

    __slots__ = ("revision",)

    def __init__(self, value: str) -> None:
        match = PKG_VERSION_RE.fullmatch(str(value))
        if not match:
            raise ValueError(f"Invalid package version: {value!r}")
        super().__init__(match.group(1))
        self.revision = int(match.group(2) or 0)

    def _compare(self, other: object) -> int:
        if isinstance(other, str):
            other = type(self)(other)
        if not isinstance(other, Version):
            raise TypeError(f"Cannot compare {type(self).__name__} with {type(other).__name__}")
        comparison = super()._compare(other)
        if comparison:
            return comparison
        return sign(self.revision - getattr(other, "revision", 0))

    def __str__(self) -> str:
        return f"{self.value}_{self.revision}" if self.revision else self.value

    def __repr__(self) -> str:
        return f"<PkgVersion {self}>"


NULL_TOKEN = NullToken()


def upstream_version(formula_info: dict[str, Any]) -> str | None:
    """上游当前 stable 版本（含 revision），与 PR 目标版本可直接比较。"""
    stable = (formula_info.get("versions") or {}).get("stable")
    if not stable:
        return None
    revision = formula_info.get("revision") or 0
    return f"{stable}_{revision}" if revision else stable


def add_label_to_pr(number: int, labels: list[str]) -> bool:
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


def main() -> int:
    print(f"[*] Starting batch AI bump for {OWNER}/{REPO} (Using requests)...")
    print(f"[*] Target condition: PR has EXACTLY labels {sorted(REQUIRED_LABELS)}")
    print(f"[*] Require upstream Homebrew stable version to be no older than the PR target")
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

        number = cast(int, pr.get("number"))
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

        stable = upstream_version(formula_info)
        if not stable:
            print(f"[SKIP] PR #{number} ({formula} {target_version}): upstream has no stable version")
            skipped_count += 1
            continue

        if PkgVersion(target_version) > PkgVersion(stable):
            print(
                f"[SKIP] PR #{number} ({formula} {target_version}): "
                f"upstream stable is {stable}, older than the PR target"
            )
            skipped_count += 1
            continue

        print(
            f"[+ ] PR #{number} ({formula} {target_version}) is not newer than upstream {stable}, "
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
