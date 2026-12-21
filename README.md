# Cognitive Firewall Aperture

Earlier prototype for checking policy before an agent action. Start with the [threat model](docs/threat_model.md), [architecture](docs/architecture.md), or [demo outputs](docs/demo_outputs.md). This repo is not a production security control.

The graph examples and utility are in `claim_graph.py`; `python -B demo_domain_mismatch.py` runs a local fixture.

For a smaller, runnable example of approval and recovery, see the [CF-KYA Refund Sandbox](https://github.com/LunaTIKTOK/cf-kya-refund-sandbox).

[Previous README and examples](https://github.com/LunaTIKTOK/Cognitive-Firewall-Aperture/commits/main/README.md)

[Run the evidence and task firewall example](examples/evidence-task-firewall): separate typed evidence from hypotheses, and validate new tasks against a fixed objective.
