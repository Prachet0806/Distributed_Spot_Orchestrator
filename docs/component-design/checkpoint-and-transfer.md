# Checkpoint and transfer

## Purpose

Capture process state, persist and verify checkpoint artifacts, transfer them
to an eligible target, and restore under the correct execution identity.

## Responsibilities

- Invoke the pinned CRIU wrapper and journal externally visible operations.
- Track checkpoint lineage, epoch, durability, validation status and retention
  locks in metadata separate from checkpoint bytes.
- Encrypt stored data, verify part and whole-object hashes, and publish a
  manifest only after successful transfer.
- Stage target files without exposing partial artifacts; preserve the
  ownership and modes required by the supported restore contract.
- Report restore status and evidence to the coordinator and validator.

`DURABLE` means persisted and integrity-verified; it does not mean a restore was
validated. Retention cleanup must not remove artifacts referenced by active
plans or recovery.

## Failure handling

Interrupted/unknown dumps, upload or restore outcomes require status resolution.
Corrupt or mismatched artifacts cannot be activated. A restore failure before
fencing may allow verified source rollback; after fencing it requires forward
recovery or quarantine.

## Applicable contracts

Protocols #4, #6, #9–#11, #15; contract matrix C05, C07–C10, C13–C15, C17.

## Implementation

`orchestrator/checkpoint_manager.py`, `criu_handlers.py`, `transfer_manager.py`,
`storage/checkpoint_store.py`, `storage/s3_manager.py`, `worker/checkpoint_hooks.py`,
`worker/restore_guard.py`; exact manifest and retention decisions are in
[ADRs 013 and 016](../adr/README.md).
