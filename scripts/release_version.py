"""Print the release tag for HEAD without changing the repository."""
import re
import subprocess
from pathlib import Path

TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
BREAKING = re.compile(r"^[\w-]+(?:\([^)]+\))?!: |^BREAKING[ -]CHANGE: ", re.MULTILINE)
FEATURE = re.compile(r"^feat(?:\([^)]+\))?: ")


def release_tag(repo: Path) -> str:
    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=repo, encoding="utf-8", errors="replace"
        ).strip()

    if git("rev-parse", "--is-shallow-repository") == "true":
        raise ValueError("Fetch the full history and tags before calculating a release")

    versions = {
        tuple(map(int, match.groups())): tag
        for tag in git("tag", "--list", "v*").splitlines()
        if (match := TAG.fullmatch(tag))
    }
    if not versions:
        return "v0.1.0"

    major, minor, patch = max(versions)
    previous = versions[major, minor, patch]
    if git("rev-parse", f"refs/tags/{previous}^{{commit}}") == git("rev-parse", "HEAD"):
        return previous
    if not git("tag", "--merged", "HEAD", "--list", previous):
        raise ValueError(f"HEAD does not include the latest release {previous}")

    messages = git("log", "--format=%B", "-z", f"refs/tags/{previous}..HEAD").split("\0")
    if any(BREAKING.search(message) for message in messages):
        return f"v{major + 1}.0.0"
    if any(FEATURE.match(message) for message in messages):
        return f"v{major}.{minor + 1}.0"
    return f"v{major}.{minor}.{patch + 1}"


if __name__ == "__main__":
    print(release_tag(Path.cwd()))
