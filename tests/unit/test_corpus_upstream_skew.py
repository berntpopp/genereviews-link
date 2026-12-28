"""Regression tests for upstream NCBI side-data/tarball skew and offline HF loading.

NCBI updates ``GRtitle_shortname_NBKid.txt`` independently of the monthly
``gene_NBK1116.tar.gz`` archive, so side-data files can list a newly published
chapter whose NXML is not yet in the tarball. These tests pin both the
skew-aware capture contract (fail-closed against dropped or forged chapters)
and the two offline HuggingFace hub fixes (``allow_patterns`` in provenance
capture and pinned ``revision`` in the BGE tokenizer).
"""

from __future__ import annotations

import io
import json
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
import respx

from genereview_link.corpus.computation_provenance import collect_computation_provenance
from genereview_link.corpus.source_capture import (
    SourceCaptureError,
    load_offline_capture,
    validate_sidedata_only_chapter_ids,
)
from genereview_link.corpus.source_fetch import PoliteRateLimiter, fetch_source_snapshot
from genereview_link.corpus.tokenizer import bge_tokenizer
from genereview_link.retrieval.model_identity import (
    BGE_MODEL_FILES,
    BGE_MODEL_NAME,
    BGE_MODEL_REVISION,
)

LISTING = b"ca/84/gene_NBK1116.tar.gz,GeneReviews,NCBI,1993,NBK1116,2026-12-01 02:42:08\n"
ARCHIVE_URL = "https://ftp.ncbi.nlm.nih.gov/pub/litarch/ca/84/gene_NBK1116.tar.gz"
LISTING_URL = "https://ftp.ncbi.nlm.nih.gov/pub/litarch/file_list.csv"
SIDEDATA_BASE = "https://ftp.ncbi.nlm.nih.gov/pub/GeneReviews"


def _tarball_with(*stems: str) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for stem in stems:
            payload = f"<article>{stem}</article>".encode()
            info = tarfile.TarInfo(f"gene_NBK1116/{stem}.nxml")
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    return buffer.getvalue()


def _mock_skewed_upstream(router: respx.Router) -> None:
    """Tarball carries only `dystonia` (NBK626079); side-data also names `sca34` (NBK626272)."""
    router.get(LISTING_URL).mock(return_value=httpx.Response(200, content=LISTING))
    router.get(ARCHIVE_URL).mock(
        return_value=httpx.Response(200, content=_tarball_with("dystonia", "TOC"))
    )
    sidedata = {
        "GRtitle_shortname_NBKid.txt": (
            b"dystonia\tDystonia\tNBK626079\t1001\nsca34\tSpinocerebellar Ataxia 34\tNBK626272\t1002\n"
        ),
        "NBKid_shortname_genesymbol.txt": (
            b"NBK626079\tdystonia\tTOR1A\nNBK626272\tsca34\tELOVL4\n"
        ),
        "NBKid_shortname_OMIM.txt": b"NBK626079\tdystonia\t128100\nNBK626272\tsca34\t133190\n",
    }
    for name, body in sidedata.items():
        router.get(f"{SIDEDATA_BASE}/{name}").mock(return_value=httpx.Response(200, content=body))


@respx.mock
async def test_snapshot_records_post_tarball_sidedata_only_chapter_ids(
    respx_mock: respx.Router, tmp_path: Path
) -> None:
    _mock_skewed_upstream(respx_mock)
    dest = tmp_path / "source"

    first = await fetch_source_snapshot(
        dest, genesis=True, acknowledge_terms=True, rate_limiter=PoliteRateLimiter(0.0)
    )

    assert first.chapter_ids == ("NBK626079",)
    capture = json.loads(first.source_metadata.read_bytes())
    assert capture["chapter_ids"] == ["NBK626079"]
    assert capture["sidedata_only_chapter_ids"] == ["NBK626272"]

    # Rerun resumes cleanly using cached nxml_stems without re-downloading the archive.
    second = await fetch_source_snapshot(
        dest, genesis=True, acknowledge_terms=True, rate_limiter=PoliteRateLimiter(0.0)
    )
    assert "gene_NBK1116.tar.gz" in second.reused
    assert second.chapter_ids == ("NBK626079",)


@respx.mock
async def test_offline_capture_fails_closed_on_tampered_skew_fields(
    respx_mock: respx.Router, tmp_path: Path
) -> None:
    _mock_skewed_upstream(respx_mock)
    dest = tmp_path / "source"
    result = await fetch_source_snapshot(
        dest, genesis=True, acknowledge_terms=True, rate_limiter=PoliteRateLimiter(0.0)
    )
    valid = json.loads(result.source_metadata.read_bytes())

    # 1. Hiding the side-data-only chapter ID must fail closed.
    missing_skew = dict(valid)
    missing_skew.pop("sidedata_only_chapter_ids")
    result.source_metadata.write_text(json.dumps(missing_skew))
    with pytest.raises(SourceCaptureError, match="sidedata_only_chapter_ids"):
        load_offline_capture(
            result.source_metadata,
            archive=result.archive,
            side_data_dir=dest,
            prior_manifest=None,
        )

    # 2. Moving a genuinely archive-present chapter into sidedata_only must fail closed.
    dropped_chapter = dict(valid)
    dropped_chapter["chapter_ids"] = ["NBK626272"]
    dropped_chapter["sidedata_only_chapter_ids"] = ["NBK626079"]
    result.source_metadata.write_text(json.dumps(dropped_chapter))
    with pytest.raises(SourceCaptureError, match="authoritative side mapping"):
        load_offline_capture(
            result.source_metadata,
            archive=result.archive,
            side_data_dir=dest,
            prior_manifest=None,
        )

    # 3. Fabricating an extra side-data-only NBK ID must fail closed.
    forged_skew = dict(valid)
    forged_skew["sidedata_only_chapter_ids"] = ["NBK626272", "NBK999999"]
    result.source_metadata.write_text(json.dumps(forged_skew))
    with pytest.raises(SourceCaptureError, match="sidedata_only_chapter_ids"):
        load_offline_capture(
            result.source_metadata,
            archive=result.archive,
            side_data_dir=dest,
            prior_manifest=None,
        )


@pytest.mark.parametrize(
    "bad_value",
    [
        [],
        ["NBK2", "NBK1"],
        ["NBK1", "NBK1"],
        ["not-an-nbk"],
        ["NBK100"],  # overlaps chapter_ids
    ],
)
def test_validate_sidedata_only_chapter_ids_rejects_malformed(bad_value: object) -> None:
    with pytest.raises(SourceCaptureError, match="sidedata_only_chapter_ids"):
        validate_sidedata_only_chapter_ids(bad_value, chapter_ids=["NBK100"])


def test_computation_provenance_passes_allow_patterns_to_snapshot_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Populate a fake snapshot dir whose files don't match hashes; we only need to
    # assert snapshot_download receives allow_patterns=sorted(BGE_MODEL_FILES).
    snapshot_dir = tmp_path / "snap"
    snapshot_dir.mkdir()
    mock_download = MagicMock(return_value=str(snapshot_dir))
    monkeypatch.setitem(sys.modules, "torch", SimpleNamespace())
    monkeypatch.setitem(
        sys.modules, "huggingface_hub", SimpleNamespace(snapshot_download=mock_download)
    )
    with pytest.raises(RuntimeError, match="file identity mismatch"):
        collect_computation_provenance(app_git_sha="a" * 40)

    mock_download.assert_called_once_with(
        BGE_MODEL_NAME,
        revision=BGE_MODEL_REVISION,
        allow_patterns=sorted(BGE_MODEL_FILES),
        local_files_only=True,
    )


def test_bge_tokenizer_pins_reviewed_model_revision(monkeypatch: pytest.MonkeyPatch) -> None:
    bge_tokenizer.cache_clear()
    sentinel = object()
    mock_from_pretrained = MagicMock(return_value=sentinel)
    monkeypatch.setitem(
        sys.modules,
        "transformers",
        SimpleNamespace(AutoTokenizer=SimpleNamespace(from_pretrained=mock_from_pretrained)),
    )
    try:
        loaded = bge_tokenizer()
        assert loaded is sentinel
        mock_from_pretrained.assert_called_once_with(
            BGE_MODEL_NAME, revision=BGE_MODEL_REVISION, use_fast=True
        )
    finally:
        bge_tokenizer.cache_clear()
