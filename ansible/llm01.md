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
- Gufo 0.45.0 in a digest-pinned rootless Podman container. The system unit
  runs as `victor` and sets an unlimited locked-memory limit. SELinux labeling
  is disabled for this container so ROCm can access the passed-through GPU devices.
- [Qwen3.8 Flash-Next](https://huggingface.co/Qwen/Qwen3.8-Flash-Next/tree/812d96e10a0dd82b69d749e68693698cf6c36daa)
  with DFlash2, vision and one active slot on the Ryzen AI Max+ 395.

On first use, Ansible runs `gufo model install flash-next-q4` in the pinned
image. [Gufo's catalog](https://github.com/gufo-org/gufo/blob/v0.45.0/src/models/qwen38_flash_next/models.lock.json)
pins the revisions and SHA-256 digests of the four Unsloth UD-Q4_K_XL
shards, BF16 image projector and incoai DFlash2 draft model. They total
112.60 GB on disk under `/home/victor/gufo-models`. The service mounts
the store read-only.

The LAN API stays at `http://llm01.fondevilla.io:8731/v1`. Its primary model ID
is `qwen3.8-flash-next`. Gufo also accepts `halogen-qwen3.8-flash-next`
for the existing LiteLLM route `local/Qwen3.8-Flash-Next`.
Gufo serves Prometheus metrics on the same port. Panels querying Halogen-specific
metrics need Gufo queries to show the new server's inference metrics.

## Context and concurrency

The [inventory](host_vars/llm01.yml) sets **1,000,000 tokens per request**,
the maximum in [Qwen's model card](https://huggingface.co/Qwen/Qwen3.8-Flash-Next/blob/812d96e10a0dd82b69d749e68693698cf6c36daa/README.md).
The [native limit](https://huggingface.co/Qwen/Qwen3.8-Flash-Next/blob/812d96e10a0dd82b69d749e68693698cf6c36daa/config.json)
is 262,144. With `--enable-yarn`, [Gufo 0.45.0](https://github.com/gufo-org/gufo/blob/v0.45.0/docs/models/qwen3.8-flash-next.md#long-context)
keeps short conversations at native scaling and adjusts the rotation as a
conversation grows, up to 1,000,000 / 262,144 ≈ 3.815×. Quality at long
distances can vary. To use only native context, set `llm01_gufo_context`
to 262144. The service template omits YaRN automatically.

Only one request runs at a time. On 2027-01-01, llm01 reported 124.9 GiB
of usable RAM and a 124 GiB AMD GTT limit on the same shared memory.
Gufo rejected a four-slot launch at 1,000,000 tokens. Its
[admission check](https://github.com/gufo-org/gufo/blob/v0.45.0/src/serving/text/text_model_runner.cpp#L269-L301)
reported 38,206,443,528 bytes (35.6 GiB) per session and 42,638,843,904
bytes (39.7 GiB) available for session state. Only one full window fit.
Gufo queues additional requests.

The window includes the rendered prompt, tool definitions, reasoning and
answer. Count a chat request with `POST /v1/chat/completions/input_tokens`
on the LAN API. The shared OpenCode config reserves 16,384 tokens for
output, leaving 983,616 for input. Use streaming and allow time for cold
prompt processing. Reusing the same conversation prefix reduces that cost.

### Flash-Next checks on 2027-01-01

`gufo model verify flash-next-q4` passed. With one slot the server loaded
in 42.5 s and logged `context_tokens=1000000`, `speculative=dflash2` and
`state_reserved_mib=26234`. Four simultaneous short requests across both
names completed through the single slot. The model also returned an exact
tool argument and identified a blue test image. A chat through LiteLLM
passed, and the gateway's `/model/info` picked up the 1,000,000-token
limit from Gufo [automatically](https://github.com/BerriAI/litellm/blob/v1.115.1/litellm/llms/openai_like/model_info.py).

The [context check](../scripts/check-llm01-context.py) ran directly against
Gufo with greedy decoding and thinking off. It counted the rendered input
with Gufo's tokenizer. The reference was about 10% into synthetic logs.

| Input tokens | Cached tokens | Result | Elapsed |
| ---: | ---: | --- | ---: |
| 999,872 | 0 | Retrieved the exact reference in 10 output tokens | 657.78 s |
| 999,999 | 999,882 | Returned the requested single token, filling the window | 0.38 s |
| 1,000,000 | — | HTTP 400 `context_length_exceeded` | — |

Gufo recorded 1,520.7 prefill tokens/s and 657.5 s to first token on
the cold request. Allow more than 11 minutes for a similar prompt plus
queue and generation time. The short LiteLLM check did not test a cold
million-token request through the proxy.

Across 132 node_exporter samples about five seconds apart, GTT usage peaked
at 110.8 GiB and `MemAvailable` fell to 8.5 GiB. Gufo limited cache growth
at its host free-memory floor. The host swapped 25.9 MiB out to zram and
6.1 MiB back in. There were no OOM kills, GPU losses or service restarts
during the test. The result establishes capacity and one successful lookup.
Other prompts can have different accuracy and processing times.

### Previous Qwen4 measurements

Before the switch on 2027-01-01, the same context check on Qwen4 Q8_0
retrieved the reference from 262,016 tokens in 91.2 s, generated one token
after 262,143 inputs and rejected 262,144 inputs.

On 2026-12-29 Gufo 0.45.0 loaded the verified Q8_0 files in 21.2 seconds
and reported four 262,144-token sessions with MTP. Four concurrent short
requests across the two model names, a structured tool call, an image
color check and a chat completion through LiteLLM passed. These checks
did not fill the four context windows.

On 2026-12-17, temporary loopback instances on llm01 used Gufo 0.40.0,
UD-Q4_K_XL weights and MTP. Each ran two batches of four simultaneous coding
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

Remove `--check --diff` to apply. Add `--tags inference` for the model service
alone. Check mode previews file changes. Image pulls, model downloads, service
cutover and HTTP verification run in apply mode.

The playbook stages the runtime and weights while the current model serves.
Before a Gufo restart it waits for both `llamacpp:requests_processing` and
`llamacpp:requests_deferred` to reach zero on `/metrics`. An idle timeout
leaves the running service alone. A restart clears the prompt cache and
interrupts service on port 8731 while the new model loads. Ansible checks
the model path, both IDs, vision, capacity and a chat completion. If the
switch fails it restores the previous unit and restarts the previous
Gufo model. A migration from Halogen still uses its own health check and
restores Halogen on failure.

## Verify and roll back

```bash
systemctl status gufo-server.service
journalctl -u gufo-server.service -n 100
curl -fsS http://127.0.0.1:8731/v1/models
curl -fsS http://127.0.0.1:8731/props | jq '{model_path, modalities, total_slots, max_prompt_tokens, context: .default_generation_settings.n_ctx}'
curl -fsS http://llm01.fondevilla.io:9100/metrics | grep -E '^node_(memory_MemAvailable_bytes|drm_memory_gtt_(size|used)_bytes|vmstat_(oom_kill|pswpin|pswpout))'
curl -fsS http://127.0.0.1:8731/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"qwen3.8-flash-next","messages":[{"role":"user","content":"Hello"}],"max_tokens":32,"reasoning_effort":"none"}'
```

Run [the context check](../scripts/check-llm01-context.py) from the
repository root on an idle server. It submits synthetic logs, checks an
exact reference near the beginning, continues to the last output position
and verifies rejection of a prompt that leaves no room for generation.
It occupies the only slot for the duration of a cold prefill.

```bash
python3 scripts/check-llm01-context.py
```

Both Qwen4 models stay on disk. To restore the previous
[AtomicChat Q8_0](https://huggingface.co/AtomicChat/Qwen4-35B-A3B-Uncensored-GGUF/tree/15a106ab34b68be0f4198355b9292c4d92fa9a3b)
service, use the SSH identity above. Ansible checks both shards and the
projector against the digests in inventory.

```bash
ansible-playbook -i ansible/inventory.yml ansible/llm01.yml \
  --private-key "$key_dir/key" --tags inference -e llm01_gufo_model=qwen4-35b-a3b-uncensored-q8_0
```

Use `llm01_gufo_model=qwen4-35b-a3b-q4` for the older Gufo 0.40.0 catalog
model. Both rollbacks restore MTP and a 262,144-token context. Check
`/ready` for the selected ID. The LiteLLM route stays the same, so update
the shared OpenCode name and context to match. For a permanent rollback,
change `llm01_gufo_model` in inventory. Applying the default inventory
without an override returns to Flash-Next.

The existing Halogen unit, launcher, settings and weights stay on the host for
rollback. As `victor`, stop Gufo before re-enabling Halogen on the same port.

```bash
sudo systemctl disable --now gufo-server.service
systemctl --user enable --now halogen-server.service
```

Wait for Halogen's `/health` endpoint before resuming traffic. Applying this
playbook again will attempt the Gufo cutover again.
