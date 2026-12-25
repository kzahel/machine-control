# Linux Desktop

Topic: `linux-desktop`

Status: public desktop 0.5.4 includes signed Debian/AppImage packages for
x64 and ARM64. Focused ARM64 Debian indefinite-access, native semantic effect
and Stop acceptance passes on Ubuntu GNOME Wayland; earlier x64 coverage
remains. Signed ARM64 portal/browser/lifecycle release acceptance remains
separate from the unreleased evidence below. The unpublished
runtime/presentation candidate passes bounded x64 native acceptance in
[Tactical 111](../docs/tactical/111-linux-runtime-presentation.md).

**Current, unreleased (2026-11-04):** after bounded Windows and Mac gates,
[Tactical 155](../docs/tactical/155-linux-shared-surface-adoption.md) replaces the
ordinary companion's grant/admission/browser coordination with the same pinned
TypeScript child. Python retains GTK, AT-SPI, portal, native peers and session
facts. The read-only native observer, 43 real native handoff/portal checks,
29 Browser/lock/restart checks and native EOF/termination rendering gates
pass. Source `0435ccf` passes 30 Debian and 28 actual outer-AppImage Settings /
shipped-SDK checks, including an outside SDK effect. The final 53-case native
desktop suite passes without skips. Original package/helper state, owned cleanup,
Off and claim release are verified. The observer supplies only
active-console-bound health and opaque,
coalesced activity facts. It has no input/command API and does not replace
ordinary-user portal effects with appliance root virtual HID. Without a healthy
qualified feed, disruptive admission stays unavailable.

**Current, unreleased (2026-10-17):** The shared Settings option retains
previously approved browser access while the same console stays locked. It
defaults off, grants no authority itself, preserves consent expiry and exact
profile selection, and refuses desktop control and new approval. The shared
model includes supported CDP and page scripts in Browser permission. Unknown or
replaced session identity revokes. [Tactical 131](../docs/tactical/131-windows-linux-browser-while-locked.md)
owns implementation and bounded source-native acceptance.

**Decision:** Extend the shared Tauri settings and tray app with an ordinary-user
Linux companion. Reuse the owned AT-SPI facade, with compositor-mediated XDG
RemoteDesktop and ScreenCast consent for input and pixels. The dedicated
appliance's root virtual-HID broker is a separate profile and is never selected
by the desktop app.

**Current, unreleased:** GTK3 still fixes the Tauri dependency graph to GLib
0.18. The [local compatibility backport](../desktop/vendor/glib/MACHINE-CONTROL.md)
applies the upstream `VariantStrIter` pointer-mutability fix while retaining
compatible types. The optimized iterator regression fails against upstream
0.18.5 on macOS and passes with the patch on macOS and
[Linux CI](https://github.com/kzahel/machine-control/actions/runs/40653259369).
This is library evidence, not new installed Linux desktop acceptance. Remove
the patch when the GTK/Tauri chain accepts a fixed upstream GLib release.

**Decision:** Start with Ubuntu 24.04 GNOME 46 Wayland. Report session, semantic,
capture, input, shortcut, and browser availability independently. KDE, wlroots,
X11, protected login/unlock, other users, and physical hardware require their
own evidence.

**Decision:** Preserve the compact Access, Permissions, Activity, and Settings
UX, native approval, scoped timed or operator-selected until-stopped grants,
Stop, expiry, own-interface protection,
session-loss revocation, and reference generations. Only the inherited operator
channel can arm or approve; same-user agents with shells are not contained.

**Decision:** Deliver Debian and AppImage packages. AppImage replacement uses
the existing signed Tauri updater. Linux joins the single desktop version,
required changelog, release script, manifest, downloads, and update service;
there is no Linux-only publication flow.

[Tactical 056](../docs/tactical/056-linux-desktop.md) owns initial acceptance;
[059](../docs/tactical/059-public-linux-desktop.md) owns exact-package retesting
and public six-platform publication.
[Linux resident control](linux-resident-control.md) owns appliance behavior;
[native distribution](native-distribution.md) owns release policy.

**Current:** Public 0.5.3 Debian x64 passes production YA verification and the
installed Python CLI's bounded native grant/portal/GTK effect/capture/restart
slice. [Installed agent CLI](installed-agent-cli.md) owns its evidence and
limits. The broader run's Stop-shortcut checkbox did not become checked under
isolated product state; startup/shortcut 0.5.3 parity is not inferred from the
accepted core slice or earlier package evidence.

**Current:** Exact signed public 0.5.0 x64 Debian/AppImage bytes pass native UI,
grant, portal, independent effect, restart, tray, and operator-loss acceptance. Signed
AppImage replacement passes tamper and active-access refusal, automatic relaunch
Off, stale generations, browser reconnect, and independent browser tasks.
Native lock revokes access and closes sharing. Reboot starts the exact app in
the background with access and sharing Off. Local and outside CLI routes reach
the same companion; the existing appliance smoke passes independently.

**Current:** Linux owns its opt-in XDG startup entry and GNOME Stop shortcut.
Foreign entries are preserved. The system Python companion uses clean library
search paths, and blocking operator IPC stays outside GTK's event thread.
Debian updates use the package manager; AppImage uses the signed updater.

**Current:** [Public downloads](https://machinecontrol.dev/downloads/) and
[desktop 0.5.4](https://github.com/kzahel/machine-control/releases/tag/desktop-v0.5.4)
serve both architectures. [Tactical 059](../docs/tactical/059-public-linux-desktop.md)
retains the earlier 0.5.0 production metadata and signed replacement acceptance.
Positive installed AppImage production-feed replacement to 0.5.4 remains
separate from authenticated production metadata and Debian acceptance.

**Open:** signed ARM64 release lifecycle, physical hardware, other compositors,
general multiple-monitor/scaling behavior, suspend/resume, arbitrary window activation, and
protected login/unlock need separate acceptance.

**Current, public 0.5.4:** the native operator supports **Until I turn it
off**, reporting `until_stopped` and null remaining seconds. Session loss still
revokes access; scopes, Stop and update exclusion remain enforced. Public
agent requests stay timed. Exact signed ARM64 Debian acceptance proves the
visible choice and status, null countdown, native semantic delivery, an
independent GTK fixture effect and Stop. [Tactical 091](../docs/tactical/091-desktop-until-stopped.md)
owns that focused evidence and unified publication. No new restart/reboot
persistence semantics are added.

**Current, development candidate:** Personal, Minimal and Appliance share the
ordinary-user resident and authorization. Provider work has bounded admission
and deadlines, with physical capacity retained for late completion. Native
approval and safety live independently of Settings; safety loss revokes access.
Disposable Settings, atomic preferences, local CLI recovery and temporary
profiles expiring on Restart pass x64 GNOME Wayland candidate acceptance.
[Runtime and presentation](runtime-and-presentation.md) owns the shared decision;
[Tactical 111](../docs/tactical/111-linux-runtime-presentation.md) owns exact-byte
qualification and open ARM64, publisher, installer/updater and physical gates.
No publication or installed replacement occurred.

**Current, development source:** an idle resident runs its safety checks every
ten seconds and on lock, switch and resume signals. A request that arrives while
idle waits for fresh checks. A shared screen is encoded only when captured, and a
Debian upgrade refreshes an activity observer the person installed. Measured in
an ARM64 VM; covered use, user switching and suspend are not yet checked live.
[Tactical 174](../docs/tactical/174-linux-idle-polling.md) owns the details.
