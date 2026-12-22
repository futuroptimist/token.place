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

NSIS restores a remembered installation destination without checking whether the runtime can operate there. The temporary directory was a registered installation, not merely an orphaned shortcut. The existing runtime guard detected the invalid destination only after installation. Hosted tests that supplied an explicit durable path did not exercise an installer inheriting a remembered temporary path. Package validation proved artifact integrity, not correct migration on an existing Windows installation.

## Fix and prevention (pending)

- **Prevent:** Reject temporary destinations before either installer format modifies or removes an installation. Keep the runtime refusal and installer ownership checks; do not silently take over a different installation. [Private tracking: K-523](https://kepler-projects.futuroptimist.chatgpt.site/#K-523).
- **Detect:** Keep routine installer, packaging, and GPU test destinations durable and isolated. Add a separate regression for a remembered or registered temporary directory, including the ordinary EXE flow without an explicit destination. Verify refusal preserves existing files and registration. [Private tracking: K-524](https://kepler-projects.futuroptimist.chatgpt.site/#K-524).
- **Detect:** Validate the proposed change on physical Windows before merge with an isolated fixture. Verify safe handling of the remembered temporary target, durable installation and launch, preservation of existing models and settings, successful Start Operator using the packaged runtime, and supported EXE/MSI upgrade and downgrade paths. Check the exact app version and durable installed executable, registry, and shortcut identity. [Private tracking: K-525](https://kepler-projects.futuroptimist.chatgpt.site/#K-525).
- **Mitigate:** Give users an actionable way to recover to a verified durable destination without automatically claiming another installation or altering models and settings. [Private tracking: K-526](https://kepler-projects.futuroptimist.chatgpt.site/#K-526).
- After review and merge, build and validate a new candidate without publishing. Publication remains a separate decision. [Private tracking: K-370](https://kepler-projects.futuroptimist.chatgpt.site/#K-370).

No fix or successful device retest is claimed in this entry.
