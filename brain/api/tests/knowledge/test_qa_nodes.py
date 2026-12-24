from __future__ import annotations

import importlib
import os
import re
import sys
import time
from pathlib import Path

import pytest

API_ROOT = Path(__file__).resolve().parents[1]
if str(API_ROOT) not in sys.path:
    sys.path.insert(0, str(API_ROOT))


def _import(module_name: str):
    return importlib.import_module(module_name)


def _configure_workspace(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    workspace = _import("knowledge.workspace")
    root = tmp_path / "workspace"
    monkeypatch.setattr(workspace, "get_workspace_root", lambda project_id="default": root)
    workspace.ensure_workspace_scaffold()
    return root


def test_qa_nodes_crud(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    # 1. Test create_node
    node = qa_nodes.create_node(
        node_id="node_1",
        label="Node 1",
        parent_ids=[],
        child_ids=[],
        order=1.0,
        hidden=False,
        qa_entries=[
            {
                "question": "What is openVman?",
                "source_path": "knowledge/intro.md",
                "hidden": False,
                "image_id": None
            }
        ]
    )
    assert node["label"] == "Node 1"
    assert node["order"] == 1.0
    assert len(node["qa_entries"]) == 1

    # 2. Test get_node
    retrieved = qa_nodes.get_node("node_1")
    assert retrieved is not None
    assert retrieved["label"] == "Node 1"

    # 3. Test list_nodes
    nodes = qa_nodes.list_nodes()
    assert "node_1" in nodes
    assert len(nodes) == 1

    # 4. Test update_node
    updated = qa_nodes.update_node("node_1", {"label": "Updated Node 1", "order": 1.5})
    assert updated["label"] == "Updated Node 1"
    assert updated["order"] == 1.5

    # 5. Test delete_node
    success = qa_nodes.delete_node("node_1")
    assert success is True
    assert qa_nodes.get_node("node_1") is None
    assert len(qa_nodes.list_nodes()) == 0


def test_new_nodes_without_an_order_go_last_among_their_siblings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    assert qa_nodes.create_node("root_a", "A")["order"] == 1.0
    assert qa_nodes.create_node("root_b", "B")["order"] == 2.0

    # 同層已經排過序（從 1 開始）時，新分類不能跟第一項同分而插到前面。
    assert qa_nodes.create_node("child_1", "1", parent_ids=["root_a"], order=1.0)["order"] == 1.0
    assert qa_nodes.create_node("child_2", "2", parent_ids=["root_a"])["order"] == 2.0
    assert qa_nodes.create_node("other", "x", parent_ids=["root_b"])["order"] == 1.0


def test_qa_nodes_move_and_reorder(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    # Create parent and children
    qa_nodes.create_node("parent_1", "Parent 1")
    qa_nodes.create_node("child_1", "Child 1")
    qa_nodes.create_node("child_2", "Child 2")

    # Move child_1 under parent_1
    qa_nodes.move_node("child_1", ["parent_1"])
    
    parent = qa_nodes.get_node("parent_1")
    child = qa_nodes.get_node("child_1")
    assert "child_1" in parent["child_ids"]
    assert "parent_1" in child["parent_ids"]

    # Reorder test
    # Set orders first
    qa_nodes.update_node("child_1", {"order": 10.0})
    qa_nodes.update_node("child_2", {"order": 20.0})
    
    # Create a new child node in between using sibling_ids_ordered
    # Suppose we have list: ["child_1", "new_child", "child_2"]
    qa_nodes.create_node("new_child", "New Child")
    qa_nodes.reorder_node("new_child", ["child_1", "new_child", "child_2"])
    
    new_c = qa_nodes.get_node("new_child")
    # simplified order: child_1 (1.0), new_child (2.0), child_2 (3.0)
    assert new_c["order"] == 2.0
    assert qa_nodes.get_node("child_1")["order"] == 1.0
    assert qa_nodes.get_node("child_2")["order"] == 3.0


def test_qa_nodes_tree_and_cycle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    # Create nodes first without linking to avoid dangling reference validation error
    qa_nodes.create_node("node_A", "Node A")
    qa_nodes.create_node("node_B", "Node B")
    qa_nodes.create_node("node_C", "Node C")

    # Link nodes to form cycle: A -> B -> C -> A
    qa_nodes.update_node("node_A", {"child_ids": ["node_B"]})
    qa_nodes.update_node("node_B", {"parent_ids": ["node_A"], "child_ids": ["node_C"]})
    qa_nodes.update_node("node_C", {"parent_ids": ["node_B"], "child_ids": ["node_A"]})

    # Node A is a root node? Node A has parent node_C.
    # To have a valid starting point for get_node_tree, we create a root node that points to node_A.
    qa_nodes.create_node("root_node", "Root Node")
    qa_nodes.update_node("root_node", {"child_ids": ["node_A"]})
    qa_nodes.update_node("node_A", {"parent_ids": ["root_node", "node_C"], "child_ids": ["node_B"]})

    tree = qa_nodes.get_node_tree()
    assert len(tree) == 1
    root_tree = tree[0]
    assert root_tree["node_id"] == "root_node"
    
    # Expand children
    children_a = root_tree["children"]
    assert len(children_a) == 1
    node_a_tree = children_a[0]
    assert node_a_tree["node_id"] == "node_A"

    children_b = node_a_tree["children"]
    assert len(children_b) == 1
    node_b_tree = children_b[0]
    assert node_b_tree["node_id"] == "node_B"

    children_c = node_b_tree["children"]
    assert len(children_c) == 1
    node_c_tree = children_c[0]
    assert node_c_tree["node_id"] == "node_C"

    # node_C points back to node_A, but node_A was already visited,
    # so node_C's children list should NOT recurse into node_A further (or contain empty children, or cycle avoided)
    # Let's verify that node_A is in node_C's children but doesn't have nested children of its own or recursion is cut off.
    children_back = node_c_tree["children"]
    assert len(children_back) == 1
    node_a_back_tree = children_back[0]
    assert node_a_back_tree["node_id"] == "node_A"
    assert len(node_a_back_tree["children"]) == 0


def test_qa_nodes_entries_management(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    qa_nodes.create_node("node_1", "Node 1")
    qa_nodes.add_qa_entry_to_node("node_1", {
        "question": "Q1",
        "source_path": "knowledge/doc.md",
        "hidden": False,
        "image_id": None
    })

    node = qa_nodes.get_node("node_1")
    assert len(node["qa_entries"]) == 1
    assert node["qa_entries"][0]["question"] == "Q1"

    # Remove QA entry
    qa_nodes.remove_qa_entry_from_node("node_1", "Q1")
    node = qa_nodes.get_node("node_1")
    assert len(node["qa_entries"]) == 0


def test_qa_nodes_duplicate_id(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    qa_nodes.create_node("node_1", "Node 1")
    with pytest.raises(ValueError, match="already exists"):
        qa_nodes.create_node("node_1", "Another Node 1")


def test_qa_nodes_dangling_references(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    with pytest.raises(ValueError, match="Parent node.*does not exist"):
        qa_nodes.create_node("node_1", "Node 1", parent_ids=["non_existent_parent"])

    with pytest.raises(ValueError, match="Child node.*does not exist"):
        qa_nodes.create_node("node_1", "Node 1", child_ids=["non_existent_child"])

    qa_nodes.create_node("node_1", "Node 1")
    with pytest.raises(ValueError, match="Parent node.*does not exist"):
        qa_nodes.update_node("node_1", {"parent_ids": ["non_existent_parent"]})


def test_qa_nodes_qa_duplicate_update(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    qa_nodes.create_node("node_1", "Node 1")
    qa_nodes.add_qa_entry_to_node("node_1", {
        "question": "Q1",
        "source_path": "path/1.md",
        "hidden": False,
        "image_id": None
    })

    # Add duplicate question with different parameters
    qa_nodes.add_qa_entry_to_node("node_1", {
        "question": "Q1",
        "source_path": "path/2.md",
        "hidden": True,
        "image_id": "img123"
    })

    node = qa_nodes.get_node("node_1")
    assert len(node["qa_entries"]) == 1
    assert node["qa_entries"][0]["source_path"] == "path/2.md"
    assert node["qa_entries"][0]["hidden"] is True
    assert node["qa_entries"][0]["image_id"] == "img123"


def test_qa_nodes_epsilon_rebalance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    # Create 3 siblings
    qa_nodes.create_node("node_A", "Node A", order=1.0)
    qa_nodes.create_node("node_B", "Node B", order=1.0000000001)
    qa_nodes.create_node("node_C", "Node C", order=2.0)

    # Set orders to be extremely close (< 1e-9 difference)
    qa_nodes.update_node("node_A", {"order": 1.0})
    qa_nodes.update_node("node_C", {"order": 1.0000000005})
    
    # Reordering B should trigger rebalance
    qa_nodes.reorder_node("node_B", ["node_A", "node_B", "node_C"])

    # Verify orders are rebalanced to 1.0, 2.0, 3.0
    assert qa_nodes.get_node("node_A")["order"] == 1.0
    assert qa_nodes.get_node("node_B")["order"] == 2.0
    assert qa_nodes.get_node("node_C")["order"] == 3.0

    # Verify error raised if a sibling doesn't exist
    with pytest.raises(ValueError, match="Sibling node.*does not exist"):
        qa_nodes.reorder_node("node_B", ["node_A", "node_B", "non_existent"])


def test_qa_nodes_corrupted_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    # Write corrupted JSON
    nodes_file = root / "knowledge" / ".qa_nodes.json"
    nodes_file.parent.mkdir(parents=True, exist_ok=True)
    with open(nodes_file, "w", encoding="utf-8") as f:
        f.write("{ invalid json")

    # Try listing or getting node, should raise ValueError
    with pytest.raises(ValueError, match="Failed to parse QA nodes file"):
        qa_nodes.list_nodes()


def test_image_cleanup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    # 1. 建立節點與 QA 項目，部分項目引用 image_id
    qa_nodes.create_node(
        node_id="node_1",
        label="Node 1",
        qa_entries=[
            {
                "question": "Q1",
                "source_path": "knowledge/doc1.md",
                "hidden": False,
                "image_id": "used_img"
            }
        ]
    )
    qa_nodes.create_node(
        node_id="node_2",
        label="Node 2",
        qa_entries=[
            {
                "question": "Q2",
                "source_path": "knowledge/doc2.md",
                "hidden": False,
                "image_id": "used_img_with_ext.png"
            },
            {
                "question": "Q3",
                "source_path": "knowledge/doc3.md",
                "hidden": False,
                "image_id": None
            }
        ]
    )

    # 2. 建立知識庫的圖片目錄，並寫入測試檔案
    images_dir = root / "knowledge" / ".qa_images"
    images_dir.mkdir(parents=True, exist_ok=True)

    file_used_old = images_dir / "used_img.png"
    file_used_new = images_dir / "used_img_with_ext.png"
    file_unused_old = images_dir / "unused_old.jpg"
    file_unused_recent = images_dir / "unused_recent.png"

    # 建立檔案
    for file_path in [file_used_old, file_used_new, file_unused_old, file_unused_recent]:
        file_path.write_text("test data")

    # 設定修改時間 (st_mtime)
    current_time = time.time()
    old_time = current_time - 700  # 大於 600 秒

    os.utime(file_used_old, (old_time, old_time))
    os.utime(file_unused_old, (old_time, old_time))
    # new 和 recent 的時間維持在當前時間

    # 3. 呼叫清理函式
    deleted_files = qa_nodes.cleanup_unused_images()

    # 4. 驗證回傳的刪除檔案清單（比對檔名或路徑）
    deleted_names = {Path(f).name for f in deleted_files}
    assert "unused_old.jpg" in deleted_names
    assert "unused_recent.png" not in deleted_names
    assert "used_img.png" not in deleted_names
    assert "used_img_with_ext.png" not in deleted_names

    # 5. 驗證檔案是否真的被刪除或保留
    assert file_used_old.exists() is True
    assert file_used_new.exists() is True
    assert file_unused_old.exists() is False
    assert file_unused_recent.exists() is True


def test_add_qa_entries_to_node_batch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    qa_nodes.create_node("node_1", "Node 1")
    qa_entries = [
        {"question": "Q1", "source_path": "path/1.md", "hidden": False, "image_id": None},
        {"question": "Q2", "source_path": "path/1.md", "hidden": True, "image_id": "img123"},
    ]
    
    qa_nodes.add_qa_entries_to_node("node_1", qa_entries)
    node = qa_nodes.get_node("node_1")
    assert len(node["qa_entries"]) == 2
    assert node["qa_entries"][0]["question"] == "Q1"
    assert node["qa_entries"][1]["question"] == "Q2"
    assert node["qa_entries"][1]["image_id"] == "img123"
    assert node["qa_entries"][1]["hidden"] is True


def test_create_node_for_csv_source_keeps_raw_question(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    root = _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")
    csv_path = root / "knowledge" / "qa" / "痛風.csv"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    csv_path.write_text(
        "index,q,a,img,url\n1,如何預防痛風？,回答,,\n",
        encoding="utf-8",
    )

    node = qa_nodes.create_node_for_source(
        "knowledge/qa/痛風.csv",
        "痛風",
    )

    assert node["qa_entries"] == [
        {
            "question": "如何預防痛風？",
            "source_path": "knowledge/qa/痛風.csv",
            "hidden": False,
            "image_id": None,
        }
    ]


def test_move_node_cycle_prevented(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    # Create language root A -> B -> C tree (within 2 category levels)
    qa_nodes.create_node("node_a", "中文")
    qa_nodes.create_node("node_b", "Node B", parent_ids=["node_a"])
    qa_nodes.create_node("node_c", "Node C", parent_ids=["node_b"])

    # 1. Moving A to itself should raise ValueError
    with pytest.raises(ValueError, match="Cannot move a node to itself or any of its descendants"):
        qa_nodes.move_node("node_a", ["node_a"])

    # 2. Moving A to C (descendant) should raise ValueError
    with pytest.raises(ValueError, match="Cannot move a node to itself or any of its descendants"):
        qa_nodes.move_node("node_a", ["node_c"])

    # 3. Moving B to C should raise ValueError
    with pytest.raises(ValueError, match="Cannot move a node to itself or any of its descendants"):
        qa_nodes.move_node("node_b", ["node_c"])

    # 4. Moving B to A is valid
    node = qa_nodes.move_node("node_b", ["node_a"])
    assert node["parent_ids"] == ["node_a"]


def test_find_language_category_matches_first_level_labels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")
    qa_nodes.create_node("zh", "繁體中文")
    qa_nodes.create_node("en", "  ENGLISH ")
    qa_nodes.create_node("es", "Espanol")
    qa_nodes.create_node("other", "活動")

    assert qa_nodes.find_language_category("zh") == "zh"
    assert qa_nodes.find_language_category("en") == "en"
    assert qa_nodes.find_language_category("es") == "es"
    assert qa_nodes.find_language_category("ja") is None
    assert qa_nodes.find_language_category("nan") is None


def test_find_language_category_ignores_nested_nodes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")
    qa_nodes.create_node("topic", "活動")
    qa_nodes.create_node("nested", "English", parent_ids=["topic"])

    assert qa_nodes.find_language_category("en") is None


def test_find_language_category_prefers_visible_then_order(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")
    qa_nodes.create_node("hidden_first", "中文", order=1.0, hidden=True)
    qa_nodes.create_node("second", "華語", order=3.0)
    qa_nodes.create_node("first", "繁體中文", order=2.0)

    assert qa_nodes.find_language_category("zh") == "first"


def test_language_labels_match_the_frontend_quick_qa_panel():
    candidates = (
        ancestor / "frontend/app/src/components/controls/quickQaText.ts"
        for ancestor in Path(__file__).resolve().parents
    )
    source = next((path for path in candidates if path.is_file()), None)
    if source is None:
        pytest.skip("frontend source is not available (container mounts only brain/api)")

    block = re.search(
        r"LANGUAGE_LABELS[^=]*=\s*\{(.*?)\};", source.read_text(encoding="utf-8"), re.S
    )
    assert block is not None
    frontend_labels = dict(re.findall(r'"([^"]+)"\s*:\s*"([^"]+)"', block.group(1)))

    assert frontend_labels == _import("knowledge.qa_nodes").LANGUAGE_LABELS


def test_category_depth_allows_three_levels_under_language_category_and_blocks_fourth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    qa_nodes.create_node("zh", "中文")
    qa_nodes.create_node("a", "A", parent_ids=["zh"])
    qa_nodes.create_node("b", "B", parent_ids=["a"])
    qa_nodes.create_node("c", "C", parent_ids=["b"])

    nodes = qa_nodes.list_nodes()
    assert qa_nodes.category_depth(nodes, "zh") == 0
    assert qa_nodes.category_depth(nodes, "a") == 1
    assert qa_nodes.category_depth(nodes, "b") == 2
    assert qa_nodes.category_depth(nodes, "c") == 3

    before = (root / "knowledge" / ".qa_nodes.json").read_bytes()
    with pytest.raises(ValueError, match=re.escape(qa_nodes.QA_CATEGORY_DEPTH_ERROR)):
        qa_nodes.create_node("d", "D", parent_ids=["c"])
    assert (root / "knowledge" / ".qa_nodes.json").read_bytes() == before


def test_category_depth_without_language_category_allows_three_levels_and_blocks_fourth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    qa_nodes.create_node("a", "A")
    qa_nodes.create_node("b", "B", parent_ids=["a"])
    qa_nodes.create_node("c", "C", parent_ids=["b"])

    nodes = qa_nodes.list_nodes()
    assert qa_nodes.category_depth(nodes, "a") == 1
    assert qa_nodes.category_depth(nodes, "b") == 2
    assert qa_nodes.category_depth(nodes, "c") == 3

    before = (root / "knowledge" / ".qa_nodes.json").read_bytes()
    with pytest.raises(ValueError, match=re.escape(qa_nodes.QA_CATEGORY_DEPTH_ERROR)):
        qa_nodes.create_node("d", "D", parent_ids=["c"])
    assert (root / "knowledge" / ".qa_nodes.json").read_bytes() == before


def test_move_node_blocks_subtree_exceeding_depth_limit_without_modifying_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    root = _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    qa_nodes.create_node("zh", "中文")
    qa_nodes.create_node("a", "A", parent_ids=["zh"])
    qa_nodes.create_node("b", "B", parent_ids=["a"])
    qa_nodes.create_node("c", "C", parent_ids=["b"])
    qa_nodes.create_node("x", "X")
    qa_nodes.create_node("x_child", "X 子分類", parent_ids=["x"])

    nodes_file = root / "knowledge" / ".qa_nodes.json"
    before = nodes_file.read_bytes()

    with pytest.raises(ValueError, match=re.escape(qa_nodes.QA_CATEGORY_DEPTH_ERROR)):
        qa_nodes.move_node("x", ["c"])
    assert nodes_file.read_bytes() == before

    # 帶子分類的 X 搬到第 2 層底下，子分類會變第 4 層，同樣要擋。
    with pytest.raises(ValueError, match=re.escape(qa_nodes.QA_CATEGORY_DEPTH_ERROR)):
        qa_nodes.move_node("x", ["b"])
    assert nodes_file.read_bytes() == before


def test_move_node_allows_leaf_under_first_level_and_noop_under_existing_parent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    qa_nodes.create_node("zh", "中文")
    qa_nodes.create_node("a", "A", parent_ids=["zh"])
    qa_nodes.create_node("x", "X")

    moved = qa_nodes.move_node("x", ["a"])
    assert moved["parent_ids"] == ["a"]
    assert qa_nodes.category_depth(qa_nodes.list_nodes(), "x") == 2

    # 搬到原本的上層底下不算超限。
    still = qa_nodes.move_node("x", ["a"])
    assert still["parent_ids"] == ["a"]


def test_category_depth_uses_deepest_position_for_multi_parent_node(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    qa_nodes.create_node("zh", "中文")
    qa_nodes.create_node("a", "A", parent_ids=["zh"])
    qa_nodes.create_node("b", "B", parent_ids=["a"])
    qa_nodes.create_node("shared", "共用", parent_ids=["zh", "b"])

    assert qa_nodes.category_depth(qa_nodes.list_nodes(), "shared") == 3
    with pytest.raises(ValueError, match=re.escape(qa_nodes.QA_CATEGORY_DEPTH_ERROR)):
        qa_nodes.create_node("under_shared", "子分類", parent_ids=["shared"])


def test_taiwanese_category_does_not_count_as_a_level_like_the_admin_ui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    """後台 categoryLanguage 把「台語」當語言分類；後端層數算法要一致，不然後台允許的位置存不進去。"""
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")

    qa_nodes.create_node("nan", "台語")
    qa_nodes.create_node("a", "A", parent_ids=["nan"])
    qa_nodes.create_node("b", "B", parent_ids=["a"])

    assert qa_nodes.category_depth(qa_nodes.list_nodes(), "b") == 2
    assert qa_nodes.find_language_category("nan") is None


def test_a_tapped_question_brings_its_own_row_whatever_the_search_finds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    root = _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")
    tapped_record = _import("knowledge.qa_tapped").tapped_record
    source = root / "knowledge" / "qa" / "quick.csv"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("q,a,img,url\nDPI,DPI 是變頻驅動器。,dpi.webp,https://example.com/dpi\n公司簡介,台灣製造。,,\n", encoding="utf-8")
    qa_nodes.create_node("dig", "數位壓力控制")
    for question in ("DPI", "公司簡介", "改掉的題目"):
        qa_nodes.add_qa_entry_to_node("dig", {"question": question, "source_path": "knowledge/qa/quick.csv"})

    record = tapped_record("數位壓力控制 DPI")
    assert record["text"] == "主題：quick\n問題：DPI\n回答：DPI 是變頻驅動器。"
    assert (record["path"], record["image_id"], record["url"]) == ("knowledge/qa/quick.csv", "dpi.webp", "https://example.com/dpi")
    assert not {"image_id", "url"} & set(tapped_record("數位壓力控制 公司簡介"))
    assert tapped_record("DPI 是什麼") is None
    assert tapped_record("數位壓力控制 改掉的題目") is None

    _import("knowledge.doc_meta").upsert_document_meta("knowledge/qa/quick.csv", enabled=False)
    assert tapped_record("數位壓力控制 DPI") is None


def test_a_tapped_question_is_told_from_its_category_and_wording(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    _configure_workspace(monkeypatch, tmp_path)
    qa_nodes = _import("knowledge.qa_nodes")
    tapped_question = _import("knowledge.qa_tapped").tapped_question
    assert tapped_question("污水泵 EG") is None

    qa_nodes.create_node("sew", "污水泵")
    qa_nodes.add_qa_entry_to_node("sew", {"question": "EG", "source_path": "knowledge/qa/zh.csv"})
    tapped = tapped_question(" 污水泵 EG ")
    assert (tapped.question, tapped.source_path) == ("EG", "knowledge/qa/zh.csv")
    assert tapped_question("脫水泵 EG") is None and tapped_question("我想看 EG") is None

    # 同名分類、同名題目來自不同文件時分不出來，不猜。
    qa_nodes.create_node("sew_en", "污水泵")
    qa_nodes.add_qa_entry_to_node("sew_en", {"question": "EG", "source_path": "knowledge/qa/en.csv"})
    assert tapped_question("污水泵 EG") is None
    qa_nodes.delete_node("sew_en")

    # 改過分類就要用新的。
    qa_nodes.update_node("sew", {"label": "排污泵"})
    assert tapped_question("污水泵 EG") is None
    assert tapped_question("排污泵 EG").question == "EG"
