# Staged NetworkPolicy compatibility patches for the VFO-69 collectors

Additive policies only, composed against the label conventions used by the
observability-ingress (PR39) staged policies. They are **not** applied by this
draft. Kubernetes and Cilium egress policies isolate selected pods even if no
separate default-deny policy exists, so selectors and the full traffic matrix
require review before activation. These policies are intended to compose with
PR39 conventions and require its current selectors to be verified.

`networkpolicy-collectors.yaml` covers node, canary, cutover, and events release identities:

- ingress: Prometheus self-scrape of the Alloy metrics port (12345) from the
  `prom` namespace, matching PR39's `app.kubernetes.io/name: prometheus`
  selector convention;
- egress: kube-dns and the Loki native push port (3100) in the `loki`
  namespace, matching PR39's backend policy conventions.

A CiliumNetworkPolicy uses the Cilium `kube-apiserver` entity on TCP/443 and TCP/6443 (Service and Talos endpoint ports),
because standard NetworkPolicy cannot select host-network API endpoints. Verify
that entity and the actual post-DNAT endpoint port against the live management API before activation. The
policy requires Cilium 1.19.x CRDs. Confirm Loki-side ingress allows these
identities on TCP/3100 under PR47; this local policy cannot prove that contract.
