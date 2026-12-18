# Orbit roadmap

**Run the same experiment wherever the right machines are available.** A lab
should be able to put its hardware to work together and still explain what
each agent had access to and how it earned its score.

These are proposed priorities. The [documentation](docs/README.md) describes what
ships today.

## 1. Make a site's results independently checkable

Orbit already records [what ran](docs/specs/trace.md) and tests Providers against
[a shared contract](packages/orbit-core/src/orbit/core/testkit/provider.py).
The next step is to make those checks easy to repeat on a lab's own deployment.

- **Qualify a site.** Package a few public Tasks with known outcomes. Exercise
  network isolation, hidden grading, memory pressure and interrupted runs on the
  intended machines. Point the same checks at the lab's scheduler and model server.
  The lab can keep its Tasks, credentials and traces inside its network.
- **Explain what changed.** Compare two sets of RunLocks. Flag differences in
  images, runtime, enforced limits, tools and grader revisions, including facts
  that cannot be verified. A deliberate change to a memory cap should show up
  [even when the score stays the same](docs/why-orbit.md#inspect-a-result).
- **Make results easy to consume.** Demonstrate an external notebook or CI job
  reading one row per episode, with links to attempts, costs and missing grades.
  Count retries separately from new trials. Leave scoring policy, uncertainty
  estimates and release thresholds to the benchmark or lab.

A useful first experiment would hold the model, Harness and Tasks fixed, vary
memory on each Provider, then compare Providers at matched limits. Report
infrastructure failures separately from scores across repeated trials. Measure
setup effort on clean machines before changing the default Linux runtime.

## 2. Make Fleet a shared rollout service

[Fleet already pools individual machines](docs/guides/fleet.md).
The next test is a lab running a large benchmark overnight while researchers
submit small experiments to the same pool of workstations, Macs and rented GPUs.

- **Measure useful throughput.** Compare Fleet with splitting the same batch
  by hand. Track verified episodes per hour, cost per result and the time the
  slowest 5% of requests spend waiting. Count missing grades and retries separately.
- **Make placement explainable.** Show why a request waited, which machines met
  its requirements and how the estimated start time compared with the actual
  one. Use that evidence to reduce repeated builds and transfers, and measure
  how quickly a small Run gets its first result during a large one.
- **Share capacity across sites.** Start with a trusted private network. Test
  what happens when a site disconnects or drains its machines. Verify which
  work can be reassigned, which data may leave each site and when resources
  are reclaimed. A faster placement must still meet the Task's requirements.

Today a [cluster Run](packages/orbit-run/src/orbit/run/providers/cluster/README.md)
uses one scheduler. A later experiment could let a lab submit through one service
while Slurm and Kubernetes retain control of their own queues and quotas.

## 3. Run real desktop experiments

**Station** would let an expert use an existing computer or VM when licensed software
cannot ship in an image. The [Station proposal](https://github.com/AgentsLastExam/orbit/pull/154)
uses a separate desktop account and grades the submission elsewhere. Start with
an approved machine, record the installed software, check that a second user
inherits no work from the first and disclose what the operator must trust.
A machine that requires open networking cannot host an offline evaluation.

**Computer use** builds on the [`computer-use` Harness](packages/orbit-run/src/orbit/run/harnesses/computer_use.py).
Adapt model-specific prompts, image processing and action formats from
[CUA-Lite](https://github.com/cua-lite/cua-lite). Keep one Orbit lifecycle for
execution, budgets, traces and grading. Report native tools and a shared action set
separately.

**Local inference** belongs in the first comparison. Connect a lab's model server
through the [Gateway](packages/orbit-run/src/orbit/run/gateway/README.md).
Check the rendered prompt, image transforms and actions against the model's
reference implementation. Record which checkpoint served each trial.

Try the same spreadsheet edit with a coding agent, a hosted GUI model and a local
open-weight model. A reviewer should see what each model saw, which action reached
the desktop and which file earned the grade, even if the final model call timed out.

## 4. Test whether rollouts improve agents

Keep inference and optimization in existing systems. Orbit's contribution is the
experiment that tells us whether a change helped.

1. **Self-improvement.** Start with an external system such as
   [Reef](https://github.com/Human-Agent-Society/reef) changing just the agent's
   prompts or tools. This tests the feedback loop before spending GPU time on training.
2. **Supervised fine-tuning.** Export reviewed demonstrations from designated
   training Tasks. Preserve observations and actions, exclude secrets and hidden
   feedback, and track every example back to its episode. Compare the updated model
   with its parent at equal budgets.
3. **Online reinforcement learning.** Pilot one external trainer with the
   [existing exports](docs/specs/trace.md#interoperability). Verify the policy version,
   sampled tokens, masks and log probabilities. A broken grader supplies no reward.
   Measure usable samples per GPU-hour and performance on the held-out Tasks.

Select candidates on a development suite. Reserve a separate private
suite for a final comparison with the parent under equal budgets. Keep those
results out of the improvement loop. Invest further when gains on unseen Tasks
justify the compute and maintenance costs.

## Expand where a workload needs it

Broaden native Windows and macOS Host support and qualify more ARM machines.
Test the Host, guest OS and image architecture independently. A Windows VM on
Linux proves a different path from running Orbit on Windows. Start from the
[current setup options](docs/guides/setup.md), including Orchard on Apple Silicon.

Prioritize new clusters, clouds such as AWS and mobile devices when a real Task
needs them. Use the same site checks to qualify each deployment.
