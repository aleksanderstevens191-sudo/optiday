"""v0.7: guided private AI server on Oracle Cloud's Always Free tier (`optiday vm`)."""
import json
import subprocess
import time

import pytest

from optiday import automations, cloudvm
from optiday.config import load_config, set_config_value


class FakeRun:
    """Stands in for subprocess.run: answers `oci ...` calls from a script of responses."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        key = " ".join(cmd[1:4]) if cmd[0] == "oci" else cmd[0]
        out = self.responses.get(key)
        if callable(out):
            out = out(cmd)
        if out is None:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        code, stdout, stderr = out
        return subprocess.CompletedProcess(cmd, code, stdout, stderr)


def ok(data):
    return (0, json.dumps({"data": data}), "")


CAPACITY = (1, "", 'ServiceError: {"code": "InternalError", "message": "Out of host capacity.", "status": 500}')


def oci_world(launch, instances=()):
    return {
        "compute instance list": ok(list(instances)),
        "iam availability-domain list": ok([{"name": "AD-1"}, {"name": "AD-2"}]),
        "compute image list": ok([{"id": "ocid1.image.new", "display-name": "Canonical-Ubuntu-24.04-aarch64"}]),
        "network subnet list": ok([{"id": "ocid1.subnet.private", "prohibit-public-ip-on-vnic": True},
                                   {"id": "ocid1.subnet.public", "prohibit-public-ip-on-vnic": False}]),
        "compute instance launch": launch,
        "compute instance list-vnics": ok([{"public-ip": "203.0.113.7"}]),
    }


def test_retry_launch_cycles_domains_until_capacity(tmp_path):
    pub = tmp_path / "k.pub"
    pub.write_text("ssh-ed25519 AAAA test")
    attempts = iter([CAPACITY, CAPACITY, CAPACITY, ok({"id": "ocid1.instance.x"})])
    run = FakeRun(oci_world(lambda cmd: next(attempts)))
    slept = []
    res = cloudvm.retry_launch(pub, every_minutes=1, hours=1, run=run, sleep=slept.append, say=lambda s: None,
                               compartment="ocid1.tenancy.t", region="us-phoenix-1")
    assert res == {"id": "ocid1.instance.x", "ad": "AD-2", "ip": "203.0.113.7"}
    assert slept == [60]  # one full round of both domains failed, then a wait
    launches = [c for c, _ in run.calls if c[1:4] == ["compute", "instance", "launch"]]
    assert len(launches) == 4
    cmd = launches[-1]
    assert cmd[cmd.index("--shape") + 1] == "VM.Standard.A1.Flex"
    assert json.loads(cmd[cmd.index("--shape-config") + 1]) == {"ocpus": 2, "memoryInGBs": 12}
    assert cmd[cmd.index("--subnet-id") + 1] == "ocid1.subnet.public"
    assert cmd[cmd.index("--image-id") + 1] == "ocid1.image.new"
    assert cmd[cmd.index("--region") + 1] == "us-phoenix-1"


def test_retry_launch_refuses_to_exceed_free_allowance(tmp_path):
    pub = tmp_path / "k.pub"
    pub.write_text("x")
    run = FakeRun(oci_world(ok({}), instances=[
        {"shape": "VM.Standard.A1.Flex", "lifecycle-state": "RUNNING", "shape-config": {"ocpus": 2}}]))
    with pytest.raises(cloudvm.VMError, match="free allowance"):
        cloudvm.retry_launch(pub, run=run, sleep=lambda s: None, say=lambda s: None, compartment="t")
    assert not any(c[1:4] == ["compute", "instance", "launch"] for c, _ in run.calls)


def test_retry_launch_stops_on_other_errors_and_gives_up_after_deadline(tmp_path):
    pub = tmp_path / "k.pub"
    pub.write_text("x")
    run = FakeRun(oci_world((1, "", "NotAuthorizedOrNotFound")))
    with pytest.raises(cloudvm.VMError, match="NotAuthorized"):
        cloudvm.retry_launch(pub, run=run, sleep=lambda s: None, say=lambda s: None, compartment="t")
    clock = iter([0, 10**6])
    run = FakeRun(oci_world(CAPACITY))
    with pytest.raises(cloudvm.VMError, match="Still out of capacity"):
        cloudvm.retry_launch(pub, run=run, sleep=lambda s: None, say=lambda s: None, compartment="t",
                             now=lambda: next(clock))


def test_missing_public_subnet_explains_the_vcn_wizard():
    world = oci_world(ok({}))
    world["network subnet list"] = ok([])
    with pytest.raises(cloudvm.VMError, match="VCN Wizard"):
        cloudvm.discover(cloudvm.oci_caller(FakeRun(world)), "t")


def test_ensure_key_makes_a_passwordless_ed25519_key_once(home, cfg):
    set_config_value("vm", "key", str(home / "ssh" / "optiday_vm"))
    cfg = load_config()
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        path = cmd[cmd.index("-f") + 1]
        open(path, "w").write("PRIVATE")
        open(path + ".pub", "w").write("ssh-ed25519 AAAA optiday-vm")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    pub, created = cloudvm.ensure_key(cfg, run=run)
    assert created and pub.read_text().startswith("ssh-ed25519")
    assert calls[0][:4] == ["ssh-keygen", "-q", "-t", "ed25519"] and calls[0][calls[0].index("-N") + 1] == ""
    assert cloudvm.ensure_key(cfg, run=run) == (pub, False)
    assert len(calls) == 1


def test_install_pipes_the_packaged_script_and_quotes_the_model(tmp_path):
    seen = {}

    def run(cmd, **kw):
        seen.update(cmd=cmd, input=kw.get("input"))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    cloudvm.install_on_server("ubuntu@203.0.113.7", tmp_path / "k", "qwen2.5:7b; rm -rf /", run=run)
    assert seen["cmd"][-2] == "ubuntu@203.0.113.7"
    assert seen["cmd"][-1] == "bash -s -- 'qwen2.5:7b; rm -rf /'"
    assert "OLLAMA_HOST=127.0.0.1:11434" in seen["input"]
    assert "BatchMode=yes" in seen["cmd"] and "IdentitiesOnly=yes" in seen["cmd"]


def test_tunnel_ready_waits_for_the_model():
    answers = iter([OSError("refused"), json.dumps({"models": []}).encode(),
                    json.dumps({"models": [{"name": "qwen2.5:7b"}]}).encode()])

    def fetch(url):
        assert url == "http://127.0.0.1:11435/api/tags"
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a

    assert cloudvm.tunnel_ready("qwen2.5:7b", fetch=fetch, sleep=lambda s: None)
    assert not cloudvm.tunnel_ready("llama3", fetch=lambda u: b'{"models": []}', tries=2, sleep=lambda s: None)


def test_status_walks_the_steps_in_order(home):
    set_config_value("vm", "key", str(home / "nokey"))
    steps = cloudvm.status(load_config(), tunnel_running=lambda: False)
    assert [s[0] for s in steps] == [False, False, False, False]
    assert steps[0][2] == "optiday vm key"
    (home / "nokey").write_text("k")
    set_config_value("vm", "host", "203.0.113.7")
    set_config_value("vm", "installed", True)
    set_config_value("ai", "base_url", "http://127.0.0.1:11435")
    steps = cloudvm.status(load_config(), tunnel_running=lambda: True)
    assert all(s[0] for s in steps)


def test_console_handoffs_are_replaced_until_the_server_is_set_up(store, cfg):
    assert cloudvm.is_console_handoff(["Claude", "cloud.oracle.com"])
    assert cloudvm.is_console_handoff(["idcs-1.identity.oraclecloud.com", "Claude"])
    assert not cloudvm.is_console_handoff(["Claude", "Google Docs"])
    for aid, places, status in [("a1", ["Claude", "cloud.oracle.com"], "suggested"),
                                ("a2", ["Claude", "cloud.oracle.com"], "approved"),
                                ("a3", ["Claude", "Google Docs"], "suggested")]:
        store.put_note(automations.PREFIX + aid, store.today(),
                       {"id": aid, "status": status, "title": aid, "created": time.time(), "updated": time.time(),
                        "task": "t", "evidence": {"places": places}})
    changed = cloudvm.absorb_handoffs(store, cfg)
    assert [c["id"] for c in changed] == ["a1"]
    assert store.get_note(automations.PREFIX + "a2")["status"] == "approved"  # your yes stands
    assert store.get_note(automations.PREFIX + "a3")["status"] == "suggested"


def test_setup_script_ships_inside_the_package():
    s = cloudvm.setup_script()
    assert s.startswith("#!/usr/bin/env bash") and "ollama pull" in s
