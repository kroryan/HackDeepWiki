"""Refresh Wiki must really wipe a clone, even with git's read-only objects.

Regression: on Windows ``shutil.rmtree(..., ignore_errors=True)`` left ``.git``
behind (git makes object/pack files read-only), the pipeline treated the
remnant as an existing clone, indexed zero files and failed with "No valid
document embeddings found".
"""

from __future__ import annotations

import os
import stat

import api.data_pipeline as pipeline
from api.fs_remove import has_checkout, remove_tree


def _fake_clone(root, with_checkout=True):
    pack = root / ".git" / "objects" / "pack"
    pack.mkdir(parents=True)
    pack_file = pack / "pack-1.pack"
    pack_file.write_bytes(b"PACK")
    os.chmod(pack_file, stat.S_IREAD)  # read-only, exactly like git leaves it
    if with_checkout:
        (root / "README.md").write_text("hello")
    return root


def test_remove_tree_deletes_read_only_git_objects(tmp_path):
    clone = _fake_clone(tmp_path / "repo")
    remove_tree(str(clone))
    assert not clone.exists()
    remove_tree(str(clone))  # missing path is a no-op


def test_has_checkout_rejects_git_only_remnant(tmp_path):
    assert has_checkout(str(_fake_clone(tmp_path / "ok")))
    assert not has_checkout(str(_fake_clone(tmp_path / "broken", with_checkout=False)))
    assert not has_checkout(str(tmp_path / "missing"))


def _patch_download(monkeypatch, calls):
    def fake_download(repo_url, local_path, repo_type=None, access_token=None):
        assert not os.path.exists(local_path) or not os.listdir(local_path)
        os.makedirs(local_path, exist_ok=True)
        with open(os.path.join(local_path, "main.py"), "w") as fh:
            fh.write("print('fresh')\n")
        calls.append(local_path)
        return ""

    monkeypatch.setattr(pipeline, "download_repo", fake_download)


def test_forced_refresh_reclones_over_read_only_clone(tmp_path, monkeypatch):
    clone = _fake_clone(tmp_path / "repos" / "acme_rocket")
    monkeypatch.setattr(pipeline, "_local_clone_dir", lambda url, kind: str(clone))
    calls: list = []
    _patch_download(monkeypatch, calls)

    pipeline.get_repo_structure("https://github.com/acme/rocket", "github", force=True)

    assert calls == [str(clone)]
    assert sorted(os.listdir(clone)) == ["main.py"]


def test_git_only_remnant_is_recloned_without_force(tmp_path, monkeypatch):
    clone = _fake_clone(tmp_path / "repos" / "acme_rocket", with_checkout=False)
    monkeypatch.setattr(pipeline, "_local_clone_dir", lambda url, kind: str(clone))
    calls: list = []
    _patch_download(monkeypatch, calls)

    pipeline.get_repo_structure("https://github.com/acme/rocket", "github")

    assert calls == [str(clone)]
    assert (clone / "main.py").exists()
