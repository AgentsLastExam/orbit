# Fleet Provider: problems and decisions

How this Provider works is in the Providers [README](../README.md#snapshots) and the
[Fleet spec](../../../../../../../docs/specs/fleet.md). This file records the problems
peculiar to it and what we decided.

## A Sandbox booted from a snapshot went to another leaf than the one that saved it

**Problem.** Only the leaf that saved a snapshot holds it, but placement took a Node's first
profile that served a demand. A Sandbox that boots from a snapshot with other needs than the
one saved, such as a continuation with other resources or container features, could match an
earlier leaf of the same Node, which then refused it (`snapshot <id> is docker:gvisor's, not
docker:runc's`).

**Decision.** Placement knows which leaf saved each snapshot a Node keeps and considers only
that leaf's profiles for a boot from it, in the control plane and in the node agent's
admission alike. A boot that leaf and its Node could never serve fails at once with the
reason rather than waiting in the queue.

## A save its Run gave up on could leave a snapshot on its Node

**Problem.** aiohttp's server, as the node agent runs it, does not cancel a handler whose
client went away. A save the Run cut short, by its bound or by the Run's cancellation, could
still finish on the Node, which then reported a snapshot no result names.

**Decision.** The Run releases the Sandbox as it gives the save up, and the node agent
deletes a snapshot whose save finishes after its Sandbox was released. A save that finishes
after the Run gave it up but before the release reaches the Node is still kept; `orbit
sandbox list` shows it for an operator to destroy.

## A snapshot verifier's solver could land where its verifier cannot boot

**Problem.** A snapshot verifier boots on the Node and leaf that saved its solver's
snapshot. Placing the solver by its own needs could choose a leaf that does not serve the
verifier, such as one without GPUs for a verifier that needs them, or a Node too small for
it, and the verifier then failed after the agent's whole run.

**Decision.** The solver's request carries its verifier's resources. One profile must serve
both, by the same rule (`unmet`) in the Run's selection, in placement and in the node
agent's admission, and placement takes for the solver only a Node whose whole capacity holds
the verifier too. One rule keeps the three in agreement; the cost is that a pair only two
different profiles of one leaf would serve is refused. A verifier that needs more GPUs than
any one Node has is refused when its solver is placed, before the agent runs.

## A solver that validation rounds save is placed for every save

**Problem.** Each validation round saves the solver and boots the next turn's solver from
that snapshot, on the same leaf; under separate verification no verifier boots from it, so
only the number of saves still to come says that the solver needs a leaf that saves that
many in a row.

**Decision.** The solver's request carries that number (`planned_saves`), and its needs
count saves in a row from it as
[Provider selection](../../../../../../../docs/specs/sandbox-image.md#provider-selection)
says, so placement and admission choose only a leaf whose profile saves that many
(`CapabilityProfile.max_saves`). Under shared verification the request also carries each
round's verifier resources, and one profile serves both, as for a snapshot verifier.

## A later Sandbox asked for the image a Node had prepared

**Problem.** A Fleet Sandbox runs the image its Node prepared, under the Node's own identity.
The episode recorded that image for the RunLock in the field its later requests read, so a
second validation round's separate verifier, or a Sandbox booted from a snapshot to copy
volumes a verifier could not view, asked for it, and the Fleet refused it (`cannot run one
prepared elsewhere`): only the key the Run named means anything to a Node.

**Decision.** The episode keeps the images the Run prepared, which every request names, apart
from those its Sandboxes started, which only the RunLock records.
