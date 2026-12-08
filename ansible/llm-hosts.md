# Reconcile the LLM hosts

`llm-hosts.yml` runs the GX10 inference playbook, the llm01 Fedora and Gufo
plays, and the shared node_exporter playbook. Inventory selects Qwen4 on GX10.
Gufo serves Qwen4 on llm01 after the playbook is applied. The exporter uses the same
release on both architectures, with an NVIDIA sampler on GX10 and the DRM
collector on llm01.

## Run from the repository root

Use an Ansible controller with `community.docker`, SSH access as `victor` and
the verified host keys for `10.1.1.230` and `llm01`. The same inventory SSH
identity authenticated to both hosts during the audit. Supply it with
`ssh-agent` or `--private-key`. [GX10 SSH setup](gx10.md#run)

```bash
# Preview all managed state, including sudo policy and Fedora system settings.
ansible-playbook -i ansible/inventory.yml ansible/llm-hosts.yml --check --diff

# Reconcile both hosts and install or update node_exporter on each.
ansible-playbook -i ansible/inventory.yml ansible/llm-hosts.yml

# Preview both inference services and their host collectors as the SSH user.
ansible-playbook -i ansible/inventory.yml ansible/llm-hosts.yml --check --diff --tags inference,host_metrics

# Install or update just the host collectors.
ansible-playbook -i ansible/inventory.yml ansible/llm-hosts.yml --tags host_metrics
```

Add `--limit gx10` or `--limit llm01` to select one host. Use
`--tags host_baseline` for Fedora system settings alone. The collector play
runs as `victor`, including enabling lingering for its user services.
[Host collector operations](llm-host-metrics.md)

With Task installed, `task -d ansible llm-hosts:check` runs the full preview
and `task -d ansible llm-hosts` applies it.

Semaphore's `gx10-check` runs `ansible/gx10.yml --check` with its GX10 limit.
The MCP, cron and signed webhook entries all reach that same template. Use the
combined playbook above for the two-host audit. [Semaphore catalog](semaphore/README.md)

## First-time sudo setup

The combined playbook installs `/etc/sudoers.d/90-homelab-victor` as
`root:root` with mode `0440`, after checking its syntax with `visudo`.
The per-user setting `Defaults:victor !authenticate` lets `victor` run
commands already authorized by the host's sudo policy without a password.
It preserves the existing command and run-as permissions.

On a new or rebuilt host that still prompts, use its current administrator
password once. Run the command separately for each host that needs setup.

```bash
ansible-playbook -i ansible/inventory.yml ansible/llm-hosts.yml --limit llm01 --tags sudo_access --ask-become-pass
ansible-playbook -i ansible/inventory.yml ansible/llm-hosts.yml --limit gx10 --tags sudo_access --ask-become-pass
```

From a `victor` SSH session, `sudo -k -n -- /usr/bin/id -u` prints `0`
using the new policy and ignoring cached credentials.

## Live audit on 2026-12-07

| Scope | Observed state | Playbook result |
| --- | --- | --- |
| GX10 inference | Ubuntu 24.04 ARM64. The pinned Qwen4 vLLM container served `qwen4-35b-a3b-fp8` on port 8001 with 1,048,576 tokens. DS4 was disabled and inactive. | Image digest, model revision, arguments, cache mount, GPU request and restart policy matched. The DS4 launcher, model catalog and unit matched the repository files. |
| llm01 inference | Fedora 43 x86_64. Halogen API and engine 0.18.5 reported healthy on port 8731, with 262,144 KV positions and medium reasoning. LiveSync and the real-estate service were disabled and inactive. | Launcher, environment file and three user units matched byte-for-byte. The running process had an 8 MiB locked-memory ceiling. [llm01 runbook](llm01.md) |
| llm01 system | The listed packages, Europe/Madrid timezone, console boot, masked sleep targets, SSH, firewalld and lingering matched. All three AMD tuning arguments were present in the running kernel, `/etc/default/grub` and all three boot entries, including rescue. | A full privileged dry run of `llm01.yml` reported 17 tasks OK and zero changes. |
| Host metrics | The initial audit found both port 9100 targets down and the GX10 sampler absent. | After installation, node_exporter v1.10.2 was active and enabled on both hosts. Management Prometheus reported both hardware targets up and ingested AMD and NVIDIA GPU samples. |

Management Prometheus reported the active Qwen4 and Halogen inference targets
up. The GX10 DS4 target on port 8000 was down with Qwen4 selected. A separate
`--check -e gx10_inference_service=ds4` predicted two changes, stopping Qwen
and enabling and starting DS4.
