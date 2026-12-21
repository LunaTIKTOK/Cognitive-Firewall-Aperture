# Evidence and task firewall

A small, offline Aperture example. The proposer can be an LLM or a fixture. It may suggest new tasks, but its output never changes the goal, becomes evidence, or acquires execution rights. The operator owns the goal, evidence registry, allowed work, and limits.

Run from the repository root (Python 3.10+, standard library only):

    python3 -B examples/evidence-task-firewall/firewall.py demo
    python3 -B examples/evidence-task-firewall/firewall.py suggest
    python3 -B -m unittest discover -s examples/evidence-task-firewall -v

The demo uses only invented invoices. One amount is supported; an amount with a valid citation is still unresolved because two trusted records conflict; a claim that a pending payment completed is unresolved. Follow-up reconciliation and duplicate-check tasks are admitted as proposals; a repeated task and a proposal to send a payment are rejected.

The `suggest` command separately demonstrates **task generation**: a deterministic proposer reads the trusted fixtures and creates reconciliation tasks from missing or pending statuses and a comparison task from conflicting amounts. It goes through the same gate; no proposed work runs. The `demo` command evaluates a prerecorded model-shaped fixture instead.

## Connect a proposer

    python3 -B examples/evidence-task-firewall/firewall.py context > context.json
    python3 -B examples/evidence-task-firewall/firewall.py evaluate < proposal.json

Give your proposer the context and ask it to return a JSON object in the shape of `output_schema`: factual claims as exact typed fields, hypotheses separately, and no more than eight candidate tasks for the listed subjects and task kinds. Treat the proposer as untrusted and do not grant it tools for this example. No model SDK or model call is included. For a deterministic multi-round rehearsal, pass an array of proposal objects; `parent` can reference a previously admitted task in that batch. Any unknown fields (including commands or capabilities) cause the task to be rejected.

Facts are accepted only when their source IDs refer to the relevant typed records and the value agrees with all relevant trusted records. This neither authenticates those records nor verifies arbitrary prose. Hypothesis text is explicitly unverified; it is not forwarded as a command. Queue entries contain only firewall-generated descriptions, scoped identifiers and bounded depth. They are proposals, not permissions or executed tasks. This example is offline, per-process and synthetic: a production integration still needs independently authenticated evidence, durable state and a separate execution authorization boundary.
