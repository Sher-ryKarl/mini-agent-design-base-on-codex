# ResearchOS Adapter Boundary

The standalone package contains only provider-neutral execution primitives.
ResearchOS remains the authority for scientific contracts, permissions,
sealed-data policy, evidence direction, and Memory/Skill governance.

An integration should pass a redacted contract/context bundle into the runtime
and receive a receipt plus artifact locator. It must not allow a worker result
to mutate ResearchOS authority or canonical Memory automatically.

The SQLite ledger is the runtime source of execution state. JSONL export is a
replay/backup projection. `UNKNOWN` is terminal for automation and requires an
explicit, separately identified policy decision before any new Attempt.
