"""Real Git checks for copying cached test repositories."""

from tests._git_fixtures import git_commit_fast, init_repo, repoint_origin, template_git


def test_cached_bare_origin_copies_are_clean_and_independent(tmp_path, git_templates):
    builds = 0

    def build(root):
        nonlocal builds
        builds += 1
        seed, bare, repo = root / "seed", root / "bare", root / "repo"
        base = init_repo(seed, {"tracked.txt": b"base\n"})
        bare.mkdir()
        template_git(bare, "init", "--template=", "--bare", "-b", "main")
        template_git(seed, "push", bare.as_posix(), "main")
        template_git(root, "clone", "-c", "core.autocrlf=false", bare.as_posix(), str(repo))
        return base

    def checkout(label):
        repo = tmp_path / label / "work tree"
        bare = repo.with_name("remote #1; fixture.git")
        base = git_templates.copy(build, repo=repo, bare=bare).encode()
        repoint_origin(repo, bare)
        assert template_git(repo, "status", "--porcelain") == b""
        assert template_git(repo, "remote", "get-url", "origin").decode().strip() == bare.as_posix()
        assert template_git(repo, "rev-parse", "@{upstream}").strip() == base
        assert set(template_git(repo, "ls-remote", "origin").splitlines()) == {
            base + b"\tHEAD", base + b"\trefs/heads/main",
        }
        return repo, bare, base

    first, first_bare, base = checkout("first")
    second, second_bare, second_base = checkout("second")
    assert second_base == base
    (first / "tracked.txt").write_bytes(b"changed\n")
    template_git(first, "add", "tracked.txt")
    git_commit_fast(first, "Change the first checkout")
    template_git(first, "push")
    tip = template_git(first, "rev-parse", "HEAD").strip()
    assert tip != base
    assert template_git(first_bare, "rev-parse", "main").strip() == tip
    assert template_git(second_bare, "rev-parse", "main").strip() == base
    assert template_git(second, "rev-parse", "HEAD").strip() == base
    assert template_git(second, "status", "--porcelain") == b""
    assert (second / "tracked.txt").read_bytes() == b"base\n"
    assert checkout("third")[2] == base
    assert builds == 1


def test_standalone_copy_supports_custom_branch_and_empty_commit(tmp_path, git_templates):
    def build(root):
        return init_repo(root / "repo", branch="fixture/empty")

    repo = tmp_path / "standalone"
    base = git_templates.copy(build, repo=repo)
    assert template_git(repo, "symbolic-ref", "--short", "HEAD").strip() == b"fixture/empty"
    assert template_git(repo, "rev-list", "HEAD").strip() == base.encode()
    assert template_git(repo, "ls-tree", "HEAD") == b""
    assert template_git(repo, "status", "--porcelain") == b""
