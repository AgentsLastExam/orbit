# Orbit roadmap

**Can a lab reproduce an evaluation on its own infrastructure and explain a change
in score?** That is the test we want Orbit to pass for Agents' Last Exam, the
OpenRSI Index and private research.

These are proposed priorities. The [documentation](docs/README.md) describes what
ships today.

## 1. Make comparisons trustworthy

Start with a small experiment a researcher can run locally and a lab can repeat
behind its firewall with its own scheduler, model endpoint and private Tasks.
Keep the Task and grader fixed. Change one thing at a time.

- **Check the site.** Run the same reference solution, idle agent and interrupted
  episode across Providers and Harnesses. Test network restrictions, hidden tests,
  resource limits, recovery and cleanup. Show which conditions the site can enforce
  before a batch starts. Refuse unmet requirements.
- **Explain differences.** Compare [RunLocks and traces](docs/specs/trace.md).
  Show changes in images, enforced limits, tools, model revisions, budgets and
  grading. Flag unknowns. An 8 GiB request can mean a private limit on one machine
  and shared memory on another. Keep those results separate.
- **Measure uncertainty.** Pair results by Task across
  [repeated trials](https://www.anthropic.com/research/demystifying-evals-for-ai-agents). Report
  missing grades, retries, cost, elapsed time and uncertainty alongside the score.
  Count a retried episode once. Make each benchmark's scoring policy explicit.

The first milestone is a comparison that runs entirely inside a lab. Its CI can
flag a regression and link it to the underlying episodes. A researcher can share
the comparison without publishing prompts, screenshots or private tests. A change
in [resource limits](https://www.anthropic.com/research/infrastructure-noise)
should be visible [even when scores match](docs/why-orbit.md#inspect-a-result).

Revisit rootless Podman with gVisor as the Linux default once it enforces memory
per Sandbox, works on Fleet Nodes and passes the same checks on fresh workstations
and managed servers. Measure setup time and how often an administrator has to help.

## 2. Run real desktop experiments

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

## 3. Test whether rollouts improve agents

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
