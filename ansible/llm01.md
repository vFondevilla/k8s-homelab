# llm01

Observed over SSH as `victor` on 2026-11-15. `llm01` resolves through the existing
network DNS; the machine's transient hostname is `fedora` (no static hostname).

## Scope

`llm01.yml` reconciles the existing Fedora 43 Workstation installation and its
Gufo workload. It requires an existing `victor` account with UID 1000, sudo,
and SSH access. This is not a bare-metal installer or a complete home-directory
backup. No disk formatting, reboot, or OS upgrade is performed.

Managed state:

- Podman/crun/toolbox, AMD firmware and Vulkan drivers, SSH/firewall packages,
  and selected observed administration tools (package presence, not exact versions).
- Europe/Madrid timezone, console boot, masked sleep/hibernate/suspend targets.
- Kernel arguments `amd_iommu=off amdgpu.gttsize=126976 ttm.pages_limit=32505856`.
  Changed boot arguments take effect after a separately scheduled reboot.
- A persistent victor user manager and disabled LiveSync and real-estate
  dashboard services.
- Gufo 0.40.0 in a digest-pinned rootless Podman container. The system unit
  runs as `victor` and sets an unlimited locked-memory limit. SELinux labeling
  is disabled for this container so ROCm can access the passed-through GPU devices.
- Qwen4 35B-A3B UD-Q4_K_XL with built-in MTP, four sessions and 262,144 tokens per
  session. The model store is `/home/victor/gufo-models`. The first run downloads
  about 37 GB of weights and image projector data, plus the runtime image.
  Gufo verifies the files against the hashes in its pinned model catalog.
  [Gufo Qwen4 documentation](https://github.com/gufo-org/gufo/blob/v0.40.0/docs/models/qwen4-35b-a3b.md)

The LAN API stays at `http://llm01.fondevilla.io:8731/v1`. Its primary model ID
is `qwen4-35b-a3b-q4`. Gufo also accepts `halogen-qwen3.8-flash-next` for the
existing LiteLLM route, so requests to that legacy route return Qwen4 after cutover.
Gufo serves Prometheus metrics on the same port. Panels querying Halogen-specific
metrics need Gufo queries to show the new server's inference metrics.

## Context and concurrency

The LiteLLM ID `local/Qwen3.8-Flash-Next` reaches the same Qwen4 weights as
`qwen4-35b-a3b-q4`. The GGUF declares 1,048,576 positions. Gufo reserves
state per session, so [the inventory](host_vars/llm01.yml) sets
`llm01_gufo_sessions: 4` and `llm01_gufo_context: 262144`. Each request
shares its window between the rendered prompt, tool definitions, reasoning
and answer. Gufo requires at least one free position to generate. Count a
chat request with `POST /v1/chat/completions/input_tokens` on the LAN API
before sending it. The shared OpenCode config reserves 16,384 tokens for
output, leaving 245,760 before automatic compaction.

On 2026-12-17, temporary loopback instances on llm01 used the production
image, weights and MTP. Each ran two batches of four simultaneous coding
requests with 192 output tokens each, greedy decoding, thinking off and
prompt caching disabled. Throughput includes queue and prompt processing
time. The last column is Gufo's startup reservation for session state.

| Sessions | Tokens per session | Total output tokens/s | Slowest first token | Reserved state |
| ---: | ---: | ---: | ---: | ---: |
| 2 | 32,768 | 99.4 | 4.15 s | 1.5 GiB |
| 4 | 131,072 | 127.9 | 0.47 s | 11.4 GiB |
| 4 | 262,144 | 129.4 | 0.47 s | 22.8 GiB |

After deployment, the LiteLLM route returned the exact tool argument from
262,016 tokens of synthetic logs in 112.5 s. A follow-up reused 262,008
tokens and completed in 0.67 s. Keep the shared prefix stable and allow
for cold prompt processing in client timeouts. A 262,143-token prompt
left one output token. Gufo rejected 262,144 input tokens with HTTP 400
`context_length_exceeded`. Four concurrent short streams also passed.
This test did not fill all four contexts at once.

## Observed state outside management

- SELinux enforcing; FedoraWorkstation default firewall zone on eno1, with
  dhcpv6-client, samba-client and ssh services; TCP/UDP 1025–65535 allowed,
  forwarding enabled, masquerading disabled. The playbook enables firewalld
  but leaves its existing policy and NetworkManager profiles intact.
- Btrfs root/home, separate ext4 boot and EFI partition. Disk UUIDs and network
  configuration are intentionally not provisioned.
- victor UID/GID 1000, wheel membership, subordinate UID/GID range
  `524288:65536`; GPU render and kfd devices were world read/write.
- Installed kernel 6.19.8-200.fc43.x86_64, Podman 5.8.1, crun 1.25.1.
- Historical stopped/created AMD toolbox and llmfit containers are not recreated.
- Other desktop/default OS packages, SSH keys, credentials, application source,
  Python/Node environments, browser state and personal files are not managed.

Hermes no longer runs on llm01. Its leftover gateway and backup units are
excluded from this playbook; existing files on the server are left untouched.

The inactive service definitions reference `obsidian-vault`,
`real-estate-monitor`, and executables under `.local/bin`.
Restore those applications, environments and secret configuration from their
own backups before enabling these services. Copying unit files alone does not
rebuild those applications. No private keys or application secrets are in these
captured files.

## Run

The management runner can preview or apply this playbook with the
`llm01-check` and `llm01-apply` templates. [Semaphore setup](semaphore/README.md#run-llm01-from-semaphore)

The shared playbook configures passwordless access to `victor`'s existing
sudo permissions and installs both hosts' collectors. A rebuilt host can use
the one-time bootstrap. [First-time sudo setup](llm-hosts.md#first-time-sudo-setup)

From the repository root, with Ansible Core available and an authenticated
1Password CLI (including a service account configured outside this repository):

```bash
: "${LLM01_SSH_KEY_REF:?Set this to the 1Password reference for the SSH private key field}"
key_dir=$(mktemp -d)
chmod 700 "$key_dir"
trap 'rm -rf "$key_dir"' EXIT
op read "$LLM01_SSH_KEY_REF" > "$key_dir/key" || exit 1
chmod 600 "$key_dir/key"
ansible-playbook -i ansible/inventory.yml ansible/llm01.yml \
  --private-key "$key_dir/key" --check --diff
```

Remove `--check --diff` to apply. Check mode previews file changes. Image pulls,
model downloads, service cutover and HTTP verification run in apply mode.

The playbook stages Gufo and its weights while Halogen is serving. It waits for
Halogen to report zero active and queued requests, stops it, and checks Gufo's
model listing and a chat completion. If activation fails during the cutover,
the playbook restores the previously active Halogen service and reports the
failed task. There is an interruption while Gufo loads the model on port 8731.

## Verify and roll back

```bash
systemctl status gufo-server.service
journalctl -u gufo-server.service -n 100
curl -fsS http://127.0.0.1:8731/v1/models
curl -fsS http://127.0.0.1:8731/props | jq '{total_slots, context: .default_generation_settings.n_ctx}'
curl -fsS http://127.0.0.1:8731/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen4-35b-a3b-q4","messages":[{"role":"user","content":"Hello"}],"max_tokens":32,"reasoning_effort":"none"}'
```

Changing either capacity setting restarts Gufo and clears its prompt cache.
Before applying, check that `llamacpp:requests_processing` and
`llamacpp:requests_deferred` are both zero on `/metrics`. To restore the
previous Qwen4 capacity, add `--tags inference -e llm01_gufo_sessions=2
-e llm01_gufo_context=32768` to the apply command. Update the inventory
and client limits together to keep that rollback across deployments.

The existing Halogen unit, launcher, settings and weights stay on the host for
rollback. As `victor`, stop Gufo before re-enabling Halogen on the same port.

```bash
sudo systemctl disable --now gufo-server.service
systemctl --user enable --now halogen-server.service
```

Wait for Halogen's `/health` endpoint before resuming traffic. Applying this
playbook again will attempt the Gufo cutover again.
