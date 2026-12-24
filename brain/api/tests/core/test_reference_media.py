"""Reply picture chosen by the decision chain among retrieved candidates."""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

import core.decision_router as decision_router
from core import reference_media
from core.decision_router import DecisionResult


def _row(question: str, image: str, distance: float, chunk: str | None = None) -> dict:
    return {
        "text": f"問題：{question}\n回答：…",
        "image_id": image,
        "_distance": distance,
        "chunk_id": chunk or question,
    }


def _steps(*rows: dict, name: str = "search_knowledge") -> list[dict]:
    return [{"name": name, "result": json.dumps({"status": "ok", "data": {"results": list(rows)}})}]


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    settings = SimpleNamespace(
        chat_reference_media_decision_enabled=True,
        chat_reference_media_timeout_seconds=1.0,
        chat_reference_media_min_confidence=0.6,
        turn_decisions_hop_timeout_seconds=0.6,
    )
    monkeypatch.setattr(reference_media, "get_settings", lambda: settings)
    return settings


def _answer(monkeypatch, choice: str, confidence: float = 0.9, calls: list | None = None):
    def fake_decide(state, questions, **kwargs):
        if calls is not None:
            calls.append((state, questions, kwargs))
        return DecisionResult({"pick": {"type": "choice", "choice": choice, "confidence": confidence}}, "clef", "clef-primary", "clef-flash")

    monkeypatch.setattr(decision_router, "decide", fake_decide)


def test_candidates_keep_pictures_only_closest_first_one_per_chunk_at_most_five():
    rows = [_row(f"Q{i}", f"p{i}.png", 0.9 - i * 0.1) for i in range(7)]
    steps = _steps(*rows, {"text": "無圖", "_distance": 0.0}, rows[0]) + _steps(_row("網路", "w.png", 0.0), name="search_web")

    candidates = reference_media.media_candidates(steps)

    assert [c["image_id"] for c in candidates] == ["p6.png", "p5.png", "p4.png", "p3.png", "p2.png"]


def test_shows_the_picked_candidate_even_when_it_is_not_the_closest(monkeypatch):
    calls = []
    _answer(monkeypatch, "c1", calls=calls)
    steps = _steps(_row("電源頻率", "page_01.png", 0.35), _row("EUSR 如何避免刮傷地面", "page_05.png", 0.47))

    media = reference_media.choose_reference_media("EUSR 會刮地嗎？", steps)

    assert media == {"image_id": "page_05.png"}
    state, questions, kwargs = calls[0]
    assert state == {"user_question": "EUSR 會刮地嗎？"}
    assert set(questions["pick"]["criteria"]) == {"c0", "c1", "none"}
    assert kwargs["purpose"] == "reference_media"


@pytest.mark.parametrize(("choice", "confidence"), [("none", 0.95), ("c0", 0.15)])
def test_no_picture_when_nothing_answers_or_the_model_is_unsure(monkeypatch, choice, confidence):
    _answer(monkeypatch, choice, confidence)
    steps = _steps(_row("電源頻率", "page_01.png", 0.35), _row("口徑", "page_05.png", 0.6))

    assert reference_media.choose_reference_media("我聽不懂，請一步一步說明", steps) == {}


def test_falls_back_when_disabled_failing_or_without_candidates(monkeypatch, _settings):
    steps = _steps(_row("電源頻率", "page_01.png", 0.35), _row("口徑", "page_05.png", 0.6))

    def broken(*args, **kwargs):
        raise decision_router.DecisionProviderError("down")

    monkeypatch.setattr(decision_router, "decide", broken)
    assert reference_media.choose_reference_media("問題", steps) is None
    assert reference_media.choose_reference_media("問題", []) is None
    _settings.chat_reference_media_decision_enabled = False
    _answer(monkeypatch, "c0")
    assert reference_media.choose_reference_media("問題", steps) is None


def test_background_choice_asks_once_per_candidate_set_and_follows_new_results(monkeypatch):
    calls = []
    release = threading.Event()

    def fake_decide(state, questions, **kwargs):
        calls.append(questions)
        release.wait(1)
        return DecisionResult({"pick": {"type": "choice", "choice": "c0", "confidence": 0.9}}, "clef", "clef-primary", "clef-flash")

    monkeypatch.setattr(decision_router, "decide", fake_decide)
    first = _steps(_row("A", "a.png", 0.3))
    choice = reference_media.ReplyMediaChoice("問題")

    choice.on_tool_round(first)
    choice.on_tool_round(list(first))
    release.set()
    assert choice.result(first) == {"image_id": "a.png"}
    assert len(calls) == 1

    second = first + _steps(_row("B", "b.png", 0.1))
    choice.on_tool_round(second)
    assert choice.result(second) == {"image_id": "b.png"}
    assert len(calls) == 2


def test_finalize_hides_citation_pictures_when_the_choice_differs(monkeypatch):
    from core import chat_service

    citations = [
        {"uri": "qa.csv", "title": "evak_qa", "image_id": "page_01.png", "distance": 0.3},
        {"uri": "catalog.md", "title": "catalog", "distance": 0.4},
    ]
    monkeypatch.setattr(chat_service, "_collect_citations_from_tool_steps", lambda steps: [dict(c) for c in citations])
    monkeypatch.setattr(chat_service, "_pii_writeback_executor", SimpleNamespace(submit=lambda *a, **k: None))
    context = SimpleNamespace(
        request_context={"metadata": {}}, trace_id="t", user_message="問題",
        turn_decision=None, session_id="s", persona_id="p", project_id="pr", prior_messages=[],
    )

    hidden = chat_service.finalize_generation(context, "回答", [], persist=False, media={})
    picked = chat_service.finalize_generation(context, "回答", [], persist=False, media={"image_id": "page_05.png"})
    kept = chat_service.finalize_generation(context, "回答", [], persist=False)

    assert "image_id" not in hidden and all("image_id" not in c for c in hidden["citations"])
    assert picked["image_id"] == "page_05.png"
    assert all("image_id" not in c for c in picked["citations"])
    assert kept["image_id"] == "page_01.png"


def _history(*turns: tuple[str, str | None]) -> list[dict]:
    messages: list[dict] = []
    for question, image in turns:
        messages.append({"role": "user", "content": question})
        metadata = {"image_id": image, "url": f"/media/{image}"} if image else {}
        messages.append({"role": "assistant", "content": "回答", "metadata": metadata})
    return messages


def test_earlier_pictures_are_newest_first_unique_with_their_question_at_most_three():
    history = _history(
        ("Q1", "p1.png"), ("Q2", None), ("Q3", "p3.png"), ("Q4", "p1.png"), ("Q5", "p5.png"), ("Q6", "p6.png"),
    )

    pictures = reference_media.earlier_pictures(history)

    assert [p["image_id"] for p in pictures] == ["p6.png", "p5.png", "p1.png"]
    assert pictures[0]["url"] == "/media/p6.png"
    assert pictures[0]["text"].startswith("Picture shown most recently")
    assert pictures[0]["text"].endswith("Q6")
    assert pictures[2]["text"].endswith("Q4")
    assert reference_media.earlier_pictures(_history(("Q", None))) == []


def test_earlier_picture_is_chosen_without_any_retrieval(monkeypatch):
    calls = []
    _answer(monkeypatch, "c0", calls=calls)
    earlier = reference_media.earlier_pictures(_history(("沉水泵最深多深？", "page_12.png")))

    choice = reference_media.ReplyMediaChoice("再給我看看剛剛那張圖", earlier=earlier)

    assert choice.result([]) == {"image_id": "page_12.png", "url": "/media/page_12.png"}
    # 建構時就開始選，收尾不再重問。
    assert len(calls) == 1
    assert "沉水泵最深多深？" in calls[0][1]["pick"]["criteria"]["c0"]


def test_earlier_pictures_come_first_and_retrieved_duplicates_are_dropped(monkeypatch):
    calls = []
    _answer(monkeypatch, "c1", calls=calls)
    earlier = reference_media.earlier_pictures(_history(("舊問題", "old.png")))
    steps = _steps(_row("新", "new.png", 0.2), _row("同一張", "old.png", 0.1))

    media = reference_media.choose_reference_media("剛剛那張和新的", steps, earlier)

    assert media == {"image_id": "new.png"}
    assert set(calls[0][1]["pick"]["criteria"]) == {"c0", "c1", "none"}


def test_without_earlier_pictures_nothing_changes(monkeypatch):
    calls = []
    _answer(monkeypatch, "c0", calls=calls)

    choice = reference_media.ReplyMediaChoice("問題")

    assert calls == []
    assert choice.result([]) is None


def test_candidates_include_rows_with_only_a_link(monkeypatch):
    # 只有網址、沒有圖的 QA 也要經過選擇；否則問天氣時會退回最近那筆引用的網址。
    linked = {**_row("型錄", "", 0.2), "url": "https://evak.test/catalog"}
    bare = {"text": "無圖也無網址", "_distance": 0.0}

    candidates = reference_media.media_candidates(_steps(linked, bare))

    assert [(c["image_id"], c["url"]) for c in candidates] == [("", "https://evak.test/catalog")]


def test_picked_link_only_candidate_shows_its_link_and_none_hides_it(monkeypatch):
    linked = {**_row("EUS 揚程", "", 0.2), "url": "https://evak.test/eus"}

    _answer(monkeypatch, "c0")
    assert reference_media.choose_reference_media("EUS 揚程多少", _steps(linked)) == {"url": "https://evak.test/eus"}

    _answer(monkeypatch, "none")
    assert reference_media.choose_reference_media("今天天氣如何", _steps(linked)) == {}


def test_finalize_hides_citation_links_when_the_choice_differs(monkeypatch):
    from core import chat_service

    citations = [
        {"uri": "qa.csv", "title": "evak_qa", "url": "https://evak.test/eus", "distance": 0.3},
        {"uri": "catalog.md", "title": "catalog", "source_url": "https://evak.test/doc", "distance": 0.4},
    ]
    monkeypatch.setattr(chat_service, "_collect_citations_from_tool_steps", lambda steps: [dict(c) for c in citations])
    monkeypatch.setattr(chat_service, "_pii_writeback_executor", SimpleNamespace(submit=lambda *a, **k: None))
    context = SimpleNamespace(
        request_context={"metadata": {}}, trace_id="t", user_message="今天天氣如何",
        turn_decision=None, session_id="s", persona_id="p", project_id="pr", prior_messages=[],
    )

    hidden = chat_service.finalize_generation(context, "回答", [], persist=False, media={})
    kept = chat_service.finalize_generation(context, "回答", [], persist=False)

    # 前台與後台拿不到 url 時會退回第一筆引用的 url／source_url，決策說不附時要一起拿掉。
    assert "url" not in hidden
    assert all("url" not in c and "source_url" not in c for c in hidden["citations"])
    assert kept["url"] == "https://evak.test/eus"


def test_link_only_rows_without_an_image_key_do_not_crash(monkeypatch):
    # 實際檢索結果裡，沒有圖的 QA 列根本沒有 image_id 這個鍵（2026-12-17 dev 實測 KeyError → 502）。
    linked = {"text": "問題：EUS…", "url": "https://evak.test/eus", "_distance": 0.2, "chunk_id": "eus"}

    candidates = reference_media.media_candidates(_steps(linked))
    _answer(monkeypatch, "c0")

    assert [(c["image_id"], c["url"]) for c in candidates] == [("", "https://evak.test/eus")]
    assert reference_media.choose_reference_media("EUS", _steps(linked)) == {"url": "https://evak.test/eus"}


def _answer_both(monkeypatch, specific: float | None, calls: list | None = None):
    def fake_decide(state, questions, **kwargs):
        if calls is not None:
            calls.append((state, questions))
        answers = {"pick": {"type": "choice", "choice": "c0", "confidence": 0.9}}
        if specific is not None:
            answers["specific"] = {"type": "noul", "noul": specific}
        return DecisionResult(answers, "clef", "clef-primary", "clef-flash")

    monkeypatch.setattr(decision_router, "decide", fake_decide)


def _linked(image: str = "eg.png") -> list[dict]:
    return _steps({**_row("EG 有幾馬力？", image, 0.2), "url": "https://example.com/eg"})


@pytest.mark.parametrize(("specific", "media"), [
    (0.95, {"image_id": "eg.png", "url": "https://example.com/eg"}),
    (0.1, {"image_id": "eg.png"}),
    (None, {"image_id": "eg.png"}),
])
def test_a_project_can_keep_links_for_questions_about_one_item(monkeypatch, specific, media):
    calls = []
    _answer_both(monkeypatch, specific, calls)

    assert reference_media.choose_reference_media("污水泵有哪些？", _linked(), conversation="") == media
    state, questions = calls[0]
    assert state == {"user_question": "污水泵有哪些？", "knowledge_base_items": ["問題：EG 有幾馬力？"]}
    assert set(questions) == {"pick", "specific"}


def test_the_model_sees_each_retrieved_question_not_its_file_name(monkeypatch):
    from knowledge.chunking import _format_qa_chunk

    calls = []
    _answer_both(monkeypatch, 0.9, calls)
    row = {**_row("", "eg.png", 0.2, chunk="eg"), "text": _format_qa_chunk("evak_quick_zh", "EG", ["EG 是沉水絞碎泵。"])}
    reference_media.choose_reference_media("EG 規格", _steps(row), conversation="")
    assert calls[0][0]["knowledge_base_items"] == ["問題：EG"]


@pytest.mark.parametrize(("second_image", "media"), [("edw.png", {"image_id": "edw.png"}), ("eg.png", {})])
def test_questions_sharing_one_picture_count_together(monkeypatch, second_image, media):
    def fake_decide(state, questions, **kwargs):
        pick = {"type": "choice", "choice": "c0", "confidence": 0.3, "probabilities": {"c0": 0.45, "c1": 0.4, "none": 0.15}}
        return DecisionResult({"pick": pick}, "clef", "clef-primary", "clef-flash")

    monkeypatch.setattr(decision_router, "decide", fake_decide)
    steps = _steps(_row("EDW", "edw.png", 0.1), _row("EDW 的揚程", second_image, 0.2))
    assert reference_media.choose_reference_media("EDW 規格", steps) == media


@pytest.mark.parametrize(("sent", "tapped"), [
    ("污水泵 EG", True), ("我想看 EG", False),
])
def test_a_tapped_question_shows_its_own_attachment_without_a_decision(monkeypatch, sent, tapped):
    from knowledge import qa_tapped

    calls = []
    _answer_both(monkeypatch, 0.0, calls)
    known = {"污水泵 EG": qa_tapped.TappedQuestion("EG", "knowledge/qa/zh.csv")}
    monkeypatch.setattr(qa_tapped, "tapped_question", lambda text, project_id: known.get(text))
    steps = _steps(
        {**_row("", "eus.png", 0.1), "text": "主題：quick\n問題：EUS\n回答：…"},
        {**_row("", "en.png", 0.1, chunk="en"), "text": "主題：quick\n問題：EG\n回答：…", "path": "knowledge/qa/en.csv"},
        {**_row("", "eg.png", 0.2, chunk="eg"), "text": "主題：quick\n問題：EG\n回答：…", "url": "https://example.com/eg",
         "path": "knowledge/qa/zh.csv"},
    )
    media = reference_media.choose_reference_media(sent, steps, conversation="")
    assert media == ({"image_id": "eg.png", "url": "https://example.com/eg"} if tapped else {"image_id": "eus.png"})
    assert len(calls) == (0 if tapped else 1)


def test_a_tapped_question_without_an_attachment_borrows_none(monkeypatch):
    from knowledge import qa_tapped

    monkeypatch.setattr(qa_tapped, "tapped_question", lambda text, project_id: qa_tapped.TappedQuestion("公司簡介", "c.csv"))
    _answer_both(monkeypatch, 0.9)
    own = {"text": "主題：quick\n問題：公司簡介\n回答：…", "path": "c.csv", "_distance": 0.0}
    assert reference_media.choose_reference_media("公司介紹 公司簡介", [*_steps(own), *_linked()]) == {}


def test_other_projects_attach_the_link_without_the_extra_question(monkeypatch):
    calls = []
    _answer_both(monkeypatch, 0.0, calls)

    assert reference_media.choose_reference_media("污水泵有哪些？", _linked())["url"] == "https://example.com/eg"
    assert set(calls[0][1]) == {"pick"}


def test_a_general_question_hides_a_link_that_has_no_picture(monkeypatch):
    _answer_both(monkeypatch, 0.1)
    assert reference_media.choose_reference_media("你們賣什麼？", _linked(image=""), conversation="") == {}


def test_without_a_decision_the_picture_stays_and_the_link_does_not(monkeypatch, _settings):
    def broken(*args, **kwargs):
        raise decision_router.DecisionProviderError("down")

    monkeypatch.setattr(decision_router, "decide", broken)
    assert reference_media.choose_reference_media("問題", _linked(), conversation="") == {"image_id": "eg.png"}
    assert reference_media.choose_reference_media("問題", [], conversation="") is None
    choice = reference_media.ReplyMediaChoice("問題", conversation="")
    choice.on_tool_round(_linked())
    assert choice.result(_linked()) == {"image_id": "eg.png"}
    _settings.chat_reference_media_decision_enabled = False
    assert reference_media.choose_reference_media("問題", _linked(), conversation="") == {"image_id": "eg.png"}


def test_the_follow_up_is_judged_with_the_last_few_messages(monkeypatch):
    calls = []
    _answer_both(monkeypatch, 0.9, calls)
    prior = [{"role": "user", "content": f"第 {i} 句"} for i in range(5)]
    prior += [{"role": "tool", "content": "內部"}, {"role": "assistant", "content": "SHAARK 是絞碎泵。"}]
    conversation = reference_media.recent_conversation(prior)

    assert conversation == "user: 第 2 句\nuser: 第 3 句\nuser: 第 4 句\nassistant: SHAARK 是絞碎泵。"
    reference_media.choose_reference_media("有幾馬力的？", _linked(), conversation=conversation)
    assert calls[0][0] == {
        "user_question": "有幾馬力的？",
        "knowledge_base_items": ["問題：EG 有幾馬力？"],
        "earlier_conversation": conversation,
    }


@pytest.mark.parametrize(("enabled", "expected"), [(True, "user: SHAARK 是什麼"), (False, None)])
def test_the_project_switch_decides_whether_links_need_a_reason(monkeypatch, enabled, expected):
    from core import chat_service

    monkeypatch.setattr(chat_service, "links_only_when_specific", lambda project_id: enabled)
    context = SimpleNamespace(project_id="p", prior_messages=[{"role": "user", "content": "SHAARK 是什麼"}])
    assert chat_service._link_conversation(context) == expected
