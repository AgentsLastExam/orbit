# orbit-fleet

`orbit-fleet` pools the Sandbox capacity of several machines behind one control plane: the
control plane (`orbit-fleet serve`) and the node agent (`orbit-fleet node`). The contract is
[the Fleet spec](../../docs/specs/fleet.md); [the Fleet guide](../../docs/guides/fleet.md)
sets one up.

It builds on `orbit-run`: a node agent lends the engine's own leaves and prepares Task
images with the engine's code. A Run reaches the Fleet only through its FleetProvider
(`orbit.run.providers.fleet`), and all three speak the protocol in `orbit.core.fleet`.

## Placement

A candidate Node with room now scores its measured create time; one that lacks the image
adds the time preparing it has taken there, and a little for each GB its copy adds to the
disk; a full Node that holds the image adds the expected wait for room, from the measured
lifetimes of its image's recent Sandboxes. A full Node that lacks the image is never waited
for. Ties go to a fixed per-image order of Nodes (rendezvous hashing), which keeps each image
on the same few Nodes.

## Reconciliation

- A Sandbox the Node holds that the ledger does not know is destroyed after a short grace,
  since the ledger may be the one behind.
- A `starting` or `ready` Sandbox missing from the Node's roster is `lost`, or `released`
  when its lease had run out.
- An offline Node's Sandboxes are `lost` and its unstarted placements go back to the queue;
  a Node that returns with the same boot ID restores the lost Sandboxes it lists.
- A machine restart ends a retained Sandbox. A snapshot survives its Node's restarts, and
  one an operator destroys is deleted once nothing boots from it.

## GPU placement

Nodes offer whole GPUs by default. A busy Node reports capacity to the control
plane so it can place the Sandbox again. Enable `--share-gpus` only on Nodes where
interference from CUDA managed memory is acceptable. Only Tasks that also specify
`gpu_memory_mb` can then share.
