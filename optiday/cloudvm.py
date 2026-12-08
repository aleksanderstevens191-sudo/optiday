"""Set up OptiDay's private AI server on Oracle Cloud's Always Free tier, one step at a time.

This replaces hopping between an AI chat and the Oracle Cloud console. The steps:

1. `optiday vm key`     makes an SSH key just for this server and copies the public half.
2. `optiday vm create`  opens Oracle's "Create instance" page and prints exactly what to pick.
3. `optiday vm retry`   (optional) keeps asking Oracle for the free Arm machine when the console
                        says "Out of capacity". Uses the official `oci` CLI; asks before it creates.
4. `optiday vm finish <ip>`  installs Ollama + the model on the server (bound to 127.0.0.1 only)
                        and connects OptiDay to it through an encrypted SSH tunnel.

`optiday vm` on its own shows which step you're on. Nothing here runs unless you type it; it never
deletes or changes anything else in your cloud account.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import time
import urllib.request
from importlib import resources
from pathlib import Path
from typing import Callable

# Oracle's Always Free Arm allowance: 1,500 OCPU-hours and 9,000 GB-hours a month, which Oracle
# equates to 2 OCPUs and 12 GB (it was 4/24 before Aug 2026). We never ask for more than this.
FREE_SHAPE = "VM.Standard.A1.Flex"
FREE_OCPUS = 2
FREE_MEMORY_GB = 12
BOOT_VOLUME_GB = 50          # Always Free includes 200 GB of block storage in total
DEFAULT_MODEL = "qwen2.5:7b"  # ~4.7 GB, comfortable in 12 GB on CPU only
DEFAULT_USER = "ubuntu"
DISPLAY_NAME = "optiday-ai"
KEY_PATH = "~/.ssh/optiday_vm"
CONSOLE_HOSTS = ("cloud.oracle.com", "oraclecloud.com", "signup.cloud.oracle.com")

Run = Callable[..., subprocess.CompletedProcess]


class VMError(RuntimeError):
    pass


# ----------------------------------------------------------------- config --

def vm_cfg(cfg) -> dict:
    return dict((cfg.get("vm", {}) or {}) if cfg is not None else {})


def key_path(cfg=None) -> Path:
    return Path(os.path.expanduser(vm_cfg(cfg).get("key") or KEY_PATH))


def is_console_handoff(places: list[str]) -> bool:
    """An Oracle Cloud console page in an agent suggestion: `optiday vm` covers this."""
    return any(any(p.lower() == h or p.lower().endswith("." + h) for h in CONSOLE_HOSTS) for p in places)


def absorb_handoffs(store, cfg=None) -> list[dict]:
    """Marks pending (not approved) "AI chat ↔ cloud.oracle.com" suggestions as replaced by `optiday vm`.
    Approved ones are left alone: you said yes to those."""
    from . import automations
    changed = []
    for it in automations.queue(store):
        places = (it.get("evidence") or {}).get("places") or []
        if it.get("status") != "suggested" or not is_console_handoff(places):
            continue
        it.update(status="replaced", replaced_by="optiday vm (private server setup)", updated=time.time())
        store.put_note(automations.PREFIX + it["id"], it.get("day", store.today()), it)
        changed.append(it)
    return changed


# -------------------------------------------------------------- 1. ssh key --

def ensure_key(cfg=None, run: Run = subprocess.run) -> tuple[Path, bool]:
    """Creates ~/.ssh/optiday_vm (ed25519) if missing. Returns (public key path, created).
    No passphrase: the always-on tunnel runs in the background where nobody can type one.
    The key only opens this one server."""
    priv = key_path(cfg)
    pub = priv.with_name(priv.name + ".pub")
    if priv.exists() and pub.exists():
        return pub, False
    priv.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    r = run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "optiday-vm", "-f", str(priv)],
            capture_output=True, text=True)
    if r.returncode != 0:
        raise VMError(f"ssh-keygen failed: {(r.stderr or r.stdout).strip()}")
    return pub, True


def copy_to_clipboard(text: str, run: Run = subprocess.run) -> bool:
    if not shutil.which("pbcopy"):
        return False
    try:
        return run(["pbcopy"], input=text, text=True, capture_output=True).returncode == 0
    except OSError:
        return False


# ------------------------------------------------------- 2. console steps --

def create_url(region: str) -> str:
    return f"https://cloud.oracle.com/compute/instances/create?region={region}" if region \
        else "https://cloud.oracle.com/compute/instances/create"


def console_steps(pub_key_path: Path) -> list[str]:
    return [
        f"Name: {DISPLAY_NAME}",
        "Image: click Change image → Canonical Ubuntu → the newest version (e.g. 24.04)",
        f"Shape: click Change shape → Ampere → {FREE_SHAPE}, set {FREE_OCPUS} OCPUs and "
        f"{FREE_MEMORY_GB} GB memory (the 'Always Free-eligible' label must stay on)",
        "Networking: keep 'Create new virtual cloud network' and 'Create new public subnet', "
        "and make sure 'Automatically assign public IPv4 address' is on",
        f"Add SSH keys: choose 'Paste public keys' and paste (already on your clipboard): {pub_key_path}",
        f"Boot volume: leave the default (about {BOOT_VOLUME_GB} GB is plenty)",
        "Click Create. When it shows RUNNING, copy the 'Public IP address' and run:  optiday vm finish <that IP>",
        "If it says 'Out of capacity': try another Availability domain, or run  optiday vm retry",
    ]


# --------------------------------------------------- 3. retry with oci CLI --

def oci_caller(run: Run = subprocess.run, region: str = "") -> Callable[..., dict]:
    """Returns oci(*args) -> parsed JSON, raising VMError with Oracle's message on failure."""
    def oci(*args: str) -> dict:
        return _oci(run, *args, *(["--region", region] if region else []))
    return oci


def _oci(run: Run, *args: str) -> dict:
    r = run(["oci", *args, "--output", "json"], capture_output=True, text=True)
    if r.returncode != 0:
        raise VMError((r.stderr or r.stdout or f"oci exited {r.returncode}").strip())
    return json.loads(r.stdout) if (r.stdout or "").strip() else {}


def oci_tenancy(config_file: Path | None = None) -> str:
    path = config_file or Path(os.path.expanduser("~/.oci/config"))
    if not path.exists():
        raise VMError("The oci CLI isn't set up. Run: brew install oci-cli && oci setup config")
    for line in path.read_text().splitlines():
        k, _, v = line.partition("=")
        if k.strip() == "tenancy":
            return v.strip()
    raise VMError(f"No tenancy= line in {path}")


def is_capacity_error(msg: str) -> bool:
    m = msg.lower()
    return "out of host capacity" in m or "out of capacity" in m


def free_ocpus_in_use(oci, compartment: str) -> float:
    items = oci("compute", "instance", "list", "--compartment-id", compartment, "--all").get("data", [])
    used = 0.0
    for it in items:
        if it.get("shape") == FREE_SHAPE and it.get("lifecycle-state") not in ("TERMINATED", "TERMINATING"):
            used += float((it.get("shape-config") or {}).get("ocpus") or 0)
    return used


def discover(oci, compartment: str) -> dict:
    """Availability domains, newest Ubuntu image for the Arm shape, and a public subnet."""
    ads = [a["name"] for a in oci("iam", "availability-domain", "list",
                                    "--compartment-id", compartment).get("data", [])]
    images = oci("compute", "image", "list", "--compartment-id", compartment,
                  "--operating-system", "Canonical Ubuntu", "--shape", FREE_SHAPE,
                  "--sort-by", "TIMECREATED", "--sort-order", "DESC").get("data", [])
    subnets = [s for s in oci("network", "subnet", "list", "--compartment-id", compartment,
                               "--all").get("data", [])
               if not s.get("prohibit-public-ip-on-vnic") and s.get("lifecycle-state", "AVAILABLE") == "AVAILABLE"]
    if not ads:
        raise VMError("Oracle returned no availability domains for your account.")
    if not images:
        raise VMError("No Ubuntu image found for the Arm shape in this region.")
    if not subnets:
        raise VMError("No public subnet yet. In the console: Networking → Virtual cloud networks → "
                      "Start VCN Wizard → 'Create VCN with Internet Connectivity' → Create. Then run this again.")
    return {"ads": ads, "image": images[0]["id"], "image_name": images[0].get("display-name", ""),
            "subnet": subnets[0]["id"]}


def launch_args(compartment: str, ad: str, image: str, subnet: str, pub_key: Path) -> list[str]:
    return ["compute", "instance", "launch", "--compartment-id", compartment, "--availability-domain", ad,
            "--shape", FREE_SHAPE,
            "--shape-config", json.dumps({"ocpus": FREE_OCPUS, "memoryInGBs": FREE_MEMORY_GB}),
            "--image-id", image, "--subnet-id", subnet, "--assign-public-ip", "true",
            "--display-name", DISPLAY_NAME, "--ssh-authorized-keys-file", str(pub_key),
            "--boot-volume-size-in-gbs", str(BOOT_VOLUME_GB), "--wait-for-state", "RUNNING"]


def public_ip(oci, compartment: str, instance_id: str) -> str:
    for v in oci("compute", "instance", "list-vnics", "--compartment-id", compartment,
                  "--instance-id", instance_id).get("data", []):
        if v.get("public-ip"):
            return v["public-ip"]
    return ""


def retry_launch(pub_key: Path, every_minutes: float = 5, hours: float = 6, run: Run = subprocess.run,
                 region: str = "",
                 sleep: Callable[[float], None] = time.sleep, say: Callable[[str], None] = print,
                 compartment: str | None = None, now: Callable[[], float] = time.time) -> dict:
    """Tries every availability domain, waits, repeats, until Oracle has a free Arm machine.
    Returns {"id", "ip", "ad"}. Raises VMError on anything other than 'out of capacity'."""
    if not shutil.which("oci") and run is subprocess.run:
        raise VMError("Needs Oracle's CLI. Run: brew install oci-cli && oci setup config  "
                      "(it asks you to upload an API key in Oracle's console once).")
    compartment = compartment or oci_tenancy()
    oci = oci_caller(run, region)
    used = free_ocpus_in_use(oci, compartment)
    if used > 0:
        raise VMError(f"You already have {used:g} Always Free Arm OCPU(s) in use; another {FREE_OCPUS} would "
                      "go past the free allowance, so I won't create one. Use that machine: optiday vm finish <ip>")
    d = discover(oci, compartment)
    say(f"Image: {d['image_name'] or d['image']}  ·  {len(d['ads'])} availability domain(s)")
    deadline = now() + hours * 3600
    attempt = 0
    while True:
        for ad in d["ads"]:
            attempt += 1
            say(f"Attempt {attempt}: asking for a free {FREE_OCPUS}-OCPU/{FREE_MEMORY_GB} GB Arm machine in {ad}…")
            try:
                res = oci(*launch_args(compartment, ad, d["image"], d["subnet"], pub_key))
            except VMError as e:
                if is_capacity_error(str(e)):
                    say("  Out of capacity there.")
                    continue
                raise
            iid = (res.get("data") or {}).get("id", "")
            return {"id": iid, "ad": ad, "ip": public_ip(oci, compartment, iid) if iid else ""}
        if now() + every_minutes * 60 > deadline:
            raise VMError(f"Still out of capacity after {hours:g} h. Run it again later (early morning US time "
                          "often works), or try the console in another availability domain.")
        say(f"No capacity right now. Trying again in {every_minutes:g} min (Ctrl-C to stop).")
        sleep(every_minutes * 60)


# --------------------------------------------------------- 4. finish setup --

def setup_script() -> str:
    return resources.files("optiday").joinpath("vm/setup-vm.sh").read_text()


def ssh_base(key: Path) -> list[str]:
    return ["/usr/bin/ssh", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=accept-new",
            "-o", "ConnectTimeout=10", "-o", "BatchMode=yes"]


def wait_for_ssh(target: str, key: Path, minutes: float = 5, run: Run = subprocess.run,
                 sleep: Callable[[float], None] = time.sleep) -> bool:
    tries = max(1, int(minutes * 60 / 10))
    for i in range(tries):
        if run(ssh_base(key) + [target, "true"], capture_output=True, text=True).returncode == 0:
            return True
        if i < tries - 1:
            sleep(10)
    return False


def install_on_server(target: str, key: Path, model: str, run: Run = subprocess.run) -> subprocess.CompletedProcess:
    """Pipes setup-vm.sh to the server (no copy left behind) and runs it with the model name."""
    return run(ssh_base(key) + [target, "bash -s -- " + shlex.quote(model)], input=setup_script(), text=True)


def _fetch_local(url: str) -> bytes:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=5) as r:
        return r.read()


def tunnel_ready(model: str, port: int | None = None, fetch: Callable[[str], bytes] = _fetch_local,
                 tries: int = 15, sleep: Callable[[float], None] = time.sleep) -> bool:
    """True once the model answers through the tunnel on this Mac."""
    from .system import TUNNEL_LOCAL_PORT
    url = f"http://127.0.0.1:{port or TUNNEL_LOCAL_PORT}/api/tags"
    for i in range(tries):
        try:
            names = [m.get("name", "") for m in json.loads(fetch(url)).get("models", [])]
            if any(n == model or n.split(":")[0] == model.split(":")[0] for n in names):
                return True
        except Exception:  # noqa: BLE001
            pass
        if i < tries - 1:
            sleep(2)
    return False


# ----------------------------------------------------------------- status --

def status(cfg, tunnel_running: Callable[[], bool] | None = None) -> list[tuple[bool, str, str]]:
    """(done, step, what to run next) for each step, in order."""
    v = vm_cfg(cfg)
    priv = key_path(cfg)
    host = str(v.get("host", ""))
    from .system import TUNNEL_LOCAL_PORT
    connected = str((cfg.get("ai", {}) or {}).get("base_url", "")).endswith(f":{TUNNEL_LOCAL_PORT}")
    if tunnel_running is None:
        from .system import TUNNEL_LABEL, _launchctl, _domain
        def tunnel_running() -> bool:  # noqa: E306
            try:
                return _launchctl("print", f"{_domain()}/{TUNNEL_LABEL}").returncode == 0
            except Exception:  # noqa: BLE001
                return False
    return [
        (priv.exists(), f"SSH key for the server ({priv})", "optiday vm key"),
        (bool(host), f"Oracle Cloud server{': ' + host if host else ''}",
         "optiday vm create   (or: optiday vm retry)"),
        (bool(v.get("installed")), f"Model on the server ({v.get('model') or DEFAULT_MODEL})",
         f"optiday vm finish {host or '<server IP>'}"),
        (connected and tunnel_running(), "OptiDay connected through the encrypted tunnel",
         f"optiday vm finish {host or '<server IP>'}"),
    ]
