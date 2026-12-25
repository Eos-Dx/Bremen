"""Worker validation serves exactly the manifest-bound keys of both release layouts."""

from __future__ import annotations

import pytest

from bremen.release_pipeline import l6_driver as d

RID = "research.example-model-v1"


def manifest(prefix: str, rels=("model/model.pkl", "configs/runtime.json")):
    return {"files": [{"relative_path": r, "s3_key": f"{prefix}releases/{RID}/{r}"} for r in rels]}


@pytest.mark.parametrize("prefix", ["", "research/catalog/"])
def test_layout_is_read_from_the_manifest_and_served_exactly(tmp_path, monkeypatch, prefix):
    assert d.release_layout(manifest(prefix), RID) == prefix
    (tmp_path / RID / "model").mkdir(parents=True)
    (tmp_path / RID / "model" / "model.pkl").write_bytes(b"m")
    monkeypatch.setattr(d, "KEY_PREFIX", prefix)
    store = d.LocalObjectStore(tmp_path)
    assert store.get_object(Bucket=d.BUCKET, Key=f"{prefix}releases/{RID}/model/model.pkl")["Body"].read() == b"m"
    assert d.catalog_uri() == f"s3://{d.BUCKET}/{prefix}releases/"
    entry = d.CatalogEntry(release_id=RID, model_id="m", model_version="1", manifest_sha256="a" * 64)
    assert entry.get_runtime_release()["manifest_key"] == f"{prefix}releases/{RID}/manifest.json"
    other = "" if prefix else "research/catalog/"
    for key in (f"{other}releases/{RID}/model/model.pkl", f"{prefix}releases/{RID}/../x",
                f"{prefix}releases/{RID}/model/missing.pkl"):
        with pytest.raises(KeyError):
            store.get_object(Bucket=d.BUCKET, Key=key)
    with pytest.raises(KeyError):
        store.get_object(Bucket="other-bucket", Key=f"{prefix}releases/{RID}/model/model.pkl")


@pytest.mark.parametrize("bad", [
    {"files": [{"relative_path": "model/model.pkl", "s3_key": f"releases/{RID}/model/other.pkl"}]},
    {"files": [{"relative_path": "a", "s3_key": f"releases/{RID}/a"},
               {"relative_path": "b", "s3_key": f"p/releases/{RID}/b"}]},
    {"files": [{"relative_path": "a", "s3_key": f"../releases/{RID}/a"}]},
    {"files": [{"relative_path": "a", "s3_key": f"releases/other-v1/a"}]},
    {"files": []},
])
def test_inconsistent_layouts_fail_closed(bad):
    with pytest.raises(d.ReleaseLayoutError):
        d.release_layout(bad, RID)


def test_deploy_catalog_key_keeps_the_legacy_root_layout(tmp_path):
    import hashlib as _h
    import json

    from bremen.release_pipeline import deploy as _deploy

    rid = "m-v1"
    manifest = {"release_id": rid, "files": [{"relative_path": "a.bin", "s3_key": f"releases/{rid}/a.bin"}]}
    data = json.dumps(manifest).encode()
    digest = _h.sha256(data).hexdigest()
    (tmp_path / "releases" / digest / rid).mkdir(parents=True)
    (tmp_path / "releases" / digest / rid / "manifest.json").write_bytes(data)
    assert _deploy.release_manifest_key(tmp_path, digest, rid) == f"releases/{rid}/manifest.json"
    manifest["files"][0]["s3_key"] = f"p/q/releases/{rid}/a.bin"
    data = json.dumps(manifest).encode()
    digest = _h.sha256(data).hexdigest()
    (tmp_path / "releases" / digest / rid).mkdir(parents=True)
    (tmp_path / "releases" / digest / rid / "manifest.json").write_bytes(data)
    assert _deploy.release_manifest_key(tmp_path, digest, rid) == f"p/q/releases/{rid}/manifest.json"
    import pytest as _pytest

    from bremen.release_pipeline.errors import StageFailed as _SF
    with _pytest.raises(_SF):
        _deploy.release_manifest_key(tmp_path, "0" * 64, rid)  # missing / digest mismatch fails closed
