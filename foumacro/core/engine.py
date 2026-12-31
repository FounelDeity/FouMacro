"""The runner. One worker drives the game, one monitor watches it, and neither can leave a key held down.

    monitor thread   scan the screen, follow Roblox's log, call stalls and disconnects   (never sends input)
    worker thread    plan -> take the next task -> run it inside an input transaction     (the only one that does)
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field

from . import performance
from .clock import Clock
from .cooldowns import CooldownManager
from .errors import Cancelled, FocusLost, NeedsRejoin, NotReady, StepFailed
from .health import Health, Look
from .profiler import span
from .state import State, StateMachine
from .tasks import Task, TaskContext, TaskQueue
from .token import CancelToken
from .watchdog import Watchdog
from .world import World

log = logging.getLogger("foumacro.engine")

STUCK_WORKER_S = 15.0       # a cancelled step that still hasn't let go: the worker is replaced
FOCUS_RETRY_S = 3.0
BACKOFF_S = 15.0
RECOVERY_LIMIT_S = 60.0
TITLE = "On the title screen"               # the same words reconnect/manager.py goes by


@dataclass
class Services:
    """Everything the engine and the routines use to see and touch the outside world. Tests pass in fakes."""

    windows: object = None
    frames: object = None
    points: object = None
    matcher: object = None
    ocr: object = None
    detector: object = None
    alerts: object = None
    stats: object = None
    recovery: object = None             # .run(ctx, level)
    reconnector: object = None          # .run(ctx, why)
    cooldowns: object = None            # CooldownManager
    extra: dict = field(default_factory=dict)


class Engine:
    def __init__(self, cfg, bus, clock: Clock, guard, lease, services: Services, routines=()):
        self.cfg, self.bus, self.clock = cfg, bus, clock
        self.guard, self.lease, self.services = guard, lease, services
        self.queue = TaskQueue()
        self.world = World()
        self.watchdog = Watchdog(clock, cfg.get("watchdog.timeout_s"), cfg.get("watchdog.diff"))
        self.cooldowns = services.cooldowns or CooldownManager(clock)
        self.health = Health(clock, cfg, bus)
        self.routines = list(routines)
        self.machine = StateMachine(self._state_changed)
        self.started_at = 0.0
        self.phase = ""
        self.step_name = ""
        self._token: CancelToken | None = None
        self._cancelled_at = 0.0
        self._reconnect_why = ""
        self._gen = 0                   # goes up when a worker is retired; a retired worker ends at its next look
        self._worker: threading.Thread | None = None
        self._monitor: threading.Thread | None = None
        self._quit = threading.Event()
        self._wake = threading.Event()  # something changed: whoever waits for work looks again at once
        self._lock = threading.RLock()
        self._plan_lock = threading.RLock()
        self._stopping_at = 0.0
        self._test_only = False
        self._titles = 0
        self._resting = False           # paused by the breaker, not by you
        self._skipped: dict[str, str] = {}

    # ================================================================ commands (any thread)
    @property
    def state(self) -> State:
        return self.machine.state

    def start(self, threaded: bool = True) -> bool:
        with self._lock:
            if not self.machine.can(State.STARTING):
                return False
            self._gen += 1
            self._reset_run()
            self.guard.unlock()
            self.machine.to(State.STARTING)
            log.info("Started")
            self.bus.emit("run", what="started")
            if threaded:
                self._spawn_worker()
        return True

    def pause(self, why: str = "Paused by you") -> bool:
        with self._lock:
            if not self.machine.can(State.PAUSED):
                return False
            self._resting = False
            self.machine.to(State.PAUSED, why)
            self._cancel("pause")
        self.guard.release_all()
        log.info("Paused: %s", why)
        return True

    def resume(self) -> bool:
        with self._lock:
            if self.state is not State.PAUSED:
                return False
            self.world.moved()          # you may have walked off: nothing about the position is trusted
            self.health.fresh()
            self.guard.unlock()
            self.machine.to(State.RUNNING)
        log.info("Resumed")
        return True

    def restart(self) -> bool:
        """Start while halted: from the beginning, with an empty list."""
        with self._lock:
            if self.state is not State.PAUSED:
                return False
            self._reset_run()
            return self.resume()

    def stop(self, why: str = "Stopped by you") -> bool:
        with self._lock:
            if not self.machine.can(State.STOPPING):
                return False
            self.machine.to(State.STOPPING, why)
            self._stopping_at = self.clock.now()
            self._cancel("stop")
            alone = self._worker is None or not self._worker.is_alive()
        self.guard.release_all()
        log.info("Stopping: %s", why)
        if alone:
            self._finish()
        return True

    def kill(self, why: str = "Emergency stop") -> None:
        """Everything up, now. The guard is locked first, so nothing can be pressed after the release."""
        self.guard.kill()
        with self._lock:
            self._gen += 1
            self._cancel("kill")
            self.queue.clear()
            self._reconnect_why = ""
            was = self.machine.active or self.state is State.STOPPING
            self.machine.to(State.KILLED, why)
        self.watchdog.disarm()
        self.guard.kill()               # once more, for a press that was already on its way
        log.warning("%s: all keys released, queue cleared", why)
        if was:
            self.bus.emit("run", what="killed")

    def request_reconnect(self, why: str) -> None:
        """Called by the monitor (disconnect, crash) or by a step that gave up."""
        with self._lock:
            if self._reconnect_why or self.state not in (State.STARTING, State.RUNNING, State.RECOVERING):
                return
            problem = self._cannot_reconnect()
            self.bus.emit("connection", what="lost", why=why)
            if problem:
                log.warning("%s. Not reconnecting: %s", why, problem)
                self.pause(f"{why}. {problem}")
                return
            log.warning("%s. Rejoining the private server", why)
            self._reconnect_why = why
            self._cancel("disconnect")
            self._wake.set()

    def test_reconnect(self) -> None:
        """The Test launch button: run the reconnect flow now, from any state that allows it."""
        if not self.machine.active and not self.start():
            return
        with self._lock:
            self._reconnect_why, self._test_only = "Test launch", True
            self._cancel("disconnect")

    def shutdown(self) -> None:
        self._quit.set()
        if self.machine.active or self.state is State.STOPPING:
            self.kill("App closed")
        else:
            self.guard.release_all()
        for t in (self._worker, self._monitor):
            if t is not None and t.is_alive() and t is not threading.current_thread():
                t.join(2.0)

    def clear_queue(self) -> None:
        self.queue.clear()

    # ================================================================ worker
    def _spawn_worker(self) -> None:
        self._worker = threading.Thread(target=self._loop, args=(self._gen,), name=f"worker-{self._gen}", daemon=True)
        self._worker.start()

    def _loop(self, gen: int) -> None:
        try:
            while gen == self._gen and self.machine.active:
                try:
                    self.step()
                except Exception:       # a bug in one pass must not end the run in silence
                    log.exception("The runner hit an unexpected error")
                    self.guard.release_all()
                    self.clock.sleep(1.0)
        finally:
            if gen == self._gen and self.state is State.STOPPING:
                self._finish()

    def step(self) -> None:
        """One pass of the runner."""
        st = self.state
        if st is State.PAUSED:
            self._rest(1.0)
            return
        if not self.machine.active:
            return
        if self._reconnect_why:
            self._reconnect()
            return
        if st is State.STARTING:
            self._begin()
            return
        self._plan()
        task = self.queue.pop_due(self.clock.now())
        if task is None:
            self._set_phase("Waiting for the next task")
            self._rest(0.5)
            return
        self._execute(task)

    def _rest(self, seconds: float) -> None:
        """Nothing to do: asleep until something changes, or until the timers are worth another look."""
        if self.clock.wait(seconds, self._wake):
            self._wake.clear()

    def _begin(self) -> None:
        if self.services.windows.find() is None:
            if self._cannot_reconnect():
                self.stop("Roblox isn't open. Open Sol's RNG and press Start, or add your private server link")
                return
            self._reconnect_why = "Roblox is not open"
            return
        self._to_running()

    def _plan(self, urgent_only: bool = False) -> bool:
        """Let every routine that is on, ready and not in line yet add its task. True if something was added."""
        with self._plan_lock:
            return self._plan_locked(urgent_only)

    def _plan_locked(self, urgent_only: bool) -> bool:
        now, added = self.clock.now(), False
        for r in self.routines:
            if urgent_only and not r.urgent:
                continue
            if not r.enabled(self.cfg) or self.queue.has(r.key):
                continue
            missing = r.missing(self)
            if missing:
                if self._skipped.get(r.key) != missing:
                    self._skipped[r.key] = missing
                    log.warning("%s is on but can't run: %s", r.title, missing)
                    self.bus.emit("skipped", key=r.key, why=missing)
                continue
            if self._skipped.pop(r.key, None):
                self.bus.emit("skipped", key=r.key, why="")
            task = r.plan(self, now)
            if task is not None and self.queue.push(task):
                self._wake.set()
                self.bus.emit("queue")
                added = True
        return added

    def _execute(self, task: Task) -> None:
        now = self.clock.now()
        with self._lock:                # a stop between the pop and here must win
            if not self.machine.active or self.state is State.PAUSED or self._reconnect_why:
                self.queue.requeue(task, now)
                return
            token = self._token = CancelToken(task.key)
        ctx = TaskContext(self, task, token, self.clock)
        self._set_phase(task.title)
        self.bus.emit("task", what="started", key=task.key, title=task.title)
        ok, why = False, ""
        try:
            with self.guard.transaction(token):
                if task.needs_input:
                    self.lease.acquire(ctx)
                self.watchdog.arm()
                with span(task.title):
                    task.run(ctx)
            ok = True
        except Cancelled as e:
            why = e.reason
        except FocusLost as e:
            why = "focus"
            self._set_phase(str(e))
        except NeedsRejoin as e:
            why = "disconnect"
            self.request_reconnect(str(e))
        except NotReady as e:
            why = "not ready"
            log.warning("%s: %s", task.title, e)
        except StepFailed as e:
            why = "failed"
            log.warning("%s: %s", task.title, e)
        except Exception:
            why = "failed"
            log.exception("%s broke", task.title)
        finally:
            self.watchdog.disarm()
            self.guard.release_all()
            with self._lock:
                if self._token is token:
                    self._token = None
        self._settle(task, ok, why, token)

    def _settle(self, task: Task, ok: bool, why: str, token: CancelToken) -> None:
        """What becomes of a task that ended: done, back in line, or dropped. Never two copies of it."""
        now = self.clock.now()
        self.bus.emit("task", what="done" if ok else "ended", key=task.key, title=task.title, why=why)
        routine = next((r for r in self.routines if r.key == task.key), None)
        if ok:
            self.health.worked(task.key)
            self.queue.finish(task)
            if routine:
                routine.done(self, now)
        elif why in ("stop", "kill"):
            self.queue.finish(task)
        elif why == "stall":
            log.warning("%s stalled: nothing changed for %d s", task.title, self.watchdog.timeout_s)
            self.world.moved()
            self._requeue_or_drop(task, routine, now, count=True)
            self._recover(task)
        elif why in ("pause", "disconnect", "preempt"):
            if why != "preempt":
                self.world.moved()
            self.queue.requeue(task, now)
        elif why == "focus":
            self.queue.requeue(task, now + FOCUS_RETRY_S)
        elif why == "not ready":
            self.queue.finish(task)
            if routine:
                routine.failed(self, now)
        else:
            self.world.moved()
            self._requeue_or_drop(task, routine, now, count=True)

    def _requeue_or_drop(self, task: Task, routine, now: float, count: bool) -> None:
        task.attempts += count
        if task.attempts < task.max_attempts:
            self.queue.requeue(task, now + BACKOFF_S * 2 ** (task.attempts - 1))
            return
        self.queue.finish(task)
        log.warning("%s given up after %d tries. It comes back on its normal timer", task.title, task.attempts)
        self.bus.emit("recovery", what="gave_up", title=task.title)
        if routine:
            routine.failed(self, now)

    # ================================================================ recovery and reconnect
    def look(self, task: Task | None = None, release: bool = True) -> Look:
        """The self-scan: what state is everything in right now? Sends nothing but key releases, and not even those when
        it is only to be shown."""
        quiet = self.watchdog.quiet_s
        since = self.clock.now() - self.guard.last_input
        step = self.step_name
        if release:
            self.guard.release_all()
        keys = tuple(self.guard.free_stuck(release))
        windows, snap = self.services.windows, self.services.detector.last
        w = windows.find()
        state = ("none" if w is None else "minimised" if w.minimized
                 else "hung" if getattr(windows, "hung", lambda h: False)(w.hwnd) else "ok")
        menu = ""
        if state == "ok" and self.services.recovery is not None and hasattr(self.services.recovery, "menu"):
            try:
                menu = self.services.recovery.menu(self)
            except Exception as e:              # a look must never be what breaks the run
                log.debug("Looking for open menus failed: %s", e)
        return Look(state, w is not None and windows.foreground() == w.hwnd, keys, snap.screen, snap.trouble, menu,
                    task.title if task else "", step, quiet, since)

    def _recover(self, task: Task) -> None:
        """Scan, find the cause, then the smallest fix for it. On its own token and with a time limit."""
        with self._lock:
            if self.state is not State.RUNNING:
                return
            self.machine.to(State.RECOVERING, task.title)
            token = self._token = CancelToken("recovery")
        self._set_phase("Finding out what went wrong")
        it, wait_s = self.health.choose(self.look(task), task.key, task.title)
        self.bus.emit("recovery", what="started", title=task.title, why=it.words, fix=it.fixed)
        if it.fix in ("pause", "rejoin", "start"):
            with self._lock:
                if self._token is token:
                    self._token = None
            self._to_running(only_from=State.RECOVERING)
            if it.fix == "pause":
                self._break(it)
            elif it.fix == "start":
                self._reconnect_why = TITLE
            else:
                self.request_reconnect(f"{task.title} stayed stuck after {it.tries - 1} fixes. {it.words}" if it.tries > 1 else it.words)
            return
        self._set_phase({"popups": "Closing what is open", "focus": "Bringing Roblox to the front",
                         "wait": "Giving the game a moment"}.get(it.fix, "Resetting the character"))
        ctx = TaskContext(self, Task("recovery", "Recovery", lambda c: None), token, self.clock, RECOVERY_LIMIT_S + wait_s)
        try:
            ctx.sleep(wait_s + (15 if it.fix == "wait" else 0))
            if it.fix == "settings":
                self.cfg.reload()
            if it.fix != "wait":
                with self.guard.transaction(token):
                    self.lease.acquire(ctx)
                    if it.fix != "focus":
                        self.services.recovery.run(ctx, 1 if it.fix == "popups" else 2)
            log.info("Fix done: %s", it.fixed)
        except Cancelled as e:
            log.info("Recovery ended early: %s", e.reason)
        except Exception as e:
            log.warning("Recovery step failed: %s", e)
        finally:
            self.guard.release_all()
            self.world.moved()
            self._to_running(only_from=State.RECOVERING)

    def _break(self, it) -> None:
        """Too many fixes in a short time: stop trying, say so, and have one more go later."""
        rest = max(0, round((self.health.open_until - self.clock.now()) / 60))
        more = f"Trying again in {rest} min" if self.health.trips < 3 else "Please have a look at the game"
        self.bus.emit("recovery", what="broken", title=it.title, why=it.words, more=more)
        self.pause(f"It kept getting stuck, last because: {it.words[0].lower() + it.words[1:]}. {more}")
        self._resting = True

    def _cannot_reconnect(self) -> str:
        if not self.cfg.get("server.auto_reconnect"):
            return "Rejoining automatically is turned off"
        return self.services.reconnector.problem()

    def _reconnect(self) -> None:
        with self._lock:
            why = self._reconnect_why
            if not self.machine.can(State.RECONNECTING) and self.state is not State.RECONNECTING:
                return
            self.machine.to(State.RECONNECTING, why)
            token = self._token = CancelToken("reconnect")
        ctx = TaskContext(self, Task("reconnect", "Reconnect", lambda c: None), token, self.clock)
        self._set_phase("Rejoining your private server")
        try:
            with self.guard.transaction(token):
                self.services.reconnector.run(ctx, why)
        except Cancelled as e:
            log.info("Rejoin interrupted: %s", e.reason)
            return                      # still wanted: it starts over after a pause, and stop has its own path
        except Exception as e:
            self._reconnect_why = ""
            log.error("Could not get back in: %s", e)
            self.bus.emit("connection", what="failed", why=str(e))
            self.stop(f"Could not get back in: {e}")
            return
        finally:
            self.guard.release_all()
        now = self.clock.now()
        self._reconnect_why = ""
        self.world.fresh_join(now)
        for t in self.queue.waiting():          # the same queue, each task from the start
            t.attempts = 0
        for r in self.routines:
            r.rejoined(self, now)
        if self._test_only:
            self._test_only = False
            self.stop("Test launch worked: Roblox is back in your server")
            return
        if why != TITLE:
            self.bus.emit("connection", what="back", why=why)
        self._to_running()

    # ================================================================ monitor
    def start_monitor(self) -> None:
        self._monitor = threading.Thread(target=self._monitor_loop, name="monitor", daemon=True)
        self._monitor.start()

    def _monitor_loop(self) -> None:
        performance.step_back()
        while not self._quit.is_set():
            began = self.clock.now()
            try:
                self.monitor_tick()
            except Exception:
                log.exception("The monitor hit an unexpected error")
            gap = self._scan_gap()
            self._quit.wait(max(0.05, gap - (self.clock.now() - began)))

    def _scan_gap(self) -> float:
        """Seconds until the next look. Rarely while nothing runs, or while there is nothing of Roblox to see."""
        if not self.machine.active or self.state is State.PAUSED:
            return performance.PASSIVE_S
        base = performance.mode(self.cfg).scan_s
        if self.state is State.RECONNECTING:
            return max(base, performance.PASSIVE_S)         # the rejoin does its own looking
        return max(base, performance.PASSIVE_S) if self.services.detector.blind else base

    def monitor_tick(self) -> None:
        """One look at the game. Sends no input."""
        with span("Watching the game"):
            snap = self.services.detector.scan(self.world, self.machine.active, self.watchdog.armed)
        self.watchdog.timeout_s = float(self.cfg.get("watchdog.timeout_s"))
        self.watchdog.diff = float(self.cfg.get("watchdog.diff"))
        self.watchdog.feed(snap.small, snap.key)
        self.bus.emit("scan", snap=snap)
        for event in snap.events:
            self._game_event(event)
        if self.state is State.RUNNING and snap.trouble:
            self.request_reconnect(snap.trouble)
        self._titles = self._titles + 1 if snap.screen == "title" else 0
        if self.state is State.RUNNING and self._titles >= 2 and not self._reconnect_why:
            with self._lock:                # started, or thrown back, to the title screen: press Start
                self._reconnect_why = TITLE
                self._cancel("disconnect")
        if self.state is State.RUNNING and self._plan(urgent_only=True):
            self.give_way()                 # a biome or merchant that won't wait
        if self.cfg.get("watchdog.enabled") and self.watchdog.stalled():
            with self._lock:
                if self._token is not None and self.state is State.RUNNING:
                    self._cancel("stall")
            self.guard.release_all()
        if self._resting and self.state is State.PAUSED and self.health.may_try_again():
            log.info("Rested long enough. Trying once more")
            self._resting = False
            self.health.open_until = 0.0
            with self._lock:
                self.guard.unlock()
                self._to_running_from_rest()
        self.services.ocr.rest()
        self._replace_stuck_worker()

    def _game_event(self, event: dict) -> None:
        kind = event["kind"]
        now, wall = self.clock.now(), self.clock.wall()
        if kind == "biome":
            if self.world.set_biome(event["name"], now, wall) and self.cfg.get("biome_watch.enabled"):
                log.info("Biome: %s", event["name"].title())
                self.bus.emit("biome", name=event["name"], wall=wall,
                              running=self.machine.active and not event.get("old"))
        elif kind == "time":
            self.world.set_time(
                event["name"],
                event.get("at", now),
                clock=event.get("clock", ""),
                solar_deg=event.get("solar_deg"),
                is_pm=event.get("is_pm"),
            )
        elif kind == "rolls":
            self.world.set_rolls_total(int(event["total"]), event.get("at", now))
        elif kind == "aura":
            name = (event["name"] or "").strip()
            if name.lower() in ("_none_", "none"):
                return
            if name.lower() == "nothing":
                name = ""
            if name != self.world.aura:
                self.world.aura = name
                self.bus.emit("aura", name=name, biome=self.world.biome,
                              running=self.machine.active and not event.get("old"))
        elif kind == "menu":
            self.world.in_menu = event["on"]
        elif kind == "merchant":
            log.info("Merchant: %s (%s)", event["name"], event["how"])
            self.bus.emit("merchant", name=event["name"], how=event["how"], running=self.machine.active)

    def _replace_stuck_worker(self) -> None:
        """A step that ignores its cancel is fenced off already; this gets the run going again without it."""
        with self._lock:
            now = self.clock.now()
            if self.state is State.STOPPING and now - self._stopping_at > STUCK_WORKER_S:
                self._gen += 1
                self._finish()
                return
            t = self._token
            if (t is None or not t.cancelled or now - self._cancelled_at < STUCK_WORKER_S
                    or self._worker is None or not self._worker.is_alive() or not self.machine.active):
                return
            log.error("A step did not let go after %d s. Carrying on without it", STUCK_WORKER_S)
            self._token = None
            self._gen += 1
            active = self.queue.active
            if active is not None:
                self.queue.finish(active)
            if self.state is State.RECOVERING:
                self.machine.to(State.RUNNING)
            self._spawn_worker()

    # ================================================================ helpers
    def _cancel(self, reason: str) -> None:
        if self._token is not None and self._token.cancel(reason):
            self._cancelled_at = self.clock.now()

    def give_way(self) -> None:
        """Ask the running step to stop for something urgent. It goes back in line."""
        with self._lock:
            active = self.queue.active
            if (active is not None and not active.urgent and self.state is State.RUNNING
                    and self.queue.better_waiting(active, self.clock.now())):
                self._cancel("preempt")

    def _to_running(self, only_from: State | None = None) -> None:
        with self._lock:
            if only_from is not None and self.state is not only_from:
                return
            if self.machine.can(State.RUNNING) and self.state is not State.PAUSED:
                begins = self.state is State.STARTING
                self.machine.to(State.RUNNING)
                if begins and self.world.biome:
                    self.bus.emit("here", biome=self.world.biome)

    def _to_running_from_rest(self) -> None:
        if self.state is State.PAUSED:
            self.world.moved()
            self.machine.to(State.RUNNING)

    def _reset_run(self) -> None:
        now = self.clock.now()
        self.queue.clear()
        if self.queue.active is not None:
            self.queue.finish(self.queue.active)
        self._token, self._reconnect_why, self._test_only = None, "", False
        self.health.fresh()
        self._skipped = {}
        self.started_at = now
        self.world.moved()
        self.world.reset_session_rolls()
        for r in self.routines:
            r.reset(self, now)

    def _finish(self) -> None:
        self.guard.release_all()
        self.watchdog.disarm()
        self.queue.clear()
        self._token = None
        why = self.machine.why
        if self.state is State.STOPPING:
            self.machine.to(State.IDLE, why)
            self.bus.emit("run", what="stopped", why=why)
            log.info("Stopped")

    def _set_phase(self, text: str) -> None:
        if text != self.phase:
            self.phase, self.step_name = text, ""
            self.bus.emit("phase", text=text)

    def on_step(self, task: Task, name: str) -> None:
        if name != self.step_name:
            self.step_name = name
            log.debug("%s: %s", task.title, name)
            self.bus.emit("step", key=task.key, title=task.title, name=name)

    def _state_changed(self, old: State, new: State, why: str) -> None:
        self._wake.set()
        self.bus.emit("state", old=old.value, new=new.value, why=why)
