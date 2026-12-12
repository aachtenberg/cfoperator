"""The LLM PR reviewer (CFOP-236, CFOP-400), without GitHub, Ollama or an API.

What is worth guarding here is not the prompt wording but the behaviour that
costs something when it drifts: which files reach the model, that nothing
forces Ollama to reload, and that a PR ends up with one review comment."""
import email.message
import io
import re
import json

import pytest
import yaml

import scripts.local_llm_review as review
from repo_paths import REPO_ROOT


def _file(name, patch="@@ -1 +1 @@\n-a\n+b", status="modified"):
    return {"filename": name, "status": status, "additions": 1, "deletions": 1, "patch": patch}


def test_noise_and_unreviewable_files_are_left_out_with_a_reason():
    files = [
        _file("agent.py"),
        _file("package-lock.json"),
        _file("ui/vendor/marked.min.js"),
        _file("k3s/base/plane/sealed-secrets/plane-app-secrets.yml"),
        _file("logo.png", patch=None),
        _file("gone.py", status="removed"),
    ]
    included, skipped = review.select_files(files, budget=10_000)
    assert [f["filename"] for f in included] == ["agent.py"]
    reasons = dict(skipped)
    assert reasons["package-lock.json"] == "generated or vendored"
    assert reasons["ui/vendor/marked.min.js"] == "generated or vendored"
    assert reasons["k3s/base/plane/sealed-secrets/plane-app-secrets.yml"] == "generated or vendored"
    assert reasons["logo.png"] == "no text diff"
    assert reasons["gone.py"] == "deleted"


def test_the_budget_skips_a_file_that_does_not_fit_but_keeps_later_small_ones():
    files = [_file("a.py", "x" * 60), _file("huge.py", "x" * 100), _file("b.py", "x" * 30)]
    # Measured with line numbers added (7 chars per one-line patch here).
    included, skipped = review.select_files(files, budget=67 + 37)
    assert [f["filename"] for f in included] == ["a.py", "b.py"]
    assert skipped == [("huge.py", "over the size budget")]


def test_the_budget_counts_what_the_model_sees_not_the_raw_patch():
    """number_patch adds a column per line; a budget on the raw patch lets the
    prompt run past it."""
    patch = "\n".join(f"+line {i}" for i in range(50))
    assert len(review.number_patch(patch)) > len(patch)
    included, skipped = review.select_files([_file("m.py", patch)], budget=len(patch))
    assert included == [] and skipped == [("m.py", "over the size budget")]


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_the_ollama_request_never_sets_num_ctx_or_keep_alive(monkeypatch):
    """A num_ctx that differs from the loaded runner's makes Ollama reload the
    model (CFOP-168); keep_alive would override how long other callers' model
    stays. The reviewer sends neither."""
    sent = {}

    def fake_urlopen(req, timeout):
        sent.update(json.loads(req.data))
        return _Resp(json.dumps({"message": {"content": '{"findings": []}'}}).encode())

    monkeypatch.setattr(review.urllib.request, "urlopen", fake_urlopen)
    answer, _ = review.ask_ollama("http://ollama:11434/", "qwen3-coder:30b", "sys", "diff",
                                  review.FINDINGS_SCHEMA)
    assert answer == {"findings": []}
    assert sent["model"] == "qwen3-coder:30b" and sent["stream"] is False
    assert sent["format"] == review.FINDINGS_SCHEMA
    assert "num_ctx" not in sent.get("options", {})
    assert "keep_alive" not in sent


PATCH = """@@ -10,3 +10,6 @@ def f():
 a = 1
-b = 2
+# a comment
+b = 3
+c = compute(b)
 d = 4"""


def test_lines_are_numbered_as_the_new_file_and_removed_lines_have_none():
    numbered = review.number_patch(PATCH).splitlines()
    assert numbered[1].split() == ["10", "a", "=", "1"]
    assert numbered[2].strip() == "-b = 2"
    assert numbered[3].split()[0] == "11" and numbered[5].split()[0] == "13"
    assert numbered[6].split()[0] == "14"
    assert review.added_lines(PATCH) == {11: "# a comment", 12: "b = 3", 13: "c = compute(b)"}


def _finding(evidence, path="m.py", line=1):
    return {"path": path, "line": line, "severity": "high", "problem": "p", "evidence": evidence}


def test_grounding_keeps_only_findings_anchored_on_added_code():
    files = [{"filename": "m.py", "patch": PATCH}]
    kept = review.ground([
        _finding("c = compute(b)", line=99),   # real, line miscounted
        _finding("b = 2"),                      # a removed line
        _finding("# a comment"),                # a comment
        _finding("x = nowhere"),                # invented
        _finding("c = compute(b)", path="other.py"),  # wrong file
    ], files)
    assert kept == [_finding("c = compute(b)", line=13)]


@pytest.mark.parametrize("line, is_comment", [
    ("# note", True), ("// note", True), ("/* note", True), (" * note", True), (" */", True),
    ("-- note", True), ("*ptr = value;", False), ("x = a * b", False),
    ("#include <stdio.h>", False), ("#[derive(Debug)]", False), ("#!/bin/sh", True),
])
def test_a_docblock_star_is_a_comment_but_a_dereference_is_code(line, is_comment):
    assert bool(review.COMMENT_LINE.match(line)) is is_comment


def test_the_ollama_url_never_reaches_the_public_log(monkeypatch, capsys):
    for k, v in {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "PR_NUMBER": "1",
                 "OLLAMA_URL": "http://10.1.2.3:11434", "REVIEW_DRY_RUN": "1"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(review, "github", lambda *a, **k: {"head": {"sha": "abcdef0"}})
    monkeypatch.setattr(review, "paged", lambda *a: [])
    review.main()
    assert "10.1.2.3" not in capsys.readouterr().out


def test_short_evidence_must_be_the_whole_line():
    """ "return" would otherwise match every return in the diff and pin the
    finding to whichever is nearest the model's guessed line."""
    patch = "@@ -1,0 +1,3 @@\n+def f():\n+    return compute(x)\n+    return"
    files = [{"filename": "m.py", "patch": patch}]
    assert review.ground([_finding("return", line=2)], files) == [_finding("return", line=3)]
    assert review.ground([_finding("compute", line=1)], files) == []
    assert review.ground([_finding("return compute(x)", line=9)], files) == [
        _finding("return compute(x)", line=2)]


def test_model_text_cannot_mention_link_or_inject_html():
    out = review.defang("ping @aachtenberg, see [here](https://evil.example) ![x](y) <img src=x> "
                        "or www.evil.example")
    assert "@aachtenberg" not in out
    assert "](" not in out and "![" not in out and "https://" not in out
    assert "www.evil" not in out
    assert "#12" not in review.defang("see #12")
    assert "<img" not in out
    body = review.render([{"path": "m.py", "line": 1, "severity": "high", "problem": "cc @someone"}],
                         {"proposed": 1, "grounded": 1, "kept": 1}, "m", "abcdef0", [1], [], 1.0)
    assert "@someone" not in body


def test_every_claim_is_verified_in_one_call_and_only_confirmed_ones_are_kept(monkeypatch):
    """One verify call per review, not one per claim: the review shares
    cfoperator's model, and every call is time cfoperator's requests queue."""
    files = [{"filename": "m.py", "patch": PATCH}]
    calls = []

    def fake_ask(system, user, schema):
        calls.append(schema)
        if schema is review.FINDINGS_SCHEMA:
            return {"findings": [_finding("b = 3", line=12), _finding("c = compute(b)", line=13)]}, {}
        return {"verdicts": [{"id": 0, "real": False, "reason": "fine"},
                             {"id": 1, "real": True, "reason": "bug"}]}, {}

    kept, counts = review.review(fake_ask, "diff", files, log=lambda *_: None)
    assert calls == [review.FINDINGS_SCHEMA, review.VERDICTS_SCHEMA]
    assert [f["line"] for f in kept] == [13]
    assert counts["proposed"] == 2 and counts["grounded"] == 2 and counts["kept"] == 1


@pytest.mark.parametrize("broken", ["propose", "verify"])
def test_an_unreadable_model_answer_fails_the_review_instead_of_passing_it(monkeypatch, broken):
    """A truncated or schema-ignoring answer parses to None. Read as "no
    findings" it would post a clean review, or silently drop every grounded
    claim at the verify step."""
    files = [{"filename": "m.py", "patch": PATCH}]

    def fake_ask(system, user, schema):
        if schema is review.FINDINGS_SCHEMA:
            return (None, {}) if broken == "propose" else (
                {"findings": [_finding("c = compute(b)", line=13)]}, {})
        return None, {}

    with pytest.raises(review.UnreadableAnswer, match=broken):
        review.review(fake_ask, "diff", files, log=lambda *_: None)


def test_a_file_name_cannot_break_out_of_its_code_span():
    out = review.code("a`@team [x](y).py")
    assert out.count("`") == 2 and "@team" not in out and "](" not in out
    body = review.render([], {"proposed": 0, "grounded": 0, "kept": 0}, "m", "abcdef0", [],
                         [("evil`@team.lock", "generated or vendored")], 0.0)
    assert "@team" not in body


def test_ollama_url_is_required_not_defaulted(monkeypatch):
    """The script is public; the homelab's address belongs in a repo variable."""
    assert not hasattr(review, "DEFAULT_OLLAMA_URL")
    for k, v in {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "PR_NUMBER": "1",
                 "OLLAMA_URL": ""}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit, match="OLLAMA_URL is required"):
        review.main()


def test_no_grounded_claim_means_no_verify_call(monkeypatch):
    calls = []
    ask = lambda *a: calls.append(a[-1]) or ({"findings": []}, {})
    kept, counts = review.review(ask, "diff", [{"filename": "m.py", "patch": PATCH}],
                                 log=lambda *_: None)
    assert kept == [] and calls == [review.FINDINGS_SCHEMA]


def test_a_later_push_edits_the_existing_review_instead_of_adding_one(monkeypatch):
    calls = []

    def fake_github(method, path, token, body=None, accept=None):
        calls.append((method, path))
        return {"html_url": "https://example/c"}

    monkeypatch.setattr(review, "github", fake_github)
    monkeypatch.setattr(review, "paged", lambda path, token: [
        {"id": 1, "body": "an unrelated comment", "user": {"login": "someone"}},
        {"id": 7, "body": review.MARKER + "\nold review", "user": {"login": "github-actions[bot]"}},
    ])
    action, _ = review.upsert_comment("o/r", "5", "t", review.MARKER + "\nnew")
    assert action == "updated"
    assert calls == [("PATCH", "/repos/o/r/issues/comments/7")]


def test_a_pasted_marker_does_not_get_someone_elses_comment_overwritten(monkeypatch):
    calls = []
    monkeypatch.setattr(review, "github",
                        lambda method, path, token, body=None, accept=None:
                        calls.append((method, path)) or {"html_url": "u"})
    monkeypatch.setattr(review, "paged", lambda path, token: [
        {"id": 3, "body": "my notes " + review.MARKER, "user": {"login": "someone"}},
    ])
    action, _ = review.upsert_comment("o/r", "5", "t", "body")
    assert action == "created"
    assert calls == [("POST", "/repos/o/r/issues/5/comments")]


def test_the_first_review_creates_the_comment(monkeypatch):
    calls = []
    monkeypatch.setattr(review, "github",
                        lambda method, path, token, body=None, accept=None:
                        calls.append((method, path)) or {"html_url": "u"})
    monkeypatch.setattr(review, "paged", lambda path, token: [{"id": 1, "body": "hi"}])
    action, _ = review.upsert_comment("o/r", "5", "t", "body")
    assert action == "created"
    assert calls == [("POST", "/repos/o/r/issues/5/comments")]


@pytest.mark.parametrize("value, expected", [("", "gemma4:26b"), ("qwen3-coder:30b", "qwen3-coder:30b")])
def test_an_unset_repo_variable_falls_back_to_the_default(monkeypatch, value, expected):
    """Actions passes an unset vars.X as an empty string, not a missing key."""
    monkeypatch.setenv("REVIEW_MODEL", value)
    assert review.env("REVIEW_MODEL", review.DEFAULT_MODEL) == expected


def _unreadable(*a):
    return None, {}


def _connection_reset(*a):
    raise ConnectionResetError("Ollama restarted mid-generation")


def _truncated_body(*a):
    raise json.JSONDecodeError("Expecting value", "", 0)


@pytest.mark.parametrize("fail", [_unreadable, _connection_reset, _truncated_body],
                         ids=lambda f: f.__name__.strip("_"))
def test_a_failed_review_replaces_the_old_one_and_fails_the_job(monkeypatch, fail):
    """Otherwise the previous push's review stays up looking current."""
    posted = []
    for k, v in {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "PR_NUMBER": "1",
                 "OLLAMA_URL": "http://ollama", "REVIEW_DRY_RUN": ""}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(review, "github", lambda *a, **k: {"head": {"sha": "abcdef0123"}, "number": 1,
                                                           "title": "t", "body": ""})
    monkeypatch.setattr(review, "paged", lambda *a: [{"filename": "m.py", "status": "modified",
                                                      "additions": 1, "deletions": 0, "patch": PATCH}])
    monkeypatch.setattr(review, "ask_ollama", fail)
    monkeypatch.setattr(review, "upsert_comment",
                        lambda repo, n, token, body, marker=None: posted.append(body) or ("updated", "u"))
    with pytest.raises(SystemExit, match="review failed"):
        review.main()
    assert len(posted) == 1 and "No review for abcdef0" in posted[0] and review.MARKER in posted[0]


def test_verdict_ids_given_as_strings_still_count(monkeypatch):
    files = [{"filename": "m.py", "patch": PATCH}]
    def ask(system, user, schema):
        if schema is review.FINDINGS_SCHEMA:
            return {"findings": [_finding("c = compute(b)", line=13)]}, {}
        return {"verdicts": [{"id": "0", "real": True, "reason": "bug"}]}, {}
    kept, _ = review.review(ask, "diff", files, log=lambda *_: None)
    assert [f["line"] for f in kept] == [13]


def test_an_off_schema_severity_is_clamped():
    body = review.render([{"path": "m.py", "line": 1, "severity": "<b>CRITICAL</b>", "problem": "p"}],
                         {"proposed": 1, "grounded": 1, "kept": 1}, "m", "abcdef0", [1], [], 1.0)
    assert "CRITICAL" not in body and "[low]" in body


# --- the OpenAI-compatible backend (CFOP-400) ---------------------------------


def test_the_openai_request_is_a_strict_json_schema_completion_with_a_bearer(monkeypatch):
    sent = {}

    def fake_urlopen(req, timeout):
        sent["url"] = req.full_url
        sent["headers"] = dict(req.header_items())
        sent["unredirected"] = dict(req.unredirected_hdrs)
        sent["body"] = json.loads(req.data)
        return _Resp(json.dumps({"choices": [{"message": {"content": '{"findings": []}'}}],
                                 "usage": {"prompt_tokens": 10, "completion_tokens": 3}}).encode())

    monkeypatch.setattr(review.urllib.request, "urlopen", fake_urlopen)
    answer, usage = review.ask_openai("https://api.example/openai/v1/", "k3y", "beam", "high",
                                      "sys", "diff", review.FINDINGS_SCHEMA)
    assert answer == {"findings": []}
    assert sent["url"] == "https://api.example/openai/v1/chat/completions"
    assert sent["headers"]["Authorization"] == "Bearer k3y"
    # Unredirected, or urllib would forward the key to a redirect's host.
    assert sent["unredirected"] == {"Authorization": "Bearer k3y"}
    body = sent["body"]
    assert body["model"] == "beam" and body["reasoning_effort"] == "high"
    fmt = body["response_format"]
    assert fmt["type"] == "json_schema" and fmt["json_schema"]["strict"] is True
    # Strict mode refuses an object that does not close itself.
    schema = fmt["json_schema"]["schema"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["findings"]["items"]["additionalProperties"] is False
    assert usage["prompt_tokens"] == 10 and usage["generated_tokens"] == 3


def test_no_reasoning_effort_means_none_is_sent(monkeypatch):
    """An empty repo variable must leave the model's own default in place,
    not send reasoning_effort="" and get a 400."""
    sent = {}
    monkeypatch.setattr(review.urllib.request, "urlopen", lambda req, timeout: sent.update(
        json.loads(req.data)) or _Resp(b'{"choices": [{"message": {"content": "{}"}}]}'))
    review.ask_openai("https://api.example/v1", "k", "m", "", "s", "u", review.FINDINGS_SCHEMA)
    assert "reasoning_effort" not in sent


def test_strict_leaves_the_ollama_schema_alone():
    """Ollama gets the schema as written; only the openai copy is closed."""
    assert "additionalProperties" not in review.FINDINGS_SCHEMA
    review.strict(review.FINDINGS_SCHEMA)
    assert "additionalProperties" not in review.FINDINGS_SCHEMA


@pytest.mark.parametrize("content, expected", [
    ('{"findings": []}', {"findings": []}),
    ('```json\n{"findings": []}\n```', {"findings": []}),
    ("", None), ("not json", None), ("[1, 2]", None), ('{"a": 1} trailing', None),
])
def test_a_fenced_or_bare_json_object_is_read_and_anything_else_is_not(content, expected):
    assert review.parse_answer(content) == expected


def test_a_null_content_is_an_unreadable_answer_not_a_crash(monkeypatch):
    """A refusal comes back with content: null."""
    monkeypatch.setattr(review.urllib.request, "urlopen", lambda req, timeout: _Resp(
        b'{"choices": [{"message": {"content": null, "refusal": "no"}}]}'))
    answer, _ = review.ask_openai("https://api.example/v1", "k", "m", "", "s", "u", review.FINDINGS_SCHEMA)
    assert answer is None


def _openai_env(monkeypatch, **extra):
    for k, v in {"GITHUB_TOKEN": "t", "GITHUB_REPOSITORY": "o/r", "PR_NUMBER": "1",
                 "REVIEW_BACKEND": "openai", "REVIEW_NAME": "Beam",
                 "REVIEW_API_URL": "https://api.reflection.ai/openai/v1",
                 "REVIEW_API_KEY": "sk-super-secret-value", "REVIEW_MODEL": "Beam-1.0",
                 "REVIEW_DRY_RUN": "1", **extra}.items():
        monkeypatch.setenv(k, v)


def test_the_api_key_never_reaches_the_public_log(monkeypatch, capsys):
    _openai_env(monkeypatch)
    monkeypatch.setattr(review, "github", lambda *a, **k: {"head": {"sha": "abcdef0"}, "number": 1,
                                                           "title": "t", "body": ""})
    monkeypatch.setattr(review, "paged", lambda *a: [{"filename": "m.py", "status": "modified",
                                                      "additions": 1, "deletions": 0, "patch": PATCH}])
    monkeypatch.setattr(review, "ask_openai", lambda *a: ({"findings": []}, {}))
    review.main()
    out = capsys.readouterr().out
    assert "sk-super-secret" not in out
    assert "### Beam review" in out and "<!-- beam-review -->" in out
    assert "Beam-1.0 at api.reflection.ai" in out


@pytest.mark.parametrize("missing", ["REVIEW_API_URL", "REVIEW_API_KEY", "REVIEW_MODEL"])
def test_the_openai_backend_requires_url_key_and_model(monkeypatch, missing):
    _openai_env(monkeypatch, **{missing: ""})
    with pytest.raises(SystemExit, match="REVIEW_API_URL, REVIEW_API_KEY and REVIEW_MODEL"):
        review.main()


def test_an_unknown_backend_is_refused(monkeypatch):
    _openai_env(monkeypatch, REVIEW_BACKEND="anthropic")
    with pytest.raises(SystemExit, match="REVIEW_BACKEND"):
        review.main()


def test_two_reviewers_under_one_bot_login_keep_separate_comments(monkeypatch):
    """Both post as github-actions[bot]; the marker, derived from the name, is
    what stops Beam's run editing the local review's comment."""
    beam = review.reviewer("Beam", "at api.example")
    assert beam.marker != review.MARKER
    assert review.reviewer("Local LLM", "x").marker == review.MARKER == "<!-- local-llm-review -->"
    calls = []
    monkeypatch.setattr(review, "github",
                        lambda method, path, token, body=None, accept=None:
                        calls.append((method, path)) or {"html_url": "u"})
    monkeypatch.setattr(review, "paged", lambda path, token: [
        {"id": 7, "body": review.MARKER + "\nlocal review", "user": {"login": "github-actions[bot]"}},
    ])
    action, _ = review.upsert_comment("o/r", "5", "t", "body", marker=beam.marker)
    assert action == "created"
    assert calls == [("POST", "/repos/o/r/issues/5/comments")]


def test_four_model_calls_and_their_retry_pauses_fit_inside_the_hosted_job_timeout():
    """Killed mid-call, the job leaves no comment at all. The budget is two
    calls per backend, primary then fallback, at their timeout plus the most
    each can spend paused on 429s (the Claude review on #344 caught the
    count going from two to four with the fallback)."""
    wf = REPO_ROOT / ".github" / "workflows" / "llm-review.yml"
    text = wf.read_text()
    minutes = int(re.search(r"timeout-minutes:\s*(\d+)", text).group(1))
    backends = 2 if "REVIEW_FALLBACK_MODEL" in text else 1
    worst = 2 * backends * (review.MODEL_TIMEOUT_SECONDS + review.RETRY_PAUSE_BUDGET_SECONDS)
    assert worst < minutes * 60 - 120, "no room left to post the comment"
    assert review.RETRY_PAUSE_BUDGET_SECONDS >= sum(review.RETRY_DELAYS_SECONDS)


def test_the_llm_review_workflow_is_the_fenced_shape_with_its_keys_from_secrets():
    """The runner is hosted, so the fence is not about the homelab here; it is
    about the key. Under plain pull_request the PR's own copy of this script
    would run with REFLECTION_API_KEY and a write token, so a same-repo PR
    could swap the reviewer out. pull_request_target runs the base branch's
    script, and the rest of the fence (same-repo only, base checkout, no
    credential kept, comment-only token) is the same shape the Ollama job
    passes, judged by the same function."""
    from test_workflows import fence_violations
    wf = REPO_ROOT / ".github" / "workflows" / "llm-review.yml"
    text = wf.read_text()
    assert "REVIEW_API_KEY: ${{ secrets.REFLECTION_API_KEY }}" in text
    assert "REVIEW_BACKEND: openai" in text
    doc = yaml.safe_load(text)
    job = doc["jobs"]["llm-review"]
    assert job["runs-on"] == "ubuntu-latest"
    assert fence_violations(doc, job) == []
    # The fallback's key too, and never a literal.
    assert "REVIEW_FALLBACK_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}" in text
    assert "REVIEW_FALLBACK_API_URL: https://openrouter.ai/api/v1" in text
    assert "REVIEW_NAME: LLM" in text, "a review Haiku served must not be titled Beam"


# --- scopes and rate limits (CFOP-403) -----------------------------------------


def test_review_runs_with_the_scope_it_is_given():
    seen = []

    def ask(system, user, schema):
        seen.append(system)
        return {"findings": []}, {}

    review.review(ask, "diff", [{"filename": "m.py", "patch": PATCH}], log=lambda *_: None,
                  prompts=review.SCOPES["thorough"])
    assert seen == [review.THOROUGH_PROPOSE_PROMPT]
    review.review(ask, "diff", [{"filename": "m.py", "patch": PATCH}], log=lambda *_: None)
    assert seen[-1] == review.PROPOSE_PROMPT


def test_the_thorough_verifier_is_not_told_its_claims_are_defects():
    """Its claims include low-severity risks; a "Claimed defects" heading
    would nudge it to reject those."""
    seen = []

    def ask(system, user, schema):
        seen.append(user)
        if schema is review.FINDINGS_SCHEMA:
            return {"findings": [_finding("c = compute(b)", line=13)]}, {}
        return {"verdicts": [{"id": 0, "real": True, "reason": "r"}]}, {}

    review.review(ask, "diff", [{"filename": "m.py", "patch": PATCH}], log=lambda *_: None,
                  prompts=review.SCOPES["thorough"])
    assert "\n\nClaims:\n" in seen[1] and "Claimed defects" not in seen[1]


def test_both_scopes_still_demand_grounding_evidence_and_forbid_the_same_noise():
    """The thorough tier widens what may be raised, not how it is anchored:
    ground still needs an added code line, and the exclusions a weak model
    needed stay (missing tests, "should be verified", comments)."""
    for propose, verify, heading in review.SCOPES.values():
        assert heading.endswith(":")
        assert "evidence" in propose and 'added\n("+") line' in propose
        assert "should be verified" in propose and "missing tests" in propose
        assert "real=true" in verify and "real=false" in verify
    assert "concrete risks" in review.THOROUGH_PROPOSE_PROMPT
    assert "concrete risks" not in review.PROPOSE_PROMPT


def test_an_unknown_scope_is_refused(monkeypatch):
    _openai_env(monkeypatch, REVIEW_SCOPE="everything")
    with pytest.raises(SystemExit, match="REVIEW_SCOPE"):
        review.main()


class _Http429(review.urllib.error.HTTPError):
    def __init__(self, headers, body=b'{"error": {"message": "slow down"}}'):
        super().__init__("https://api.example/v1/chat/completions", 429, "Too Many Requests",
                         email.message.Message(), io.BytesIO(body))
        for k, v in headers.items():
            self.headers[k] = v


def _request():
    return review.urllib.request.Request("https://api.example/v1/chat/completions", data=b"{}")


def test_a_short_429_is_retried_with_a_growing_pause(monkeypatch):
    attempts, slept = [], []

    def urlopen(req, timeout):
        attempts.append(1)
        if len(attempts) < 3:
            raise _Http429({"Retry-After": "2"})
        return _Resp(b'{"ok": true}')

    monkeypatch.setattr(review.urllib.request, "urlopen", urlopen)
    assert review._open_with_retry(_request(), sleep=slept.append) == {"ok": True}
    assert len(attempts) == 3 and slept == [5, 15]


def test_a_429_the_job_cannot_wait_out_fails_at_once_with_the_apis_words(monkeypatch):
    """A daily allowance comes back with Retry-After of many hours and
    x-should-retry: false. Sleeping on it would only hit the job timeout
    and leave no comment; the PR should say what happened instead."""
    slept = []
    body = b'{"error": {"message": "daily output token allowance used; renews at 00:00 UTC"}}'
    monkeypatch.setattr(review.urllib.request, "urlopen", lambda req, timeout: (_ for _ in ()).throw(
        _Http429({"Retry-After": "80573", "x-should-retry": "false"}, body)))
    with pytest.raises(review.RateLimited, match="renews at 00:00 UTC"):
        review._open_with_retry(_request(), sleep=slept.append)
    assert slept == []
    err = review.RateLimited("daily output token allowance used; renews at 00:00 UTC")
    text = review.render_failure(err, "m", "abcdef0")
    assert "rate limited by the API" in text and "renews at 00:00 UTC" in text


def test_the_api_message_cannot_break_the_italic_span(monkeypatch):
    """Inside _..._ a newline ends the span and an underscore closes it."""
    body = b'{"error": {"message": "daily_allowance_exhausted\\nsee\\n  billing"}}'
    monkeypatch.setattr(review.urllib.request, "urlopen", lambda req, timeout: (_ for _ in ()).throw(
        _Http429({"x-should-retry": "false"}, body)))
    with pytest.raises(review.RateLimited) as info:
        review._open_with_retry(_request(), sleep=lambda s: None)
    assert str(info.value) == "daily_allowance_exhausted see billing"
    line = [l for l in review.render_failure(info.value, "m", "abcdef0").splitlines() if "No review" in l][0]
    assert line.startswith("_") and line.endswith("_") and "\\_" in line and "\n" not in line


def test_a_retried_429_response_is_closed(monkeypatch):
    closed = []

    class Closing(_Http429):
        def close(self):
            closed.append(1)

    attempts = []

    def urlopen(req, timeout):
        attempts.append(1)
        if len(attempts) == 1:
            raise Closing({})
        return _Resp(b'{"ok": true}')

    monkeypatch.setattr(review.urllib.request, "urlopen", urlopen)
    review._open_with_retry(_request(), sleep=lambda s: None)
    assert closed == [1]


def test_retries_are_bounded(monkeypatch):
    monkeypatch.setattr(review.urllib.request, "urlopen", lambda req, timeout: (_ for _ in ()).throw(
        _Http429({})))
    with pytest.raises(review.RateLimited):
        review._open_with_retry(_request(), sleep=lambda s: None)


class _EmptyResp:
    def read(self):
        return b'{"html_url": "https://example/c"}'

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_a_reset_github_connection_is_retried_with_a_short_backoff(monkeypatch):
    """HOMELAB-85: the review was done and the job died posting it, URLError
    errno 104. A few short tries should land the comment instead."""
    attempts, slept = [], []

    def urlopen(req, timeout):
        attempts.append(req.get_method())
        if len(attempts) < 3:
            raise review.urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))
        return _EmptyResp()

    monkeypatch.setattr(review.urllib.request, "urlopen", urlopen)
    out = review.github("GET", "/repos/o/r/issues/1/comments", "t", sleep=slept.append)
    assert out["html_url"] == "https://example/c"
    assert attempts == ["GET", "GET", "GET"]
    assert slept == list(review.GITHUB_RETRY_DELAYS_SECONDS[:2])


def test_a_dropped_post_is_not_retried_inside_github(monkeypatch):
    """A reset after GitHub stored the comment must not POST a second copy.
    github() leaves that to the caller, which looks first."""
    attempts, slept = [], []

    def urlopen(req, timeout):
        attempts.append(1)
        raise review.urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))

    monkeypatch.setattr(review.urllib.request, "urlopen", urlopen)
    with pytest.raises(review.urllib.error.URLError):
        review.github("POST", "/repos/o/r/issues/1/comments", "t", {"body": "x"}, sleep=slept.append)
    assert attempts == [1] and slept == []


def test_a_dropped_post_is_not_repeated_when_the_comment_landed(monkeypatch):
    posts = []

    def fake_github(method, path, token, body=None, accept=None):
        if method == "POST":
            posts.append(path)
            raise review.urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))
        raise AssertionError(method)

    def fake_paged(path, token):
        if posts:
            return [{"id": 9, "body": review.MARKER + "\nlanded",
                     "html_url": "https://example/landed",
                     "user": {"login": "github-actions[bot]"}}]
        return []

    monkeypatch.setattr(review, "github", fake_github)
    monkeypatch.setattr(review, "paged", fake_paged)
    action, url = review.upsert_comment("o/r", "5", "t", review.MARKER + "\nnew", sleep=lambda s: None)
    assert posts == ["/repos/o/r/issues/5/comments"]
    assert action == "created" and url == "https://example/landed"


def test_a_dropped_post_is_retried_when_the_comment_never_landed(monkeypatch):
    posts = []

    def fake_github(method, path, token, body=None, accept=None):
        if method != "POST":
            raise AssertionError(method)
        posts.append(1)
        if len(posts) == 1:
            raise review.urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))
        return {"html_url": "https://example/ok"}

    monkeypatch.setattr(review, "github", fake_github)
    monkeypatch.setattr(review, "paged", lambda *a: [])
    action, url = review.upsert_comment("o/r", "5", "t", "body", sleep=lambda s: None)
    assert len(posts) == 2
    assert action == "created" and url == "https://example/ok"


def test_a_github_connection_reset_is_not_retried_forever(monkeypatch):
    attempts, slept = [], []

    def urlopen(req, timeout):
        attempts.append(1)
        raise review.urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))

    monkeypatch.setattr(review.urllib.request, "urlopen", urlopen)
    with pytest.raises(review.urllib.error.URLError):
        review.github("GET", "/repos/o/r", "t", sleep=slept.append)
    assert len(attempts) == len(review.GITHUB_RETRY_DELAYS_SECONDS) + 1
    assert slept == list(review.GITHUB_RETRY_DELAYS_SECONDS)


def test_a_github_timeout_is_not_retried(monkeypatch):
    """Retrying a hung call would spend the minute the job keeps for posting."""
    attempts = []

    def urlopen(req, timeout):
        attempts.append(1)
        raise review.urllib.error.URLError(TimeoutError("timed out"))

    monkeypatch.setattr(review.urllib.request, "urlopen", urlopen)
    with pytest.raises(review.urllib.error.URLError):
        review.github("GET", "/repos/o/r", "t", sleep=lambda s: None)
    assert attempts == [1]


def test_a_github_http_error_is_not_retried(monkeypatch):
    attempts = []

    def urlopen(req, timeout):
        attempts.append(1)
        raise review.urllib.error.HTTPError("u", 422, "no", email.message.Message(), io.BytesIO(b""))

    monkeypatch.setattr(review.urllib.request, "urlopen", urlopen)
    with pytest.raises(review.urllib.error.HTTPError):
        review.github("POST", "/repos/o/r/issues/1/comments", "t", {"body": "x"}, sleep=lambda s: None)
    assert attempts == [1]


def test_a_non_429_http_error_is_not_retried(monkeypatch):
    attempts = []

    def urlopen(req, timeout):
        attempts.append(1)
        raise review.urllib.error.HTTPError("u", 500, "boom", email.message.Message(), io.BytesIO(b""))

    monkeypatch.setattr(review.urllib.request, "urlopen", urlopen)
    with pytest.raises(review.urllib.error.HTTPError):
        review._open_with_retry(_request(), sleep=lambda s: None)
    assert len(attempts) == 1
    err = review.urllib.error.HTTPError("u", 500, "boom", email.message.Message(), io.BytesIO(b""))
    assert "HTTP 500 from the API" in review.render_failure(err, "m", "abcdef0")


# --- the fallback backend (CFOP-404) -------------------------------------------


def _pr_env(monkeypatch, **extra):
    _openai_env(monkeypatch, REVIEW_NAME="LLM", **extra)
    monkeypatch.setattr(review, "github", lambda *a, **k: {"head": {"sha": "abcdef0123"}, "number": 1,
                                                           "title": "t", "body": ""})
    monkeypatch.setattr(review, "paged", lambda *a: [{"filename": "m.py", "status": "modified",
                                                      "additions": 1, "deletions": 0, "patch": PATCH}])


def _fallback_env(monkeypatch):
    for k, v in {"REVIEW_FALLBACK_API_URL": "https://openrouter.ai/api/v1",
                 "REVIEW_FALLBACK_API_KEY": "or-key", "REVIEW_FALLBACK_MODEL": "anthropic/claude-haiku-5.5"}.items():
        monkeypatch.setenv(k, v)


def test_the_fallback_reviews_when_the_primary_is_rate_limited_and_the_footer_says_so(monkeypatch, capsys):
    _pr_env(monkeypatch)
    _fallback_env(monkeypatch)
    calls = []

    def ask_openai(url, key, model, effort, system, user, schema):
        calls.append(model)
        if model == "Beam-1.0":
            raise review.RateLimited("daily output token allowance used; renews at 00:00 UTC")
        if schema is review.FINDINGS_SCHEMA:
            return {"findings": [_finding("c = compute(b)", line=13)]}, {}
        return {"verdicts": [{"id": 0, "real": True, "reason": "bug"}]}, {}

    monkeypatch.setattr(review, "ask_openai", ask_openai)
    review.main()  # no SystemExit: a review was posted
    out = capsys.readouterr().out
    assert calls == ["Beam-1.0", "anthropic/claude-haiku-5.5", "anthropic/claude-haiku-5.5"]
    assert "could not review (rate limited by the API (daily" in out, "the log says why the primary failed"
    comment = out[out.index("<!-- llm-review -->"):]
    assert "### LLM review" in comment
    assert "`m.py`:13" in comment
    assert "anthropic/claude-haiku-5.5 at openrouter.ai, standing in for Beam-1.0 (rate limited by the API)" in comment
    assert "renews at" not in comment, "the footer carries the short reason, not the API's paragraph"
    assert "No review" not in comment


def test_the_fallback_is_not_consulted_when_the_primary_answers(monkeypatch, capsys):
    _pr_env(monkeypatch)
    _fallback_env(monkeypatch)
    calls = []
    monkeypatch.setattr(review, "ask_openai", lambda url, key, model, *a: calls.append(model) or ({"findings": []}, {}))
    review.main()
    assert calls == ["Beam-1.0"]
    assert "standing in" not in capsys.readouterr().out


def test_both_failing_posts_one_comment_naming_both_and_fails_the_job(monkeypatch, capsys):
    _pr_env(monkeypatch, REVIEW_DRY_RUN="")
    _fallback_env(monkeypatch)
    posted = []

    def ask_openai(url, key, model, effort, system, user, schema):
        if model == "Beam-1.0":
            raise review.RateLimited("allowance used")
        raise review.urllib.error.HTTPError("u", 502, "bad gateway", email.message.Message(), io.BytesIO(b""))

    monkeypatch.setattr(review, "ask_openai", ask_openai)
    monkeypatch.setattr(review, "upsert_comment",
                        lambda repo, n, token, body, marker=None: posted.append(body) or ("created", "u"))
    with pytest.raises(SystemExit, match="review failed"):
        review.main()
    assert len(posted) == 1
    body = posted[0]
    assert "No review for abcdef0" in body
    assert "`Beam-1.0` rate limited by the API (allowance used)" in body
    assert "fallback `anthropic/claude-haiku-5.5` HTTP 502 from the API" in body


def test_without_a_fallback_a_primary_failure_is_reported_as_before(monkeypatch):
    _pr_env(monkeypatch, REVIEW_DRY_RUN="")
    posted = []
    monkeypatch.setattr(review, "ask_openai", lambda *a: (_ for _ in ()).throw(review.RateLimited("used")))
    monkeypatch.setattr(review, "upsert_comment",
                        lambda repo, n, token, body, marker=None: posted.append(body) or ("created", "u"))
    with pytest.raises(SystemExit, match="review failed"):
        review.main()
    assert "rate limited by the API (used)" in posted[0] and "fallback" not in posted[0]


@pytest.mark.parametrize("missing", ["REVIEW_FALLBACK_API_URL", "REVIEW_FALLBACK_API_KEY", "REVIEW_FALLBACK_MODEL"])
def test_a_half_configured_fallback_is_refused_up_front(monkeypatch, missing):
    """It would fail exactly when it is needed, after the primary already had."""
    _pr_env(monkeypatch)
    _fallback_env(monkeypatch)
    monkeypatch.setenv(missing, "")
    with pytest.raises(SystemExit, match="go together"):
        review.main()


def test_no_fallback_env_means_no_fallback(monkeypatch):
    for k in ("REVIEW_FALLBACK_API_URL", "REVIEW_FALLBACK_API_KEY", "REVIEW_FALLBACK_MODEL"):
        monkeypatch.delenv(k, raising=False)
    assert review.fallback_from_env() is None
