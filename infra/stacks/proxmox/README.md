# Proxmox operator runbook

Use these read-only checks in the Proxmox **Shell** or an administrative SSH
session. Keep the output private. It can include management addresses, client
identities, and storage paths.

For the Portainer VM, see [docker-core access, provisioning and recovery](docker-core/README.md).

## Find a quorum witness

A QDevice client runs on each participating cluster member. Its external
counterpart, QNetd, runs as a service. When QNetd runs directly on a host,
there is no separate guest entry to find in the Proxmox UI.

Start on a **cluster member**. Open the node's shell and run the following
commands.

```sh
pvecm status
systemctl is-active corosync-qdevice
corosync-qdevice-tool -s
```

1. Check `Quorate`, `Total votes`, and `Quorum`. A cluster can still be quorate
   while its witness is unreachable. Look for the `Qdevice` flag and check the
   membership table as well.
2. Read `QNetd host` in the client output to locate the witness and its port.
   Check that the state is `Connected`. The cluster configuration lives in
   `/etc/pve/corosync.conf` on members.
3. For a network QDevice, `A` means the witness is reachable and `V` means
   it grants a vote. `NA` indicates a communication problem. `NV` means no
   vote was granted, which can occur during a partition.

On the **witness host** identified above, inspect the service and its clients.

```sh
systemctl is-enabled corosync-qnetd
systemctl is-active corosync-qnetd
corosync-qnetd-tool -s
corosync-qnetd-tool -l
```

Check the listener, TLS policy, and client count in the summary. Match the
cluster name and node IDs in the detailed listing to the membership table.
A standalone witness can serve a cluster without belonging to it.

If the client is disconnected, compare its destination with the listener.
On Debian, inspect the service unit with `systemctl cat corosync-qnetd` and
the options in `/etc/default/corosync-qnetd`. Check routing and firewall rules
for the reported TCP port. Compare `journalctl -u corosync-qdevice -n 50` on
the member with `journalctl -u corosync-qnetd -n 50` on the witness.

## Choose a VM bridge and datastore

Run these checks on the target node and any intended migration destination.

```sh
ip -br address
bridge link show
bridge vlan show
pvesm status --content images
```

- Match each bridge to its physical uplink and allowed VLANs. Use
  `ethtool INTERFACE` with the physical interface name to confirm link speed.
- Select an active datastore that supports VM images. Matching storage IDs on
  two hosts do not guarantee that they share the same disks. Check the storage
  type and backend in **Datacenter → Storage**.
- For NFS, inspect the mounted export and route to the server. Replace the
  placeholders with values from the storage configuration.

```sh
findmnt -no SOURCE,FSTYPE,OPTIONS --mountpoint "$MOUNTPOINT"
ip route get "$SERVER_IP"
```

Confirm that the source address and outgoing interface match the intended
storage network. In the [VM stack template](../../README.md#add-a-proxmox-vm-stack),
set `vm.node_name`, `vm.bridge`, and `vm.datastore_id` using the verified values.
The [template](../../templates/proxmox-vm/variables.tf) defaults to `vmbr0`
when the bridge is omitted. Confirm that the source template exists on the
chosen node.

## Before maintenance

- Check whether the remaining members and reachable witness can meet the
  reported quorum threshold. Restore expected votes before taking another
  host offline. Quorum alone does not enable automatic guest failover.
- Check whether the host also provides storage or runs a storage appliance.
  Migrating a VM can leave its disks on the same backend. Before taking that
  backend offline, move dependent disks to independent storage or shut down
  the affected guests. Check attached ISOs and local devices as well.
- Before changing cluster membership, review the
  [Proxmox QDevice membership procedure](https://pve.proxmox.com/pve-docs/chapter-pvecm.html#_adding_deleting_nodes_after_qdevice_setup).
  Proxmox calls for removing the QDevice before adding or removing a member.
