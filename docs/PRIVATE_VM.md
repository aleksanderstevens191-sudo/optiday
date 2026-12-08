# Private AI server on Oracle Cloud (free)

OptiDay's AI can run on a small server you own instead of your Mac. Oracle Cloud's Always Free
tier includes an Arm machine that is big enough for `qwen2.5:7b`. `optiday vm` does the setup
one step at a time, so you don't have to go back and forth between an AI chat and Oracle's
console.

```
optiday vm                                # where am I? shows the 4 steps and the next command
optiday vm key                            # 1. SSH key just for this server (copied to the clipboard)
optiday vm create --region us-phoenix-1   # 2. opens Create instance and lists exactly what to pick
optiday vm retry                          #    (optional) keep trying when it says "Out of capacity"
optiday vm finish <public IP>             # 3+4. install Ollama + the model, connect OptiDay
```

## What it picks

| Setting | Value | Why |
| --- | --- | --- |
| Shape | `VM.Standard.A1.Flex`, 2 OCPUs, 12 GB | Oracle's Always Free Arm allowance is 1,500 OCPU-hours and 9,000 GB-hours a month, which Oracle equates to 2 OCPUs / 12 GB (it was 4 / 24 before August 2026) |
| Image | Canonical Ubuntu, newest | `setup-vm.sh` expects Ubuntu/Debian |
| Disk | ~50 GB boot volume | Always Free includes 200 GB of block storage in total |
| Model | `qwen2.5:7b` | ~4.7 GB, fits comfortably in 12 GB with no GPU |
| Login | user `ubuntu`, key `~/.ssh/optiday_vm` | the key has no passphrase because the tunnel runs in the background; it only opens this server |

Check Oracle's [Always Free resources](https://docs.oracle.com/iaas/Content/FreeTier/resourceref.htm)
page before you create anything: Oracle has changed these limits before.

## "Out of capacity"

The free Arm machines are often sold out in popular regions. The console just says
"Out of host capacity" and you have to click Create again. `optiday vm retry` does that for you
with Oracle's official CLI:

1. `brew install oci-cli`, then `oci setup config` (it makes an API key; upload the public half in
   the console under your profile → API keys).
2. If you have no network yet: Networking → Virtual cloud networks → Start VCN Wizard →
   "Create VCN with Internet Connectivity".
3. `optiday vm retry` asks before it starts. It tries every availability domain, waits 5 minutes,
   and repeats for up to 6 hours (`--every`, `--hours`). It stops on any error other than
   capacity, and it refuses to run if you already have an Always Free Arm machine, so it can't
   take you past the free allowance.

## Privacy

Same as `optiday connect-vm`: Ollama on the server listens on the server's own `127.0.0.1` only,
the firewall allows SSH only, and your Mac reaches it through an encrypted SSH tunnel. Only short
text excerpts of your day are sent, never screenshots. `optiday disconnect-vm` switches back to
your Mac. The server address is stored in your local `config.toml` (`[vm]`), never in this repo.

## Agent suggestions

While the server isn't set up, OptiDay no longer suggests handing "AI chat ↔ cloud.oracle.com"
back-and-forth to an agent; `optiday vm` replaces those suggestions. Ones you already approved are
left alone. `optiday agents unapprove <id>` takes back an approval before it runs.
