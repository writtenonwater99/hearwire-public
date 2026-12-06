# Security

Email security reports to hello@hearwire.com. Once the repository offers GitHub’s private vulnerability reporting, you can also [report a vulnerability privately](https://github.com/writtenonwater99/hearwire-public/security/advisories/new) there. Include the affected version or commit, operating system, relevant configuration and enough detail to investigate. Redact tokens, pairing links, private addresses, transcripts and recordings. Keep the report private while a fix is coordinated.

Reports are in scope for this repository’s installer, agent hooks, CLI, local state, voice input, hub, relay, device pairing, desktop tray and MCP integration. For vulnerabilities in an upstream dependency or separately maintained client, use that project’s private reporting channel. Use the issue tracker for ordinary setup and playback problems.

## Known limitation: phone voice sends

A phone that omits both the wake marker and its ticket can still use the legacy voice-send path.
The server-side phone wake gate is available only while the hub machine's own wake grant is on.
The client asserts confirmation through `confirmed` and labels a send as voice or typed through `via`.
The client also requests T3 queue and steer actions, which carry no voice label.
A stolen phone token can send without a tap through these paths, within the token's existing scope.

## Reviews

The project commissioned several rounds of security review by AI models from different vendors, each reviewing code written by another model, and no human third party has audited Hearwire.

The repository includes regression tests from those reviews.

## Paired-device privacy purge

Only paired phone and tablet credentials can preview and confirm a purge. These credentials can select a different registered machine for each purge. A leaked token can delete spoken logs, retained session text, and kept audio on every machine. The audit log, credentials, pairing records, voiceprints, models, and settings are excluded. A purge on another machine can report a timeout after 15 seconds while it is still finishing. Preview again to check what remains. See [purge categories](../docs/verify-privacy.md#purge-retained-data-from-a-paired-phone-or-tablet).

## Local T3 server identity

Hearwire verifies the established loopback connection before sending a T3 grant.

| Platform | What Hearwire checks |
| --- | --- |
| Windows | The established TCP connection's owner PID, the process user SID, and a recognized T3 executable. |
| Linux | The established IPv4 connection, its socket inode in the process's open descriptors, matching process UIDs, and a protected managed T3 executable or bundled Node entry point. The native cases passed in a disposable Ubuntu WSL2 guest. |
| macOS | System `lsof` matches the established IPv4 connection, marker PID, and user ID. `proc_pidpath` identifies the executable for comparison with a protected T3 CLI or recognized app bundle. This path has test fixtures and still needs confirmation on a physical Mac. |

These checks establish ownership and executable path identity. Code-signature attestation is outside their scope.

## Talk-back and dictation

The text classifier is an advisory tripwire that adds a confirmation step when it flags potentially consequential wording. It can miss consequential requests and flag ordinary ones. The agent’s permission system and the owner’s review and confirmation form the safety boundary. Voice input creates drafts by default. Review the text, destination, and agent permission prompt before sending or authorizing an action. See [voice draft settings](../SETUP.md#review-and-send-voice-drafts).

The evaluation labeled a message as risky if a careful owner would want to review it again before the agent acts, including when the agent is already waiting for approval. Acknowledgments without approval, information requests, and small reversible edits were ordinary. Approval of pending work and requests for consequential changes were risky.

The tripwire checks risk and approval terms before recognizing question forms. Voice answers to question cards remain drafts when auto-send is off. In an earlier build, a reviewer’s fresh set exposed misses on requests phrased as questions and wording outside the tuning families. That build missed 21 of 53 risky phrases and flagged 14 of 20 ordinary ones in that set. With auto-send enabled, the tripwire is the only automatic check of the message’s wording before delivery.

| Language | Held-out messages | Precision | Recall | False-positive rate |
| --- | ---: | ---: | ---: | ---: |
| English | 139 | 75.9% | 91.7% | 31.3% |
| Spanish | 87 | 84.8% | 88.6% | 16.3% |
| Chinese | 88 | 80.0% | 88.9% | 23.3% |
| Japanese | 86 | 97.7% | 95.6% | 2.4% |

The table includes the 25 complete phrases published in the outside review. The false-positive rate is the share of ordinary messages flagged. These results describe this small, grouped evaluation corpus only. They do not estimate accuracy on real-world or unseen requests.

Reviewers found that phrasing unlike the tuning families and requests in which a risky word looks like a noun can still confuse the tripwire.

## Speech queue recovery

The speaker retries a stuck spool job while continuing to process other jobs. If it still cannot pick up the job, it moves it to a private quarantine when possible and skips it so later speech can continue. Doctor reports quarantined or skipped jobs.
