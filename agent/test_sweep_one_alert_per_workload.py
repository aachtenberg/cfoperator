"""One sweep posts one alert about one workload (CFOP-890).

On 2026-12-27 three sweep phases each noticed postgrest being OOMKilled. The
verifier kept all three, each in its own words, and the sweep posted three
alerts within 150 ms. Triage sent each on, and three investigations into one
pod ran back to back. The night's three sweeps did that eight times over.

Nothing keyed on prose could have joined them, so the join is on the workload
each finding names, read from the cluster snapshot. These tests hold the rule
to what makes it safe: the name comes from the snapshot and not from the
model, a finding naming two workloads is left alone, the merge happens after
verification and after dismissals, and what the merged findings said still
reaches the investigation.

The texts are the ones that sweep stored, clipped.
"""
from http.server import ThreadingHTTPServer
import json
import threading
from types import SimpleNamespace

import pytest

from agent.agent import CFOperator, Forwarded
from event_runtime.server import make_handler

POSTGREST_A = ("The postgrest pod postgrest-5678fc88b9-x6r29 in the data namespace is being "
               "OOMKilled repeatedly. It has restarted 11 times in about 4h42m.")
POSTGREST_B = ("The postgrest pod in the data namespace (postgrest-5678fc88b9-x6r29) is "
               "repeatedly OOMKilled. Its memory limit is 256Mi.")
POSTGREST_C = ("The data/postgrest Deployment (pod postgrest-5678fc88b9-x6r29) is in a "
               "repeating OOMKilled restart loop.")
# Names postgrest and hq-ingest: about either, or about what they share.
TWO_NAMED = ("The data/postgrest container was OOMKilled once. The hq-ingest CronJob pod "
             "(data/hq-ingest-29972127-6l7f9) had a container exit at the same second.")
NO_WORKLOAD = "The root filesystem on ubuntu-llm-01 is at 91%."


class _Cluster:
    """kubectl for a cluster holding exactly ``kinds``."""

    KINDS = {
        'pods': ['postgrest-5678fc88b9-x6r29', 'hq-ingest-29972127-6l7f9', 'tempo-0',
                 'promtail-dwp5q', 'cfoperator-7c9d5b6f44-abcde', 'cfoperator-mcp-6d5f4c8b97-fghij'],
        'deployments': ['postgrest', 'cfoperator', 'cfoperator-mcp'],
        'daemonsets': ['promtail'],
        'statefulsets': ['tempo', 'prometheus'],
        'cronjobs': ['hq-ingest'],
        'jobs': ['hq-ingest-29972127'],
        'services': ['postgrest', 'tempo'],
        'ingresses': [],
    }

    def __init__(self, forbidden=(), **overrides):
        self.kinds = {**self.KINDS, **overrides}
        self.forbidden = set(forbidden)

    def get_nodes(self):
        return {'success': True, 'nodes': [{'name': 'ubuntu-llm-01', 'ready': 'True'}]}

    def _run_kubectl(self, args, timeout=30):
        kind = args[1]
        if kind in self.forbidden:
            return {'success': False, 'stdout': '', 'stderr': f'Error from server (Forbidden): {kind}'}
        return {'success': True, 'stderr': '',
                'stdout': ''.join(f'{kind}/{name}\n' for name in self.kinds[kind])}


def _keeps_everything(**kwargs):
    """A verifier that confirms the finding it was handed, word for word."""
    draft = json.loads(kwargs['messages'][0]['content'].split('Draft finding JSON:\n', 1)[1]
                       .split('\n\nAlready resolved', 1)[0])
    return {'response': json.dumps([{'severity': draft['severity'], 'finding': draft['finding'],
                                     'evidence': 'fresh'}]),
            'tool_calls': 1}


def _operator(cluster=None, chat=_keeps_everything, dismissed=()):
    op = CFOperator.__new__(CFOperator)
    op.config = {'chat': {'max_tool_iterations': 6}, 'ooda': {'noise': {'enabled': False}}}
    op.kb = SimpleNamespace(
        get_setting=lambda name, default='': '',
        _kb=SimpleNamespace(get_dismissed_finding_keys=lambda days=30: set(dismissed)))
    op._resolve_provider = lambda *_a, **_kw: ('ollama', 'http://localhost:11434', 'test-model')
    op._get_infra_summary = lambda: 'Cluster namespaces: apps, monitoring, data'
    op._chat_with_tools_with_fallback = chat
    if cluster is not None:
        op.tools = SimpleNamespace(k8s_tools=cluster)
    return op


def _finding(text, severity='warning'):
    return {'severity': severity, 'finding': text, 'evidence': 'draft evidence'}


def _named(text, cluster=None):
    op = _operator(cluster or _Cluster())
    return op._workloads_named(text, op._ground_truth_snapshot())


# --- what a finding names ---------------------------------------------------

def test_the_snapshot_keeps_controllers_apart_from_everything_else():
    snapshot = _operator(_Cluster())._ground_truth_snapshot()
    assert snapshot['controllers'] == {
        'deployments': {'postgrest', 'cfoperator', 'cfoperator-mcp'},
        'daemonsets': {'promtail'},
        'statefulsets': {'tempo', 'prometheus'},
        'cronjobs': {'hq-ingest'},
    }
    # The flat set the suppressor reads is as it was.
    assert 'postgrest-5678fc88b9-x6r29' in snapshot['workloads']


def test_a_controller_is_named_by_its_own_name_or_by_one_of_its_pods():
    assert _named('The postgrest pod in the data namespace keeps getting OOMKilled.') == {'postgrest'}
    assert _named('Pod postgrest-5678fc88b9-x6r29 was OOMKilled.') == {'postgrest'}
    assert _named('The image is `postgrest/postgrest:latest`.') == {'postgrest'}
    assert _named('hq-ingest-29972127-6l7f9 exited 1') == {'hq-ingest'}
    assert _named('Job hq-ingest-29972127 hit its backoff limit') == {'hq-ingest'}
    assert _named('tempo-0 fails its blocklist poll') == {'tempo'}
    assert _named('promtail-dwp5q restarted with exit code 255') == {'promtail'}


def test_a_pod_that_has_since_been_replaced_still_names_its_owner():
    """The sweep phase saw the old pod; the snapshot is taken later."""
    assert _named('Pod postgrest-7d9c6b5f48-zzzzz is in CrashLoopBackOff') == {'postgrest'}


def test_a_deployment_is_not_a_pod_of_a_shorter_named_one():
    assert _named('cfoperator-mcp returned 502') == {'cfoperator-mcp'}
    assert _named('pod cfoperator-mcp-6d5f4c8b97-fghij is not ready') == {'cfoperator-mcp'}
    # promtail-agent ends like a DaemonSet pod and here it is a Deployment.
    cluster = _Cluster(deployments=['promtail-agent'])
    assert _named('promtail-agent is not ready', cluster) == {'promtail-agent'}


def test_a_name_shaped_like_a_pod_names_nothing_the_cluster_does_not_list():
    assert _named('Pod ghost-5678fc88b9-x6r29 was OOMKilled.') == set()
    assert _named('the homelab-root application is Degraded') == set()
    assert _named(NO_WORKLOAD) == set()


def test_a_word_the_sweep_uses_as_scaffolding_is_not_a_workload():
    """`prometheus` is a StatefulSet here, and "Prometheus shows 5 restarts"
    is in half the findings about something else."""
    assert _named('Prometheus shows postgrest restarted 5 times') == {'postgrest'}
    assert _named('prometheus-0 is not ready') == {'prometheus'}


def test_a_name_in_two_namespaces_identifies_neither():
    cluster = _Cluster(deployments=['postgrest', 'postgrest', 'cfoperator'])
    assert _named('The postgrest pod keeps getting OOMKilled.', cluster) == set()
    assert _named('cfoperator is not ready', cluster) == {'cfoperator'}


# --- the tag ----------------------------------------------------------------

def test_three_phrasings_of_one_problem_get_one_tag():
    out = _operator(_Cluster())._verify_findings(
        [_finding(POSTGREST_A), _finding(POSTGREST_B), _finding(POSTGREST_C)])
    assert [f.get('workload') for f in out] == ['postgrest'] * 3


def test_a_finding_that_names_two_workloads_is_not_tagged():
    out = _operator(_Cluster())._verify_findings([_finding(TWO_NAMED), _finding(NO_WORKLOAD)])
    assert len(out) == 2
    assert all('workload' not in f for f in out)


def test_no_tag_when_a_controller_kind_could_not_be_listed():
    """With cronjobs unread, TWO_NAMED would look as if it named postgrest alone."""
    out = _operator(_Cluster(forbidden=('cronjobs',)))._verify_findings(
        [_finding(TWO_NAMED), _finding(POSTGREST_A)])
    assert len(out) == 2
    assert all('workload' not in f for f in out)


def test_an_unreadable_kind_that_is_not_a_controller_costs_nothing():
    out = _operator(_Cluster(forbidden=('ingresses',)))._verify_findings([_finding(POSTGREST_A)])
    assert out[0]['workload'] == 'postgrest'


def test_the_tag_never_comes_from_the_finding_itself():
    op = _operator(_Cluster())
    planted = [{'severity': 'warning', 'finding': NO_WORKLOAD, 'workload': 'postgrest'}]
    op._tag_workloads(planted, op._ground_truth_snapshot())
    assert 'workload' not in planted[0]
    planted = [{'severity': 'warning', 'finding': POSTGREST_A, 'workload': 'tempo'}]
    op._tag_workloads(planted, None)
    assert 'workload' not in planted[0], 'no snapshot, so nothing vouches for the name'


def test_a_disproved_finding_does_not_take_its_neighbour_with_it():
    """Why the tag is applied after the verdicts: merged before them, the
    finding the verifier threw out would have been the alert."""
    def chat(**kwargs):
        if 'restart loop' in kwargs['messages'][0]['content']:
            return {'response': '[]', 'tool_calls': 2}
        return _keeps_everything(**kwargs)

    out = _operator(_Cluster(), chat=chat)._verify_findings(
        [_finding(POSTGREST_C, 'critical'), _finding(POSTGREST_A)])
    assert [f['finding'] for f in out] == [POSTGREST_A]
    assert out[0]['workload'] == 'postgrest'


def test_a_tagging_fault_costs_the_merge_and_not_the_verification():
    op = _operator(_Cluster())
    op._workloads_named = lambda *a, **kw: 1 / 0
    out = op._verify_findings([_finding(POSTGREST_A), _finding(POSTGREST_B)])
    assert [f['finding'] for f in out] == [POSTGREST_A, POSTGREST_B]


# --- the alerts -------------------------------------------------------------

class _Runtime:
    def __init__(self):
        self.alerts = []

    def handle_alert(self, alert):
        self.alerts.append(alert)
        return {"alert_id": alert.alert_id, "status": "completed"}


@pytest.fixture
def runtime(monkeypatch):
    """The runtime's own /alert handler on a free port, as in test_event_runtime_forward."""
    monkeypatch.setenv("CFOP_RUNTIME_TOKEN", "shared-runtime-token")
    rt = _Runtime()
    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(rt))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("CFOP_EVENT_RUNTIME_URL", f"http://127.0.0.1:{server.server_address[1]}")
    try:
        yield rt
    finally:
        server.shutdown()
        server.server_close()


def _swept(op, findings):
    """Verify, then post: the two steps of the sweep this change touches."""
    return op._post_findings_to_event_runtime(op._verify_findings(findings))


def test_one_sweep_posts_one_alert_about_one_workload(runtime):
    op = _operator(_Cluster())
    sent = _swept(op, [_finding(POSTGREST_A), _finding(NO_WORKLOAD),
                       _finding(POSTGREST_B), _finding(POSTGREST_C)])

    assert sent == Forwarded(sent=2, delivered=2)
    assert [a.summary for a in runtime.alerts] == [POSTGREST_A, NO_WORKLOAD]
    merged = runtime.alerts[0]
    assert merged.details['workload'] == 'postgrest'
    assert merged.details['also_reported'] == [POSTGREST_B, POSTGREST_C]
    assert 'also_reported' not in runtime.alerts[1].details


def test_what_the_merged_findings_said_reaches_the_investigation(runtime):
    """The prompt frames 500 characters of details. Behind a long remediation
    and evidence, the second observation would never be read."""
    from agent.prompt_injection import frame_alert_details

    op = _operator(_Cluster())
    findings = [_finding(POSTGREST_A), _finding(POSTGREST_B)]
    for f in findings:
        f['workload'] = 'postgrest'
        f['remediation'] = 'Raise the memory limit. ' * 40
        f['evidence'] = 'max_over_time(container_memory_working_set_bytes) ' * 40
    op._post_findings_to_event_runtime(findings)

    alert = runtime.alerts[0]
    assert next(iter(alert.details)) == 'also_reported'
    framed = frame_alert_details({'summary': alert.summary, 'details': alert.details})
    assert POSTGREST_B[:120] in framed


def test_the_most_severe_finding_is_the_alert(runtime):
    op = _operator(_Cluster())
    _swept(op, [_finding(POSTGREST_A, 'info'), _finding(POSTGREST_B, 'critical'),
                _finding(POSTGREST_C, 'warning')])

    assert len(runtime.alerts) == 1
    assert runtime.alerts[0].summary == POSTGREST_B
    assert runtime.alerts[0].severity.value == 'critical'
    assert runtime.alerts[0].details['also_reported'] == [POSTGREST_A, POSTGREST_C]


def test_a_finding_naming_two_workloads_keeps_its_own_alert(runtime):
    op = _operator(_Cluster())
    assert _swept(op, [_finding(POSTGREST_A), _finding(TWO_NAMED)]) == Forwarded(sent=2, delivered=2)
    assert [a.summary for a in runtime.alerts] == [POSTGREST_A, TWO_NAMED]


def test_a_dismissed_finding_does_not_take_the_others_with_it(runtime):
    """Grouped after the dismissal check: the operator dismissed one wording,
    not the workload."""
    op = _operator(_Cluster(), dismissed={POSTGREST_A})
    assert _swept(op, [_finding(POSTGREST_A), _finding(POSTGREST_B),
                       _finding(POSTGREST_C)]) == Forwarded(sent=1, delivered=1)
    assert runtime.alerts[0].summary == POSTGREST_B
    assert runtime.alerts[0].details['also_reported'] == [POSTGREST_C]


def test_without_a_snapshot_every_finding_is_its_own_alert(runtime):
    """No K8sTools, no tag, and the sweep posts as it did before."""
    op = _operator(cluster=None)
    assert _swept(op, [_finding(POSTGREST_A), _finding(POSTGREST_B)]) == Forwarded(sent=2, delivered=2)
    assert all('workload' not in a.details for a in runtime.alerts)
