# FPT Ulmo.5 + December security candidate (2026-12-25)

Isolated branch `upgrade/ulmo5-fpt-20261225`, not a downgrade of the existing Verawood build refs. Base FPT `320efc7ae18dec68ec50f754bd04935e81d7fc58`, official Ulmo.4 `46c543590c78aa1bfa846d47a4f1c5c6ec388490`, Ulmo.5 tag `e8e829e31c68140bdcdc78ee08a43fe2be6530a7`, official `release/ulmo` `084e5fed241883b30fd457690cb47601931435c2` with December security fixes. PR #6 merged 38 upstream commits, 73 changed files. Tutor 21.0.11, tutor-mfe 21.0.3, tutor-indigo 21.2.1. Common MFE tag release/ulmo.5; source-mounted LMS/CMS uses the FPT candidate (includes later upstream security patches). No major downgrade on a Verawood runtime.

Learning branch with the same name in thaipro23/frontend-app-learning at 60ae53f1e930c29b85b809105d989adf20b00717, tree c8d804c1ec0627c502d3332e168e434d05348233. Header 8.2.1 and footer 14.9.5 pinned using resolved artifacts from the FPT production MFE lockfile; required notifications dependencies ported. CI ran npm ci, lint, type checks, Jest (774 passed, 3 skipped) and webpack (2 warnings). Ulmo navigation and sidebar remain; port confirmed-attempt remount, timer and styles from FPT Verawood. Backport changed Unit Reset 0.4.20 and connector Studio files from 5166d6c16ea547997204428db5d29dae63434367. The build branch adds connector 0.1.21 and supports start-based cooldown for new timed Finals. Existing attempts retain their previous rules. See [Quiz and Final](FPT_CMS_QUIZ_PERFORMANCE.md). FPT Indigo/Authn/Authoring patches preserved from Ulmo baseline. Separate perfect-pass branch not merged: grading behavior is outside this update.

## Isolated build on Linux or WSL

Check out full clones of CMS-FPT as edx-platform and frontend-app-learning side by side, both on `build/production-ulmo`. Keep Git history for the security ancestry check. Use a separate Tutor 21 virtual environment with Docker, explicit TUTOR_ROOT and TUTOR_PLUGINS_ROOT, and initialized config.yml for Ulmo with mfe and indigo enabled. Configure the test MinIO endpoint and buckets, FPT_MINIO_ENABLED and FPT_REPORT_PROXY_ENABLED for the required storage checks. Keep credentials outside Git. From edx-platform run

```bash
export FPT_ULMO_BUILD_ONLY=1
export FPT_LEARNING_REPO="$(realpath ../frontend-app-learning)"
export FPT_LEARNING_BRANCH=build/production-ulmo
bash scripts/fpt-ulmo-upgrade.sh && bash scripts/fpt-ui-build.sh
```

This path links the FEID, external MinIO, Connector, Unit Reset and Indigo plugins in the isolated Tutor root. It does not roll out the images. Test connector 0.1.21 and updated Unit Reset across all LMS and Studio pods before activating the corresponding Dash features.

## Gate before publishing
- Fresh isolated Python virtualenv and Tutor roots; no production secrets or database. Verify actual target is still Ulmo. Never downgrade Verawood.
- Install pinned Tutor packages, validate build mounts and FPT header/footer slots, render Authn/Studio and LMS/CMS settings. Verify build can consume updated dependencies and any Tutor patches.
- Run static plugin checks and Learning unit/build checks; test FEID/SSO, completion, grades, Quiz and Final retake, two tabs, timeout, image and question export/publish, analytics events and MinIO. Full Docker build/UAT required. Do not use old clean-rebuild or --restart scripts against production during validation.
- Build openedx/mfe locally on test or personal Linux/WSL. Push immutable images only after successful validation. Dash-CMS uses its own Jenkins build or local pipeline. Keep backup and digest. No production rollout in this PR.

This is an integration candidate, not a certified production release. No real cluster or image build verified here.

## Earlier CI findings and build safety

CI: npm ci succeeded; initial Learning lint failed. Timer formatting and prop declarations updated, CI rerun required. First full core CI also reported existing style failures and MySQL client library mismatch on lint runners. Install system MySQL development libraries and build mysqlclient from source in the pylint CI job, with import check. No change to database runtime. FPT build-only path rejects --restart and guard bypasses. Correct stale active-session build marker to confirmed-attempt nonce. Check actual HTML references to local JS/CSS in copied MFE image for Authn, dashboard, Learning and Authoring. This is a static verification, not proof of rendered pages.

### Browser acceptance on isolated UAT (mandatory before Harbor/production)

Use the real built image, same proxy paths and HTTPS origins as planned deployment. Open Authn, learner-dashboard, Learning with a test account and mapped course, and Studio Authoring with a test staff account. For each, check DevTools Console for uncaught errors, failed dynamic imports/ChunkLoadError, and Network for 404/5xx scripts or wrong MIME type (HTML instead of JS). Verify actual visible heading/navigation/content, not merely HTTP 200. Test hard refresh, deep link, transition from old cached assets, logout/login, light/dark, video, timed Quiz and Final Test, and a confirmed reset with new nonce. Check each backend readiness and CORS/CSRF, OAuth redirect, cookie scope, API host and plugin endpoints. Capture screenshot and browser errors for each route. Use new immutable image tags, retain the prior image digests. If any check fails, block publish/deploy. Do not claim browser smoke has run unless evidence is recorded.

Learning rerun passed ESLint and TypeScript but Jest could not find ts-jest (previously transitively installed by the old footer). Pinned direct dev dependencies ts-jest 29.3.2 and jest-environment-jsdom 29.7.0, update tree guard. CI rerun required. npm ci audit reported 114 vulnerabilities including 5 critical across the complete graph: triage production-only audit and remediate exploitable high/critical issues before release; do not use npm audit fix --force. Commit lint also failed due to upstream HTTP 503; not a reason to waive validation.

Follow-up: Learning test bootstrap now configures analytics service (production already initializes it). Remove outer distribution package markers that shadow installed packages, retain nested test packages, run actual pytest plugin tests including analytics. Rebuild CI mysqlclient for migrations/static jobs. Prewarm ItemBank structural fixture without creating learner selection; preserve no-write assertion. No production runtime changes from these CI fixes.

## Public registration

Both production settings modules set `ALLOW_PUBLIC_ACCOUNT_CREATION = False` after loading YAML. The shared RegistrationView rejects public POST requests before validation and account creation, even when a site permits signup. A separate feature flag for disabling password login is unchanged. Existing users, Django admin and signed connector provisioning retain their existing paths.

Rebuild the openedx image and roll out both LMS and Studio. On isolated UAT check the effective Django setting and FEATURES value are both False, including any deployment overrides. With empty forms, expect HTTP 403 and registration-disabled for create_account and both v1/v2 registration routes under api/user and user_api. Confirm no account is written. Check an existing FEID/Google login and authorized admin and Dash provisioning separately. Keep prior image digests for rollback. Reverting to an older image may reopen registration.
