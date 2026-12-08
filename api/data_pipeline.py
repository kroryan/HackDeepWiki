import asyncio
import base64
import fnmatch
import glob
import hashlib
import json
import logging
import os
import re
import subprocess
from typing import Optional
from urllib.parse import quote, urlparse, urlunparse

import adalflow as adal
import requests
import tiktoken
from adalflow.components.data_process import ToEmbeddings
from adalflow.core.db import LocalDB
from adalflow.core.types import Document, List
from requests.exceptions import RequestException

# Module-level import so api.code_splitter is loaded (and its
# EntityMapping.register("CodeAwareSplitter", ...) runs) at app startup, BEFORE
# any LocalDB.load_state() reload path can run in prepare_db_index. The local
# import inside prepare_data_pipeline alone is too late for the cached-.pkl
# early-return path, which would otherwise log "Unknown class type:
# CodeAwareSplitter" on every reload of a code-split project.
from api import code_splitter  # noqa: F401
from api.config import DEFAULT_EXCLUDED_DIRS, DEFAULT_EXCLUDED_FILES, configs
from api.data_root import get_data_root as get_adalflow_default_root_path
from api.fs_remove import has_checkout, remove_tree
from api.git_exe import git_executable
from api.network_policy import validate_outbound_url
from api.ollama_patch import OllamaDocumentProcessor
from api.tools.embedder import get_embedder

# Configure logging
logger = logging.getLogger(__name__)

# Maximum token limit for OpenAI embedding models
MAX_EMBEDDING_TOKENS = 8192
# Explicit connect/read bounds for source-provider APIs.  No remote request in
# the ingest path may wait forever and pin a FastAPI worker.
REMOTE_API_TIMEOUT = (10, 60)

# File extensions the indexer embeds. Module-level (not local to
# read_all_documents) so api.jobs.incremental.compute_diff walks the SAME set
# the splitter/embedder would touch -- otherwise the incremental diff tracks a
# different file set than the index, and a changed .rb/.kt would be missed by
# the diff (or a changed .html flagged by the diff but never re-embedded).
# Single source of truth for "what counts as a tracked source file".
CODE_EXTENSIONS: List[str] = [
    ".py", ".js", ".ts", ".java", ".cpp", ".c", ".h", ".hpp", ".go", ".rs",
    ".jsx", ".tsx", ".html", ".css", ".php", ".swift", ".cs",
]
DOC_EXTENSIONS: List[str] = [".md", ".txt", ".rst", ".json", ".yaml", ".yml"]

# Example/template config files that must NEVER be excluded, even though
# the exclude list's `.env.*` / `*.env` globs would catch them. These are
# documentation (the literal "copy this to .env and fill in your keys"
# template) -- they contain NO secrets -- and the wiki needs them to show
# users which env vars a project expects. Verified the globs were silently
# swallowing `.env.example`, so the generated wiki could never document the
# project's configuration surface. Matched on basename via fnmatch.
EXAMPLE_TEMPLATE_ALLOWLIST = (
    ".env.example", ".env.sample", ".env.template", ".env.dist",
    ".env.defaults", ".env.dev.example", ".env.prod.example",
    "*.env.example", "*.env.sample", "*.env.template",
)


def _is_example_template(file_name: str) -> bool:
    """True if the basename is an example/template config (allowlisted),
    i.e. it should survive the `.env.*` / `*.env` exclude globs."""
    if not file_name:
        return False
    name = os.path.basename(file_name)
    for pat in EXAMPLE_TEMPLATE_ALLOWLIST:
        if fnmatch.fnmatch(name, pat):
            return True
    return False

def count_tokens(text: str, embedder_type: str = None, is_ollama_embedder: bool = None) -> int:
    """
    Count the number of tokens in a text string using tiktoken.

    Args:
        text (str): The text to count tokens for.
        embedder_type (str, optional): The embedder type ('openai', 'google', 'ollama', 'bedrock').
                                     If None, will be determined from configuration.
        is_ollama_embedder (bool, optional): DEPRECATED. Use embedder_type instead.
                                           If None, will be determined from configuration.

    Returns:
        int: The number of tokens in the text.
    """
    try:
        # Handle backward compatibility
        if embedder_type is None and is_ollama_embedder is not None:
            embedder_type = 'ollama' if is_ollama_embedder else None
        
        # Determine embedder type if not specified
        if embedder_type is None:
            from api.config import get_embedder_type
            embedder_type = get_embedder_type()

        # Choose encoding based on embedder type
        if embedder_type == 'ollama':
            # Ollama typically uses cl100k_base encoding
            encoding = tiktoken.get_encoding("cl100k_base")
        elif embedder_type == 'google':
            # Google uses similar tokenization to GPT models for rough estimation
            encoding = tiktoken.get_encoding("cl100k_base")
        elif embedder_type == 'bedrock':
            # Bedrock embedding models vary; use a common GPT-like encoding for rough estimation
            encoding = tiktoken.get_encoding("cl100k_base")
        else:  # OpenAI or default
            # Use OpenAI embedding model encoding
            encoding = tiktoken.encoding_for_model("text-embedding-3-small")

        return len(encoding.encode(text))
    except Exception as e:
        # Fallback to a simple approximation if tiktoken fails
        logger.warning(f"Error counting tokens with tiktoken: {e}")
        # Rough approximation: 4 characters per token
        return len(text) // 4

def _build_clone_url(repo_url: str, repo_type: str = None, access_token: str = None) -> str:
    """Embeds an access token into a clone URL using each provider's auth
    scheme. Shared by download_repo (sync) and clone_repo_with_progress
    (async) so the two clones never drift out of sync with each other.
    """
    if not access_token:
        return repo_url
    parsed = urlparse(repo_url)
    # URL-encode the token to handle special characters
    encoded_token = quote(access_token, safe='')
    if repo_type == "github":
        # Format: https://{token}@{domain}/owner/repo.git
        # Works for both github.com and enterprise GitHub domains
        return urlunparse((parsed.scheme, f"{encoded_token}@{parsed.netloc}", parsed.path, '', '', ''))
    elif repo_type == "gitlab":
        # Format: https://oauth2:{token}@gitlab.com/owner/repo.git
        return urlunparse((parsed.scheme, f"oauth2:{encoded_token}@{parsed.netloc}", parsed.path, '', '', ''))
    elif repo_type == "bitbucket":
        # Bitbucket has two token formats with different auth schemes:
        #   - HTTP access tokens (prefix "ATCTT") use x-bitbucket-api-token-auth
        #   - App passwords (deprecated, EOL June 2026) use x-token-auth
        # Detect by token prefix so existing app password users keep working.
        auth_scheme = "x-bitbucket-api-token-auth" if access_token.startswith("ATCTT") else "x-token-auth"
        # Format: https://{auth_scheme}:{token}@bitbucket.org/owner/repo.git
        return urlunparse((parsed.scheme, f"{auth_scheme}:{encoded_token}@{parsed.netloc}", parsed.path, '', '', ''))
    return repo_url


def _sanitize_clone_error(error_msg: str, access_token: str = None) -> str:
    if access_token:
        error_msg = error_msg.replace(access_token, "***TOKEN***")
        error_msg = error_msg.replace(quote(access_token, safe=''), "***TOKEN***")
    return error_msg


def download_repo(repo_url: str, local_path: str, repo_type: str = None, access_token: str = None) -> str:
    """
    Downloads a Git repository (GitHub, GitLab, or Bitbucket) to a specified local path.

    Args:
        repo_type(str): Type of repository
        repo_url (str): The URL of the Git repository to clone.
        local_path (str): The local directory where the repository will be cloned.
        access_token (str, optional): Access token for private repositories.

    Returns:
        str: The output message from the `git` command.
    """
    try:
        # Resolve git first: on Windows this provisions a portable MinGit when
        # git isn't installed, instead of dying later with [WinError 2].
        logger.info(f"Preparing to clone repository to {local_path}")
        git_bin = git_executable()

        # Check if repository already exists
        if os.path.exists(local_path) and os.listdir(local_path):
            # Directory exists and is not empty
            logger.warning(f"Repository already exists at {local_path}. Using existing repository.")
            return f"Using existing repository at {local_path}"

        # Ensure the local path exists
        os.makedirs(local_path, exist_ok=True)

        clone_url = _build_clone_url(repo_url, repo_type, access_token)
        if access_token:
            logger.info("Using access token for authentication")

        # Clone the repository
        logger.info(f"Cloning repository from {repo_url} to {local_path}")
        # We use repo_url in the log to avoid exposing the token in logs
        result = subprocess.run(
            [git_bin, "clone", "--depth=1", "--single-branch", clone_url, local_path],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )

        logger.info("Repository cloned successfully")
        return result.stdout.decode("utf-8")

    except subprocess.CalledProcessError as e:
        error_msg = _sanitize_clone_error(e.stderr.decode('utf-8'), access_token)
        raise ValueError(f"Error during cloning: {error_msg}")
    except Exception as e:
        raise ValueError(f"An unexpected error occurred: {str(e)}")

# Alias for backward compatibility
download_github_repo = download_repo

_GIT_PROGRESS_RE = re.compile(r'^(?:remote:\s*)?([A-Za-z][A-Za-z \t]*?):\s*(\d{1,3})%')


def _parse_git_progress_line(line: str):
    """Parses one line of `git clone --progress`'s stderr output, e.g.
    "Receiving objects:  45% (450/1000), 1.20 MiB | 800.00 KiB/s" or
    "remote: Counting objects: 100% (500/500), done." into
    {"phase": "Receiving objects", "percent": 45}. Returns None for lines
    that carry no percentage (git also prints plain status lines).
    """
    line = line.strip()
    if not line:
        return None
    m = _GIT_PROGRESS_RE.match(line)
    if m:
        return {"phase": m.group(1).strip(), "percent": min(100, int(m.group(2)))}
    if line.lower().startswith("cloning into"):
        return {"phase": "Cloning", "percent": 0}
    return None


async def clone_repo_with_progress(repo_url: str, local_path: str, repo_type: str = None,
                                    access_token: str = None, on_progress=None,
                                    force: bool = False) -> None:
    """Same clone `download_repo` performs, but async and reporting git's
    own --progress phases (Enumerating/Counting/Compressing/Receiving/
    Resolving, each 0-100%) via `await on_progress(dict)` as they happen,
    instead of blocking silently until the whole clone finishes. Used by
    the /ws/repo/clone endpoint so the UI can show a real progress bar for
    the one potentially slow step in "open a repo for the first time"
    instead of a plain spinner.

    force: "Refresh Wiki" semantics -- wipe an existing clone and re-clone
        fresh instead of reusing it, so a refresh actually picks up new
        commits pushed to the remote since the first clone (this repo is
        never git-pulled otherwise -- see DatabaseManager._create_repo).
    """
    if os.path.exists(local_path) and (force or not has_checkout(local_path)):
        if on_progress:
            await on_progress({"phase": "Refreshing clone", "percent": 0})
        remove_tree(local_path)

    if has_checkout(local_path):
        if on_progress:
            await on_progress({"phase": "Using existing clone", "percent": 100})
        return

    os.makedirs(local_path, exist_ok=True)
    clone_url = _build_clone_url(repo_url, repo_type, access_token)

    # May download portable MinGit on first Windows run; keep it off the loop.
    git_bin = await asyncio.to_thread(git_executable)

    # git runs in a worker thread with a plain subprocess, not
    # asyncio.create_subprocess_exec: on Windows uvicorn's reload/worker mode
    # runs a SelectorEventLoop, which has no subprocess support and raises a
    # message-less NotImplementedError -- the clone never started, and a
    # forced refresh left an empty directory behind. Progress lines are
    # handed back to the loop through a queue as git prints them.
    loop = asyncio.get_running_loop()
    lines: "asyncio.Queue[Optional[str]]" = asyncio.Queue()
    stderr_chunks: list = []

    def run_git() -> int:
        proc = subprocess.Popen(
            [git_bin, "clone", "--progress", "--depth=1", "--single-branch", clone_url, local_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        buffer = ""
        try:
            while True:
                chunk = proc.stderr.read(256)
                if not chunk:
                    break
                stderr_chunks.append(chunk)
                buffer += chunk.decode("utf-8", errors="replace")
                parts = re.split(r"[\r\n]", buffer)
                buffer = parts.pop()
                for line in parts:
                    loop.call_soon_threadsafe(lines.put_nowait, line)
        finally:
            proc.stderr.close()
            returncode = proc.wait()
            loop.call_soon_threadsafe(lines.put_nowait, None)
        return returncode

    git_task = asyncio.create_task(asyncio.to_thread(run_git))
    while True:
        line = await lines.get()
        if line is None:
            break
        parsed = _parse_git_progress_line(line)
        if parsed and on_progress:
            await on_progress(parsed)
    returncode = await git_task

    if returncode != 0:
        error_msg = _sanitize_clone_error(b"".join(stderr_chunks).decode("utf-8", errors="replace"), access_token)
        raise ValueError(f"Error during cloning: {error_msg}")


_README_PATTERN = re.compile(r'^readme(?:\.[^.]+)?$', re.IGNORECASE)


def _walk_repo_tree(local_dir: str):
    """Builds the same {path, type} tree shape the GitHub/GitLab/Bitbucket
    APIs return (filtered to files, i.e. type == 'blob') plus the
    top-level README's content, by walking an already-cloned local
    directory instead of paginating a provider API.
    """
    tree = []
    readme_content = ""
    for root, dirs, files in os.walk(local_dir):
        dirs[:] = [d for d in dirs if d != '.git']
        rel_dir = os.path.relpath(root, local_dir)
        for file in files:
            rel_file = file if rel_dir == '.' else f"{rel_dir}/{file}"
            rel_file = rel_file.replace(os.sep, '/')
            tree.append({"path": rel_file, "type": "blob"})
            if rel_dir == '.' and not readme_content and _README_PATTERN.match(file):
                try:
                    with open(os.path.join(root, file), "r", encoding="utf-8", errors="replace") as f:
                        readme_content = f.read()
                except OSError:
                    pass
    return tree, readme_content


def _repo_default_branch(local_dir: str) -> str:
    try:
        result = subprocess.run(
            [git_executable(), "branch", "--show-current"],
            cwd=local_dir, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        return result.stdout.decode("utf-8").strip() or "main"
    except Exception:
        return "main"


def get_repo_structure(repo_url: str, repo_type: str, access_token: str = None, force: bool = False) -> dict:
    """File tree + default branch + README for a github/gitlab/bitbucket
    repo, read from the same local clone wiki generation itself uses
    (cloning it fresh via download_repo if it isn't there yet) instead of
    the provider's REST API -- the synchronous, no-progress counterpart to
    clone_repo_with_progress, used as the HTTP fallback when the WS
    /ws/repo/clone endpoint is unavailable.

    force: "Refresh Wiki" semantics -- wipe an existing clone and re-clone
        fresh. See clone_repo_with_progress.
    """
    local_dir = _local_clone_dir(repo_url, repo_type)
    if os.path.isdir(local_dir) and (force or not has_checkout(local_dir)):
        remove_tree(local_dir)
    if not has_checkout(local_dir):
        download_repo(repo_url, local_dir, repo_type, access_token)
    tree, readme_content = _walk_repo_tree(local_dir)
    return {
        "default_branch": _repo_default_branch(local_dir),
        "tree": tree,
        "readme": readme_content,
    }

def _exclude_website_user_content(documents: List[Document], repo_dir: str) -> List[Document]:
    """For a crawled website, drop pages the crawler flagged as likely
    user-generated content (profile/comment/forum pages -- see
    api.web_crawler.crawler._is_user_content) from the RAG index entirely.

    This is a hard filter, independent of the wiki-structure prompt telling
    the LLM to exclude these pages: the prompt is advisory (the LLM could
    still cite one via a retrieval match), while this guarantees such pages
    are never embedded/retrievable in the first place. User-generated
    content is excluded entirely -- there is no separate analysis pass for it.

    A no-op for anything that isn't a crawled website (no _site_meta.json
    present).
    """
    try:
        from api.web_crawler.site_store import read_site_meta
    except ImportError:
        return documents
    meta = read_site_meta(repo_dir)
    pages = meta.get("pages") or []
    if not pages:
        return documents
    user_content_paths = {
        p["relpath"] for p in pages
        if isinstance(p, dict) and p.get("likely_user_content")
    }
    if not user_content_paths:
        return documents
    filtered = [
        d for d in documents
        if (d.meta_data or {}).get("file_path") not in user_content_paths
    ]
    dropped = len(documents) - len(filtered)
    if dropped:
        logger.info(f"Excluded {dropped} likely-user-content page(s) from website RAG index")
    return filtered


def read_all_documents(path: str, embedder_type: str = None, is_ollama_embedder: bool = None,
                      excluded_dirs: List[str] = None, excluded_files: List[str] = None,
                      included_dirs: List[str] = None, included_files: List[str] = None):
    """
    Recursively reads all documents in a directory and its subdirectories.

    Args:
        path (str): The root directory path.
        embedder_type (str, optional): The embedder type ('openai', 'google', 'ollama').
                                     If None, will be determined from configuration.
        is_ollama_embedder (bool, optional): DEPRECATED. Use embedder_type instead.
                                           If None, will be determined from configuration.
        excluded_dirs (List[str], optional): List of directories to exclude from processing.
            Overrides the default configuration if provided.
        excluded_files (List[str], optional): List of file patterns to exclude from processing.
            Overrides the default configuration if provided.
        included_dirs (List[str], optional): List of directories to include exclusively.
            When provided, only files in these directories will be processed.
        included_files (List[str], optional): List of file patterns to include exclusively.
            When provided, only files matching these patterns will be processed.

    Returns:
        list: A list of Document objects with metadata.
    """
    # Handle backward compatibility
    if embedder_type is None and is_ollama_embedder is not None:
        embedder_type = 'ollama' if is_ollama_embedder else None
    documents = []
    # File extensions to look for, prioritizing code files. Reuse the
    # module-level CODE_EXTENSIONS / DOC_EXTENSIONS (single source of truth,
    # also used by api.jobs.incremental.compute_diff so the diff matches
    # exactly what the indexer would re-embed).
    code_extensions = CODE_EXTENSIONS
    doc_extensions = DOC_EXTENSIONS

    # Determine filtering mode: inclusion or exclusion
    use_inclusion_mode = (included_dirs is not None and len(included_dirs) > 0) or (included_files is not None and len(included_files) > 0)

    if use_inclusion_mode:
        # Inclusion mode: only process specified directories and files
        final_included_dirs = set(included_dirs) if included_dirs else set()
        final_included_files = set(included_files) if included_files else set()

        logger.info("Using inclusion mode")
        logger.info(f"Included directories: {list(final_included_dirs)}")
        logger.info(f"Included files: {list(final_included_files)}")

        # Convert to lists for processing
        included_dirs = list(final_included_dirs)
        included_files = list(final_included_files)
        excluded_dirs = []
        excluded_files = []
    else:
        # Exclusion mode: use default exclusions plus any additional ones
        final_excluded_dirs = set(DEFAULT_EXCLUDED_DIRS)
        final_excluded_files = set(DEFAULT_EXCLUDED_FILES)

        # Add any additional excluded directories from config
        if "file_filters" in configs and "excluded_dirs" in configs["file_filters"]:
            final_excluded_dirs.update(configs["file_filters"]["excluded_dirs"])

        # Add any additional excluded files from config
        if "file_filters" in configs and "excluded_files" in configs["file_filters"]:
            final_excluded_files.update(configs["file_filters"]["excluded_files"])

        # Add any explicitly provided excluded directories and files
        if excluded_dirs is not None:
            final_excluded_dirs.update(excluded_dirs)

        if excluded_files is not None:
            final_excluded_files.update(excluded_files)

        # Convert back to lists for compatibility
        excluded_dirs = list(final_excluded_dirs)
        excluded_files = list(final_excluded_files)
        included_dirs = []
        included_files = []

        logger.info("Using exclusion mode")
        logger.info(f"Excluded directories: {excluded_dirs}")
        logger.info(f"Excluded files: {excluded_files}")

    logger.info(f"Reading documents from {path}")

    def should_process_file(file_path: str, use_inclusion: bool, included_dirs: List[str], included_files: List[str],
                           excluded_dirs: List[str], excluded_files: List[str]) -> bool:
        """
        Determine if a file should be processed based on inclusion/exclusion rules.

        Args:
            file_path (str): The file path to check
            use_inclusion (bool): Whether to use inclusion mode
            included_dirs (List[str]): List of directories to include
            included_files (List[str]): List of files to include
            excluded_dirs (List[str]): List of directories to exclude
            excluded_files (List[str]): List of files to exclude

        Returns:
            bool: True if the file should be processed, False otherwise
        """
        # Relative to the repo root, not the raw absolute path -- otherwise
        # any excluded-dir name (docs/tmp/bin/build/log/target/... -- ~35
        # common names, see DEFAULT_EXCLUDED_DIRS) that happens to appear
        # ANYWHERE in the repo's ancestor path (e.g. the app's own data root,
        # or a local repo the user pointed at, living under a real directory
        # literally named "tmp" or "build") silently excluded every single
        # file in the entire repo -- verified live: a data root under
        # /tmp/claude.../ matched the "./tmp/" exclusion pattern via the
        # unrelated /tmp ancestor, not anything inside the repo itself, and
        # read_all_documents returned zero documents for a perfectly normal
        # repo as a result.
        rel_path = os.path.relpath(file_path, path)
        file_path_parts = os.path.normpath(rel_path).split(os.sep)
        file_name = os.path.basename(file_path)

        if use_inclusion:
            # Inclusion mode: file must be in included directories or match included files
            is_included = False

            # Check if file is in an included directory
            if included_dirs:
                for included in included_dirs:
                    clean_included = included.strip("./").rstrip("/")
                    if clean_included in file_path_parts:
                        is_included = True
                        break

            # Check if file matches included file patterns (fnmatch so glob
            # patterns work, not just exact/endswith matches).
            if not is_included and included_files:
                for included_file in included_files:
                    if fnmatch.fnmatch(file_name, included_file):
                        is_included = True
                        break

            # If no inclusion rules are specified for a category, allow all files from that category
            if not included_dirs and not included_files:
                is_included = True
            elif not included_dirs and included_files:
                # Only file patterns specified, allow all directories
                pass  # is_included is already set based on file patterns
            elif included_dirs and not included_files:
                # Only directory patterns specified, allow all files in included directories
                pass  # is_included is already set based on directory patterns

            return is_included
        else:
            # Exclusion mode: file must not be in excluded directories or match excluded files
            is_excluded = False

            # Check if file is in an excluded directory
            for excluded in excluded_dirs:
                clean_excluded = excluded.strip("./").rstrip("/")
                if clean_excluded in file_path_parts:
                    is_excluded = True
                    break

            # Check if file matches excluded file patterns. Use fnmatch so
            # glob entries in the exclude list (*.min.js, *.map, *.gz, *.env,
            # .env.*, ...) actually match -- the old `file_name ==
            # excluded_file` exact comparison meant every glob pattern
            # silently never excluded anything (jquery.min.js was indexed
            # despite "*.min.js" in the list), which both bloated the RAG
            # index with minified/binary junk and left config files that
            # SHOULD be excluded (literal names like pyproject.toml) working
            # by coincidence. fnmatch handles both literal names and globs.
            if not is_excluded:
                for excluded_file in excluded_files:
                    if fnmatch.fnmatch(file_name, excluded_file):
                        is_excluded = True
                        break

            # Example/template config files (.env.example, *.env.sample, ...)
            # are documentation, not secrets -- they must survive the
            # `.env.*` / `*.env` globs so the wiki can show users which env
            # vars the project expects (matters most in user-focused mode,
            # where configuration docs are exactly what the audience wants).
            if is_excluded and _is_example_template(file_name):
                is_excluded = False

            return not is_excluded

    # Process code files first
    for ext in code_extensions:
        files = glob.glob(f"{path}/**/*{ext}", recursive=True)
        for file_path in files:
            # Check if file should be processed based on inclusion/exclusion rules
            if not should_process_file(file_path, use_inclusion_mode, included_dirs, included_files, excluded_dirs, excluded_files):
                continue

            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    content = f.read()
                    relative_path = os.path.relpath(file_path, path)

                    # Determine if this is an implementation file (vs a test
                    # fixture/benchmark). The old heuristic wrongly excluded
                    # any path starting with "app_" (flagging common main
                    # entry points like app.py / app_server.py as
                    # non-implementation) and matched "test" anywhere in the
                    # path (false positives: protest.py, latest.py). Use path
                    # COMPONENTS instead: a file in a tests/test/__tests__
                    # directory, or named test_*/*_test.py/*_test.ts, is a
                    # test; everything else is an implementation file.
                    _parts = relative_path.split("/")
                    _name = _parts[-1].lower()
                    _test_dirs = {"tests", "test", "__tests__", "spec", "specs"}
                    is_implementation = not (
                        any(p.lower() in _test_dirs for p in _parts[:-1])
                        or _name.startswith("test_")
                        or _name.startswith("test.")
                        or _name.endswith("_test.py")
                        or _name.endswith("_test.ts")
                        or _name.endswith(".test.js")
                        or _name.endswith(".spec.js")
                        or _name.endswith(".spec.ts")
                    )

                    # Check token count
                    token_count = count_tokens(content, embedder_type)
                    if token_count > MAX_EMBEDDING_TOKENS * 10:
                        logger.warning(f"Skipping large file {relative_path}: Token count ({token_count}) exceeds limit")
                        continue

                    doc = Document(
                        text=content,
                        meta_data={
                            "file_path": relative_path,
                            "type": ext[1:],
                            "is_code": True,
                            "is_implementation": is_implementation,
                            "title": relative_path,
                            "token_count": token_count,
                        },
                    )
                    documents.append(doc)
            except Exception as e:
                logger.error(f"Error reading {file_path}: {e}")

    # Then process documentation files
    for ext in doc_extensions:
        files = glob.glob(f"{path}/**/*{ext}", recursive=True)
        for file_path in files:
            # Check if file should be processed based on inclusion/exclusion rules
            if not should_process_file(file_path, use_inclusion_mode, included_dirs, included_files, excluded_dirs, excluded_files):
                continue

            try:
                with open(file_path, "r", encoding="utf-8") as f:
                    content = f.read()
                    relative_path = os.path.relpath(file_path, path)

                    # Check token count
                    token_count = count_tokens(content, embedder_type)
                    if token_count > MAX_EMBEDDING_TOKENS:
                        logger.warning(f"Skipping large file {relative_path}: Token count ({token_count}) exceeds limit")
                        continue

                    doc = Document(
                        text=content,
                        meta_data={
                            "file_path": relative_path,
                            "type": ext[1:],
                            "is_code": False,
                            "is_implementation": False,
                            "title": relative_path,
                            "token_count": token_count,
                        },
                    )
                    documents.append(doc)
            except Exception as e:
                logger.error(f"Error reading {file_path}: {e}")

    logger.info(f"Found {len(documents)} documents")
    return documents

def prepare_data_pipeline(embedder_type: str = None, is_ollama_embedder: bool = None):
    """
    Creates and returns the data transformation pipeline.

    Args:
        embedder_type (str, optional): The embedder type ('openai', 'google', 'ollama').
                                     If None, will be determined from configuration.
        is_ollama_embedder (bool, optional): DEPRECATED. Use embedder_type instead.
                                           If None, will be determined from configuration.

    Returns:
        adal.Sequential: The data transformation pipeline
    """
    from api.config import get_embedder_config, get_embedder_type

    # Handle backward compatibility
    if embedder_type is None and is_ollama_embedder is not None:
        embedder_type = 'ollama' if is_ollama_embedder else None
    
    # Determine embedder type if not specified
    if embedder_type is None:
        embedder_type = get_embedder_type()

    # B18: code files must not be split mid-function. The plain word-splitter
    # cuts a function body in half at the 500-word window; CodeAwareSplitter
    # dispatches per document -- code is split on def/class/heading/paragraph
    # boundaries, prose keeps the exact previous word-splitter behaviour.
    from api.code_splitter import CodeAwareSplitter

    splitter = CodeAwareSplitter(**configs["text_splitter"])
    embedder_config = get_embedder_config()

    embedder = get_embedder(embedder_type=embedder_type)

    # Choose appropriate processor based on embedder type
    if embedder_type == 'ollama':
        model_name = embedder_config.get("model_kwargs", {}).get("model")
        if not model_name:
            raise ValueError("Ollama embedding model is not configured")
        batch_size = int(
            os.getenv(
                "OLLAMA_EMBED_BATCH_SIZE",
                str(embedder_config.get("batch_size", 32)),
            )
        )
        embedder_transformer = OllamaDocumentProcessor(
            embedder=embedder,
            model_name=model_name,
            batch_size=batch_size,
        )
    else:
        # Use batch processing for OpenAI and Google embedders
        batch_size = embedder_config.get("batch_size", 500)
        embedder_transformer = ToEmbeddings(
            embedder=embedder, batch_size=batch_size
        )

    data_transformer = adal.Sequential(
        splitter, embedder_transformer
    )  # sequential will chain together splitter and embedder
    return data_transformer

def transform_documents_and_save_to_db(
    documents: List[Document], db_path: str, embedder_type: str = None, is_ollama_embedder: bool = None
) -> LocalDB:
    """
    Transforms a list of documents and saves them to a local database.

    Args:
        documents (list): A list of `Document` objects.
        db_path (str): The path to the local database file.
        embedder_type (str, optional): The embedder type ('openai', 'google', 'ollama').
                                     If None, will be determined from configuration.
        is_ollama_embedder (bool, optional): DEPRECATED. Use embedder_type instead.
                                           If None, will be determined from configuration.
    """
    # Get the data transformer
    data_transformer = prepare_data_pipeline(embedder_type, is_ollama_embedder)

    # Save the documents to a local database
    db = LocalDB()
    db.register_transformer(transformer=data_transformer, key="split_and_embed")
    db.load(documents)
    db.transform(key="split_and_embed")
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    db.save_state(filepath=db_path)
    return db

def get_github_file_content(repo_url: str, file_path: str, access_token: str = None) -> str:
    """
    Retrieves the content of a file from a GitHub repository using the GitHub API.
    Supports both public GitHub (github.com) and GitHub Enterprise (custom domains).
    
    Args:
        repo_url (str): The URL of the GitHub repository 
                       (e.g., "https://github.com/username/repo" or "https://github.company.com/username/repo")
        file_path (str): The path to the file within the repository (e.g., "src/main.py")
        access_token (str, optional): GitHub personal access token for private repositories

    Returns:
        str: The content of the file as a string

    Raises:
        ValueError: If the file cannot be fetched or if the URL is not a valid GitHub URL
    """
    try:
        # Parse the repository URL to support both github.com and enterprise GitHub
        parsed_url = urlparse(repo_url)
        if not parsed_url.scheme or not parsed_url.netloc:
            raise ValueError("Not a valid GitHub repository URL")

        # Check if it's a GitHub-like URL structure
        path_parts = parsed_url.path.strip('/').split('/')
        if len(path_parts) < 2:
            raise ValueError("Invalid GitHub URL format - expected format: https://domain/owner/repo")

        owner = path_parts[-2]
        repo = path_parts[-1].replace(".git", "")

        # Determine the API base URL
        if parsed_url.netloc == "github.com":
            # Public GitHub
            api_base = "https://api.github.com"
        else:
            # GitHub Enterprise - API is typically at https://domain/api/v3/
            api_base = f"{parsed_url.scheme}://{parsed_url.netloc}/api/v3"
        
        # Use GitHub API to get file content
        # The API endpoint for getting file content is: /repos/{owner}/{repo}/contents/{path}
        api_url = f"{api_base}/repos/{owner}/{repo}/contents/{file_path}"

        # Fetch file content from GitHub API
        headers = {}
        if access_token:
            headers["Authorization"] = f"token {access_token}"
        logger.info(f"Fetching file content from GitHub API: {api_url}")
        try:
            validate_outbound_url(api_url)
            response = requests.get(
                api_url, headers=headers, timeout=REMOTE_API_TIMEOUT
            )
            response.raise_for_status()
        except RequestException as e:
            raise ValueError(f"Error fetching file content: {e}")
        try:
            content_data = response.json()
        except json.JSONDecodeError:
            raise ValueError("Invalid response from GitHub API")

        # Check if we got an error response
        if "message" in content_data and "documentation_url" in content_data:
            raise ValueError(f"GitHub API error: {content_data['message']}")

        # GitHub API returns file content as base64 encoded string
        if "content" in content_data and "encoding" in content_data:
            if content_data["encoding"] == "base64":
                # The content might be split into lines, so join them first
                content_base64 = content_data["content"].replace("\n", "")
                content = base64.b64decode(content_base64).decode("utf-8")
                return content
            else:
                raise ValueError(f"Unexpected encoding: {content_data['encoding']}")
        else:
            raise ValueError("File content not found in GitHub API response")

    except Exception as e:
        raise ValueError(f"Failed to get file content: {str(e)}")

def get_gitlab_file_content(repo_url: str, file_path: str, access_token: str = None) -> str:
    """
    Retrieves the content of a file from a GitLab repository (cloud or self-hosted).

    Args:
        repo_url (str): The GitLab repo URL (e.g., "https://gitlab.com/username/repo" or "http://localhost/group/project")
        file_path (str): File path within the repository (e.g., "src/main.py")
        access_token (str, optional): GitLab personal access token

    Returns:
        str: File content

    Raises:
        ValueError: If anything fails
    """
    try:
        # Parse and validate the URL
        parsed_url = urlparse(repo_url)
        if not parsed_url.scheme or not parsed_url.netloc:
            raise ValueError("Not a valid GitLab repository URL")

        gitlab_domain = f"{parsed_url.scheme}://{parsed_url.netloc}"
        if parsed_url.port not in (None, 80, 443):
            gitlab_domain += f":{parsed_url.port}"
        path_parts = parsed_url.path.strip("/").split("/")
        if len(path_parts) < 2:
            raise ValueError("Invalid GitLab URL format — expected something like https://gitlab.domain.com/group/project")

        # Build project path and encode for API
        project_path = "/".join(path_parts).replace(".git", "")
        encoded_project_path = quote(project_path, safe='')

        # Encode file path
        encoded_file_path = quote(file_path, safe='')

        # Try to get the default branch from the project info
        default_branch = None
        try:
            project_info_url = f"{gitlab_domain}/api/v4/projects/{encoded_project_path}"
            project_headers = {}
            if access_token:
                project_headers["PRIVATE-TOKEN"] = access_token
            
            validate_outbound_url(project_info_url)
            project_response = requests.get(
                project_info_url,
                headers=project_headers,
                timeout=REMOTE_API_TIMEOUT,
            )
            if project_response.status_code == 200:
                project_data = project_response.json()
                default_branch = project_data.get('default_branch', 'main')
                logger.info(f"Found default branch: {default_branch}")
            else:
                logger.warning("Could not fetch project info, using 'main' as default branch")
                default_branch = 'main'
        except Exception as e:
            logger.warning(f"Error fetching project info: {e}, using 'main' as default branch")
            default_branch = 'main'

        api_url = f"{gitlab_domain}/api/v4/projects/{encoded_project_path}/repository/files/{encoded_file_path}/raw?ref={default_branch}"
        # Fetch file content from GitLab API
        headers = {}
        if access_token:
            headers["PRIVATE-TOKEN"] = access_token
        logger.info(f"Fetching file content from GitLab API: {api_url}")
        try:
            validate_outbound_url(api_url)
            response = requests.get(
                api_url, headers=headers, timeout=REMOTE_API_TIMEOUT
            )
            response.raise_for_status()
            content = response.text
        except RequestException as e:
            raise ValueError(f"Error fetching file content: {e}")

        # Check for GitLab error response (JSON instead of raw file)
        if content.startswith("{") and '"message":' in content:
            try:
                error_data = json.loads(content)
                if "message" in error_data:
                    raise ValueError(f"GitLab API error: {error_data['message']}")
            except json.JSONDecodeError:
                pass

        return content

    except Exception as e:
        raise ValueError(f"Failed to get file content: {str(e)}")

def get_bitbucket_file_content(repo_url: str, file_path: str, access_token: str = None) -> str:
    """
    Retrieves the content of a file from a Bitbucket repository using the Bitbucket API.

    Args:
        repo_url (str): The URL of the Bitbucket repository (e.g., "https://bitbucket.org/username/repo")
        file_path (str): The path to the file within the repository (e.g., "src/main.py")
        access_token (str, optional): Bitbucket personal access token for private repositories

    Returns:
        str: The content of the file as a string
    """
    try:
        # Extract owner and repo name from Bitbucket URL
        if not (repo_url.startswith("https://bitbucket.org/") or repo_url.startswith("http://bitbucket.org/")):
            raise ValueError("Not a valid Bitbucket repository URL")

        parts = repo_url.rstrip('/').split('/')
        if len(parts) < 5:
            raise ValueError("Invalid Bitbucket URL format")

        owner = parts[-2]
        repo = parts[-1].replace(".git", "")

        # Try to get the default branch from the repository info
        default_branch = None
        try:
            repo_info_url = f"https://api.bitbucket.org/2.0/repositories/{owner}/{repo}"
            repo_headers = {}
            if access_token:
                repo_headers["Authorization"] = f"Bearer {access_token}"
            
            validate_outbound_url(repo_info_url)
            repo_response = requests.get(
                repo_info_url,
                headers=repo_headers,
                timeout=REMOTE_API_TIMEOUT,
            )
            if repo_response.status_code == 200:
                repo_data = repo_response.json()
                default_branch = repo_data.get('mainbranch', {}).get('name', 'main')
                logger.info(f"Found default branch: {default_branch}")
            else:
                logger.warning("Could not fetch repository info, using 'main' as default branch")
                default_branch = 'main'
        except Exception as e:
            logger.warning(f"Error fetching repository info: {e}, using 'main' as default branch")
            default_branch = 'main'

        # Use Bitbucket API to get file content
        # The API endpoint for getting file content is: /2.0/repositories/{owner}/{repo}/src/{branch}/{path}
        api_url = f"https://api.bitbucket.org/2.0/repositories/{owner}/{repo}/src/{default_branch}/{file_path}"

        # Fetch file content from Bitbucket API
        headers = {}
        if access_token:
            headers["Authorization"] = f"Bearer {access_token}"
        logger.info(f"Fetching file content from Bitbucket API: {api_url}")
        try:
            validate_outbound_url(api_url)
            response = requests.get(
                api_url, headers=headers, timeout=REMOTE_API_TIMEOUT
            )
            if response.status_code == 200:
                content = response.text
            elif response.status_code == 404:
                raise ValueError("File not found on Bitbucket. Please check the file path and repository.")
            elif response.status_code == 401:
                raise ValueError("Unauthorized access to Bitbucket. Please check your access token.")
            elif response.status_code == 403:
                raise ValueError("Forbidden access to Bitbucket. You might not have permission to access this file.")
            elif response.status_code == 500:
                raise ValueError("Internal server error on Bitbucket. Please try again later.")
            else:
                response.raise_for_status()
                content = response.text
            return content
        except RequestException as e:
            raise ValueError(f"Error fetching file content: {e}")

    except Exception as e:
        raise ValueError(f"Failed to get file content: {str(e)}")


def get_local_file_content(repo_path: str, file_path: str) -> str:
    """Read a file's content directly from a local repository directory on
    disk. Used for repo_type == 'local' (and any other non-github/gitlab/
    bitbucket type), where repo_url doubles as a filesystem path -- the
    same convention DatabaseManager.prepare_database already uses to
    decide "local" vs. "clone from URL" (just "doesn't start with
    http(s)://", see prepare_database above).

    file_path is resolved relative to repo_path and validated to stay
    inside it, so a crafted "../../etc/passwd" can't escape the repo root.
    """
    repo_root = os.path.abspath(repo_path)
    full_path = os.path.abspath(os.path.join(repo_root, file_path))
    if full_path != repo_root and not full_path.startswith(repo_root + os.sep):
        raise ValueError(f"File path '{file_path}' resolves outside the repository root")
    if not os.path.isfile(full_path):
        raise ValueError(f"File not found: {file_path}")
    try:
        with open(full_path, "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError as e:
        raise ValueError(f"Error reading file {file_path}: {e}")


def _local_clone_dir(repo_url: str, repo_type: str) -> str:
    """Local clone directory for a github/gitlab/bitbucket repo_url, using
    the exact same naming convention DatabaseManager._create_repo already
    uses (~/.adalflow/repos/{owner}_{repo}, or HACKDEEPWIKI_DATA_DIR's
    equivalent) -- so this resolves to the very clone wiki generation
    already made, without re-deriving or duplicating that logic elsewhere.
    """
    root_path = get_adalflow_default_root_path()
    url_parts = repo_url.rstrip('/').split('/')
    if repo_type in ("github", "gitlab", "bitbucket") and len(url_parts) >= 5:
        owner = url_parts[-2]
        repo = url_parts[-1].replace(".git", "")
        repo_name = f"{owner}_{repo}"
    else:
        repo_name = url_parts[-1].replace(".git", "")
    return os.path.join(root_path, "repos", repo_name)


def get_file_content(repo_url: str, file_path: str, repo_type: str = None, access_token: str = None) -> str:
    """
    Retrieves the content of a file from a Git repository (GitHub, GitLab,
    Bitbucket) or, for a local repository, directly from disk.

    Args:
        repo_type (str): Type of repository
        repo_url (str): The URL of the repository, or its local filesystem
            path when repo_type == 'local'
        file_path (str): The path to the file within the repository
        access_token (str, optional): Access token for private repositories

    Returns:
        str: The content of the file as a string

    Raises:
        ValueError: If the file cannot be fetched or if the URL is not valid
    """
    if repo_type in ("github", "gitlab", "bitbucket"):
        # Wiki generation already cloned this repo to disk (DatabaseManager
        # ._create_repo) -- prefer reading straight from that clone over
        # the provider's REST API, which is both slower per file and
        # subject to a low unauthenticated rate limit that a single wiki
        # page's citations (a dozen-plus files) can trip in one go. Only
        # fall back to the API if there's no local clone yet, or the file
        # genuinely isn't in it.
        local_dir = _local_clone_dir(repo_url, repo_type)
        if os.path.isdir(local_dir):
            try:
                return get_local_file_content(local_dir, file_path)
            except ValueError:
                pass

    if repo_type == "github":
        return get_github_file_content(repo_url, file_path, access_token)
    elif repo_type == "gitlab":
        return get_gitlab_file_content(repo_url, file_path, access_token)
    elif repo_type == "bitbucket":
        return get_bitbucket_file_content(repo_url, file_path, access_token)
    else:
        return get_local_file_content(repo_url, file_path)

class DatabaseManager:
    """
    Manages the creation, loading, transformation, and persistence of LocalDB instances.
    """

    def __init__(self):
        self.db = None
        self.repo_url_or_path = None
        self.repo_paths = None

    def prepare_database(self, repo_url_or_path: str, repo_type: str = None, access_token: str = None,
                         embedder_type: str = None, is_ollama_embedder: bool = None,
                         excluded_dirs: List[str] = None, excluded_files: List[str] = None,
                         included_dirs: List[str] = None, included_files: List[str] = None,
                         force: bool = False) -> List[Document]:
        """
        Create a new database from the repository.

        Args:
            repo_type(str): Type of repository
            repo_url_or_path (str): The URL or local path of the repository
            access_token (str, optional): Access token for private repositories
            embedder_type (str, optional): Embedder type to use ('openai', 'google', 'ollama').
                                         If None, will be determined from configuration.
            is_ollama_embedder (bool, optional): DEPRECATED. Use embedder_type instead.
                                               If None, will be determined from configuration.
            excluded_dirs (List[str], optional): List of directories to exclude from processing
            excluded_files (List[str], optional): List of file patterns to exclude from processing
            included_dirs (List[str], optional): List of directories to include exclusively
            included_files (List[str], optional): List of file patterns to include exclusively
            force (bool, optional): "Refresh Wiki" semantics -- re-clone git-hosted repos
                fresh (see _create_repo) AND rebuild the embeddings index from scratch
                instead of trusting whatever's cached on disk (see prepare_db_index).
                Without this, a cached .pkl is loaded as-is regardless of whether the
                underlying files changed since it was built (no mtime/hash check exists),
                so a "refreshed" wiki could still be written from stale embeddings.

        Returns:
            List[Document]: List of Document objects
        """
        # Handle backward compatibility
        if embedder_type is None and is_ollama_embedder is not None:
            embedder_type = 'ollama' if is_ollama_embedder else None

        self.reset_database()
        self._create_repo(repo_url_or_path, repo_type, access_token, force=force)
        return self.prepare_db_index(embedder_type=embedder_type, excluded_dirs=excluded_dirs, excluded_files=excluded_files,
                                   included_dirs=included_dirs, included_files=included_files, force=force)

    def reset_database(self):
        """
        Reset the database to its initial state.
        """
        self.db = None
        self.repo_url_or_path = None
        self.repo_paths = None

    def _extract_repo_name_from_url(self, repo_url_or_path: str, repo_type: str) -> str:
        # Extract owner and repo name to create unique identifier
        url_parts = repo_url_or_path.rstrip('/').split('/')

        if repo_type in ["github", "gitlab", "bitbucket"] and len(url_parts) >= 5:
            # GitHub URL format: https://github.com/owner/repo
            # GitLab URL format: https://gitlab.com/owner/repo or https://gitlab.com/group/subgroup/repo
            # Bitbucket URL format: https://bitbucket.org/owner/repo
            owner = url_parts[-2]
            repo = url_parts[-1].replace(".git", "")
            repo_name = f"{owner}_{repo}"
        else:
            repo_name = url_parts[-1].replace(".git", "")
        return repo_name

    def _create_repo(self, repo_url_or_path: str, repo_type: str = None, access_token: str = None,
                      force: bool = False) -> None:
        """
        Download and prepare all paths.
        Paths:
        ~/.adalflow/repos/{owner}_{repo_name} (for url, local path will be the same)
        ~/.adalflow/databases/{owner}_{repo_name}.pkl

        Args:
            repo_type(str): Type of repository
            repo_url_or_path (str): The URL or local path of the repository
            access_token (str, optional): Access token for private repositories
            force (bool, optional): "Refresh Wiki" semantics -- re-clone a git-hosted
                repo from scratch instead of reusing whatever's already on disk, so
                the wiki reflects the remote's current state instead of whatever
                commit happened to be cloned the first time. No-op for local paths
                (already read live from disk) and websites (their own /ws/website/crawl
                "fresh" flag already handles this).
        """
        logger.info(f"Preparing repo storage for {repo_url_or_path}...")

        try:
            # Strip whitespace to handle URLs with leading/trailing spaces
            repo_url_or_path = repo_url_or_path.strip()
            
            root_path = get_adalflow_default_root_path()

            os.makedirs(root_path, exist_ok=True)
            # website: the "repo" is a directory of crawled Markdown pages the
            # /ws/website/crawl endpoint already produced (see
            # api.web_crawler.site_store.website_local_dir) -- there is
            # nothing to git-clone, so skip straight to using that directory.
            #
            # fanwiki: a MediaWiki XML export imported via api.fanwiki_import,
            # which writes into the exact same website_local_dir(start_url)
            # layout (front-matter Markdown pages + _site_meta.json) so it can
            # share every bit of this "read pages from a local dir" handling
            # -- the only thing that must stay repo_type-distinct is the
            # frontend's *crawl* trigger (fetchRepositoryStructure), which
            # must never re-crawl a fanwiki import's synthetic start_url.
            if repo_type in ("website", "fanwiki"):
                from api.web_crawler.site_store import website_local_dir, website_repo_name
                repo_name = website_repo_name(repo_url_or_path)
                save_repo_dir = website_local_dir(repo_url_or_path)
                if not (os.path.isdir(save_repo_dir) and os.listdir(save_repo_dir)):
                    raise ValueError(
                        f"No crawled/imported data found for {repo_url_or_path} at {save_repo_dir}. "
                        "The site must be crawled via /ws/website/crawl, or a fanwiki dump imported "
                        "via /ws/fanwiki/import, before generating a wiki."
                    )
            # url
            elif repo_url_or_path.startswith("https://") or repo_url_or_path.startswith("http://"):
                # Extract the repository name from the URL
                repo_name = self._extract_repo_name_from_url(repo_url_or_path, repo_type)
                logger.info(f"Extracted repo name: {repo_name}")

                save_repo_dir = os.path.join(root_path, "repos", repo_name)

                # Check if the repository directory already exists and is not empty
                if force and os.path.exists(save_repo_dir):
                    logger.info(f"Force refresh requested: removing existing clone at {save_repo_dir} to re-clone fresh.")
                    remove_tree(save_repo_dir)
                elif os.path.exists(save_repo_dir) and not has_checkout(save_repo_dir):
                    logger.warning(f"Clone at {save_repo_dir} has no checked-out files (interrupted clone or failed delete); re-cloning.")
                    remove_tree(save_repo_dir)

                if not has_checkout(save_repo_dir):
                    # Only download if the repository doesn't exist or is empty
                    download_repo(repo_url_or_path, save_repo_dir, repo_type, access_token)
                else:
                    logger.info(f"Repository already exists at {save_repo_dir}. Using existing repository.")
            else:  # local path
                # os.path.basename of a path ending in "/" returns "" (the local-repo
                # UI always appends a trailing slash), which used to collapse the
                # cache filename to the literal "databases/.pkl" -- every local repo
                # opened this way shared and clobbered the same cache file. Strip the
                # trailing slash first, and fall back to a hash of the full path if
                # basename is still empty (e.g. repo_url_or_path == "/").
                repo_name = os.path.basename(repo_url_or_path.rstrip('/').rstrip('\\'))
                if not repo_name:
                    repo_name = hashlib.sha1(repo_url_or_path.encode('utf-8')).hexdigest()[:16]
                save_repo_dir = repo_url_or_path

            save_db_file = os.path.join(root_path, "databases", f"{repo_name}.pkl")
            os.makedirs(save_repo_dir, exist_ok=True)
            os.makedirs(os.path.dirname(save_db_file), exist_ok=True)

            self.repo_paths = {
                "save_repo_dir": save_repo_dir,
                "save_db_file": save_db_file,
            }
            self.repo_url_or_path = repo_url_or_path
            logger.info(f"Repo paths: {self.repo_paths}")

        except Exception as e:
            logger.error(f"Failed to create repository structure: {e}")
            raise

    def prepare_db_index(self, embedder_type: str = None, is_ollama_embedder: bool = None,
                        excluded_dirs: List[str] = None, excluded_files: List[str] = None,
                        included_dirs: List[str] = None, included_files: List[str] = None,
                        force: bool = False) -> List[Document]:
        """
        Prepare the indexed database for the repository.

        Args:
            embedder_type (str, optional): Embedder type to use ('openai', 'google', 'ollama').
                                         If None, will be determined from configuration.
            is_ollama_embedder (bool, optional): DEPRECATED. Use embedder_type instead.
                                               If None, will be determined from configuration.
            excluded_dirs (List[str], optional): List of directories to exclude from processing
            excluded_files (List[str], optional): List of file patterns to exclude from processing
            included_dirs (List[str], optional): List of directories to include exclusively
            included_files (List[str], optional): List of file patterns to include exclusively
            force (bool, optional): "Refresh Wiki" semantics -- skip loading the cached
                .pkl (there's no mtime/hash check, so a cache hit is otherwise trusted
                blindly even if the underlying files changed since it was built) and
                rebuild the embeddings index from scratch so RAG-backed content actually
                reflects the current state of the repo/folder/site.

        Returns:
            List[Document]: List of Document objects
        """
        def _embedding_vector_length(doc: Document) -> int:
            vector = getattr(doc, "vector", None)
            if vector is None:
                return 0
            try:
                if hasattr(vector, "shape"):
                    if len(vector.shape) == 0:
                        return 0
                    return int(vector.shape[-1])
                if hasattr(vector, "__len__"):
                    return int(len(vector))
            except Exception:
                return 0
            return 0

        # Handle backward compatibility
        if embedder_type is None and is_ollama_embedder is not None:
            embedder_type = 'ollama' if is_ollama_embedder else None
        # check the database
        if force and self.repo_paths and os.path.exists(self.repo_paths["save_db_file"]):
            logger.info("Force refresh requested: discarding cached embeddings database to rebuild fresh.")
        elif self.repo_paths and os.path.exists(self.repo_paths["save_db_file"]):
            logger.info("Loading existing database...")
            # Validate the cached index was built with the SAME embedder
            # configuration currently in effect. Without this, switching
            # embedder (OpenAI<->Ollama) or even just changing
            # `dimensions`/`model` reuses a .pkl whose vectors don't match
            # the query embedder's dimension, and FAISS fails at retrieval
            # with "All embeddings should be of the same size" -- a hard
            # error with no usable wiki. There's no mtime/hash on the .pkl
            # otherwise (see `force` docstring), so this fingerprint is the
            # only automatic invalidation signal.
            fingerprint_path = self.repo_paths["save_db_file"] + ".fingerprint"
            current_fingerprint = self._embedder_fingerprint(embedder_type)
            cached_fingerprint = None
            try:
                if os.path.exists(fingerprint_path):
                    with open(fingerprint_path, "r", encoding="utf-8") as f:
                        cached_fingerprint = f.read().strip()
            except OSError:
                pass
            if current_fingerprint and cached_fingerprint and cached_fingerprint != current_fingerprint:
                logger.warning(
                    "Cached embeddings were built with a different embedder config "
                    "(cached=%s, current=%s) -- rebuilding index from scratch to "
                    "avoid a dimension/provider mismatch at retrieval time.",
                    cached_fingerprint, current_fingerprint,
                )
                # Fall through to a fresh build instead of loading the stale .pkl.
            else:
                try:
                    self.db = LocalDB.load_state(self.repo_paths["save_db_file"])
                    documents = self.db.get_transformed_data(key="split_and_embed")
                    if documents:
                        lengths = [_embedding_vector_length(doc) for doc in documents]
                        non_empty = sum(1 for n in lengths if n > 0)
                        empty = len(lengths) - non_empty
                        sample_sizes = sorted({n for n in lengths if n > 0})[:3]
                        logger.info(
                            "Loaded %s documents from existing database (embeddings: %s non-empty, %s empty; sample_dims=%s)",
                            len(documents),
                            non_empty,
                            empty,
                            sample_sizes,
                        )

                        if non_empty == 0:
                            logger.warning(
                                "Existing database contains no usable embeddings. Rebuilding embeddings..."
                            )
                        else:
                            return documents
                except Exception as e:
                    logger.error(f"Error loading existing database: {e}")
                    # Continue to create a new database

        # prepare the database
        logger.info("Creating new database...")
        documents = read_all_documents(
            self.repo_paths["save_repo_dir"],
            embedder_type=embedder_type,
            excluded_dirs=excluded_dirs,
            excluded_files=excluded_files,
            included_dirs=included_dirs,
            included_files=included_files
        )
        documents = _exclude_website_user_content(documents, self.repo_paths["save_repo_dir"])
        self.db = transform_documents_and_save_to_db(
            documents, self.repo_paths["save_db_file"], embedder_type=embedder_type
        )
        # Persist the embedder config fingerprint alongside the freshly built
        # .pkl so a future prepare_db_index call can detect that the index no
        # longer matches the active embedder (see the load-side check above).
        fingerprint_path = self.repo_paths["save_db_file"] + ".fingerprint"
        current_fingerprint = self._embedder_fingerprint(embedder_type)
        if current_fingerprint:
            try:
                with open(fingerprint_path, "w", encoding="utf-8") as f:
                    f.write(current_fingerprint)
            except OSError as e:
                logger.warning(f"Could not write embedder fingerprint: {e}")
        logger.info(f"Total documents: {len(documents)}")
        transformed_docs = self.db.get_transformed_data(key="split_and_embed")
        logger.info(f"Total transformed documents: {len(transformed_docs)}")
        return transformed_docs

    @staticmethod
    def _embedder_fingerprint(embedder_type: str = None) -> Optional[str]:
        """A stable signature of the active embedder configuration (provider
        type + model + dimensions + any task_type/batch settings) so the
        cached .pkl can be auto-invalidated when the user switches embedder
        or changes `dimensions` without clicking "Refresh Wiki". Returns
        None if the config can't be read, in which case no fingerprint
        check is applied (safe fallback -- behaves as before)."""
        try:
            from api.config import get_embedder_config
            cfg = get_embedder_config() or {}
            model_kwargs = cfg.get("model_kwargs", {}) or {}
            parts = [
                str(embedder_type or ""),
                str(cfg.get("client_class", "")),
                str(model_kwargs.get("model", "")),
                str(model_kwargs.get("dimensions", "")),
                str(model_kwargs.get("task_type", "")),
                str(cfg.get("batch_size", "")),
            ]
            return "|".join(parts)
        except Exception:
            return None

    def prepare_retriever(self, repo_url_or_path: str, repo_type: str = None, access_token: str = None):
        """
        Prepare the retriever for a repository.
        This is a compatibility method for the isolated API.

        Args:
            repo_type(str): Type of repository
            repo_url_or_path (str): The URL or local path of the repository
            access_token (str, optional): Access token for private repositories

        Returns:
            List[Document]: List of Document objects
        """
        return self.prepare_database(repo_url_or_path, repo_type, access_token)
