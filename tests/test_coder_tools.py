"""The coder tools that use the model (ask_repo, summarize, draft_code), the client, the self-check,
vector search, reranking and the idle pre-computing. A fake Coder stands in for Kaggle."""
import json

import httpx
import pytest

from coder import client as client_mod
from coder import precompute, search, selfcheck, service, tasks
from coder.client import CoderClient, CoderError, Offline, parse_json
from coder.index import Index

PY = '''def start_blocker(meters, budget):
    """Which meter stops the start?"""
    for m in meters:
        if m.used >= 5:
            return m
    return None


def over_stop(meters):
    return None
'''


@pytest.fixture(autouse=True)
def no_real_coder(monkeypatch):
    monkeypatch.delenv("CODER_URL", raising=False)
    monkeypatch.delenv("CODER_KEY", raising=False)
    monkeypatch.delenv("CODER_RUN_TESTS", raising=False)


class FakeClient:
    """Answers like the Coder. replies: JSON strings (or exceptions) for chat(), in order."""

    def __init__(self, replies=(), online=True, embedder=None, scores=None):
        self.replies, self.chats, self.up = list(replies), [], online
        self.embedder, self.scores, self.embedded = embedder, scores, []

    def online(self, background=False):
        self.online_calls = getattr(self, 'online_calls', 0) + 1
        return self.up

    def link_status(self):
        return "online" if self.up else "offline (press Start Coder)"

    def warning_line(self, check=False):
        note = getattr(self, "warning", None)
        return "\nFree limit: " + note if note else ""

    def chat(self, messages, schema=None, max_tokens=800, background=False):
        self.chats.append(messages)
        if not self.up:
            raise Offline("offline")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)

    def embed(self, texts, background=False):
        if not self.up:
            raise Offline("offline")
        self.embedded += texts
        return [self.embedder._vec(t).tolist() for t in texts]

    def rerank(self, query, docs):
        if not self.up:
            raise Offline("offline")
        return self.scores(query, docs) if self.scores else None


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "budget.py").write_text(PY)
    (root / "src" / "notes.md").write_text("# Notes\nsome text\n" * 5)
    (root / ".env").write_text("TOKEN=abc\n")
    return root


def make(repo, tmp_path, client=None):
    return service.Coder(tmp_path / "home", [repo], client=client)


ANSWER = {"answer": "start_blocker returns the first meter that is used up.",
          "refs": ["src/budget.py:1-6", "src/invented.py:3"], "confidence": "high"}


# --- the client ------------------------------------------------------------------------------
def test_parse_json_handles_fences_and_chatter():
    assert parse_json('{"a": 1}') == {"a": 1}
    assert parse_json('Here you go:\n```json\n{"a": 2}\n```') == {"a": 2}
    assert parse_json('Sure! {"a": 3} hope it helps') == {"a": 3}
    with pytest.raises(CoderError):
        parse_json("no json here")


def client_with(handler, clock=lambda: 0.0):
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return CoderClient("https://coder.ngrok.test/", "k" * 40, http=http, clock=clock)


def test_client_sends_the_key_and_reads_the_reply():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers["authorization"]
        seen["ngrok"] = request.headers["ngrok-skip-browser-warning"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"message": {"content": "hello"}})
    c = client_with(handler)
    assert c.chat([{"role": "user", "content": "q"}], schema={"type": "object"}, max_tokens=50) == "hello"
    assert seen["auth"] == "Bearer " + "k" * 40 and seen["ngrok"] == "1"
    assert seen["body"]["format"] == {"type": "object"} and seen["body"]["options"]["num_predict"] == 50
    assert seen["body"]["stream"] is False


def test_unreachable_means_offline_and_is_remembered_for_a_while():
    now = [100.0]
    calls = []

    def handler(request):
        calls.append(1)
        raise httpx.ConnectError("no route")
    c = client_with(handler, clock=lambda: now[0])
    assert c.online() is False
    assert c.online() is False and len(calls) == 1          # not asked again within 30 s
    now[0] += client_mod.OFFLINE_MEMORY_SEC + 1
    assert c.online() is False and len(calls) == 2


def test_ngrok_error_page_means_offline():
    c = client_with(lambda r: httpx.Response(404, headers={"ngrok-error-code": "ERR_NGROK_3200"}))
    with pytest.raises(Offline):
        c.chat([])


def test_wrong_key_and_lockout_are_errors_not_offline():
    for status, text in ((401, "refused the key"), (429, "locked")):
        c = client_with(lambda r, s=status: httpx.Response(s, json={}))
        with pytest.raises(CoderError, match=text):
            c.chat([])
        assert c.online() is False


def test_embed_checks_the_reply_size():
    c = client_with(lambda r: httpx.Response(200, json={"embeddings": [[0.1]]}))
    with pytest.raises(CoderError):
        c.embed(["a", "b"])
    assert c.embed(["a"]) == [[0.1]]


def test_rerank_503_means_no_reranker_and_is_not_asked_again():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503, json={})
    c = client_with(handler)
    assert c.rerank("q", ["a"]) is None and c.rerank("q", ["a"]) is None
    assert len(calls) == 1                       # asked once, then remembered
    assert c._offline_until == 0.0               # a 503 on /rerank is "no reranker", not "offline"


def test_rerank_scores_are_validated():
    c = client_with(lambda r: httpx.Response(200, json={"scores": [0.2, 0.9]}))
    assert c.rerank("q", ["a", "b"]) == [0.2, 0.9]
    assert c.rerank("q", ["only one"]) is None


def test_a_reranker_that_is_loaded_but_failing_is_remembered_and_reported(repo, tmp_path):
    """Kaggle, 2026-12-11: /rerank answered 500 on every call for a whole run and NOTHING on this
    side said so -- search just quietly used its own order."""
    c = client_with(lambda r: httpx.Response(500, json={"error": "rerank failed: RuntimeError"}))
    assert c.rerank("q", ["a", "b"]) is None
    assert c.rerank_failed == "RuntimeError"
    assert not c._rerank_missing                  # a 500 is not a 503: keep asking, it may recover
    coder = make(repo, tmp_path, c)
    assert "reranker is loaded but failing (RuntimeError)" in coder.status()


def test_a_rerank_error_without_a_usable_type_still_says_something():
    c = client_with(lambda r: httpx.Response(502, text="<html>bad gateway</html>"))
    assert c.rerank("q", ["a"]) is None
    assert c.rerank_failed == "HTTP 502"


def test_from_env(monkeypatch):
    assert CoderClient.from_env() is None
    monkeypatch.setenv("CODER_URL", "https://x.ngrok.test/")
    assert CoderClient.from_env() is None
    monkeypatch.setenv("CODER_KEY", "k" * 40)
    assert CoderClient.from_env().url == "https://x.ngrok.test"


# --- shrinking long logs ---------------------------------------------------------------------
def test_shrink_keeps_trouble_head_and_tail_and_says_what_was_left_out():
    lines = [f"INFO step {i} fine" for i in range(5000)]
    lines[2500] = "ERROR something exploded in module x"
    text = "\n".join(lines)
    out = tasks.shrink(text, 8000)
    assert len(out) <= 9000
    assert "INFO step 0 fine" in out and "INFO step 4999 fine" in out
    assert "[line 2501] ERROR something exploded" in out and "lines left out" in out
    assert tasks.shrink("short", 100) == "short"


# --- ask_repo ------------------------------------------------------------------------------
def test_ask_repo_answers_caches_and_drops_invented_refs(repo, tmp_path):
    fake = FakeClient([ANSWER])
    coder = make(repo, tmp_path, fake)
    first = coder.ask_repo("which meter stops the start?")
    assert "first meter that is used up" in first
    assert "src/budget.py:1-6" in first and "invented" not in first
    assert "Confidence: high" in first and "answer #1" in first
    assert "src/budget.py" in "".join(m["content"] for m in fake.chats[0])       # the code was sent
    assert "TOKEN=abc" not in "".join(m["content"] for m in fake.chats[0])       # never the secrets file
    again = coder.ask_repo("Which meter stops the start?  ")
    assert again.endswith("(cached, answer #1)") and len(fake.chats) == 1        # no second model call


def test_ask_repo_cache_is_dropped_when_a_used_file_changes(repo, tmp_path):
    fake = FakeClient([ANSWER, {**ANSWER, "answer": "now different"}])
    coder = make(repo, tmp_path, fake)
    coder.ask_repo("which meter stops the start?")
    (repo / "src" / "budget.py").write_text(PY + "\n# edited\n")
    assert "now different" in coder.ask_repo("which meter stops the start?")


def test_low_confidence_answers_are_not_cached(repo, tmp_path):
    fake = FakeClient([{**ANSWER, "confidence": "low"}, ANSWER])
    coder = make(repo, tmp_path, fake)
    assert "Confidence: low" in coder.ask_repo("which meter stops the start?")
    assert coder.cache.get("ask_repo", "which meter stops the start?") is None
    assert "cached" not in coder.ask_repo("which meter stops the start?")
    assert len(fake.chats) == 2


# --- the model announcing instead of answering (measured on Kaggle, 2026-12-11) ----------------
# The live 30B returned {"answer": "I'll trace a spoken turn in Jarvis ...", "refs": [...6 refs]}
# with done_reason "stop": the required fields were satisfied, so it stopped. 0/10 on the trace
# question, three passes running, and the refs were left to carry the content.
ANNOUNCED = {"answer": "I'll trace a spoken turn in Jarvis from audio arrival to the first sentence.",
             "refs": ["src/budget.py:1-6"], "confidence": "high"}


def test_an_announcement_is_told_apart_from_a_short_real_answer():
    assert tasks.is_announcement(ANNOUNCED["answer"])
    assert tasks.is_announcement("Let me look at how the budget guard works.")
    assert tasks.is_announcement("  I will walk through the pairing flow.  ")
    # A real answer must never be retried, however short, and length alone must not condemn one.
    assert not tasks.is_announcement("start_blocker returns the first meter that is used up.")
    assert not tasks.is_announcement("It is set in src/config.py:72.")
    assert not tasks.is_announcement("")
    assert not tasks.is_announcement("I'll explain each step. " + "x" * 400)


def test_the_prompt_tells_the_model_the_answer_field_is_all_the_reader_sees(repo, tmp_path):
    fake = FakeClient([ANSWER])
    make(repo, tmp_path, fake).ask_repo("which meter stops the start?")
    sent = "".join(m["content"] for m in fake.chats[0])
    assert "the whole answer" in sent and "refs" in sent


def test_ask_retries_once_when_the_model_only_announced(repo, tmp_path):
    fake = FakeClient([ANNOUNCED, ANSWER])
    out = make(repo, tmp_path, fake).ask_repo("trace which meter stops the start, step by step")
    assert "first meter that is used up" in out and "I'll trace" not in out
    assert len(fake.chats) == 2                                   # exactly one corrective round
    assert "only said what you were about to do" in fake.chats[1][-1]["content"]


def test_a_real_answer_is_never_retried(repo, tmp_path):
    fake = FakeClient([ANSWER])
    make(repo, tmp_path, fake).ask_repo("which meter stops the start?")
    assert len(fake.chats) == 1                                   # no second call, no extra GPU time


def test_the_announcement_is_kept_when_the_retry_announces_too(repo, tmp_path):
    """Two rounds is the cap: the answer may be poor, but it is never empty and never a third call."""
    fake = FakeClient([ANNOUNCED, ANNOUNCED])
    out = make(repo, tmp_path, fake).ask_repo("trace which meter stops the start, step by step")
    assert "I'll trace" in out and len(fake.chats) == 2


def test_ask_repo_offline_returns_the_closest_code(repo, tmp_path):
    coder = make(repo, tmp_path, FakeClient(online=False))
    out = coder.ask_repo("which meter stops the start?")
    assert out.startswith("The Coder is offline") and "src/budget.py" in out


def test_ask_repo_without_setup_and_on_coder_error(repo, tmp_path):
    assert "CODER_URL and CODER_KEY are not set" in make(repo, tmp_path / "a", None).ask_repo("start blocker")
    bad = make(repo, tmp_path / "b", FakeClient(["not json at all"]))
    out = bad.ask_repo("start blocker")
    assert "could not answer" in out and "src/budget.py" in out


# --- summarize -------------------------------------------------------------------------------
def test_summarize_a_file_with_the_model_and_cache_it(repo, tmp_path):
    log = repo / "run.txt"
    log.write_text("\n".join(f"line {i}" for i in range(50)) + "\nERROR boom\n")
    reply = {"summary": "One error: boom.", "key_points": ["ERROR boom at the end"]}
    fake = FakeClient([reply])
    coder = make(repo, tmp_path, fake)
    out = coder.summarize(str(log), "what failed?")
    assert out.startswith("One error: boom.") and "- ERROR boom at the end" in out
    assert "what failed?" in fake.chats[0][1]["content"]
    assert coder.summarize(str(log), "what failed?").endswith("(cached, answer #1)")
    log.write_text("different\n")
    fake.replies.append(reply)
    assert "cached" not in coder.summarize(str(log), "what failed?")


def test_summarize_text_and_refuses_secrets_and_outside_files(repo, tmp_path):
    fake = FakeClient([{"summary": "s", "key_points": []}])
    coder = make(repo, tmp_path, fake)
    assert coder.summarize("line one\nline two\nERROR x").startswith("s")
    assert "not found, or not inside" in coder.summarize(str(repo / ".env")).lower()
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    assert "not found, or not inside" in coder.summarize(str(outside)).lower()
    assert "not found, or not inside" in coder.summarize("nope/missing.log").lower()


def test_summarize_offline_still_reduces_the_log(repo, tmp_path):
    lines = [f"INFO step {i}" for i in range(3000)]
    lines[1500] = "Traceback (most recent call last): boom"
    coder = make(repo, tmp_path, FakeClient(online=False))
    out = coder.summarize("\n".join(lines), "what failed?")
    assert out.startswith("The Coder is offline") and "Traceback (most recent call last): boom" in out
    assert len(out) < 8000


# --- draft_code --------------------------------------------------------------------------------
GOOD = {"files": [{"path": "src/extra.py", "content": "def extra():\n    return 1\n"}], "notes": "added extra"}
BROKEN = {"files": [{"path": "src/extra.py", "content": "def extra(:\n    return 1\n"}], "notes": ""}


def test_draft_is_shown_checked_and_never_written(repo, tmp_path):
    coder = make(repo, tmp_path, FakeClient([GOOD]))
    out = coder.draft_code("add a function extra", ["src/budget.py"])
    assert out.startswith("[Draft by the coder model. NOT written to disk.")
    assert "````src/extra.py\ndef extra():" in out and "Checks: passed" in out
    assert "not run (CODER_RUN_TESTS=1" in out and "answer #1" in out
    assert not (repo / "src" / "extra.py").exists()


def test_broken_draft_is_sent_back_with_the_error_and_fixed(repo, tmp_path):
    fake = FakeClient([BROKEN, GOOD])
    out = make(repo, tmp_path, fake).draft_code("add a function extra")
    assert "Checks: passed" in out and len(fake.chats) == 2
    retry = fake.chats[1][1]["content"]
    assert "syntax error" in retry and "def extra(:" in retry and "Fix them" in retry


def test_draft_that_never_passes_says_failed(repo, tmp_path):
    out = make(repo, tmp_path, FakeClient([BROKEN, BROKEN, BROKEN])).draft_code("add a function extra")
    assert "Checks: FAILED after 3 tries" in out and "answer #" not in out


def test_draft_paths_outside_the_project_or_secrets_are_rejected(repo, tmp_path):
    evil = {"files": [{"path": "../outside.py", "content": "x = 1\n"},
                      {"path": ".env", "content": "A=1\n"},
                      {"path": "/etc/passwd.py", "content": "x = 1\n"},
                      {"path": "C:/Windows/x.py", "content": "x = 1\n"}], "notes": ""}
    out = make(repo, tmp_path, FakeClient([evil, evil, evil])).draft_code("do something")
    assert "FAILED" in out and "path is not allowed" in out
    assert "````" not in out.split("Notes:")[0].replace("[Draft", "")        # nothing accepted to show


def test_draft_context_must_be_allowed_and_cache_can_be_skipped(repo, tmp_path):
    fake = FakeClient([GOOD, GOOD])
    coder = make(repo, tmp_path, fake)
    assert "not found or not allowed" in coder.draft_code("x", [".env"]).lower()
    coder.draft_code("add extra")
    assert "(cached" in coder.draft_code("add extra") and len(fake.chats) == 1
    assert "(cached" not in coder.draft_code("add extra", fresh=True) and len(fake.chats) == 2


def test_draft_offline_and_unset(repo, tmp_path):
    assert "offline" in make(repo, tmp_path / "a", FakeClient(online=False)).draft_code("x").lower()
    assert "not set" in make(repo, tmp_path / "b", None).draft_code("x")


# --- self-check ----------------------------------------------------------------------------------
def test_target_path_rules(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    ok = selfcheck.target_path("src/a.py", [root])
    assert ok and ok[1] == (root / "src" / "a.py").resolve()
    assert selfcheck.target_path("./src/a.py", [root])
    for bad in ("../a.py", "/abs/a.py", "C:/a.py", "", ".env", "keys.enc", "a.exe", "src/../../a.py", "secrets.py"):
        assert selfcheck.target_path(bad, [root]) is None, bad
    other = tmp_path / "other"
    other.mkdir()
    assert selfcheck.target_path("proj/a.py", [root, other])[0] == root
    assert selfcheck.target_path("a.py", [root, other]) is None


def test_python_and_js_syntax_checks():
    assert selfcheck.check_python("x = 1\n", "a.py") == []
    assert "syntax error on line 1" in selfcheck.check_python("def f(:\n", "a.py")[0]


def test_tests_are_off_unless_asked_for(repo):
    result = selfcheck.check_draft([repo], GOOD["files"])
    assert result["problems"] == [] and result["tests"].startswith("not run")
    assert result["clean"] == {"src/extra.py": "def extra():\n    return 1\n"}


def test_related_tests_run_in_a_copy_when_enabled(tmp_path):
    root = tmp_path / "proj"
    (root / "tests").mkdir(parents=True)
    (root / "conftest.py").write_text("")
    (root / "calc.py").write_text("def add(a, b):\n    return a - b\n")           # the original is wrong
    (root / "tests" / "test_calc.py").write_text("from calc import add\n\ndef test_add():\n    assert add(1, 2) == 3\n")
    fixed = [{"path": "calc.py", "content": "def add(a, b):\n    return a + b\n"}]
    broken = [{"path": "calc.py", "content": "def add(a, b):\n    return a * b\n"}]
    good = selfcheck.check_draft([root], fixed, run_tests_too=True)
    assert good["problems"] == [] and good["tests"].startswith("tests passed")
    bad = selfcheck.check_draft([root], broken, run_tests_too=True)
    assert bad["problems"] and "FAILED" in bad["problems"][0]
    assert (root / "calc.py").read_text().endswith("a - b\n")                        # the real file is untouched
    nothing = selfcheck.check_draft([root], [{"path": "other.py", "content": "x = 1\n"}], run_tests_too=True)
    assert "no related tests" in nothing["tests"]


# --- vector search and reranking -----------------------------------------------------------------
@pytest.fixture
def indexed(repo, tmp_path, embedder):
    (repo / "src" / "audio.py").write_text(
        "def detect_silence(levels):\n    return all(l < 3 for l in levels)\n\n\n"
        "def play_sound(name):\n    return name\n")
    idx = Index(tmp_path / "i.db", [repo])
    idx.refresh()
    return idx


def fill_vectors(idx, embedder):
    while True:
        rows = idx.chunks_without_vectors(8)
        if not rows:
            return
        idx.add_vectors([r["id"] for r in rows], [embedder._vec(idx.vector_text(r)).tolist() for r in rows])


def test_vectors_find_by_meaning_words_and_survive_reindex(indexed, repo, embedder):
    assert indexed.vector_coverage() == 0 and indexed.vector_matrix() is None
    fill_vectors(indexed, embedder)
    assert indexed.vector_coverage() == 1.0
    hits = search.search(indexed, "levels silence", 3, qvec=embedder._vec("levels silence"))
    assert hits[0]["name"] == "detect_silence"
    (repo / "src" / "audio.py").write_text("def detect_silence(levels):\n    return False\n")
    indexed.refresh()
    assert 0 < indexed.vector_coverage() < 1                                       # only the changed file lost its vectors
    assert indexed.chunks_without_vectors(50) and all("audio.py" in indexed.display(r["path"])
                                                      for r in indexed.chunks_without_vectors(50))


def test_vectors_with_wrong_size_are_ignored(indexed, embedder):
    fill_vectors(indexed, embedder)
    assert search.by_vectors(indexed, [0.1, 0.2]) == []
    assert search.by_vectors(indexed, [0.0] * embedder.DIM) == []


def test_rerank_reorders_and_a_crashing_reranker_is_ignored(indexed):
    plain = search.search(indexed, "start meters budget", 3)
    last = plain[-1]
    flipped = search.search(indexed, "start meters budget", 3, rerank=lambda q, docs: [
        1.0 if f":{last['first']}-{last['last']}" in d.split("\n")[0] else 0.0 for d in docs])
    assert flipped[0]["name"] == last["name"] and "rerank" in flipped[0]

    def crash(q, docs):
        raise RuntimeError("gpu")
    assert [h["name"] for h in search.search(indexed, "start meters budget", 3, rerank=crash)] == \
        [h["name"] for h in plain]
    assert [h["name"] for h in search.search(indexed, "start meters budget", 3, rerank=lambda q, d: [1.0])] == \
        [h["name"] for h in plain]                                                  # wrong length: ignored


def test_deep_search_uses_embeddings_and_reranker_when_the_coder_is_up(repo, tmp_path, embedder):
    fake = FakeClient(embedder=embedder, scores=lambda q, docs: [float("start_blocker" in d) for d in docs])
    coder = make(repo, tmp_path, fake)
    coder.index.refresh()
    fill_vectors(coder.index, embedder)
    out = coder.search_code("which meter stops the start", deep=True)
    assert "start_blocker" in out.splitlines()[0] and fake.embedded == ["which meter stops the start"]
    fake.up = False
    assert "start_blocker" in coder.search_code("start blocker", deep=True)           # falls back quietly


# --- idle pre-computing ------------------------------------------------------------------------------
def pre(coder, quiet=True):
    clock = [1000.0]
    coder.last_activity = 1000.0 - (60 if quiet else 1)
    return precompute.Precomputer(coder, idle_after=30, clock=lambda: clock[0])


def test_precompute_makes_vectors_first_then_one_summary_per_step(repo, tmp_path, embedder):
    fake = FakeClient([{"summary": "Budget limits."}, {"summary": "Some notes."}], embedder=embedder)
    coder = make(repo, tmp_path, fake)
    p = pre(coder)
    steps = []
    for _ in range(10):
        did = p.step()
        if did is None:
            break
        steps.append(did)
    assert steps[0] == "vectors" and steps.count("summary") == 2 and steps[-1] == "summary"
    assert coder.index.vector_coverage() == 1.0
    assert "Budget limits." in coder.repo_map("src/budget")
    assert coder.status().count("2 file summaries") == 1


def test_precompute_waits_for_quiet_and_does_nothing_offline(repo, tmp_path, embedder):
    coder = make(repo, tmp_path, FakeClient([{"summary": "x"}], embedder=embedder))
    assert pre(coder, quiet=False).step() is None
    coder.client.up = False
    assert pre(coder).step() is None
    assert make(repo, tmp_path / "x", None).client is None
    assert precompute.Precomputer(make(repo, tmp_path / "y", None)).step() is None


def test_a_summary_is_dropped_if_the_file_changed_meanwhile(repo, tmp_path):
    coder = make(repo, tmp_path, FakeClient())
    coder.index.refresh()
    key = next(r["path"] for r in coder.index.files() if r["path"].endswith("budget.py"))
    old = coder.index.file_hash(key)
    (repo / "src" / "budget.py").write_text(PY + "\n# changed\n")
    coder.index.refresh()
    assert coder.index.set_summary(key, "describes old code", old) is False
    assert coder.index.set_summary(key, "describes new code", coder.index.file_hash(key)) is True


def test_status_reports_the_coder_link(repo, tmp_path):
    assert "Coder: not set up" in make(repo, tmp_path / "a", None).status()
    assert "Coder: online" in make(repo, tmp_path / "b", FakeClient()).status()
    assert "Coder: offline" in make(repo, tmp_path / "c", FakeClient(online=False)).status()


# --- key fingerprint and refused keys ------------------------------------------------------------
def test_fingerprint_matches_the_one_the_kaggle_side_prints():
    import coder_main
    key = "k" * 43 + "="
    assert CoderClient("https://x.test", key).fingerprint() == coder_main.key_fingerprint(key)
    assert len(coder_main.key_fingerprint(key)) == 8 and key not in coder_main.key_fingerprint(key)
    assert coder_main.key_fingerprint(key) != coder_main.key_fingerprint(key + "x")


def test_a_refused_key_is_not_retried_for_a_minute_and_says_how_to_compare():
    now = [0.0]
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(429, json={"error": "too many wrong keys, try later"})
    c = client_with(handler, clock=lambda: now[0])
    with pytest.raises(CoderError, match="fingerprint " + c.fingerprint()):
        c.chat([])
    for _ in range(5):
        assert c.online() is False
    assert len(calls) == 1                                   # no hammering the proxy with the wrong key
    now[0] += client_mod.REFUSED_MEMORY_SEC + 1
    assert c.online() is False and len(calls) == 2


def test_status_tells_a_refused_key_from_an_offline_coder(repo, tmp_path):
    refused = client_with(lambda r: httpx.Response(401, json={}))
    text = make(repo, tmp_path / "a", refused).status()
    assert "REFUSED the key" in text and refused.fingerprint() in text
    down = client_with(lambda r: (_ for _ in ()).throw(httpx.ConnectError("x")))
    assert "offline (press Start Coder; key fingerprint here" in make(repo, tmp_path / "b", down).status()
    up = client_with(lambda r: httpx.Response(200, json={}))
    assert "online (key fingerprint" in make(repo, tmp_path / "c", up).status()


# --- ranking: code before prose, exact names first (first run, 2026-10-09) -------------------
def test_code_outranks_the_docs_that_describe_it(repo, tmp_path):
    # Same shape as the real src/budget.py: the docstring uses the words of the question.
    (repo / "src" / "budget.py").write_text(
        'def start_blocker(meters, budget):\n'
        '    """The limit that forbids starting now, if any: already at the auto-stop, or too\n'
        '    little left for a session (start-up alone takes a few minutes)."""\n'
        '    return budget.over_stop(meters) or budget.too_little_left(meters, 5)\n')
    (repo / "docs").mkdir()
    (repo / "docs" / "PLAN.md").write_text(
        "The limit that forbids starting now is checked before the GPU work starts; "
        "it refuses when too little time is left for a session.\n" * 3)
    (repo / "README.md").write_text("Which limit forbids starting now: see the budget guard.\n" * 3)
    coder = make(repo, tmp_path, None)
    top = coder.search_code("which limit forbids starting now").splitlines()[0]
    assert "src/budget.py" in top and "start_blocker" in top
    # The prose is still found, and comes first when the question asks for the docs.
    assert "docs/PLAN.md" in coder.search_code("limit forbids starting now")
    asked = coder.search_code("docs about the limit that forbids starting")
    assert "docs/PLAN.md" in asked.splitlines()[0] or "README.md" in asked.splitlines()[0]


def test_a_name_that_matches_every_word_comes_first(repo, tmp_path):
    (repo / "src" / "other.py").write_text(
        "def helper():\n    # start blocker start blocker start blocker\n    return 1\n" * 4)
    coder = make(repo, tmp_path, None)
    assert "start_blocker" in coder.search_code("start blocker").splitlines()[0]


# --- the pre-computing must never keep the Coder (and the GPU) alive ----------------------------------
def test_with_nothing_left_to_do_it_sends_no_request_and_waits_ten_minutes(repo, tmp_path, embedder):
    fake = FakeClient([{"summary": "a"}, {"summary": "b"}, {"summary": "c"}], embedder=embedder)
    coder = make(repo, tmp_path, fake)
    p = pre(coder)
    while p.step():                    # do all the work there is
        pass
    calls = (fake.online_calls, len(fake.embedded), len(fake.chats))
    p.wait = 0
    for _ in range(5):
        assert p.step() is None
    assert p.wait == precompute.IDLE_RECHECK_SEC
    assert (fake.online_calls, len(fake.embedded), len(fake.chats)) == calls     # not one more request


def test_when_the_coder_is_offline_it_waits_five_minutes_between_tries(repo, tmp_path, embedder):
    coder = make(repo, tmp_path, FakeClient(online=False, embedder=embedder))
    p = pre(coder)
    assert p.step() is None and p.wait == precompute.OFFLINE_RECHECK_SEC


def test_the_loop_waits_the_chosen_time_and_returns_to_normal_afterwards(repo, tmp_path, embedder):
    coder = make(repo, tmp_path, FakeClient([{"summary": "a"}] * 5, embedder=embedder))
    p = pre(coder)
    waits = []
    original = p.stopping.wait

    def fake_wait(seconds):
        waits.append(seconds)
        return len(waits) > 3                       # stop after three rounds
    p.stopping.wait = fake_wait
    p._loop()
    assert waits[0] == p.tick and set(waits) <= {p.tick, precompute.IDLE_RECHECK_SEC}


def test_background_calls_carry_the_marker_and_foreground_calls_do_not():
    seen = []

    def handler(request):
        seen.append(request.headers.get("x-coder-background"))
        return httpx.Response(200, json={"message": {"content": "x"}, "embeddings": [[0.1]]})
    c = client_with(handler)
    c.online()
    c.online(background=True)
    c.chat([], background=True)
    c.embed(["a"], background=True)
    c.chat([])
    assert seen == [None, "1", "1", "1", None]


# --- long and complex tasks (found by the first long/complex benchmark, 2026-10-09) -------------------
def test_json_cut_off_by_the_length_limit_is_repaired_not_lost():
    from coder.client import repair_truncated_json
    cut = '{"summary": "Three problems.", "key_points": ["CUDA out of memory", "Connection reset", "KeyError tok'
    value = parse_json(cut)
    assert value["summary"] == "Three problems." and value["key_points"][:2] == ["CUDA out of memory", "Connection reset"]
    assert repair_truncated_json('{"a": [1, 2, {"b": "x') == {"a": [1, 2, {"b": "x"}]}
    assert repair_truncated_json("not json") is None
    assert repair_truncated_json('{"answer": "long text that never ends') == {"answer": "long text that never ends"}
    with pytest.raises(CoderError):
        parse_json("totally not json")


def test_a_cut_off_summary_is_kept_and_marked(repo, tmp_path):
    cut = '{"summary": "Found two problems.", "key_points": ["first problem", "second problem", "third prob'
    fake = FakeClient([cut])
    fake.last_done_reason = "length"
    out = make(repo, tmp_path, fake).summarize("line\n" * 10 + "ERROR boom", "list every problem")
    assert out.startswith("Found two problems.") and "- first problem" in out and "- second problem" in out
    assert "cut at the length limit" in out


def test_summaries_get_a_big_enough_output_budget():
    assert tasks.SUMMARY_TOKENS >= 1000 and tasks.ASK_TOKENS >= 900
    seen = {}

    class Spy(FakeClient):
        def chat(self, messages, schema=None, max_tokens=800, background=False):
            seen["max"] = max_tokens
            return json.dumps({"summary": "s", "key_points": []})
    tasks.summarize(Spy(), "x", "q")
    assert seen["max"] == tasks.SUMMARY_TOKENS


def test_long_or_trace_questions_read_more_of_the_code():
    c = service.Coder
    assert c._chunks_for("where is the budget stop?") == service.ASK_CHUNKS
    assert c._chunks_for("Trace what happens when the button is pressed") == service.ASK_CHUNKS_WIDE
    assert c._chunks_for("walk me through the start-up") == service.ASK_CHUNKS_WIDE
    assert c._chunks_for("word " * 40) == service.ASK_CHUNKS_WIDE


def test_names_the_model_invented_are_flagged_and_the_answer_is_not_cached(repo, tmp_path):
    answer = {"answer": "It calls `start_blocker` and then `kaggle.api.competitions.submissions_create()` "
                        "using `src/budget.py`.", "refs": ["src/budget.py:1-6"], "confidence": "high"}
    fake = FakeClient([answer, answer])
    coder = make(repo, tmp_path, fake)
    out = coder.ask_repo("which meter stops the start?")
    assert "Not found anywhere in the indexed code" in out
    assert "competitions" in out and "submissions_create" in out
    assert "start_blocker" not in out.split("Not found anywhere")[1]          # the real name is not flagged
    assert "answer #" not in out
    coder.ask_repo("which meter stops the start?")
    assert len(fake.chats) == 2                                                # asked again: not cached


def test_real_names_paths_and_commands_are_not_flagged(repo, tmp_path):
    coder = make(repo, tmp_path, None)
    coder.index.refresh()
    text = "Run `python scripts/x.py`, see `src/budget.py`, call `start_blocker()` or `budget.over_stop` or `meters`."
    assert coder._unverified_names(text) == []
    assert coder._unverified_names("uses `totally_invented_helper()` and `Imaginary.thing`") == [
        "totally_invented_helper", "Imaginary", "thing"]


def test_a_wide_question_sends_more_pieces_to_the_model(repo, tmp_path):
    for i in range(12):
        (repo / "src" / f"mod{i}.py").write_text(f"def step_{i}():\n    return 'start button pressed {i}'\n")
    fake = FakeClient([ANSWER])
    coder = make(repo, tmp_path, fake)
    coder.ask_repo("Trace step by step what happens when the start button is pressed")
    sent = "".join(m["content"] for m in fake.chats[0])
    assert sent.count("<file path=") > service.ASK_CHUNKS


# --- experiment C: the repo map in the prompt (docs/CODER_IMPROVEMENTS.md) -------------------------
def test_the_repo_map_is_sent_with_the_question_and_can_be_switched_off(repo, tmp_path, monkeypatch):
    fake = FakeClient([ANSWER, ANSWER])
    coder = make(repo, tmp_path, fake)
    coder.ask_repo("which meter stops the start?")
    system = fake.chats[0][0]["content"]
    assert "<repo_map>" in system and "src/budget.py" in system and "start_blocker" in system
    assert "never name anything absent from this list" in system
    monkeypatch.setenv("CODER_REPO_MAP", "0")
    coder._map = None
    coder.cache.conn.execute("DELETE FROM answers")        # ask the model again, not the cache
    coder.cache.conn.commit()
    coder.ask_repo("which meter stops the start?")
    assert len(fake.chats) == 2 and "<repo_map>" not in fake.chats[1][0]["content"]


def test_the_map_is_identical_between_calls_so_ollama_can_cache_it(repo, tmp_path):
    """Ollama only reuses a cached prompt prefix if it is byte-identical, so the map must not
    change between questions within its cache window."""
    second = {**ANSWER, "answer": "a different answer"}
    fake = FakeClient([ANSWER, second])
    coder = make(repo, tmp_path, fake)
    coder.ask_repo("where is the start blocker")
    coder.ask_repo("what does over_stop return")      # also in this fixture's budget.py
    assert len(fake.chats) == 2
    assert fake.chats[0][0]["content"] == fake.chats[1][0]["content"]
    assert fake.chats[0][1]["content"] != fake.chats[1][1]["content"]   # only the question changed


def test_the_map_prefers_a_written_summary_over_bare_names(repo, tmp_path):
    coder = make(repo, tmp_path, FakeClient())
    coder.index.refresh()
    key = next(r["path"] for r in coder.index.files() if r["path"].endswith("budget.py"))
    assert "start_blocker" in coder.prompt_map()
    coder.index.set_summary(key, "Free-limit meters and the auto-stop.", coder.index.file_hash(key))
    coder._map = None
    line = next(l for l in coder.prompt_map().splitlines() if "budget.py" in l)
    assert line.endswith("Free-limit meters and the auto-stop.") and "L):" in line


def test_a_huge_map_is_shortened_but_still_lists_every_file():
    """150 files with long name lists: the names get cut, every path stays."""
    lines = [f"src/module{i}.py (120L): " + ", ".join(f"function_with_a_long_name_{j}" for j in range(12))
             for i in range(150)]
    out = tasks.shrink_map("\n".join(lines), limit=14_000)
    assert len(out) <= 14_000
    assert out.count("\n") + 1 == 150                     # no file was dropped
    assert "src/module0.py" in out and "src/module149.py" in out
    assert "..." in out and "more files not listed" not in out


def test_an_absurd_map_drops_files_last_and_says_how_many():
    lines = [f"src/a_very_long_path_number_{i}/and_a_file_name_{i}.py (9L): names" for i in range(2000)]
    out = tasks.shrink_map("\n".join(lines), limit=3_000)
    assert len(out) <= 3_000 and "more files not listed" in out
    assert "src/a_very_long_path_number_0" in out


def test_system_text_without_a_map_is_unchanged():
    assert tasks.system_text("") == tasks.SYSTEM
    assert tasks.system_text("   ") == tasks.SYSTEM
    assert tasks.system_text("src/x.py (3L): f").startswith(tasks.SYSTEM)


# --- D: the model may ask for one more round of files --------------------------------------------
NEEDY = {"answer": "", "refs": [], "confidence": "low", "need": ["src/helper.py"]}
AFTER = {"answer": "start_blocker asks helper.over_limit first.",
         "refs": ["src/helper.py:1-2"], "confidence": "high"}


@pytest.fixture
def repo_with_helper(repo):
    (repo / "src" / "helper.py").write_text("def over_limit(m):\n    return m.used >= 5\n")
    return repo


@pytest.fixture
def followup_on(monkeypatch):
    """Experiment D is off by default (it lost on the benchmark), so its tests switch it on."""
    monkeypatch.setenv("CODER_FOLLOWUP", "1")


def test_the_model_can_ask_for_a_file_and_gets_a_second_round(repo_with_helper, tmp_path, followup_on):
    fake = FakeClient([NEEDY, AFTER])
    coder = make(repo_with_helper, tmp_path, fake)
    out = coder.ask_repo("which meter stops the start?")
    assert "helper.over_limit" in out and len(fake.chats) == 2
    first = fake.chats[0][1]["content"]
    assert "in `need`" in first                                # the invitation was there
    second = fake.chats[1][1]["content"]
    assert "def over_limit" in second and "extra files you asked for" in second
    assert "leave `need` empty" in second                       # it may not ask again
    assert "it asked to read these too: src/helper.py" in out
    assert "src/helper.py:1-2" in out                           # a fetched file is a valid ref


def test_the_followup_is_capped_at_one_extra_round(repo_with_helper, tmp_path, followup_on):
    """Even if the model asks again, there is no third call: the cost cannot run away."""
    fake = FakeClient([NEEDY, {**NEEDY, "answer": "still unsure"}, AFTER])
    out = make(repo_with_helper, tmp_path, fake).ask_repo("which meter stops the start?")
    assert len(fake.chats) == 2 and "still unsure" in out


def test_a_followup_can_be_switched_off(repo_with_helper, tmp_path, monkeypatch):
    monkeypatch.setenv("CODER_FOLLOWUP", "0")
    fake = FakeClient([ANSWER])
    coder = make(repo_with_helper, tmp_path, fake)
    coder.ask_repo("which meter stops the start?")
    assert len(fake.chats) == 1
    assert "in `need`" not in fake.chats[0][1]["content"]


@pytest.mark.parametrize("wanted", ["../../outside.py", "/etc/passwd", ".env", "src/nope.py",
                                    "C:/Windows/win.ini"])
def test_a_file_the_model_asks_for_goes_through_the_safety_checks(repo, tmp_path, wanted, followup_on):
    """It may name anything; only files inside the folders, and never secrets, are fetched."""
    fake = FakeClient([{**NEEDY, "need": [wanted]}, ANSWER])
    coder = make(repo, tmp_path, fake)
    out = coder.ask_repo("which meter stops the start?")
    assert "it asked to read these too" not in out
    assert len(fake.chats) == 2                                  # asked again without the file
    assert "TOKEN=abc" not in "".join(m["content"] for m in fake.chats[1])
    assert "in `need`" not in fake.chats[1][1]["content"]


def test_a_file_already_shown_is_not_fetched_again(repo, tmp_path, followup_on):
    fake = FakeClient([{**NEEDY, "need": ["src/budget.py"], "answer": "a partial answer"}])
    coder = make(repo, tmp_path, fake)
    out = coder.ask_repo("which meter stops the start?")
    assert len(fake.chats) == 1 and "a partial answer" in out    # nothing new to show
    assert "it asked to read these too" not in out


def test_too_many_requested_files_are_trimmed(repo, tmp_path, monkeypatch, followup_on):
    for i in range(6):
        (repo / "src" / f"m{i}.py").write_text(f"def f{i}():\n    return {i}\n")
    wanted = [f"src/m{i}.py" for i in range(6)]
    fake = FakeClient([{**NEEDY, "need": wanted}, AFTER])
    coder = make(repo, tmp_path, fake)
    out = coder.ask_repo("which meter stops the start?")
    assert out.count("src/m") <= tasks.MAX_NEED + 1
    sent = fake.chats[1][1]["content"]
    assert sum(f"src/m{i}.py" in sent for i in range(6)) <= tasks.MAX_NEED


def test_a_huge_requested_file_is_cut_not_sent_whole(repo, tmp_path, followup_on):
    (repo / "src" / "big.py").write_text("def f():\n    return 1\n" + "# filler\n" * 20_000)
    fake = FakeClient([{**NEEDY, "need": ["src/big.py"]}, AFTER])
    coder = make(repo, tmp_path, fake)
    coder.ask_repo("which meter stops the start?")
    sent = fake.chats[1][1]["content"]
    assert "file continues" in sent and len(sent) < service.FOLLOWUP_TOTAL_CHARS + 20_000


def test_the_cache_goes_stale_when_a_fetched_file_changes(repo_with_helper, tmp_path, followup_on):
    """The follow-up file is part of the answer, so editing it must drop the cached answer."""
    fake = FakeClient([NEEDY, AFTER, NEEDY, {**AFTER, "answer": "now different"}])
    coder = make(repo_with_helper, tmp_path, fake)
    coder.ask_repo("which meter stops the start?")
    assert "(cached" in coder.ask_repo("which meter stops the start?")
    (repo_with_helper / "src" / "helper.py").write_text("def over_limit(m):\n    return False\n")
    assert "now different" in coder.ask_repo("which meter stops the start?")


# --- A: house style for drafts, and the refs rule ------------------------------------------------
def test_the_style_rules_are_sent_with_a_draft_and_can_be_switched_off(repo, tmp_path, monkeypatch):
    fake = FakeClient([GOOD, GOOD])
    coder = make(repo, tmp_path, fake)
    coder.draft_code("add a function extra")
    sent = fake.chats[0][1]["content"]
    assert "A comment says WHY" in sent and "Args:/Returns:" in sent
    assert "def minutes_until_stop" in sent              # the example, as there was no context file
    monkeypatch.setenv("CODER_STYLE", "0")
    coder.draft_code("add a function extra", fresh=True)
    assert "A comment says WHY" not in fake.chats[1][1]["content"]


def test_the_style_example_is_left_out_when_real_files_are_given(repo, tmp_path):
    fake = FakeClient([GOOD])
    make(repo, tmp_path, fake).draft_code("add extra", ["src/budget.py"])
    sent = fake.chats[0][1]["content"]
    assert "A comment says WHY" in sent and "def minutes_until_stop" not in sent
    assert "def start_blocker" in sent                   # it copies the real file instead


def test_the_system_prompt_demands_a_ref_it_was_really_shown():
    assert "actually SHOWN" in tasks.SYSTEM
    assert "repo map is only proof that the file exists" in tasks.SYSTEM


# --- B: the draft writes and runs its own asserts ------------------------------------------------
WITH_TEST = {**GOOD, "test": "from extra import extra\nassert extra() == 1\n"}
WITH_BAD_TEST = {**GOOD, "test": "from extra import extra\nassert extra() == 99\n"}


def test_a_draft_is_asked_for_its_own_test_and_it_is_run(repo, tmp_path):
    fake = FakeClient([WITH_TEST])
    out = make(repo, tmp_path, fake).draft_code("add a function extra")
    assert "Also return `test`" in fake.chats[0][1]["content"]
    assert "Self-test: the model's own asserts passed" in out and "Checks: passed" in out


def test_a_failing_self_test_is_sent_back_to_be_fixed(repo, tmp_path):
    fake = FakeClient([WITH_BAD_TEST, WITH_TEST])
    out = make(repo, tmp_path, fake).draft_code("add a function extra")
    assert len(fake.chats) == 2 and "Checks: passed" in out
    assert "own test failed" in fake.chats[1][1]["content"]


def test_the_self_test_can_be_switched_off(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("CODER_SELFTEST", "0")
    fake = FakeClient([GOOD])
    out = make(repo, tmp_path, fake).draft_code("add a function extra")
    assert "Also return `test`" not in fake.chats[0][1]["content"]
    assert "Self-test:" not in out


def test_a_draft_without_a_test_still_passes(repo, tmp_path):
    out = make(repo, tmp_path, FakeClient([GOOD])).draft_code("add a function extra")
    assert "Checks: passed" in out and "Self-test:" not in out


@pytest.mark.parametrize("hostile", [
    "import os\nos.system('echo hi')\n",
    "open('stolen.txt', 'w').write('x')\n",
    "exec('print(1)')\n",
    "import subprocess\n",
    "__import__('socket')\n",
])
def test_a_self_test_that_touches_the_system_is_never_run(repo, tmp_path, hostile):
    """The test comes from a model: anything but pure computation must be refused, not executed."""
    fake = FakeClient([{**GOOD, "test": hostile}])
    out = make(repo, tmp_path, fake).draft_code("add a function extra")
    assert "self-test not run" in out
    assert "Checks: passed" in out              # a refused test is not a failed draft
    assert not (repo / "stolen.txt").exists() and not (tmp_path / "stolen.txt").exists()


def test_a_self_test_is_refused_when_the_draft_itself_is_not_safe_to_import(repo, tmp_path):
    draft = {"files": [{"path": "src/extra.py",
                        "content": "import socket\n\n\ndef extra():\n    return 1\n"}],
             "notes": "", "test": "from extra import extra\nassert extra() == 1\n"}
    out = make(repo, tmp_path, FakeClient([draft])).draft_code("add extra")
    assert "self-test not run" in out and "socket" in out


def test_an_endless_self_test_is_stopped(repo, tmp_path, monkeypatch):
    monkeypatch.setattr(selfcheck, "SELFTEST_TIMEOUT_SEC", 2)
    fake = FakeClient([{**GOOD, "test": "while True:\n    pass\n"}])
    out = make(repo, tmp_path, fake).draft_code("add a function extra")
    assert "self-test could not be run" in out and "Checks: passed" in out


def test_unsafe_code_names_what_it_refused():
    assert selfcheck.unsafe_code("x = 1\n") is None
    assert selfcheck.unsafe_code("import re\nx = re.escape('a')\n") is None
    assert "syntax error" in selfcheck.unsafe_code("def f(:\n")
    assert "subprocess" in selfcheck.unsafe_code("import subprocess\n")
    assert "open()" in selfcheck.unsafe_code("open('a')\n")


def test_run_draft_test_needs_something_to_run():
    assert selfcheck.run_draft_test({}, "assert True")[0] is None
    assert selfcheck.run_draft_test({"a.py": "x = 1\n"}, "")[0] is None
    assert selfcheck.run_draft_test({"a.md": "text"}, "assert True")[0] is None
    assert selfcheck.run_draft_test({"a.py": "x = 1\n"}, "assert True\n" * 9000)[0] is None


# --- E: a bad answer is remembered -------------------------------------------------------------
def test_rating_bad_remembers_the_question_and_warns_the_next_time(repo, tmp_path):
    fake = FakeClient([ANSWER, {**ANSWER, "answer": "the second answer"}])
    coder = make(repo, tmp_path, fake)
    coder.ask_repo("which meter stops the start?")
    assert "Remembered" in coder.rate(1, "bad", "it is over_stop, not start_blocker")
    out = coder.ask_repo("which meter stops the start now?")
    sent = fake.chats[1][1]["content"]
    assert "marked WRONG" in sent and "which meter stops the start?" in sent
    assert "over_stop, not start_blocker" in sent
    assert "the second answer" in out


def test_a_good_rating_remembers_nothing(repo, tmp_path):
    fake = FakeClient([ANSWER, ANSWER])
    coder = make(repo, tmp_path, fake)
    coder.ask_repo("which meter stops the start?")
    assert "Remembered" not in coder.rate(1, "good")
    coder.cache.conn.execute("DELETE FROM answers")
    coder.cache.conn.commit()
    coder.ask_repo("which meter stops the start?")
    assert "marked WRONG" not in fake.chats[1][1]["content"]


def test_an_unrelated_question_is_not_warned(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("CODER_FOLLOWUP", "0")       # keep this about notes, one call per question
    fake = FakeClient([ANSWER, ANSWER])
    coder = make(repo, tmp_path, fake)
    coder.ask_repo("which meter stops the start?")
    coder.rate(1, "bad", "wrong")
    coder.ask_repo("what do the notes in the markdown file say?")
    assert "marked WRONG" not in fake.chats[1][1]["content"]


def test_notes_can_be_switched_off(repo, tmp_path, monkeypatch):
    fake = FakeClient([ANSWER, ANSWER])
    coder = make(repo, tmp_path, fake)
    coder.ask_repo("which meter stops the start?")
    coder.rate(1, "bad", "wrong")
    monkeypatch.setenv("CODER_NOTES", "0")
    coder.ask_repo("which meter stops the start really?")
    assert "marked WRONG" not in fake.chats[1][1]["content"]


def test_notes_are_capped_and_newest_first(repo, tmp_path):
    coder = make(repo, tmp_path, FakeClient([ANSWER] * 6))
    for i in range(5):
        coder.ask_repo(f"which meter stops the start variant {i}?")
        coder.rate(i + 1, "bad", f"correction {i}")
    notes = coder.cache.notes_for("ask_repo", "which meter stops the start?")
    assert len(notes) == 3 and "correction 4" in notes[0]["correction"]


def test_a_note_is_only_about_its_own_task(tmp_path):
    from coder.cache import Cache
    cache = Cache(tmp_path / "c.db")
    aid = cache.put("ask_repo", "where is the budget meter", "an answer", [])
    cache.rate(aid, "bad")
    cache.add_note(aid, "wrong file")
    assert cache.notes_for("ask_repo", "where is the budget meter")
    assert cache.notes_for("draft_code", "where is the budget meter") == []
    assert cache.add_note(999) is False


# --- the agentic loop: investigate ---------------------------------------------------------------
PLAN = {"steps": ["where is the start blocker decided", "what do the notes say about it"]}
STEP1 = {"answer": "start_blocker returns the first used-up meter.",
         "refs": ["src/budget.py:1-6"], "confidence": "high"}
STEP2 = {"answer": "the notes only describe it.", "refs": ["src/notes.md:1-2"], "confidence": "medium"}
FINAL = {"answer": "The start is blocked by start_blocker in src/budget.py.",
         "refs": ["src/budget.py:1-6"], "confidence": "high"}


def test_investigate_plans_answers_each_step_then_writes_one_answer(repo, tmp_path):
    fake = FakeClient([PLAN, STEP1, STEP2, FINAL])
    coder = make(repo, tmp_path, fake)
    out = coder.investigate("trace how the start is blocked from the button to the meter")
    assert len(fake.chats) == 4                         # plan + 2 steps + write-up
    assert "The start is blocked by start_blocker" in out
    assert "Looked at it in 2 steps:" in out
    assert "where is the start blocker decided" in out  # the plan is shown, so the work is checkable
    assert "src/budget.py:1-6" in out and "answer #1" in out
    plan_prompt = fake.chats[0][1]["content"]
    assert "INDEPENDENT sub-questions" in plan_prompt
    writeup = fake.chats[3][1]["content"]
    assert "What was found:" in writeup and "start_blocker returns" in writeup


def test_each_step_gets_its_own_search(repo, tmp_path):
    """The whole point: a step searches on its own, so it sees code the one-shot search misses."""
    fake = FakeClient([PLAN, STEP1, STEP2, FINAL])
    coder = make(repo, tmp_path, fake)
    searched = []
    original = coder._deep_search
    coder._deep_search = lambda q, n: (searched.append(q), original(q, n))[1]
    coder.investigate("trace the whole thing")
    assert searched == PLAN["steps"]


def test_investigate_is_capped_so_the_gpu_cost_cannot_run_away(repo, tmp_path):
    many = {"steps": [f"where is the start blocker, question {i}" for i in range(20)]}
    fake = FakeClient([many] + [STEP1] * 20 + [FINAL])
    coder = make(repo, tmp_path, fake)
    out = coder.investigate("a huge question", max_steps=2)
    assert len(fake.chats) == 4                          # plan + 2 steps + write-up, never 20
    assert "Looked at it in 2 steps:" in out


def test_investigate_caps_at_the_module_limit_even_if_asked_for_more(repo, tmp_path):
    many = {"steps": [f"where is the start blocker, question {i}" for i in range(20)]}
    fake = FakeClient([many] + [STEP1] * 20 + [FINAL])
    coder = make(repo, tmp_path, fake)
    coder.investigate("a huge question", max_steps=99)
    assert len(fake.chats) == tasks.MAX_STEPS + 2


def test_a_step_that_finds_nothing_is_reported_not_invented(repo, tmp_path):
    plan = {"steps": ["where is the quantum flux capacitor calibrated"]}
    fake = FakeClient([plan, FINAL])
    coder = make(repo, tmp_path, fake)
    coder._deep_search = lambda q, n: []
    out = coder.investigate("trace the flux capacitor")
    assert "nothing found" in out and len(fake.chats) == 2     # plan + write-up, no step call
    assert "no matching code was found" in fake.chats[1][1]["content"]


def test_investigate_drops_refs_to_files_it_never_saw(repo, tmp_path):
    fake = FakeClient([PLAN, STEP1, STEP2, {**FINAL, "refs": ["src/budget.py:1-6", "src/made_up.py:9"]}])
    out = make(repo, tmp_path, fake).investigate("trace it")
    assert "src/budget.py:1-6" in out and "src/made_up.py" not in out


def test_investigate_caches_and_the_cache_goes_stale(repo, tmp_path):
    fake = FakeClient([PLAN, STEP1, STEP2, FINAL,
                       PLAN, STEP1, STEP2, {**FINAL, "answer": "a different answer"}])
    coder = make(repo, tmp_path, fake)
    coder.investigate("trace it")
    assert "(cached" in coder.investigate("trace it") and len(fake.chats) == 4
    (repo / "src" / "budget.py").write_text(PY + "\n# edited\n")
    assert "a different answer" in coder.investigate("trace it")


def test_investigate_does_not_cache_a_low_confidence_answer(repo, tmp_path):
    fake = FakeClient([PLAN, STEP1, STEP2, {**FINAL, "confidence": "low"}])
    out = make(repo, tmp_path, fake).investigate("trace it")
    assert "not cached" in out and "answer #" not in out


def test_investigate_offline_and_unset(repo, tmp_path):
    offline = make(repo, tmp_path / "a", FakeClient(online=False)).investigate("trace it")
    assert "offline" in offline.lower() and "Closest code instead" in offline
    assert "not set" in make(repo, tmp_path / "b", None).investigate("trace it")
    assert "Ask a question" in make(repo, tmp_path / "c", FakeClient([PLAN])).investigate("  ")


def test_investigate_flags_names_it_invented(repo, tmp_path):
    invented = {**FINAL, "answer": "It is done by `totally_made_up_function`."}
    fake = FakeClient([PLAN, STEP1, STEP2, invented])
    out = make(repo, tmp_path, fake).investigate("trace it")
    assert "totally_made_up_function" in out and "may have invented them" in out
    assert "not cached" in out


def test_a_plan_the_model_returns_empty_falls_back_to_the_question(repo, tmp_path):
    fake = FakeClient([{"steps": []}, STEP1, FINAL])
    coder = make(repo, tmp_path, fake)
    out = coder.investigate("where is the start blocker")
    assert "Looked at it in 1 steps:" in out and "where is the start blocker" in out


# --- D's real trigger: an answer that cites a file it was never shown ----------------------------
BLUFF = {"answer": "The start is blocked, see the helper.", "refs": ["src/helper.py:1-2"],
         "confidence": "high"}


def test_citing_a_file_it_was_not_shown_fetches_it_and_asks_again(repo_with_helper, tmp_path, followup_on):
    """Measured: the model answers cross-file questions at high confidence from the repo map and
    cites files it never read. The citation is the evidence that it needed the file."""
    fake = FakeClient([BLUFF, AFTER])
    coder = make(repo_with_helper, tmp_path, fake)
    out = coder.ask_repo("which meter stops the start?")
    assert len(fake.chats) == 2
    assert "def over_limit" in fake.chats[1][1]["content"]     # the cited file was really fetched
    assert "it asked to read these too: src/helper.py" in out
    assert "helper.over_limit" in out


def test_an_invented_citation_keeps_the_first_answer(repo, tmp_path, followup_on):
    """With no repo map to check against, the model sometimes cites paths that do not exist. They
    cannot be fetched, so the answer it already gave stands (with the bad ref stripped)."""
    fake = FakeClient([{**BLUFF, "refs": ["src/does_not_exist.py:1"]}])
    coder = make(repo, tmp_path, fake)
    out = coder.ask_repo("which meter stops the start?")
    assert len(fake.chats) == 1                                # nothing to fetch, no second call
    assert "The start is blocked" in out and "does_not_exist" not in out
    assert "Refs: none given" in out


def test_a_ref_to_a_shown_file_does_not_trigger_a_second_round(repo, tmp_path, followup_on):
    fake = FakeClient([ANSWER])
    coder = make(repo, tmp_path, fake)
    coder.ask_repo("which meter stops the start?")
    assert len(fake.chats) == 1          # src/budget.py was shown; src/invented.py is not fetchable


def test_the_bluff_trigger_is_off_with_the_followup_switch(repo_with_helper, tmp_path, monkeypatch):
    monkeypatch.setenv("CODER_FOLLOWUP", "0")
    fake = FakeClient([BLUFF])
    coder = make(repo_with_helper, tmp_path, fake)
    coder.ask_repo("which meter stops the start?")
    assert len(fake.chats) == 1


def test_cited_but_unseen_only_returns_readable_files_inside_the_project(repo_with_helper, tmp_path):
    coder = make(repo_with_helper, tmp_path, FakeClient())
    hits = [{"path": "src/budget.py"}]
    refs = ["src/budget.py:1-6", "src/helper.py:2", "../../outside.py:1", ".env:1",
            "src/nope.py:4", "src/helper.py:9"]
    assert coder._cited_but_unseen(refs, hits) == ["src/helper.py"]


def test_the_followup_is_off_by_default(repo_with_helper, tmp_path):
    """It lost on the benchmark (traces 27/30 -> 23/30 for 35% more time), so a plain install must
    not pay for it: the model's `need` is ignored unless CODER_FOLLOWUP=1."""
    fake = FakeClient([{**NEEDY, "answer": "answered without the extra file"}])
    coder = make(repo_with_helper, tmp_path, fake)
    out = coder.ask_repo("which meter stops the start?")
    assert len(fake.chats) == 1 and "it asked to read these too" not in out
    assert "in `need`" not in fake.chats[0][1]["content"]

def test_an_optional_schema_field_is_never_filled_so_the_asked_for_ones_are_required():
    """Measured 2026-10-09: Ollama's structured output fills exactly the fields in `required`.
    With `test` (and `need`) only in `properties`, the model returned them NEVER, however firmly
    the prompt asked, and both experiments looked inert. Keep them required."""
    assert "test" in tasks.DRAFT_SCHEMA_WITH_TEST["required"]
    assert "need" in tasks.ASK_SCHEMA_WITH_NEED["required"]
    # and the plain schemas stay as they were, so a normal draft/answer is not forced to invent one
    assert "test" not in tasks.DRAFT_SCHEMA["required"]
    assert "need" not in tasks.ASK_SCHEMA["required"]


def test_the_test_field_is_only_demanded_when_the_self_test_is_on(repo, tmp_path, monkeypatch):
    fake = FakeClient([WITH_TEST])
    make(repo, tmp_path, fake).draft_code("add a function extra")
    monkeypatch.setenv("CODER_SELFTEST", "0")
    fake2 = FakeClient([GOOD])
    make(repo, tmp_path / "b", fake2).draft_code("add a function extra")
    # the fake records messages, not schemas, so check the prompt that goes with each schema
    assert "Also return `test`" in fake.chats[0][1]["content"]
    assert "Also return `test`" not in fake2.chats[0][1]["content"]

def test_the_note_threshold_catches_rephrasings_without_false_warnings(tmp_path):
    """Swept against the benchmark's own questions on 2026-10-12: 0.34 warns 4/4 realistic
    rephrasings and 0 wrong questions, while 0.25 and below start confusing "spoken yes or no"
    with "spoken due time for a reminder". Do not lower it without re-running that sweep."""
    from coder.cache import Cache
    cache = Cache(tmp_path / "notes.db")
    stored = "How does Jarvis decide a session has been idle too long?"
    aid = cache.put("ask_repo", stored, "a wrong answer", [])
    cache.rate(aid, "bad")
    cache.add_note(aid, "it is idle_reached in src/timer.py")

    assert cache.notes_for("ask_repo", "How does Jarvis work out the session has been idle too long?")
    assert cache.notes_for("ask_repo", "When does Jarvis decide a session is idle?")
    for unrelated in ("Which function strips emoji from the model's replies?",
                      "Where is a spoken due time for a reminder turned into a date?",
                      "Which code stores paired phones and hashes their tokens?"):
        assert not cache.notes_for("ask_repo", unrelated), unrelated
