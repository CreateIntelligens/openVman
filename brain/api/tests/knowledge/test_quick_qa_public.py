"""網站嵌入金鑰讀快速問答時只拿得到前台會顯示的內容。

嵌入金鑰在第三方網頁裡，任何人都拿得到；隱藏的分類、隱藏題目的答案、內部檔名與
沒被顯示題目引用的圖片都不能經由它讀到。後台（沒帶嵌入身分）照舊拿到完整資料。
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

API_ROOT = Path(__file__).resolve().parents[2]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))

from main import app  # noqa: E402

SOURCE = "knowledge/qa/faq.csv"
EMBED = {"X-Principal-Type": "embed_key"}
_CONTENT = (
    "index,q,a,img,url,display\n"
    "10,甲題,甲答,shown.png,https://example.com/a,true\n"
    "20,乙題,乙答,,,true\n"
    "30,丙題,員工價代碼 STAFF-2026,hidden-row.png,,false\n"
    "40,丁題,丁答,,,true\n"
    "50,戊題,尚未公告的新品,secret-node.png,,true\n"
    "60,己題,己答,,,true\n"
)


@pytest.fixture(autouse=True)
def _fresh_image_cache():
    from knowledge.qa_public import clear_visible_image_cache

    clear_visible_image_cache()
    yield
    clear_visible_image_cache()


@pytest.fixture
def workspace(monkeypatch, tmp_path) -> Path:
    import knowledge.indexer
    import knowledge.workspace
    import memory.embedder
    import routes.knowledge
    import routes.knowledge_qa

    root = tmp_path / "workspace"
    monkeypatch.setattr(knowledge.workspace, "get_workspace_root", lambda project_id="default": root)
    knowledge.workspace.ensure_workspace_scaffold()
    monkeypatch.setattr(knowledge.indexer, "rebuild_knowledge_index", lambda project_id="default": {"status": "ok"})
    monkeypatch.setattr(routes.knowledge_qa, "schedule_reindex", lambda project_id="default": None)
    monkeypatch.setattr(routes.knowledge, "schedule_reindex", lambda project_id="default": None)

    class FakeEmbedder:
        def encode(self, texts, **kwargs):
            return [[0.1] * 768 for _ in texts]

    monkeypatch.setattr(memory.embedder, "get_embedder", lambda *a, **k: FakeEmbedder())
    return root


@pytest.fixture
def client(workspace) -> TestClient:
    import knowledge.doc_meta
    from config import get_settings
    from knowledge import qa_nodes

    doc = workspace / SOURCE
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text(_CONTENT, encoding="utf-8")
    knowledge.doc_meta.upsert_document_meta(SOURCE, "default", source_type="qa")
    images = workspace / "knowledge" / ".qa_images"
    images.mkdir(parents=True, exist_ok=True)
    for name in ("shown.png", "hidden-row.png", "secret-node.png", "orphan.png"):
        (images / name).write_bytes(b"\x89PNG\r\n\x1a\n" + name.encode())

    client = TestClient(app, headers={"X-Internal-Token": get_settings().gateway_internal_token})
    for node_id, label in (("shown", "公開"), ("mixed", "混合"), ("secret", "隱藏"), ("inner", "隱藏底下")):
        assert client.post("/brain/knowledge/qa/nodes", json={"node_id": node_id, "label": label}).status_code < 300

    def entry(question: str, hidden: bool = False) -> dict:
        return {"question": question, "source_path": SOURCE, "hidden": hidden, "image_id": None}

    qa_nodes.update_node("shown", {"qa_entries": [entry("甲題"), entry("乙題")]})
    qa_nodes.update_node("mixed", {"qa_entries": [entry("丙題", hidden=True), entry("丁題")]})
    qa_nodes.update_node("secret", {"hidden": True, "qa_entries": [entry("戊題")], "child_ids": ["inner"]})
    qa_nodes.update_node("inner", {"parent_ids": ["secret"], "qa_entries": [entry("己題")]})
    return client


def _ids(tree: list[dict]) -> set[str]:
    found = set()
    for node in tree:
        found.add(node["node_id"])
        found |= _ids(node.get("children", []))
    return found


def test_admin_still_sees_everything(client):
    tree = client.get("/brain/knowledge/qa/nodes").json()

    assert {"shown", "mixed", "secret", "inner"} <= _ids(tree)
    rows = client.get("/brain/knowledge/qa/nodes/mixed/merged").json()
    assert {row["q"] for row in rows} == {"丙題", "丁題"}
    assert all("source_file" in row for row in rows)


def test_embed_tree_drops_hidden_nodes_entries_and_internal_fields(client):
    tree = client.get("/brain/knowledge/qa/nodes", headers=EMBED).json()

    assert _ids(tree) == {"shown", "mixed"}
    entries = {e["question"] for node in tree for e in node["qa_entries"]}
    assert entries == {"甲題", "乙題", "丁題"}
    text = str(tree)
    assert "source_path" not in text and SOURCE not in text and "hidden" not in text


def test_embed_merged_returns_only_shown_rows_without_editor_fields(client):
    rows = client.get("/brain/knowledge/qa/nodes/mixed/merged", headers=EMBED).json()

    assert [row["q"] for row in rows] == ["丁題"]
    assert set(rows[0]) <= {"index", "q", "a", "img", "url", "image_kind"}
    shown = client.get("/brain/knowledge/qa/nodes/shown/merged", headers=EMBED).json()
    assert {row["q"]: row["url"] for row in shown}["甲題"] == "https://example.com/a"


@pytest.mark.parametrize("node_id", ["secret", "inner", "missing"])
def test_embed_merged_of_a_hidden_or_missing_node_is_not_found(client, node_id):
    response = client.get(f"/brain/knowledge/qa/nodes/{node_id}/merged", headers=EMBED)

    assert response.status_code == 404
    assert "尚未公告" not in response.text


def test_embed_reads_images_of_shown_questions_only(client):
    assert client.get("/brain/knowledge/qa/images/shown.png", headers=EMBED).status_code == 200
    # 不帶副檔名、大小寫不同也是同一張圖。
    assert client.get("/brain/knowledge/qa/images/SHOWN", headers=EMBED).status_code == 200
    for name in ("hidden-row.png", "secret-node.png", "orphan.png", "ORPHAN"):
        assert client.get(f"/brain/knowledge/qa/images/{name}", headers=EMBED).status_code == 404, name


def test_admin_still_reads_every_image(client):
    for name in ("shown.png", "hidden-row.png", "secret-node.png", "orphan.png"):
        assert client.get(f"/brain/knowledge/qa/images/{name}").status_code == 200, name


def test_hiding_a_category_closes_its_images_at_once(client):
    from knowledge import qa_nodes

    assert client.get("/brain/knowledge/qa/images/shown.png", headers=EMBED).status_code == 200
    qa_nodes.update_node("shown", {"hidden": True})

    # 題目樹檔案變了就重算，不等快取過期。
    assert client.get("/brain/knowledge/qa/images/shown.png", headers=EMBED).status_code == 404


def test_image_list_is_cached_until_it_expires(client, monkeypatch):
    import knowledge.qa_public as qa_public

    calls = []
    real = qa_public._compute_visible_image_paths
    monkeypatch.setattr(qa_public, "_compute_visible_image_paths", lambda pid: calls.append(pid) or real(pid))

    qa_public.visible_image_paths("default", now=1000.0)
    qa_public.visible_image_paths("default", now=1030.0)
    assert len(calls) == 1
    qa_public.visible_image_paths("default", now=1000.0 + qa_public._IMAGE_CACHE_SECONDS + 1)
    assert len(calls) == 2
