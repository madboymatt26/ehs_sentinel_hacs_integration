# Maintained EHS Sentinel fork

Source of this component: `madboymatt26/ehs_sentinel_hacs_integration`, maintained
branch `sunhaven/main`. Fork release: **2.2.7**.
Upstream merge baseline: `echoDaveD/ehs_sentinel_hacs_integration` tag
`v2.2.6`, commit `762286c406238d6f93a0e4cfb9c06458981a9fbc`, by echoDaveD.
The fork's original baseline was
v2.0.2 (`af4783c8aaae8b0be80cdc8a1cea0b73f973fe32`).

The adjacent LICENSE reproduces upstream's abbreviated notice verbatim.
Upstream attribution, domain and stable naming/unique IDs are preserved.
Local patches add source freshness, strict readback, bounded transport and
resilient polling; they are not claimed to exist in upstream 2.0.2. Version
2.0.4 also marks periodic freshness publication as an event-loop callback;
2.0.3 failed real interval dispatch and must not be deployed.
See the fork's MAINTENANCE.md and immutable release for provenance/tests.

Version 2.2.7 merges upstream 2.2.6 and keeps the fork's freshness checks,
confirmed writes, legacy identities, entity enable rules, recorder efficiency and
statistics sensors. Restored values stay unavailable until received live.
No installation or restart is part of this merge.

No house configuration, credentials, account storage, packet logs or FSV
backups are included. Publication is not physical commissioning or permission
to send commands, import FSVs, change write mode or restart an installation.
