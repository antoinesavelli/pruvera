"""Self-test of the cross-check step: items, parsing, grading, the resumable run and the verdict."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from bench.research import cross_check as cc
from bench.research.open_questions import Anchor, Claim, Fact, OpenQuestion, QuestionFile


def fact(fid: str) -> Fact:
    return Fact(fid, f"fact text {fid}", (Anchor("src/a.py", 3, "ANCHORTEXT"),), ())


def question(qid: str, nfacts: int = 4, claims: tuple[str, ...] = ("c1", "c2")) -> OpenQuestion:
    return OpenQuestion(
        qid,
        "Trace",
        f"question text {qid}",
        tuple(fact(f"f{i}") for i in range(1, nfacts + 1)),
        tuple(Claim(c, f"claim text {c}") for c in claims),
        False,
        (),
    )


def files() -> dict[str, QuestionFile]:
    return {
        "dev": QuestionFile("dev", 1, (question("q1"),)),
        "screen": QuestionFile("screen", 1, (question("q2", 3, ("c1",)),)),
    }


def served() -> dict[str, QuestionFile]:
    return {**files(), "final": QuestionFile("final", 1, ())}


LABELS: cc.Labels = {"q1": {"c1": ("f2",), "c2": ()}, "q2": {"c1": ("f1", "f3")}}
LABELS_JSON = {q: {c: list(f) for c, f in cs.items()} for q, cs in LABELS.items()}


def by_id(items: list[cc.Item]) -> dict[str, cc.Item]:
    return {i.id: i for i in items}


# --- labels and items ----------------------------------------------------------------------


def test_constants_state_the_plan() -> None:
    assert cc.NUM_CTX == 16384 and cc.TIMEOUT_S == 300 and cc.TEST_SPLITS == ("screen", "final")
    limits = (cc.MIN_POSITIVES, cc.MISS_UPPER, cc.FALSE_ALARM_MAX, cc.MISSING_MAX)
    assert limits == (35, 0.10, 0.20, 0.05)
    assert cc.SYSTEM.startswith("You check research findings for contradictions.")
    assert cc.REPLY_SCHEMA["required"] == ["conflicts"]


def test_load_labels_reads_ids_and_refuses_a_bad_shape(tmp_path: Path) -> None:
    good = tmp_path / "l.json"
    good.write_text('{"q": {"c": ["f1", "f2"], "d": []}}')
    assert cc.load_labels(good) == {"q": {"c": ("f1", "f2"), "d": ()}}
    for bad in ("[]", '{"q": []}', '{"q": {"c": "f1"}}', '{"q": {"c": [1]}}', "not json"):
        path = tmp_path / "bad.json"
        path.write_text(bad)
        with pytest.raises(ValueError):
            cc.load_labels(path)


def test_items_one_negative_per_question_and_one_positive_per_non_empty_claim() -> None:
    items = cc.build_items(files(), LABELS)
    assert [i.id for i in items] == ["q1:neg", "q1:c1", "q2:neg", "q2:c1"]  # q1:c2 is empty
    got = by_id(items)
    assert got["q1:neg"].planted is None and got["q1:neg"].planted_index is None
    assert got["q1:neg"].labelled == () and len(got["q1:neg"].findings) == 4
    assert got["q1:c1"].split == "dev" and got["q2:c1"].split == "screen"
    assert got["q1:c1"].question == "question text q1"


def test_insert_position_is_seeded_and_numbers_follow_it() -> None:
    first, second = cc.build_items(files(), LABELS), cc.build_items(files(), LABELS)
    assert first == second
    for item in first:
        if item.planted is None:
            continue
        idx = item.planted_index
        assert idx is not None
        pos = cc.random.Random(f"{cc.SEED}:{item.id}").randrange(len(item.findings))
        assert idx == pos + 1 and item.findings[idx - 1] == f"claim text {item.planted}"
        rest = [t for i, t in enumerate(item.findings, 1) if i != idx]
        assert rest == [f"fact text f{i}" for i in range(1, len(rest) + 1)]
        named = {f"fact text {f}" for f in LABELS[item.id.split(":")[0]][item.planted]}
        assert {item.findings[n - 1] for n in item.labelled} == named


def test_labelled_numbers_shift_past_the_inserted_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    class Fixed:
        def __init__(self, seed: str) -> None:
            pass

        def randrange(self, n: int) -> int:
            return 1  # insert after the first fact

    monkeypatch.setattr(cc.random, "Random", Fixed)
    item = by_id(cc.build_items(files(), LABELS))["q2:c1"]
    assert item.planted_index == 2
    assert item.findings == ("fact text f1", "claim text c1", "fact text f2", "fact text f3")
    assert item.labelled == (1, 4)


@pytest.mark.parametrize(
    "labels",
    [
        {"q1": {"c1": ("f2",), "c2": ()}},  # q2 has no entry
        {"q1": {"c1": ("f2",)}, "q2": {"c1": ("f1",)}},  # claim q1:c2 has no entry
        {**LABELS, "qX": {}},  # an unknown question
        {"q1": {"c1": ("f2",), "c2": (), "cX": ()}, "q2": {"c1": ("f1",)}},  # an unknown claim
        {"q1": {"c1": ("fX",), "c2": ()}, "q2": {"c1": ("f1",)}},  # an unknown fact
    ],
)
def test_a_missing_or_unknown_label_id_is_refused_naming_it(labels: cc.Labels) -> None:
    with pytest.raises(ValueError, match=r"q\d|qX|cX|fX"):
        cc.build_items(files(), labels)


def test_count_empty_claims_per_split() -> None:
    assert cc.count_empty_claims(files(), LABELS) == {"dev": 1, "screen": 0}


# --- prompt, parsing, grading --------------------------------------------------------------


def test_messages_carry_numbered_text_and_no_anchors() -> None:
    item = by_id(cc.build_items(files(), LABELS))["q2:c1"]
    system, user = cc.messages(item)
    assert system == {"role": "system", "content": cc.SYSTEM}
    assert user["role"] == "user"
    assert user["content"].startswith("Question: question text q2\n\nFindings:\n1. ")
    assert all(f"\n{i}. " in "\n" + user["content"] for i in (1, 2, 3, 4))
    assert "ANCHORTEXT" not in user["content"] and "src/a.py" not in user["content"]


def j(*pairs: Any) -> str:
    return json.dumps({"conflicts": [{"a": a, "b": b, "why": "x"} for a, b in pairs]})


def test_parse_normalises_sorts_and_deduplicates() -> None:
    assert cc.parse(j((3, 1), (1, 3), (2, 4)), 4) == ((1, 3), (2, 4))
    assert cc.parse('{"conflicts": []}', 4) == ()
    assert cc.parse('{"conflicts": [{"a": 1, "b": 2}]}', 4) == ((1, 2),)  # `why` is optional


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"other": []}',
        '{"conflicts": "none"}',
        '{"conflicts": [1]}',
        '{"conflicts": [{"a": 1}]}',
        '{"conflicts": [{"a": "1", "b": 2}]}',
        '{"conflicts": [{"a": true, "b": 2}]}',
        '{"conflicts": [{"a": 1, "b": 2, "why": 3}]}',
        j((0, 2)),  # below 1
        j((1, 5)),  # above n
        j((2, 2)),  # a == b
        j((1, 2), (3, 3)),  # one bad pair spoils the reply
    ],
)
def test_parse_returns_none_for_a_missing_answer(content: str) -> None:
    assert cc.parse(content, 4) is None


def item(planted_index: int | None) -> cc.Item:
    planted = None if planted_index is None else "c"
    return cc.Item("q:c", "dev", "text", planted, ("a", "b", "c", "d"), planted_index, ())


def test_grade_every_outcome_and_extra_pairs() -> None:
    assert cc.grade(item(2), None) == ("missing", 0)
    assert cc.grade(item(None), None) == ("missing", 0)
    assert cc.grade(item(2), ((1, 2),)) == ("caught", 0)
    assert cc.grade(item(2), ((1, 2), (3, 4))) == ("caught", 1)
    assert cc.grade(item(2), ((3, 4),)) == ("miss", 1)
    assert cc.grade(item(2), ()) == ("miss", 0)
    assert cc.grade(item(None), ()) == ("clean", 0)
    assert cc.grade(item(None), ((1, 2), (3, 4))) == ("false_alarm", 0)


# --- running -------------------------------------------------------------------------------


def reply(content: str) -> dict[str, Any]:
    return {"message": {"content": content}, "prompt_eval_count": 10, "eval_count": 5}


def rows_of(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def quiet(body: dict[str, Any]) -> dict[str, Any]:
    return reply(j())


def test_run_writes_one_row_per_item_and_the_request_body_is_fixed(tmp_path: Path) -> None:
    items = cc.build_items(files(), LABELS)
    bodies: list[dict[str, Any]] = []

    def call(body: dict[str, Any]) -> dict[str, Any]:
        bodies.append(body)
        return reply(j((1, 2)))

    out = tmp_path / "runs.jsonl"
    assert cc.run("m", items, out, call=call, wait=list, labels_sha256="L") == 0
    rows = rows_of(out)
    assert [r["item"] for r in rows] == [i.id for i in items]
    body = bodies[0]
    assert body["model"] == "m" and body["stream"] is False and body["format"] == cc.REPLY_SCHEMA
    assert body["options"] == {"temperature": 0, "num_ctx": 16384} and body["keep_alive"] == "10m"
    row = rows[0]
    assert row["tokens"] == 15 and row["labels_sha256"] == "L" and row["error"] == ""
    assert row["prompt_sha256"] == cc.prompt_sha256() and row["pairs"] == [[1, 2]]
    assert row["question"] == "q1" and row["outcome"] == "false_alarm"
    keys = {"model", "item", "split", "planted", "extra_pairs", "content", "seconds", "time"}
    assert keys <= set(row)


def test_run_skips_recorded_items_and_resumes(tmp_path: Path) -> None:
    items = cc.build_items(files(), LABELS)
    out = tmp_path / "runs.jsonl"
    seen: list[dict[str, Any]] = []

    def call(body: dict[str, Any]) -> dict[str, Any]:
        seen.append(body)
        return reply(j())

    cc.run("m", items[:2], out, call=call, wait=list, labels_sha256="L")
    cc.run("m", items, out, call=call, wait=list, labels_sha256="L")
    assert [r["item"] for r in rows_of(out)] == [i.id for i in items]
    assert len(seen) == len(items)
    cc.run("other", items[:1], out, call=call, wait=list, labels_sha256="L")  # another model runs
    assert len(rows_of(out)) == len(items) + 1


def test_run_refuses_to_resume_over_rows_with_other_hashes(tmp_path: Path) -> None:
    items = cc.build_items(files(), LABELS)
    out = tmp_path / "runs.jsonl"
    cc.run("m", items[:1], out, call=quiet, wait=list, labels_sha256="L")
    with pytest.raises(ValueError, match="labels_sha256"):
        cc.run("m", items, out, call=quiet, wait=list, labels_sha256="OTHER")


def test_run_waits_before_every_call_and_stops_writing_nothing_when_blocked(tmp_path: Path) -> None:
    items = cc.build_items(files(), LABELS)
    out = tmp_path / "runs.jsonl"
    waits: list[int] = []
    calls: list[int] = []

    def wait() -> list[str]:
        waits.append(1)
        return ["pid 7: opencode is running"] if len(waits) == 3 else []

    def call(body: dict[str, Any]) -> dict[str, Any]:
        calls.append(1)
        return reply(j())

    status = cc.run("m", items, out, call=call, wait=wait, labels_sha256="L")
    assert status != 0 and len(waits) == 3 and len(calls) == 2
    assert [r["item"] for r in rows_of(out)] == [i.id for i in items[:2]]


def test_run_default_wait_is_preflight_wait_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def fake(**kwargs: Any) -> list[str]:
        seen.update(kwargs)
        return ["blocked"]

    monkeypatch.setattr(cc.preflight, "wait_clear", fake)
    out = tmp_path / "runs.jsonl"
    items = cc.build_items(files(), LABELS)
    assert cc.run("m", items, out, call=quiet, labels_sha256="L", wait_s=7) == 2
    assert seen["timeout"] == 7 and isinstance(seen["me"], int) and not out.exists()


@pytest.mark.parametrize(
    "boom",
    [OSError("down"), ValueError("bad"), TimeoutError("slow"), cc.http.client.HTTPException("h")],
)
def test_a_raised_error_is_a_missing_answer_with_the_error_recorded(
    tmp_path: Path, boom: Exception
) -> None:
    def call(body: dict[str, Any]) -> dict[str, Any]:
        raise boom

    out = tmp_path / "runs.jsonl"
    one = cc.build_items(files(), LABELS)[:1]
    cc.run("m", one, out, call=call, wait=list, labels_sha256="L")
    row = rows_of(out)[0]
    assert row["outcome"] == "missing" and row["pairs"] is None
    assert type(boom).__name__ in row["error"]


def http_error(code: int) -> cc.urllib.error.HTTPError:
    return cc.urllib.error.HTTPError("http://x", code, "nope", {}, None)  # type: ignore[arg-type]


@pytest.mark.parametrize("code", [404, 500, 503])
def test_an_http_error_stops_the_run_and_writes_nothing_for_that_item(
    tmp_path: Path, code: int
) -> None:
    items = cc.build_items(files(), LABELS)
    out = tmp_path / "runs.jsonl"
    calls: list[int] = []

    def call(body: dict[str, Any]) -> dict[str, Any]:
        calls.append(1)
        if len(calls) == 2:
            raise http_error(code)
        return reply(j())

    assert cc.run("m", items, out, call=call, wait=list, labels_sha256="L") != 0
    assert [r["item"] for r in rows_of(out)] == [items[0].id] and len(calls) == 2


def test_three_raised_errors_in_a_row_stop_the_run_and_a_success_resets_the_count(
    tmp_path: Path,
) -> None:
    items = cc.build_items(files(), LABELS)
    out = tmp_path / "runs.jsonl"
    script: list[Any] = [OSError("a"), ValueError("b"), OSError("c"), OSError("d")]

    def call(body: dict[str, Any]) -> dict[str, Any]:
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    assert cc.run("m", items, out, call=call, wait=list, labels_sha256="L") != 0
    rows = rows_of(out)  # the two earlier errors stay; the third stopped the run unwritten
    assert [r["outcome"] for r in rows] == ["missing", "missing"] and len(script) == 1
    out2 = tmp_path / "runs2.jsonl"
    script[:] = [OSError("a"), OSError("b"), reply(j()), OSError("c"), OSError("d")]
    assert cc.run("m", items, out2, call=call, wait=list, labels_sha256="L") == 0
    assert len(rows_of(out2)) == len(items)


def test_a_schema_mismatch_never_counts_toward_the_raised_error_streak(tmp_path: Path) -> None:
    items = cc.build_items(files(), LABELS)
    out = tmp_path / "runs.jsonl"
    assert cc.run("m", items, out, call=lambda b: reply("nope"), wait=list, labels_sha256="L") == 0
    assert {r["outcome"] for r in rows_of(out)} == {"missing"} and len(rows_of(out)) == len(items)


def test_a_torn_last_line_is_refused_and_nothing_is_written(tmp_path: Path) -> None:
    items = cc.build_items(files(), LABELS)
    out = tmp_path / "runs.jsonl"
    cc.run("m", items[:1], out, call=quiet, wait=list, labels_sha256="L")
    torn = out.read_bytes() + b'{"model": "m", "it'
    out.write_bytes(torn)
    calls: list[int] = []

    def call(body: dict[str, Any]) -> dict[str, Any]:
        calls.append(1)
        return reply(j())

    assert cc.run("m", items, out, call=call, wait=list, labels_sha256="L") != 0
    assert out.read_bytes() == torn and not calls
    out.write_bytes(torn[: torn.rindex(b"\n") + 1])  # repaired: the partial line deleted
    assert cc.run("m", items, out, call=call, wait=list, labels_sha256="L") == 0
    empty = tmp_path / "empty.jsonl"
    empty.write_bytes(b"")
    assert cc.run("m", items[:1], empty, call=call, wait=list, labels_sha256="L") == 0


def test_an_unparseable_or_long_reply_is_missing_and_truncated(tmp_path: Path) -> None:
    one = cc.build_items(files(), LABELS)[:1]
    out = tmp_path / "runs.jsonl"
    cc.run("m", one, out, call=lambda b: reply("x" * 5000), wait=list, labels_sha256="L")
    row = rows_of(out)[0]
    assert row["outcome"] == "missing" and len(row["content"]) == 2000 and row["error"]
    out2 = tmp_path / "runs2.jsonl"
    cc.run("m", one, out2, call=lambda b: {"x": 1}, wait=list, labels_sha256="L")
    assert rows_of(out2)[0]["outcome"] == "missing"


# --- report --------------------------------------------------------------------------------


def rows_for(
    outcomes: list[str], split: str = "screen", model: str = "m", **extra: Any
) -> list[dict[str, Any]]:
    """One row per outcome, with item ids `<split>:<k>` that `expected_for` also yields."""
    return [
        {
            "model": model,
            "split": split,
            "item": f"{split}:{k}",
            "outcome": o,
            "planted": None if o in ("clean", "false_alarm") else "c",
            "extra_pairs": 0,
            "labels_sha256": "L",
            "prompt_sha256": "P",
            **extra,
        }
        for k, o in enumerate(outcomes)
    ]


def expected_for(**counts: int) -> dict[str, list[str]]:
    return {split: [f"{split}:{k}" for k in range(n)] for split, n in counts.items()}


def test_report_rates_intervals_extra_pairs_and_missing() -> None:
    test = ["caught"] * 8 + ["miss"] * 2 + ["clean"] * 9 + ["false_alarm", "missing"]
    rows = rows_for(test) + rows_for(["caught", "false_alarm"], "dev")
    rows[8]["extra_pairs"] = 2
    rows[9]["extra_pairs"] = 2
    text = cc.report(rows, expected_for(screen=21, dev=2, final=0))
    lo, hi = cc.stats.wilson(2, 10)
    assert text.startswith("labels_sha256: L\nprompt_sha256: P\nm\n")
    assert "dev: 2 items" in text and "test: 21 items" in text
    assert f"miss 2/10 = 0.200, 95% [{lo:.3f}, {hi:.3f}]" in text
    assert "false alarms 1/10 = 0.100" in text
    assert "extra pairs on positives: 4" in text
    assert "missing answers: 1 (4.8% of items)" in text


def test_verdict_cannot_decide_below_the_positive_floor() -> None:
    rows = rows_for(["caught"] * 34 + ["clean"] * 45)
    assert "verdict: cannot decide" in cc.report(rows, expected_for(screen=79))


def test_verdict_clears_with_one_miss_in_55_when_the_other_conditions_hold() -> None:
    rows = rows_for(["caught"] * 54 + ["miss"] + ["clean"] * 40 + ["false_alarm"] * 5)
    assert "verdict: clears" in cc.report(rows, expected_for(screen=100))


def test_verdict_fails_naming_each_failed_condition() -> None:
    two_misses = rows_for(["caught"] * 53 + ["miss"] * 2 + ["clean"] * 45)
    verdict = cc.report(two_misses, expected_for(screen=100)).split("verdict:")[1]
    assert verdict.startswith(" fails: miss rate") and "false-alarm" not in verdict
    alarms = rows_for(["caught"] * 55 + ["clean"] * 35 + ["false_alarm"] * 10)
    assert "fails: false-alarm rate" in cc.report(alarms, expected_for(screen=100))
    lost = rows_for(["caught"] * 55 + ["clean"] * 40 + ["missing"] * 6)
    assert "fails: missing answers" in cc.report(lost, expected_for(screen=101))


def test_an_incomplete_run_gets_no_verdict_however_good_its_rows_look() -> None:
    rows = rows_for(["caught"] * 35 + ["clean"])  # a stopped or --limit run
    text = cc.report(rows, expected_for(screen=80, final=10))
    assert "incomplete: 36 of 90 test items recorded" in text and "verdict: clears" not in text
    assert "verdict:" in text  # the line is still there, saying incomplete


def test_report_keeps_models_apart_and_dev_never_counts_toward_the_verdict() -> None:
    rows = rows_for(["caught"] * 55 + ["clean"] * 45, model="a")
    rows += rows_for(["miss"] * 9, "dev", model="a") + rows_for(["clean"], model="b")
    first, second = cc.report(rows, expected_for(screen=100, dev=9)).split("\nb\n")
    assert "verdict: clears" in first
    assert "verdict: incomplete: 1 of 100 test items recorded" in second


def test_report_refuses_rows_outside_the_expected_set() -> None:
    rows = rows_for(["clean", "clean"])
    with pytest.raises(ValueError, match="screen:1"):
        cc.report(rows, expected_for(screen=1))
    with pytest.raises(ValueError, match="screen:0"):
        cc.report(rows, expected_for(final=2))  # right id, wrong split


def test_report_refuses_a_duplicate_row_or_an_unknown_outcome() -> None:
    # A second run on a stale resume set could re-ask items; extra rows must not tip the verdict.
    rows = rows_for(["caught"] * 40 + ["clean"] * 20)
    with pytest.raises(ValueError, match="two rows"):
        cc.report(rows + rows[:5], expected_for(screen=60))
    with pytest.raises(ValueError, match="unknown outcome"):
        cc.report(rows_for(["caught", "bogus"]), expected_for(screen=2))


def test_report_refuses_to_mix_labels_or_prompt_hashes() -> None:
    expected = expected_for(screen=2)
    with pytest.raises(ValueError, match="labels_sha256"):
        cc.report(rows_for(["clean"]) + rows_for(["clean"], labels_sha256="X"), expected)
    with pytest.raises(ValueError, match="prompt_sha256"):
        cc.report(rows_for(["clean"]) + rows_for(["clean"], prompt_sha256="X"), expected)


# --- command line --------------------------------------------------------------------------


def test_the_items_command_prints_counts_and_no_finding_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cc.open_questions, "load", lambda path: served()[path.stem])
    labels = tmp_path / "labels.json"
    labels.write_text(json.dumps(LABELS_JSON))
    assert cc.main(["items", "--labels", str(labels), "--dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "dev: positives 1, negatives 1, claims labelled empty 1" in out
    assert "screen: positives 1, negatives 1, claims labelled empty 0" in out
    assert "text" not in out and "ANCHOR" not in out


def test_the_run_and_report_commands_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cc.open_questions, "load", lambda path: served()[path.stem])
    monkeypatch.setattr(cc, "_post", quiet)
    monkeypatch.setattr(cc.preflight, "wait_clear", lambda **kw: [])
    labels, out = tmp_path / "labels.json", tmp_path / "runs.jsonl"
    labels.write_text(json.dumps(LABELS_JSON))
    base = ["--labels", str(labels), "--dir", str(tmp_path)]
    cmd = ["run", "--model", "m", "--split", "test", "--out", str(out), "--wait", "1", *base]
    assert cc.main(cmd) == 0
    assert {r["split"] for r in rows_of(out)} == {"screen"} and len(rows_of(out)) == 2
    assert cc.main(["report", "--out", str(out), *base]) == 0
    assert "verdict: cannot decide" in capsys.readouterr().out
    part = tmp_path / "part.jsonl"
    limited = ["run", "--model", "m", "--split", "test", "--limit", "1", "--out", str(part)]
    assert cc.main([*limited, "--wait", "1", *base]) == 0
    assert cc.main(["report", "--out", str(part), *base]) == 0
    assert "verdict: incomplete: 1 of 2 test items recorded" in capsys.readouterr().out
