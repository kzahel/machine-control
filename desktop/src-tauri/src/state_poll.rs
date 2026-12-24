//! Pace of the shared app's status and update loops.
//!
//! While the resident is in use, or Settings is open, the loops run each
//! second. Otherwise the macOS resident reports changes itself, and the loops
//! only look every ten seconds in case a report was lost. The Windows and
//! Linux residents do not report changes yet, so there they stay at a second.
use std::sync::{Condvar, Mutex, MutexGuard};
use std::time::Duration;

const FAST: Duration = Duration::from_secs(1);
const IDLE: Duration = if cfg!(target_os = "macos") {
    Duration::from_secs(10)
} else {
    FAST
};

/// One lock for both values: what a loop read is only comparable with the
/// changes counted at the same moment.
struct State {
    changes: u64,
    in_use: bool,
}
struct Cadence {
    state: Mutex<State>,
    woken: Condvar,
}
static CADENCE: Cadence = Cadence::new();

impl Cadence {
    const fn new() -> Self {
        Self {
            state: Mutex::new(State {
                changes: 0,
                in_use: true,
            }),
            woken: Condvar::new(),
        }
    }
    fn lock(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(|error| error.into_inner())
    }
    fn changed(&self, used: bool) {
        let mut state = self.lock();
        state.changes = state.changes.wrapping_add(1);
        state.in_use |= used;
        drop(state);
        self.woken.notify_all();
    }
    /// `seen` is the number of changes known before the state was read. An idle
    /// result from before a later change is dropped; that change makes the
    /// caller's next wait return at once, so it reads the state again.
    fn report(&self, in_use: bool, seen: u64) {
        let mut state = self.lock();
        if state.in_use == in_use || (!in_use && state.changes != seen) {
            return;
        }
        state.in_use = in_use;
        drop(state);
        self.woken.notify_all();
    }
    /// Waits until idle time is over, something changed, or use began.
    fn wait_idle(&self, seen: u64, idle: Duration) -> u64 {
        let (state, _) = self
            .woken
            .wait_timeout_while(self.lock(), idle, |state| {
                state.changes == seen && !state.in_use
            })
            .unwrap_or_else(|error| error.into_inner());
        state.changes
    }
}

/// Wake idle loops now. Safe from any thread, including the main one.
pub fn changed() {
    CADENCE.changed(false);
}

#[cfg(target_os = "macos")]
pub extern "C" fn resident_changed() {
    CADENCE.changed(true);
}

pub fn in_use() -> bool {
    CADENCE.lock().in_use
}

/// Whether the status loop must look again in a second.
pub fn needs_fast(state: &serde_json::Value, settings_open: bool) -> bool {
    settings_open || state["polling"] == true || state["pending"]["id"].is_string()
}

/// One loop's view of the changes it has already handled.
#[derive(Default)]
pub struct Pace(u64);
impl Pace {
    pub fn wait(&mut self, fast: bool) {
        self.0 = if fast {
            // The state read after this covers every change so far.
            std::thread::sleep(FAST);
            CADENCE.lock().changes
        } else {
            CADENCE.wait_idle(self.0, IDLE)
        };
    }
    /// Tells the other loops what this one read after its last wait.
    pub fn report(&self, in_use: bool) {
        CADENCE.report(in_use, self.0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Instant;

    const LONG: Duration = Duration::from_secs(30);
    const SHORT: Duration = Duration::from_millis(50);

    #[test]
    fn loops_are_fast_only_while_used() {
        use serde_json::json;
        assert!(!needs_fast(&json!({"polling": false}), false));
        assert!(needs_fast(&json!({"polling": true}), false));
        assert!(needs_fast(&json!({"polling": false}), true));
        assert!(needs_fast(&json!({"pending": {"id": "request"}}), false));
    }

    #[test]
    fn an_idle_result_from_before_a_change_is_dropped() {
        let cadence = Cadence::new();
        cadence.report(false, 0);
        assert!(!cadence.lock().in_use);
        // The status loop reads an idle state, then the resident turns active.
        let seen = cadence.lock().changes;
        cadence.changed(true);
        cadence.report(false, seen);
        assert!(cadence.lock().in_use, "A stale result hid a new use");
        // Its next wait returns at once, and what it then reads counts.
        let start = Instant::now();
        let seen = cadence.wait_idle(seen, LONG);
        assert!(start.elapsed() < LONG / 3);
        cadence.report(false, seen);
        assert!(!cadence.lock().in_use);
    }

    #[test]
    fn an_active_result_is_never_dropped() {
        let cadence = Cadence::new();
        cadence.report(false, 0);
        cadence.changed(false);
        assert!(!cadence.lock().in_use);
        cadence.report(true, 0);
        assert!(cadence.lock().in_use);
    }

    #[test]
    fn a_new_use_wakes_a_loop_that_already_handled_the_change() {
        // Settings opens: the update loop wakes first, still sees idle and
        // waits again. The status loop's result must wake it once more.
        let cadence = Cadence::new();
        cadence.report(false, 0);
        cadence.changed(false);
        let start = Instant::now();
        std::thread::scope(|scope| {
            let updates = scope.spawn(|| {
                let seen = cadence.wait_idle(0, LONG);
                cadence.wait_idle(seen, LONG)
            });
            std::thread::sleep(SHORT);
            cadence.report(true, 1);
            assert_eq!(updates.join().unwrap(), 1);
        });
        assert!(start.elapsed() < LONG / 3);
    }

    #[test]
    fn idle_wait_ends_on_a_change_and_never_misses_an_earlier_one() {
        let cadence = Cadence::new();
        cadence.report(false, 0);
        cadence.changed(false);
        let start = Instant::now();
        // A change from before the wait began must not be slept through.
        let seen = cadence.wait_idle(0, LONG);
        std::thread::scope(|scope| {
            scope.spawn(|| {
                std::thread::sleep(SHORT);
                cadence.changed(false);
            });
            assert_eq!(cadence.wait_idle(seen, LONG), seen + 1);
        });
        assert!(start.elapsed() < LONG / 3);
        // With nothing new, the slow check still happens.
        let start = Instant::now();
        cadence.wait_idle(seen + 1, SHORT);
        assert!(start.elapsed() >= SHORT);
    }
}
