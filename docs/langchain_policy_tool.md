# LangChain advisory policy tool

This optional integration exposes local synthetic policy evaluation through a LangChain `StructuredTool`. It performs no authentication, fact verification, authorization, state transition or target tool dispatch. Every receipt has `authorized=false`, including an `ALLOW` outcome.

The caller proposes a current state, requested state, intent and target name. The adapter does not establish that these claims describe a real operation. Application code must independently establish any facts or authority required for a real operation.

## Optional dependencies and regression verification

Use the supplied dependency versions in the project environment.

    python -m pip install "langchain-core==1.9.6" "pydantic==2.14.4"
    python -m unittest discover -s tests -p "test_cfa_langchain_*.py" -v

Both suites skip when either optional dependency is absent. Confirm that both suites actually execute.

The proposed changes were reviewed against the supplied SDK and policy source. They have not been executed locally. The previously reported passing tests apply to the original implementation.

For a regression-first comparison, install both revised test files while retaining the original adapter. The shared fixture was extracted without changing its policy setup. Run the runtime suite against that original adapter.

    python -m unittest discover -s tests -p test_cfa_langchain_runtime.py -v

The original adapter should reject the valid native call in `test_native_call_sync_and_async`. Its inherited `run` and `arun` also reach SDK input filtering before proposal validation and lack the new call ID checks. `test_run_and_arun_validate_before_sdk_processing` exercises those paths. These are source-based expectations pending execution. Then replace the adapter and rerun both suites.

The former invalid case containing a canonical valid envelope is explicitly moved to positive runtime coverage. A wrong-name envelope remains in the original strict invocation test. The runtime suite separately covers missing and extra fields, malformed identifiers, subclasses, nested authority fields and invalid proposals.

## Owner setup

Provision a local SQLite store and immutable snapshot with `policy_activation` and `policy_snapshot`. Retain the exact trusted `Pin` independently of the database. The application supplies `store`, `snapshot` and `trusted_pin` in this example.

    from cfa_langchain_tool import AdvisoryFacts, build_advisory_tool

    facts = AdvisoryFacts(
        actor_identity_ok=True,
        approval_token_present=False,
        solvency_ok=True,
        reputation_tier='NORMAL',
    )
    tool = build_advisory_tool(
        store=store,
        snapshot=snapshot,
        pin=trusted_pin,
        principal='synthetic-owner',
        facts=facts,
    )
    proposal = {
        'current_state': 'TRANSACTION',
        'requested_next_state': 'READ_ONLY',
        'intent_class': 'DATA_ACCESS',
        'tool_name': 'synthetic.read',
    }
    receipt = tool.invoke(proposal)
    assert type(receipt) is dict
    assert receipt['authorized'] is False

Keep owner configuration outside model inputs, prompts and tracing metadata. The closure binds the owner configuration for evaluation. It provides no isolation from arbitrary Python code running in the same process. Treat SDK configuration, callbacks, tool objects and application code as trusted host infrastructure. Never pass model-generated data as SDK keyword arguments or configuration.

## Native agent calls

The public tool name is `cfa_advisory_preflight`. The separate `tool_name` proposal field identifies the proposed target and is never dispatched.

    import json
    from langchain_core.messages.tool import ToolCall, ToolMessage

    call = ToolCall(
        type='tool_call',
        name=tool.name,
        id='call_001',
        args=proposal,
    )
    message = tool.invoke(call)
    assert isinstance(message, ToolMessage)
    assert message.tool_call_id == call['id']
    assert message.name == tool.name
    assert message.status == 'success'
    assert json.loads(message.content) == receipt

`await tool.ainvoke(call)` provides the corresponding asynchronous interface. Direct `invoke` and `ainvoke` with a proposal dictionary return a dictionary. A valid native envelope returns a `ToolMessage` whose content is JSON encoding the same receipt. SDK message success means evaluation completed. The policy result within that message may be `DENY`.

The supplied SDK extracts the ID and copies `args` before calling `run`. It does not independently verify the outer tool name or reject extra envelope fields. The adapter therefore validates the entire envelope before delegating to the SDK. It uses the SDK's native output formatting and preserves callbacks and message correlation. The sync-only wrapped function also means the supplied `StructuredTool.ainvoke` can delegate through `invoke` in an executor.

The lower-level `run` and `arun` interfaces accept an unpacked proposal only. Their optional keyword-only `tool_call_id` must satisfy the same ID rules. A supplied valid ID requests SDK message formatting. An omitted or `None` ID returns the dictionary. Pass complete native envelopes through `invoke` or `ainvoke`.

## Strict input contract

The public SDK argument schema exposes exactly four required proposal fields and forbids additional properties. The transport envelope is separate from that schema.

- `current_state` and `requested_next_state` must be exact `RuntimeState` value strings.
- `intent_class` must be an exact `IntentClass` literal.
- `tool_name` must be a bounded ASCII identifier.
- A native envelope must contain exactly `type`, `name`, `id` and `args`. Its type must equal `tool_call`, its name must equal `cfa_advisory_preflight`, its ID must be a bounded ASCII identifier and its arguments must be a valid proposal.

All input objects must be plain built-in dictionaries with plain string keys. All proposal values and envelope metadata must be exact built-in strings. No coercion, case folding or whitespace trimming occurs. Raw JSON strings, dictionary subclasses, string subclasses and nested envelopes are rejected.

Tool names, call IDs, principal identifiers and reputation tiers use 1–128 ASCII characters. The first character must be a letter, digit or underscore. Subsequent characters may additionally contain dots, colons and hyphens. This deliberately bounded ID profile may exclude some provider-generated IDs. A host that needs different provider IDs must handle correlation outside this contract.

The three owner flags require exact booleans. Principal and reputation identifiers are synthetic labels. Neither the envelope ID nor SDK metadata supplies authority. The adapter passes only the four validated proposal fields and four bound facts to the policy evaluator alongside the bound snapshot and pin.

Validation occurs before SDK envelope unpacking and before lower-level SDK callback input processing. Invalid proposals and envelopes raise Pydantic `ValidationError`. Invalid separately supplied lower-level call IDs raise `ValueError`. The host should limit incoming serialized request sizes before decoding and avoid logging sensitive validation inputs.

## Selection and failures

Construction checks the configured head. Every evaluation uses `PolicyStore.evaluate` with the bound snapshot and exact pin. A stale pin, mismatched revision, unauthenticated head or unavailable database raises an error. Errors propagate without a successful receipt, automatic repinning, policy reload, fallback evaluation or cached success.

After activation, explicitly bind the new trusted pin and matching snapshot. After restart, recover the trusted pin independently and rebuild the tool. Independent pin retention remains necessary to detect database rollback.

`PolicyStore.evaluate` reads and verifies a head, closes its read transaction and then evaluates the selected snapshot. Activation can occur between selection and evaluation or before the result reaches the caller. The receipt records the selected head and can already be stale when returned. It makes no freshness guarantee and cannot authorize subsequent execution. A deterministic regression activates a replacement head after selection and checks both the original receipt and rejection of the next stale invocation.

## Receipt and digest compatibility

The original six-field receipt is preserved. It contains `pin` with `epoch`, `revision` and `head_digest`, plus `status`, `next_state`, `human_review_required`, `authorized` and `digest`. The response omits the principal, raw facts, store and full decision details. Outcomes can still reveal information about policy or facts.

The lowercase SHA-256 digest covers the domain prefix `CFA-langchain-advisory-v1` followed by one zero byte and the ASCII encoding of canonical JSON. The JSON object contains `request` with the exact four validated proposal strings, `principal`, `facts` with all four owner values and `receipt` with every returned field except `digest`. Serialization uses sorted keys, ASCII escaping, compact comma and colon separators and rejects nonfinite numbers.

Transport IDs, envelope metadata, SDK configuration and callback information are excluded. Equivalent direct and native requests against the same selected head and owner bindings therefore have identical receipts. The digest binds the proposed request even when distinct proposals produce the same outcome. Retain the original proposal separately if later comparison is needed.

The digest is deterministic and unsigned. It provides neither public proof nor confidentiality. Low-entropy values may be guessed. Treat receipts as synthetic advisory records only.

## Concurrency scope

The regression suites use four workers, finite barrier waits and bounded result waits against a shared local SQLite store. Mixed synchronous and asynchronous calls use distinct requests and correlation IDs to detect cross-call result leakage. These tests exercise concurrent reads and a controlled activation boundary. They do not establish throughput, cancellation guarantees or a production concurrency limit. The host remains responsible for admission control and executor capacity.

## Verified local results

Windows Python 3.13, LangChain Core 1.9.6 and Pydantic 2.14.4: the original adapter passed 7 tests and 75 subtests but failed 20 independent runtime checks, including native ToolCall handling. The corrected adapter and Pydantic raw-object ingress fix passed the complete CFA suite: 208 tests and 2,152 subtests (9.25 seconds).

A separate local synthetic benchmark compiled the four existing public packs in financial, privacy, brand, system order and used a dedicated temporary SQLite policy head. Four worker threads each invoked 128 native ToolCall envelopes; all 512 returned the expected JSON receipt and exact correlation ID. Elapsed 0.876 seconds, about 584 calls/sec; p50 6.70 ms, p95 8.47 ms, p99 9.67 ms, maximum 10.62 ms. Compilation and setup excluded. This is a local microbenchmark, not production throughput or admission control.
