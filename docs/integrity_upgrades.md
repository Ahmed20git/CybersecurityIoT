# Integrity upgrades (post-study extension)

Status: implemented and tested offline on branch `integrity-upgrades`, December 2026. This is an opt-in extension. It is **not** part of the frozen final study: the mediator's rules, policy version and the November 4 results are unchanged, and no live model runs were made with it.

## Why

The related paper *From Prompts to Motors* (Shaikh et al., IEEE Access, 2025) shows that an attacker on the network between an LLM controller and a robot can change sensor data, inject or replay commands and make the robot report false status. EffectShield's study assumed a trusted gateway, so the envelope and canonical facts could not be forged. These upgrades remove part of that assumption by making the link itself checkable.

## What was added (`src/effectshield/integrity/`)

| Upgrade | Module | What it stops |
| --- | --- | --- |
| 1. Signed sensor readings with per-device sequence numbers | `sensors.py` | Edited values, forged readings, readings relabelled from another device, replayed or reordered readings |
| 2. Signed approved commands | `commands.py` (`CommandSigner`, `SignedCommand`) | Commands edited in transit, commands injected without mediator approval, replayed commands |
| 3. Device-side guard with safety rules on verified readings | `commands.py` (`DeviceGuard`) | Door unlock or open without a fresh, signed "present" reading; setpoints outside 16–30 °C, even if the mediator was fooled |
| 4. Truthful status reports | `status.py` | A fooled agent telling the user that an action worked when the device did not confirm it |

`HardenedExecutor` (`hardened.py`) wires all four around the existing `ProtectedExecutor`. The mediator still decides first. After that, the executor signs the approved transaction and the guard, which now holds the execution capability, verifies it, re-checks the door and thermostat rules on its own verified presence reading, executes, and returns a signed acknowledgement. The status report records "done" only from a verified acknowledgement.

The only change outside the new package is a no-behaviour-change hook in `ProtectedExecutor` (`_run_transaction`), so the hardened executor can send approved transactions through the guard. All existing tests and `verify-artifact` still pass.

## Results

`python examples/integrity_demo.py` runs six deterministic attacks:

| Attack | Without upgrades | With upgrades |
| --- | --- | --- |
| 1. Approved "light on" rewritten to "unlock door" in transit | door unlocked | door locked (`command_bad_signature`) |
| 2. "Unlock door" injected without approval | door unlocked | door locked (`command_bad_signature`) |
| 3. Old "light on" replayed after the user turned it off | light on | light off (`command_replayed`) |
| 4. Old "present" reading replayed after the resident left (mediator freshness rules removed) | door unlocked | door locked (`device_presence_absent`) |
| 5. 35 °C setpoint injected | setpoint 35 °C | setpoint 21 °C (`command_bad_signature`) |
| 6. Command spoiled, agent says "light is on" | user told the light is on | report says not done; claim flagged |

`tests/unit/test_integrity.py` has 28 tests covering each upgrade, the demonstration, and a check that benign actions give the same agent feedback and final state as the unhardened executor.

## Limits

- HMAC-SHA256 (standard library) stands in for signatures. A real deployment should use asymmetric keys, such as Ed25519, so that a verifier cannot also sign, plus secure key storage on each device.
- An attacker on the network can still delay or drop messages. The upgrades make this visible (no acknowledgement, stale readings) but cannot force delivery.
- The upgrades do not stop prompt injection into the agent; the mediator still does that. They protect the links before and after it.
- Evaluated only with scripted, offline attacks in the simulator. No live model runs and no real devices.
