# 2026-12-21 Windows desktop installer reused a temporary destination

## Summary

The unpublished Windows v0.1.25 candidate installed into a temporary test directory and launched from there. The desktop correctly refused to start bundled Python from a temporary location. This is a candidate acceptance incident, not a production relay outage.

## Impact

On the Windows acceptance machine, Start Operator failed with `desktop_python_runtime_invalid` at `bundled_runtime_resolution`, categorized as `bundled_runtime_temporary_installation`. The durable v0.1.17 executable remained unchanged. No new release was published; this evidence does not establish impact on existing production installations.

## Timeline

- **October 18:** [#1924](https://github.com/futuroptimist/token.place/pull/1924) added the runtime refusal after a v0.1.24 temporary candidate installation exposed an incomplete bundled runtime.
- **October 19 (Pacific):** [#1926](https://github.com/futuroptimist/token.place/pull/1926) documented that NSIS reused a destination remembered from temporary installer validation. The change made the test harness choose a durable destination explicitly; it did not change the installer's remembered-path behavior. See [the original failed run](https://github.com/futuroptimist/token.place/actions/runs/39344498944).
- **December 21 (Pacific):** [Dry run #1403](https://github.com/futuroptimist/token.place/actions/runs/50767815438) passed hosted packaging. The Windows archive and both installers matched the recorded digests and build manifest for source `19b4953`. On the acceptance machine, the EXE in-place attempt installed v0.1.25 into a prior temporary test directory. Both installer finish and the updated Start Menu shortcut launched that copy. Read-only inspection confirmed that the remembered path and the uninstall registration both pointed to the temporary location.

The initial uninstall-first attempts for both formats failed; later attempts succeeded. The observed ownership refusal does not establish why the first attempts failed or show that the intentional legacy uninstall safeguards were wrong. The start date of the underlying installer behavior is unknown.

## Root cause and coverage gap

NSIS restores a remembered installation destination without checking whether the runtime can operate there. The temporary directory was a registered installation, not merely an orphaned shortcut. The existing runtime guard detected the invalid destination only after installation. Hosted tests that supplied an explicit durable path did not exercise an installer inheriting a remembered temporary path. The October change isolated test installs by supplying a destination explicitly; it left the installer fallback unchanged. The December recurrence is consistent with that coverage gap. The record does not establish which earlier run first wrote the directory on the acceptance machine.

The remembered location selects a destination; the uninstall registration identifies an installed instance; the shortcut only launches a target. In December all three pointed to the temporary copy. Removing a shortcut or clearing a remembered hint alone is not equivalent to uninstalling the registered instance. Recovery must establish exact instance ownership and use supported cleanup for that instance, then verify its corresponding registration and shortcuts. Ambiguous ownership should stop recovery before mutation. Do not delete registry keys or directories by name, reuse an occupied destination without verified ownership, or remove shared model and settings data.

## Evidence at a glance

| Source | Version / artifact | Path class | Observed result |
| --- | --- | --- | --- |
| [October #1924](https://github.com/futuroptimist/token.place/pull/1924) | v0.1.24 candidate incident | Temporary candidate installation | Bundled runtime failed; the follow-up added the temporary-path refusal. |
| [October hosted failure](https://github.com/futuroptimist/token.place/actions/runs/39344498944) and [#1926](https://github.com/futuroptimist/token.place/pull/1926) | v0.1.25 Windows packaging and identity harness | Remembered temporary destination | Installer reused the destination and runtime refused; the harness fix explicitly selected durable paths. |
| [December dry run #1403](https://github.com/futuroptimist/token.place/actions/runs/50767815438) | Unpublished v0.1.25, source `19b4953`; Windows ZIP, EXE and MSI | Artifact validation, not an existing installation | Packaging passed; the archived and extracted artifacts matched recorded checksums. |
| December physical Windows acceptance | v0.1.25 EXE in-place install; durable v0.1.17 copy | Registered temporary destination vs. durable directory | Finish and Start Menu launched the temporary copy; Start Operator refused, and the durable executable remained unchanged. |

The reproduced mechanism is remembered-path reuse. The originating write on the acceptance machine, first failure date, and cause of the initial uninstall-first failures remain unknown.

## Fix and prevention (pending)

- **Prevent:** Reject temporary destinations before either installer format modifies or removes an installation. Keep the runtime refusal and installer ownership checks; do not silently take over a different installation. [Private tracking: K-523](https://kepler-projects.futuroptimist.chatgpt.site/#K-523).
- **Detect:** Keep routine installer, packaging, and GPU test destinations durable and isolated. Add a separate regression for a remembered or registered temporary directory, including the ordinary EXE flow without an explicit destination. Verify refusal preserves existing files and registration. [Private tracking: K-524](https://kepler-projects.futuroptimist.chatgpt.site/#K-524).
- **Detect:** Validate the proposed change on physical Windows before merge with an isolated fixture. Verify safe handling of the remembered temporary target, durable installation and launch, preservation of existing models and settings, successful Start Operator using the packaged runtime, and supported EXE/MSI upgrade and downgrade paths. Check the exact app version and durable installed executable, registry, and shortcut identity. [Private tracking: K-525](https://kepler-projects.futuroptimist.chatgpt.site/#K-525).
- **Mitigate:** Give users an actionable way to recover to a verified durable destination without automatically claiming another installation or altering models and settings. [Private tracking: K-526](https://kepler-projects.futuroptimist.chatgpt.site/#K-526).
- After review and merge, build and validate a new candidate without publishing. Publication remains a separate decision. [Private tracking: K-370](https://kepler-projects.futuroptimist.chatgpt.site/#K-370).

### Completion evidence

| Action | Evidence required before closing |
| --- | --- |
| Prevent temporary installs | Reviewed commit and exact-head EXE/MSI results showing temporary targets refused before file, registration, or uninstall mutations; ordinary durable targets still accepted. |
| Detect in automation | Exact-head job receipt from an isolated fixture showing the ordinary EXE flow without a destination override, a registered remembered temporary target, and before/after checks for preserved files and registration. Routine packaging and GPU fixtures use separate durable destinations. |
| Detect on physical Windows | Redacted exact-candidate receipt identifying source, installer checksum, installed app version and durable executable/registration/shortcut agreement. Record Start Operator outcome, supported upgrade and downgrade results, and settings/model preservation. |
| Mitigate | Reviewed recovery guidance plus an isolated recovery receipt showing verified ownership, supported cleanup, preserved data, and launch from the recovered durable installation. |
| Rebuild without publishing | Exact-source build-only run link, signed artifact identities and hashes, and candidate validation results; publishing stays separate. |

No fix or successful device retest is claimed in this entry.
