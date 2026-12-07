# Reconcile the LLM hosts

`llm-hosts.yml` runs the GX10 inference playbook, the llm01 Fedora and Halogen
plays, and the shared node_exporter playbook. Inventory selects Qwen4 on GX10.
Halogen and the Fedora baseline run on llm01. The exporter uses the same
release on both architectures, with an NVIDIA sampler on GX10 and the DRM
collector on llm01.

## Run from the repository root

Use an Ansible controller with `community.docker`, SSH access as `victor` and
the verified host keys for `10.1.1.230` and `llm01`. The same inventory SSH
identity authenticated to both hosts during the audit. Supply it with
`ssh-agent` or `--private-key`. [GX10 SSH setup](gx10.md#run)

```bash
# Preview all managed state. Fedora's system tasks require llm01 sudo.
ansible-playbook -i ansible/inventory.yml ansible/llm-hosts.yml --check --diff --ask-become-pass

# Preview both inference services and their host collectors as the SSH user.
ansible-playbook -i ansible/inventory.yml ansible/llm-hosts.yml --check --diff --tags inference,host_metrics

# Install or update just the host collectors.
ansible-playbook -i ansible/inventory.yml ansible/llm-hosts.yml --tags host_metrics
```

Add `--limit gx10` or `--limit llm01` to select one host. Use
`--tags host_baseline` for Fedora system settings alone. For full reconciliation,
remove `--check --diff` from the first command. Both hosts already have user
lingering enabled. The collector play needs elevated privileges to enable it
on a host where it is missing. [Host collector operations](llm-host-metrics.md)

With Task installed, `task -d ansible llm-hosts:check -- --ask-become-pass`
runs the full preview. `task -d ansible llm-hosts -- --tags host_metrics`
applies only the collectors.

Semaphore's `gx10-check` runs `ansible/gx10.yml --check` with its GX10 limit.
The MCP, cron and signed webhook entries all reach that same template. Use the
combined playbook above for the two-host audit. [Semaphore catalog](semaphore/README.md)

## Live audit on 2026-12-07

| Scope | Observed state | Playbook result |
| --- | --- | --- |
| GX10 inference | Ubuntu 24.04 ARM64. The pinned Qwen4 vLLM container served `qwen4-35b-a3b-fp8` on port 8001 with 1,048,576 tokens. DS4 was disabled and inactive. | Image digest, model revision, arguments, cache mount, GPU request and restart policy matched. The DS4 launcher, model catalog and unit matched the repository files. |
| llm01 inference | Fedora 43 x86_64. Halogen API and engine 0.18.5 reported healthy on port 8731, with 262,144 KV positions and medium reasoning. LiveSync and the real-estate service were disabled and inactive. | Launcher, environment file and three user units matched byte-for-byte. The running process had an 8 MiB locked-memory ceiling. [Halogen runtime](llm01.md) |
| llm01 system | The listed packages, Europe/Madrid timezone, console boot, masked sleep targets, SSH, firewalld and lingering matched. All three AMD tuning arguments were present in the running kernel, `/etc/default/grub` and all three boot entries, including rescue. | A full privileged dry run of `llm01.yml` reported 17 tasks OK and zero changes. |
| Host metrics | Neither host had the exporter unit or a listener on port 9100. The GX10 NVIDIA sampler and timer were absent. Management Prometheus discovered both hardware targets and reported connection refused for each. | The full dry run predicted seven changed tasks on GX10 and four on llm01, all for the first collector install. Both hosts completed with zero failures. |

Management Prometheus reported the active Qwen4 and Halogen inference targets
up. The GX10 DS4 target on port 8000 was down with Qwen4 selected. A separate
`--check -e gx10_inference_service=ds4` predicted two changes, stopping Qwen
and enabling and starting DS4.
