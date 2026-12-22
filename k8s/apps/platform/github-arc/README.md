# GitHub Actions Runner Controller

The management cluster runs one shared, ephemeral scale set for `cloud-viking-io`.
The `apps-control-plane` ApplicationSet deploys the management overlay through
`in-cluster-github-arc`. The overlay installs the controller and CRDs in
`arc-system` and the scale set in `arc-runners-cloud-viking`. Both charts
are pinned to `0.15.1`. Keep this overlay out of tenant discovery.

Use `runs-on: cloud-viking-io` in trusted organization repositories. The
scale set also accepts `hwpo-flex-publisher`. The `hwpo-sniffer` image
workflow can use `HWPO_FLEX_IMAGE_RUNNER_LABELS=["cloud-viking-io"]`.
Personal repositories should use a GitHub-hosted runner such as `ubuntu-latest`.

## Register the organization App

The [GitHub App manifest flow](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest)
uses `bootstrap/cloud-viking-io.json`. The App requires organization
self-hosted runner administration read/write and metadata read-only.
Webhooks are disabled. Keep contents and workflows permissions disabled.

Use Python 3, OpenSSL, an authenticated 1Password CLI and a browser on the
same machine. From the repository root, run

```sh
python3 scripts/bootstrap-github-arc.py cloud-viking-io
```

Open the printed local URL, select **Create App on GitHub**, review permissions
and create the App in `cloud-viking-io`. Once the callback confirms that
credentials are saved, follow the link to install the App in that organization.
Then run

```sh
python3 scripts/bootstrap-github-arc.py cloud-viking-io --discover-installation
python3 scripts/bootstrap-github-arc.py cloud-viking-io --ensure-runner-group
```

The runner group command requests a private-only group named `cloud-viking-io`
if missing. It preserves any existing access settings. Check the group's
repository access in GitHub before enabling jobs. Restrict access to trusted
private repositories because jobs can use privileged Docker and reach Zot.

The script stores `app_id`, `installation_id` and `private_key` in the
`GitHub ARC cloud-viking-io` item in the `Lab` vault. To change the vault,
pass `--vault NAME` on every command and ensure 1Password Connect exposes
it to the cluster's secret store. Use `--name UNIQUE-NAME` for name conflicts
or `--installation-id ID` to verify and save a specific installation.

Existing credentials are retained. The script rejects duplicate item titles
and conflicting installation IDs. If saving fails, keep the process open
and follow the retry instructions. If interrupted after App creation, recover
the existing App in GitHub settings and generate a replacement key.
Keep private keys out of Git and logs.

## Runner behavior

The listener stays running. The scale set starts at zero idle runners and
allows five concurrent jobs. Each runner uses UID/GID 1001, drops Linux
capabilities, disables privilege escalation, uses the runtime default
seccomp profile and has no mounted Kubernetes API token. The organization
namespace permits the privileged Docker-in-Docker sidecar. The daemon
shares a Unix socket with the runner. Docker storage and the work directory
use per-pod `emptyDir` volumes.

NetworkPolicies deny ingress and permit DNS to kube-dns, HTTPS to public
destinations and registry access. The Zot policy allows HTTPS to
`10.253.0.131` and TCP 5000 to Zot backend pods for the Cilium ingress
proxy. Update `zot-egress-policy.yaml` if the ingress address changes.

Review the pinned runner image in `org-values.yaml` monthly and after
security updates. Keep the runner and Docker initialization images aligned.

## Verification and key rotation

After adding a new App key, update the 1Password item's `private_key`.
Keep the previous key valid until the replacement works. External Secrets
retries automatically. To trigger a refresh and check the rollout, run

```sh
kubectl -n arc-runners-cloud-viking annotate externalsecret arc-cloud-viking-io-app force-sync="$(date +%s)" --overwrite
kubectl -n arc-runners-cloud-viking get externalsecret arc-cloud-viking-io-app
kubectl -n arc-runners-cloud-viking get secret arc-cloud-viking-io-app -o jsonpath='{.metadata.resourceVersion}{"\\n"}'
kubectl -n arc-runners-cloud-viking get autoscalingrunnersets.actions.github.com
kubectl -n arc-system get autoscalinglisteners.actions.github.com,pods
```

Confirm the ExternalSecret is Ready and the source Secret's resource version
has changed. ARC refreshes the listener configuration Secret and recreates
the listener pod. If needed, trigger reconciliation with
`kubectl -n arc-system annotate autoscalinglistener.actions.github.com <listener-name> rotation-check="$(date +%s)" --overwrite`.

Run this manual smoke workflow from an authorized organization repository.
Confirm the job completes and the runner pod is removed before revoking
the previous key.

```yaml
name: ARC organization smoke
on:
  workflow_dispatch:
jobs:
  smoke:
    runs-on: cloud-viking-io
    steps:
      - name: Confirm runner and Docker
        run: |
          echo "Repository: $GITHUB_REPOSITORY"
          echo "Runner: $RUNNER_NAME"
          docker version
```

Verify DNS, public HTTPS and Zot access from an authorized disposable job.
Check that other cluster, private, link-local and metadata addresses remain
unreachable.

Run the regression tests from the repository root with PyYAML, Kustomize and Helm installed.

```sh
python3 -m unittest discover -s scripts/tests -p test_bootstrap_github_arc.py -v
python3 -m unittest discover -s k8s/apps/platform/github-arc/overlays/management/tests -v
```
