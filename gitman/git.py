"""Utilities to call Git commands."""

import os
import re
import shutil
from contextlib import suppress

import log

from . import common, settings
from .exceptions import ShellError
from .shell import call, pwd

SHALLOW_DEPTH = "--depth=1"
SHALLOW_FILTER = "--filter=blob:none"


def sanitize_sparse_paths(sparse_paths):
    """Strip trailing glob patterns for cone mode (e.g. 'src/*' -> 'src')."""
    return [p.rstrip("/*") if p.endswith("/*") else p for p in sparse_paths]


def git(*args, **kwargs):
    return call("git", *args, **kwargs)


def gitsvn(*args, **kwargs):
    return call("git", "svn", *args, **kwargs)


def clone(
    type,
    repo,
    path,
    *,
    cache=settings.CACHE,
    sparse_paths=None,
    rev=None,
    user_params=None,
    shallow=False,
):
    """Clone a new Git repository."""
    log.debug("Creating a new repository...")

    if user_params is None:
        user_params = []

    if type == "git-svn":
        # just the preparation for the svn deep clone / checkout here
        # clone will be made in update function to simplify source.py).
        os.makedirs(path)
        return

    assert type == "git"

    name = repo.split("/")[-1]
    if name.endswith(".git"):
        name = name[:-4]

    normpath = os.path.normpath(path)
    reference = os.path.join(cache, name + ".reference")
    sparse_paths_repo = repo if settings.CACHE_DISABLE else reference

    shallow = shallow and is_shallowable(rev)
    sparse = sparse_paths and sparse_paths[0]

    if not shallow and not settings.CACHE_DISABLE and not os.path.isdir(reference):
        git("clone", "--mirror", repo, reference, *user_params)

    # A SHA can't be cloned with `--branch`, so it is fetched into a new repository
    if sparse or (shallow and is_sha(rev)):
        os.makedirs(normpath)
        git("-C", normpath, "init")
        git("-C", normpath, "remote", "add", "origin", repo)

        if not shallow and not settings.CACHE_DISABLE:
            with open(
                "%s/%s/.git/objects/info/alternates" % (os.getcwd(), normpath),
                "w",
                encoding="utf-8",
            ) as fd:
                fd.write("%s/objects" % sparse_paths_repo)

        if sparse:
            git("-C", normpath, "sparse-checkout", "init", "--cone")
            git(
                "-C",
                normpath,
                "sparse-checkout",
                "set",
                *sanitize_sparse_paths(sparse_paths),
            )
        if shallow:
            try:
                git(
                    "-C",
                    normpath,
                    "fetch",
                    SHALLOW_DEPTH,
                    SHALLOW_FILTER,
                    "origin",
                    f"+{rev}:refs/remotes/origin/{rev}",
                )
            except ShellError:
                # Don't leave a half-initialized repository behind
                shutil.rmtree(normpath)
                raise
        else:
            git("-C", normpath, "fetch", "origin")
        git("-C", normpath, "checkout", rev)
    elif shallow:
        git(
            "clone",
            SHALLOW_DEPTH,
            SHALLOW_FILTER,
            "--single-branch",
            "--branch",
            rev,
            repo,
            normpath,
            *user_params,
        )
        # Allow switching to other revisions later
        git("-C", normpath, "remote", "set-branches", "origin", "*")
    elif settings.CACHE_DISABLE:
        git("clone", repo, normpath, *user_params)
    else:
        git("clone", "--reference-if-able", reference, repo, normpath, *user_params)


def create_branch_local(type, name: str, base_ref: str = "HEAD", recreate: bool = True):
    """Create a local branch.

    :param recreate: delete and create if already exists
    """
    if type == "git-svn":
        return  # ignore creating branch in case of git-svn

    assert type == "git"

    # Check if branch exists and delete
    if recreate and _local_branch_exists(name):
        git("branch", "-D", name, _show=False)

    # Create branch
    git("branch", name, base_ref, _show=False)


def checkout(type, branch_name: str):
    """Checkout a specific branch.

    :param branch_name: branch name for the checkout
    """
    if type == "git-svn":
        return  # ignore checkout in the case of git-svn

    assert type == "git"

    # Checkout branch
    git("checkout", branch_name)


def is_sha(rev, full=False):
    """Heuristically determine whether a revision corresponds to a commit SHA.

    Any sequence of 7 to 40 hexadecimal digits will be recognized as a
    commit SHA. The minimum of 7 digits is not an arbitrary choice, it
    is the default length for short SHAs in Git.

    :param full: only recognize a full SHA of exactly 40 hexadecimal digits
    """
    if not rev:
        return False
    is_hex = re.match("^[0-9a-f]{7,40}$", rev) is not None
    return is_hex and (not full or len(rev) == 40)


def is_shallowable(rev):
    """Determine whether a revision can be fetched on its own.

    This is possible for branches, tags, and full SHAs, but not for short SHAs
    or rev-parse strings.
    """
    if not rev or "@" in rev:
        return False
    return not is_sha(rev) or is_sha(rev, full=True)


def fetch(type, repo, path, rev=None, shallow=False):  # pylint: disable=unused-argument
    """Fetch the latest changes from the remote repository."""

    if type == "git-svn":
        # deep clone happens in update function
        return

    assert type == "git"

    git("remote", "set-url", "origin", repo)
    args = ["fetch", "--tags", "--force", "--prune", "origin"]
    shallow = shallow and is_shallowable(rev)
    if rev:
        if is_sha(rev) and not shallow:
            pass  # fetch only works with a SHA if already present locally
        elif "@" in rev:
            pass  # fetch doesn't work with rev-parse
        else:
            if shallow:
                # `--tags` would download every tag with its commit and tree, even
                # with a depth of 1. Without it, git still lists the remote tags
                # but only keeps those that point at the fetched commit.
                args.remove("--tags")
                # Storing a tracking ref makes git follow tags and enables checkout
                refspec = f"+{rev}:refs/remotes/origin/{rev}"
                args.extend([SHALLOW_DEPTH, SHALLOW_FILTER, refspec])
            else:
                args.append(rev)
    git(*args)


def valid():
    """Confirm the current directory is a valid working tree.

    Checking both the git working tree exists and that the top leve
    directory path matches the current directory path.
    """

    log.debug("Checking for a valid working tree...")

    try:
        git("rev-parse", "--is-inside-work-tree", _show=False)
    except ShellError:
        return False

    log.debug("Checking for a valid git top level...")
    gittoplevel = os.path.normpath(
        os.path.normcase(git("rev-parse", "--show-toplevel", _show=False)[0])
    )

    currentdir = os.path.normpath(os.path.normcase(pwd(_show=False)))
    status = False

    if gittoplevel == currentdir:
        status = True
    else:
        log.debug(
            "git top level: %s != current working directory: %s",
            gittoplevel,
            currentdir,
        )
        status = False
    return status


def rebuild(type, repo):  # pylint: disable=unused-argument
    """Rebuild a missing repo .git directory."""

    if type == "git-svn":
        # ignore rebuild in case of git-svn
        return

    assert type == "git"

    common.show("Rebuilding missing git repo...", color="message")
    git("init", _show=True)
    git("remote", "add", "origin", repo, _show=True)
    common.show("Rebuilt git repo...", color="message")


def changes(type, include_untracked=False, display_status=True, _show=False):
    """Determine if there are changes in the working tree."""
    status = False

    if type == "git-svn":
        return status  # ignore changes in case of git-svn

    assert type == "git"

    try:
        # Refresh changes
        git("update-index", "-q", "--refresh", _show=False)

        # Check for uncommitted changes
        git("diff-index", "--quiet", "HEAD", _show=_show)

        # Check for untracked files
        lines = git(
            "ls-files", "--others", "--exclude-standard", _show=_show, _stream=False
        )

    except ShellError:
        status = True

    else:
        status = bool(lines) and include_untracked

    if status and display_status:
        with suppress(ShellError):
            lines = git("status", _show=True, _stream=False)
            common.show(*lines, color="git_changes")

    return status


def am(patch, _skip=False):
    """Apply a patch.

    :param patch: the patch to be applied
    :param _skip: skip patch if applying fails
    """
    try:
        git("am", "--3way", patch, _show=True)
    except ShellError as e:
        if _skip:
            # Check if current git am is stuck
            rebase_dir = git("rev-parse", "--git-path", "rebase-apply", _show=False)
            if rebase_dir and os.path.isdir(rebase_dir[0]):
                try:
                    git("am", "--skip", _show=True, _ignore=True)
                except ShellError:
                    pass
        raise ShellError from e


def apply_sparse_checkout(sparse_paths):
    """Re-apply sparse-checkout paths to an existing working tree."""
    git("sparse-checkout", "set", *sanitize_sparse_paths(sparse_paths))


def update(
    type, repo, path, *, clean=True, fetch=False, rev=None
):  # pylint: disable=redefined-outer-name,unused-argument

    if type == "git-svn":
        # make deep clone here for simplification of sources.py
        # and to realize consistent readonly clone (always forced)

        # completly empty current directory (remove also hidden content)
        for root, dirs, files in os.walk("."):
            for f in files:
                os.unlink(os.path.join(root, f))
            for d in dirs:
                shutil.rmtree(os.path.join(root, d))

        # clone specified svn revision
        gitsvn("clone", "-r", rev, repo, ".")
        return

    assert type == "git"

    # Update the working tree to the specified revision.
    hide = {"_show": False, "_ignore": True}

    git("stash", **hide)
    if clean:
        git("clean", "--force", "-d", "-x", _show=False)

    rev = _get_sha_from_rev(rev)
    git("checkout", "--force", rev, _stream=False)
    git("branch", "--set-upstream-to", "origin/" + rev, **hide)

    if fetch:
        # if `rev` was a branch it might be tracking something older
        git("pull", "--ff-only", "--no-rebase", **hide)


def get_url(type):
    """Get the current repository's URL."""
    if type == "git-svn":
        return git("config", "--get", "svn-remote.svn.url", _show=False)[0]

    assert type == "git"

    return git("config", "--get", "remote.origin.url", _show=False)[0]


def get_hash(type, short=False, _show=False):
    """Get the current working tree's hash."""
    if type == "git-svn":
        return "".join(filter(str.isdigit, gitsvn("info", _show=_show)[4]))

    assert type == "git"
    args = ["rev-parse"]
    if short:
        args.append("--short")
    args.append("HEAD")
    return git(*args, _show=_show, _stream=False)[0]


def get_tag():
    """Get the current working tree's tag (if on a tag)."""
    return git("describe", "--tags", "--exact-match", _show=False, _ignore=True)[0]


def is_fetch_required(type, rev):
    if type == "git-svn":
        return False

    assert type == "git"

    return rev not in (get_branch(), get_hash(type), get_tag())


def get_branch():
    """Get the current working tree's branch."""
    return git("rev-parse", "--abbrev-ref", "HEAD", _show=False)[0]


def get_object_rev(object_name):
    """Get the revision associated with the object specified."""
    log_results = git("log", "-n", "1", object_name, _show=False, _ignore=True)

    commit_sha = None

    if len(log_results) > 0:
        if "commit" in log_results[0]:
            commit_sha = log_results[0].replace("commit ", "")

    return commit_sha


def _local_branch_exists(name) -> bool:
    """Check if a local branch exists."""
    try:
        git("rev-parse", "--verify", name, _show=False)
        return True
    except ShellError:
        return False


def _get_sha_from_rev(rev):
    """Get a rev-parse string's hash."""
    if "@{" in rev:
        parts = rev.split("@")
        branch = parts[0]
        date = parts[1].strip("{}")
        git("checkout", "--force", branch, _show=False)
        rev = git(
            "rev-list",
            "-n",
            "1",
            "--before={!r}".format(date),
            "--first-parent",
            branch,
            _show=False,
        )[0]
    return rev
